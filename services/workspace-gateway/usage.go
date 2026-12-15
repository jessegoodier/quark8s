package main

// "Your usage today" on the dashboard: the signed-in user's own awake hours and CPU hours since 00:00 UTC (Prometheus,
// atelet's series for their atespace, as resources.go reads them) and, with Bedrock, today's spend against their daily
// limit (bedrock-finops-proxy's realtime counter). A source that is off or fails is left out; the page still renders.

import (
	"context"
	"errors"
	"fmt"
	"log/slog"
	"regexp"
	"sync"
	"time"

	"github.com/aws/aws-sdk-go-v2/service/dynamodb"
	"github.com/aws/aws-sdk-go-v2/service/dynamodb/types"
)

// usageAtespace is what an atespace looks like (registry.go: "u-" + a DNS-label id). It goes into PromQL, so anything
// else is refused rather than escaped.
var usageAtespace = regexp.MustCompile(`^u-[a-z0-9-]{1,61}$`)

type userUsage struct {
	Prometheus           bool // AwakeHours and CPUHours were read
	AwakeHours, CPUHours float64
	Bedrock              bool // SpendUSD and LimitUSD were read
	SpendUSD, LimitUSD   float64
}

// usageToday reads ws's owner's usage since 00:00 UTC. All of the user's workspaces share one atespace and one daily
// Bedrock quota, so it is the user's total. nil when there is nothing to show.
func (g *gateway) usageToday(ctx context.Context, ws *workspace, extras ...*workspace) *userUsage {
	if ws == nil {
		return nil
	}
	ctx, cancel := context.WithTimeout(ctx, 3*time.Second)
	defer cancel()
	now := time.Now().UTC()
	if g.admin != nil && g.admin.now != nil {
		now = g.admin.now().UTC()
	} else if g.resources != nil && g.resources.now != nil {
		now = g.resources.now().UTC()
	}

	hasBedrock := ws.Bedrock
	for _, x := range extras {
		if x != nil && x.Bedrock {
			hasBedrock = true
			break
		}
	}

	var (
		wg                    sync.WaitGroup
		wantProm, wantBedrock bool
		awake, cpu            float64
		awakeErr, cpuErr      error
		spend                 float64
		spendErr              error
	)
	if g.resources != nil && usageAtespace.MatchString(ws.Ref.atespace) {
		wantProm = true
		// At least 5m, as atelet samples each minute; "It was running", every 2 minutes, as resources.go counts.
		over := promDur(max(int64(now.Sub(now.Truncate(24*time.Hour)).Seconds()), 300))
		sel := fmt.Sprintf(`{ate_template_atespace=%q}`, ws.Ref.atespace)
		one := func(q string) (float64, error) {
			rs, err := g.resources.prom.query(ctx, q)
			if err != nil || len(rs) != 1 { // no series: it didn't run today
				return 0, err
			}
			return *rs[0].values[0], nil
		}
		wg.Add(2)
		go func() {
			defer wg.Done()
			awake, awakeErr = one("count_over_time(sum(ate_actor_stats_memory_working_set_bytes" + sel + ")[" + over + ":2m]) / 30")
		}()
		go func() {
			defer wg.Done()
			cpu, cpuErr = one("sum(increase(ate_actor_stats_cpu_time_seconds_total" + sel + "[" + over + "])) / 3600")
		}()
	}
	a := g.admin
	if a != nil && a.ddb != nil && a.realtime != "" && hasBedrock {
		wantBedrock = true
		day := now.Format("2006-01-02")
		wg.Add(1)
		go func() {
			defer wg.Done()
			spend, spendErr = a.spendToday(ctx, ws.User, day)
		}()
	}
	wg.Wait()

	u := &userUsage{}
	if wantProm {
		if err := errors.Join(awakeErr, cpuErr); err != nil {
			slog.Warn("usage", "user", ws.User, "err", err)
		} else {
			u.Prometheus, u.AwakeHours, u.CPUHours = true, awake, cpu
		}
	}
	if wantBedrock {
		if spendErr != nil {
			slog.Warn("usage spend", "user", ws.User, "err", spendErr)
		} else {
			u.Bedrock, u.SpendUSD, u.LimitUSD = true, spend, a.defaultLimit
			if ws.DailyLimitUSD > 0 {
				u.LimitUSD = ws.DailyLimitUSD
			}
		}
	}
	if !u.Prometheus && !u.Bedrock {
		return nil
	}
	return u
}

// spendToday is user's Bedrock spend on day (UTC), from the counter readRealtime reads. BatchGetItem, as that is all
// the gateway's IAM allows on the realtime table (AdminReadCounters, github.tf).
func (a *adminSource) spendToday(ctx context.Context, user, day string) (float64, error) {
	out, err := a.ddb.BatchGetItem(ctx, &dynamodb.BatchGetItemInput{RequestItems: map[string]types.KeysAndAttributes{
		a.realtime: {Keys: []map[string]types.AttributeValue{key("quota:daily:" + user + ":" + day)}}}})
	if err != nil {
		return 0, err
	}
	if len(out.UnprocessedKeys) > 0 {
		return 0, fmt.Errorf("throttled")
	}
	for _, it := range out.Responses[a.realtime] {
		return numF(it, "spend_usd"), nil
	}
	return 0, nil // nothing spent today
}
