package main

import (
	"fmt"
	"net"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
)

func TestBrowserPage(t *testing.T) {
	for _, tc := range []struct {
		method, path, accept, dest, upgrade string
		want                                bool
	}{
		{"GET", "/quark8s/dashboard?tab=1", "text/html", "", "", true},
		{"GET", "/quark8s/setup", "*/*", "document", "", true},
		{"GET", "/", "text/html", "", "", true},
		{"GET", "/quark8s/settings", "text/html", "empty", "", false},
		{"GET", "/quark8s/dashboard", "application/json", "", "", false},
		{"GET", "/quark8s/healthz", "text/html", "", "", false},
		{"GET", "/github/callback", "text/html", "", "", false},
		{"GET", "/quark8s/github/connect", "text/html", "", "", false},
		{"GET", "/", "text/html", "", "websocket", false},
		{"POST", "/quark8s/dashboard", "text/html", "document", "", false},
		{"HEAD", "/quark8s/dashboard", "text/html", "", "", false},
	} {
		r := httptest.NewRequest(tc.method, tc.path, nil)
		r.Header.Set("Accept", tc.accept)
		r.Header.Set("Sec-Fetch-Dest", tc.dest)
		r.Header.Set("Upgrade", tc.upgrade)
		if got := browserPage(r); got != tc.want {
			t.Errorf("%+v: got %t", tc, got)
		}
	}
}

func TestConnectionStages(t *testing.T) {
	b := new(bridge)
	const host = "test.ts.net:8443"
	const path = "/quark8s/dashboard?tab=1"
	request := func(method string) *httptest.ResponseRecorder {
		r := httptest.NewRequest(method, "https://"+host+path, nil)
		r.Header.Set("Accept", "text/html")
		r.Header.Set("X-Forwarded-Proto", "https")
		w := httptest.NewRecorder()
		b.ServeHTTP(w, r)
		return w
	}
	check := func(stage string) {
		t.Helper()
		w := request("GET")
		if w.Code != 503 || w.Header().Get("Cache-Control") != "no-store" || w.Header().Get("Retry-After") != "3" || !strings.Contains(w.Body.String(), `http-equiv="refresh" content="3"`) || !strings.Contains(w.Body.String(), `aria-current="step">`+stage) {
			t.Errorf("bad startup response: %d %s", w.Code, w.Body)
		}
	}
	check("Connect to the cluster")
	if w := request("POST"); w.Code != 503 || strings.Contains(w.Body.String(), "refresh") {
		t.Fatal("replayed POST")
	}
	for _, code := range []int{502, 504, 503, 403, 200} {
		s := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			if r.Host != host || r.RequestURI != path || r.Header.Get("X-Forwarded-Proto") != "https" {
				t.Errorf("forwarded to %s %s", r.Host, r.RequestURI)
			}
			w.WriteHeader(code)
			fmt.Fprint(w, "upstream")
		}))
		b.upstream.Store(newProxy(s.Listener.Addr().(*net.TCPAddr).Port))
		if code == 502 || code == 504 {
			check("Reach the workspace gateway")
		} else if w := request("GET"); w.Code != code || w.Body.String() != "upstream" {
			t.Errorf("lost upstream page %d", code)
		}
		if w := request("POST"); w.Code != code || w.Body.String() != "upstream" {
			t.Error("changed POST response")
		}
		s.Close()
		check("Connect to the cluster")
	}
}

func TestForwardedPort(t *testing.T) {
	for line, want := range map[string]int{
		"Forwarding from 127.0.0.1:32768 -> 8080": 32768,
		"Forwarding from 0.0.0.0:32768 -> 8080":   0,
		"Forwarding from 127.0.0.1:32768 -> 80":   0,
		"Forwarding from 127.0.0.1:65536 -> 8080": 0,
		"Handling connection for 8080":            0,
	} {
		if got := forwardedPort(line); got != want {
			t.Errorf("port for %q: %d", line, got)
		}
	}
}
