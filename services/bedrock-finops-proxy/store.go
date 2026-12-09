package main

import (
	"bytes"
	"context"
	"errors"
	"strconv"
	"time"

	"github.com/aws/aws-sdk-go-v2/aws"
	"github.com/aws/aws-sdk-go-v2/service/dynamodb"
	"github.com/aws/aws-sdk-go-v2/service/dynamodb/types"
	"github.com/aws/aws-sdk-go-v2/service/s3"
)

// DynamoDB holds daily quota and in-flight activity keys (one UpdateItem per request start/end/meter).
// Move the realtime table to Valkey/ElastiCache if latency or write volume demands it.

type userSettings struct {
	DailyLimitUSD   float64 // 0 = use the default
	PromptLogOptOut bool
}

type ledgerEntry struct {
	User, Actor, ActorUID, Model, RequestID, UpstreamRequestID string
	Time                                                       time.Time
	Usage                                                      usage
	CostUSD                                                    float64
	Status                                                     int
	Partial                                                    bool // client went away before invocationMetrics
}

type store interface {
	User(ctx context.Context, user string) (userSettings, error)
	Spend(ctx context.Context, user, day string) (float64, error)
	AddSpend(ctx context.Context, user, day string, usd float64) error
	Activity(ctx context.Context, actor string, delta int) error
	Ledger(ctx context.Context, e ledgerEntry) error
	PromptLog(ctx context.Context, key string, body []byte) error
}

type awsStore struct {
	ddb                          *dynamodb.Client
	s3                           *s3.Client
	users, ledger, realtime, bkt string
}

func quotaKey(user, day string) string { return "quota:daily:" + user + ":" + day }
func activityKey(actor string) string  { return "actor:activity:" + actor }

func s(v string) types.AttributeValue   { return &types.AttributeValueMemberS{Value: v} }
func n(v string) types.AttributeValue   { return &types.AttributeValueMemberN{Value: v} }
func ni(v int64) types.AttributeValue   { return n(strconv.FormatInt(v, 10)) }
func nf(v float64) types.AttributeValue { return n(strconv.FormatFloat(v, 'f', 8, 64)) }
func ttl(d time.Duration) types.AttributeValue {
	return ni(time.Now().Add(d).Unix())
}

func (a *awsStore) User(ctx context.Context, user string) (userSettings, error) {
	out, err := a.ddb.GetItem(ctx, &dynamodb.GetItemInput{
		TableName: &a.users, Key: map[string]types.AttributeValue{"pk": s("USER#" + user)},
		ProjectionExpression: aws.String("daily_limit_usd, prompt_log_opt_out"),
	})
	if err != nil {
		return userSettings{}, err
	}
	var u userSettings
	if v, ok := out.Item["daily_limit_usd"].(*types.AttributeValueMemberN); ok {
		u.DailyLimitUSD, _ = strconv.ParseFloat(v.Value, 64)
	}
	if v, ok := out.Item["prompt_log_opt_out"].(*types.AttributeValueMemberBOOL); ok {
		u.PromptLogOptOut = v.Value
	}
	return u, nil
}

func (a *awsStore) Spend(ctx context.Context, user, day string) (float64, error) {
	out, err := a.ddb.GetItem(ctx, &dynamodb.GetItemInput{
		TableName: &a.realtime, Key: map[string]types.AttributeValue{"pk": s(quotaKey(user, day))},
		ConsistentRead: aws.Bool(true),
	})
	if err != nil {
		return 0, err
	}
	v, ok := out.Item["spend_usd"].(*types.AttributeValueMemberN)
	if !ok {
		return 0, nil
	}
	return strconv.ParseFloat(v.Value, 64)
}

func (a *awsStore) AddSpend(ctx context.Context, user, day string, usd float64) error {
	_, err := a.ddb.UpdateItem(ctx, &dynamodb.UpdateItemInput{
		TableName: &a.realtime, Key: map[string]types.AttributeValue{"pk": s(quotaKey(user, day))},
		UpdateExpression:          aws.String("ADD spend_usd :c SET #ttl = if_not_exists(#ttl, :ttl)"),
		ExpressionAttributeNames:  map[string]string{"#ttl": "ttl"},
		ExpressionAttributeValues: map[string]types.AttributeValue{":c": nf(usd), ":ttl": ttl(48 * time.Hour)},
	})
	return err
}

// Activity feeds workspace-gateway's idle check: in_flight counts open Bedrock requests, last_ts is the
// last start or end. A crashed pod leaks +1, so readers must treat in_flight>0 with an old last_ts as stale.
func (a *awsStore) Activity(ctx context.Context, actor string, delta int) error {
	_, err := a.ddb.UpdateItem(ctx, &dynamodb.UpdateItemInput{
		TableName: &a.realtime, Key: map[string]types.AttributeValue{"pk": s(activityKey(actor))},
		UpdateExpression:         aws.String("ADD in_flight :d SET last_ts = :now, #ttl = :ttl"),
		ExpressionAttributeNames: map[string]string{"#ttl": "ttl"},
		ExpressionAttributeValues: map[string]types.AttributeValue{
			":d": ni(int64(delta)), ":now": ni(time.Now().Unix()), ":ttl": ttl(24 * time.Hour),
		},
	})
	return err
}

func (a *awsStore) Ledger(ctx context.Context, e ledgerEntry) error {
	_, err := a.ddb.PutItem(ctx, &dynamodb.PutItemInput{
		TableName: &a.ledger,
		Item: map[string]types.AttributeValue{
			"pk": s("USER#" + e.User), "sk": s("TS#" + e.Time.UTC().Format(time.RFC3339Nano) + "#" + e.RequestID),
			"actor": s(e.Actor), "actor_uid": s(e.ActorUID), "model_id": s(e.Model),
			"input_tokens": ni(e.Usage.Input), "output_tokens": ni(e.Usage.Output),
			"cache_read_tokens": ni(e.Usage.CacheRead), "cache_write_tokens": ni(e.Usage.CacheWrite),
			"cache_write_1h_tokens": ni(e.Usage.CacheWrite1h),
			"cost_usd":              nf(e.CostUSD), "pricing_version": s(pricingVersion), "status": ni(int64(e.Status)),
			"partial": &types.AttributeValueMemberBOOL{Value: e.Partial}, "upstream_request_id": s(e.UpstreamRequestID),
			"ttl": ttl(90 * 24 * time.Hour),
		},
	})
	return err
}

func (a *awsStore) PromptLog(ctx context.Context, key string, body []byte) error {
	if a.bkt == "" {
		return errors.New("prompt log bucket not configured")
	}
	_, err := a.s3.PutObject(ctx, &s3.PutObjectInput{
		Bucket: &a.bkt, Key: &key, Body: bytes.NewReader(body), ContentType: aws.String("application/json"),
	}) // SSE-KMS comes from the bucket default
	return err
}
