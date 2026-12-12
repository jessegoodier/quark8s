package main

import (
	"net/http"
	"net/http/httptest"
	"testing"
	"time"
)

func TestEditorOriginPolicy(t *testing.T) {
	for _, tc := range []struct {
		name    string
		method  string
		origins []string
		upgrade string
		allowed bool
	}{
		{name: "navigation", method: "GET", allowed: true},
		{name: "same origin", method: "GET", origins: []string{"https://workspace.example:8443"}, allowed: true},
		{name: "same origin websocket", method: "GET", origins: []string{"https://workspace.example:8443"}, upgrade: "websocket", allowed: true},
		{name: "websocket without origin", method: "GET", upgrade: "websocket"},
		{name: "post without origin", method: "POST"},
		{name: "same origin post", method: "POST", origins: []string{"https://workspace.example:8443"}, allowed: true},
		{name: "cross origin", method: "GET", origins: []string{"https://another.example:8443"}},
		{name: "different port", method: "GET", origins: []string{"https://workspace.example:8080"}},
		{name: "opaque origin", method: "GET", origins: []string{"null"}},
		{name: "invalid origin URL", method: "GET", origins: []string{"https://workspace.example:8443/path"}},
		{name: "multiple origins", method: "GET", origins: []string{"https://workspace.example:8443", "https://another.example"}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			r := httptest.NewRequest(tc.method, "http://workspace.example:8443/code/", nil)
			for _, origin := range tc.origins {
				r.Header.Add("Origin", origin)
			}
			if tc.upgrade != "" {
				r.Header.Set("Upgrade", tc.upgrade)
			}
			if got := allowsEditorOrigin(r); got != tc.allowed {
				t.Fatalf("allowsEditorOrigin = %t, want %t", got, tc.allowed)
			}
		})
	}
}

func TestPrimaryPortPolicy(t *testing.T) {
	for _, tc := range []struct {
		ui      string
		want    string
		wantErr bool
	}{
		{ui: "", want: "8082"},
		{ui: "quark", want: "8082"},
		{ui: "QUARK", want: "8082"},
		{ui: "paperclip", want: "8084"},
		{ui: "t3", want: "8083"},
		{ui: " T3 ", want: "8083"},
		{ui: "other", wantErr: true},
	} {
		got, err := primaryPort(tc.ui)
		if (err != nil) != tc.wantErr {
			t.Errorf("primaryPort(%q) err=%v, wantErr=%t", tc.ui, err, tc.wantErr)
			continue
		}
		if got != tc.want {
			t.Errorf("primaryPort(%q) = %q, want %q", tc.ui, got, tc.want)
		}
	}
}

func TestWorkspaceRoutes(t *testing.T) {
	quark := http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) { w.WriteHeader(http.StatusNoContent) })
	editor := http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) { w.WriteHeader(http.StatusOK) })
	for path, want := range map[string]int{
		"/": 204, "/v1/health": 204, "/codebase": 204, "/code": 200, "/code/?folder=%2Fhome%2Fdev": 200,
	} {
		w := httptest.NewRecorder()
		workspaceWeb(quark, editor).ServeHTTP(w, httptest.NewRequest("GET", path, nil))
		if w.Code != want {
			t.Errorf("%s returned %d, want %d", path, w.Code, want)
		}
	}
}

func TestPaperclipOrigin(t *testing.T) {
	for _, origin := range []string{"", "https://elsewhere.example"} {
		r := httptest.NewRequest("POST", "https://workspace.example/api/companies", nil)
		if origin != "" {
			r.Header.Set("Origin", origin)
		}
		w := httptest.NewRecorder()
		paperclipHandler(http.NotFoundHandler(), nil).ServeHTTP(w, r)
		if w.Code != http.StatusForbidden {
			t.Fatalf("%q: got %d", origin, w.Code)
		}
	}
}

func TestPaperclipReadiness(t *testing.T) {
	started, release := make(chan struct{}), make(chan struct{})
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		close(started)
		<-release
		w.WriteHeader(http.StatusOK)
	}))
	defer server.Close()
	ready := waitForPaperclip(server.URL)
	handler := paperclipHandler(http.NotFoundHandler(), ready)
	check := func(want int) {
		r := httptest.NewRequest("GET", "http://workspace.example/quark8s/ready", nil)
		w := httptest.NewRecorder()
		handler.ServeHTTP(w, r)
		if w.Code != want {
			t.Errorf("got %d, want %d", w.Code, want)
		}
	}
	<-started
	check(503)
	check(503)
	close(release)
	select {
	case <-ready:
		check(200)
	case <-time.After(3 * time.Second):
		t.Fatal("never ready")
	}
}
