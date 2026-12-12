package main

import (
	"bufio"
	"context"
	"crypto/tls"
	"crypto/x509"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"net"
	"net/http"
	"net/url"
	"os"
	"strconv"
	"strings"
	"time"
)

// targetActorHeader is Substrate's atenet.TargetActorHeader ("<atespace>/<actor>"). The router reads it only from the
// outer CONNECT request; headers inside the tunnel are never used for routing.
const targetActorHeader = "ate-target-actor"

// routerDialer opens CONNECT-TLS tunnels to actors through atenet-router (Substrate internal/ateclient/router.go),
// presenting the pod's podidentity certificate and verifying the router's servicedns certificate.
type routerDialer struct {
	addr       string // atenet-router.ate-system.svc:8444
	serverName string // atenet-router.ate-system.svc
	certFile   string // projected podCertificate credential bundle (key + chain in one PEM)
	caFile     string // projected servicedns ClusterTrustBundle
	resumeWait time.Duration
	// revert puts a CRASHED actor back to SUSPENDED on its last snapshot, so the router's next resume can restore it.
	revert func(ctx context.Context, atespace, actor string) error
}

// tlsConfig re-reads both files on every dial: kubelet rotates the pod certificate (and the trust bundle) in place.
func (d *routerDialer) tlsConfig() (*tls.Config, error) {
	bundle, err := os.ReadFile(d.certFile)
	if err != nil {
		return nil, err
	}
	cert, err := tls.X509KeyPair(bundle, bundle) // each side skips the other's PEM blocks
	if err != nil {
		return nil, fmt.Errorf("client credential bundle: %w", err)
	}
	ca, err := os.ReadFile(d.caFile)
	if err != nil {
		return nil, err
	}
	pool := x509.NewCertPool()
	if !pool.AppendCertsFromPEM(ca) {
		return nil, errors.New("router CA bundle has no certificates")
	}
	return &tls.Config{
		ServerName:   d.serverName,
		RootCAs:      pool,
		Certificates: []tls.Certificate{cert},
		MinVersion:   tls.VersionTLS12,
	}, nil
}

// statusError is a non-2xx CONNECT response from the router.
type statusError struct {
	code int
	msg  string
}

func (e *statusError) Error() string { return fmt.Sprintf("router CONNECT: %d %s", e.code, e.msg) }

// dialActor opens a tunnel to port on atespace/actor. While the router is resuming the actor it parks the CONNECT for
// only --parked-request-budget (5s) and then answers 503/504, so retry those until resumeWait has passed.
func (d *routerDialer) dialActor(ctx context.Context, atespace, actor string, port int) (net.Conn, error) {
	deadline := time.Now().Add(d.resumeWait)
	for reverted := false; ; {
		c, err := d.connectOnce(ctx, atespace, actor, port)
		var se *statusError
		// The node under a running actor went away: Substrate marks it CRASHED and never resumes it by itself.
		if errors.As(err, &se) && !reverted && d.revert != nil && strings.Contains(se.msg, "ACTOR_STATE_CRASHED") {
			reverted = true
			if rerr := d.revert(ctx, atespace, actor); rerr != nil {
				return nil, fmt.Errorf("%w (revert: %w)", err, rerr)
			}
			slog.Warn("reverted crashed actor to its last snapshot", "actor", atespace+"/"+actor)
			continue
		}
		if err == nil || !errors.As(err, &se) || (se.code != http.StatusServiceUnavailable && se.code != http.StatusGatewayTimeout) || time.Now().After(deadline) {
			return c, err
		}
		select {
		case <-ctx.Done():
			return nil, ctx.Err()
		case <-time.After(time.Second):
		}
	}
}

func (d *routerDialer) connectOnce(ctx context.Context, atespace, actor string, port int) (net.Conn, error) {
	cfg, err := d.tlsConfig()
	if err != nil {
		return nil, err
	}
	raw, err := (&net.Dialer{Timeout: 10 * time.Second, KeepAlive: 30 * time.Second}).DialContext(ctx, "tcp", d.addr)
	if err != nil {
		return nil, err
	}
	conn := tls.Client(raw, cfg)
	stop := context.AfterFunc(ctx, func() { _ = conn.Close() })
	defer stop()
	if err := conn.HandshakeContext(ctx); err != nil {
		_ = conn.Close()
		return nil, fmt.Errorf("router TLS handshake: %w", err)
	}
	dest := net.JoinHostPort(actor, strconv.Itoa(port))
	req := &http.Request{
		Method: http.MethodConnect,
		URL:    &url.URL{Host: dest},
		Host:   dest,
		Header: http.Header{targetActorHeader: {atespace + "/" + actor}},
	}
	if err := req.Write(conn); err != nil {
		_ = conn.Close()
		return nil, err
	}
	br := bufio.NewReader(conn)
	resp, err := http.ReadResponse(br, req)
	if err != nil {
		_ = conn.Close()
		return nil, fmt.Errorf("router CONNECT response: %w", err)
	}
	if resp.StatusCode/100 != 2 {
		body, _ := io.ReadAll(io.LimitReader(resp.Body, 4<<10))
		_ = resp.Body.Close()
		_ = conn.Close()
		return nil, &statusError{code: resp.StatusCode, msg: strings.TrimSpace(string(body))}
	}
	if !stop() { // ctx ended (and closed conn) after the response arrived
		return nil, ctx.Err()
	}
	return &tunnelConn{Conn: conn, r: br}, nil
}

// tunnelConn returns the bytes http.ReadResponse buffered past the CONNECT response first.
type tunnelConn struct {
	net.Conn
	r *bufio.Reader
}

func (c *tunnelConn) Read(p []byte) (int, error) { return c.r.Read(p) }

// upstreamHost encodes an actor as the outbound URL host, so http.Transport pools connections per actor and DialContext
// can recover it. Atespace and actor names are DNS labels, so the first dot separates them.
func upstreamHost(atespace, actor string, port int) string {
	return net.JoinHostPort(actor+"."+atespace, strconv.Itoa(port))
}

// DialContext is the http.Transport hook: addr comes from upstreamHost.
func (d *routerDialer) DialContext(ctx context.Context, _, addr string) (net.Conn, error) {
	host, portStr, err := net.SplitHostPort(addr)
	if err != nil {
		return nil, err
	}
	actor, atespace, ok := strings.Cut(host, ".")
	port, perr := strconv.Atoi(portStr)
	if !ok || perr != nil {
		return nil, fmt.Errorf("bad upstream address %q", addr)
	}
	return d.dialActor(ctx, atespace, actor, port)
}
