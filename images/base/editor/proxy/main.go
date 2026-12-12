// workspace-web serves the browser applications on the workspace's HTTP port.
// WORKSPACE_UI selects the primary UI on "/": "quark" (default, :8082), "t3" (:8083) or "paperclip" (:8084).
// VSCodium Web is always served on /code/* (:8787).
package main

import (
	"fmt"
	"log"
	"net/http"
	"net/http/httputil"
	"net/url"
	"os"
	"strings"
	"time"
)

func main() {
	port, err := primaryPort(os.Getenv("WORKSPACE_UI"))
	if err != nil {
		log.Fatal(err)
	}
	server := &http.Server{
		Addr:              ":8080",
		Handler:           workspaceWeb(primaryProxy(port), loopbackProxy("8787")),
		ReadHeaderTimeout: 10 * time.Second,
		IdleTimeout:       60 * time.Second,
	}
	log.Fatal(server.ListenAndServe())
}

// primaryPort maps WORKSPACE_UI to the loopback port that owns "/".
// Fails closed on unknown values so a misconfigured template does not silently serve the wrong UI.
func primaryPort(ui string) (string, error) {
	switch strings.ToLower(strings.TrimSpace(ui)) {
	case "", "quark":
		return "8082", nil
	case "paperclip":
		return "8084", nil
	case "t3":
		return "8083", nil
	default:
		return "", fmt.Errorf("unsupported WORKSPACE_UI %q (want quark, t3 or paperclip)", ui)
	}
}

// Paperclip trusts its loopback caller. Validate the browser origin before
// presenting the local Host and Origin to its board API and WebSockets.
func primaryProxy(port string) http.Handler {
	proxy := loopbackProxy(port)
	if port != "8084" {
		return proxy
	}
	rewrite := proxy.Rewrite
	proxy.Rewrite = func(r *httputil.ProxyRequest) {
		rewrite(r)
		r.Out.Host = r.Out.URL.Host
		if r.In.Header.Get("Origin") != "" {
			r.Out.Header.Set("Origin", "http://"+r.Out.Host)
		}
	}
	return paperclipHandler(proxy, waitForPaperclip("http://127.0.0.1:8084/api/health"))
}

// Substrate cancels individual checks quickly. Let a single local health check
// finish even if its caller has gone away. Paperclip is the entrypoint's main
// child, so a server exit also terminates this workspace and its readiness.
func waitForPaperclip(url string) <-chan struct{} {
	ready := make(chan struct{})
	go func() {
		client := &http.Client{Timeout: 8 * time.Second}
		for {
			resp, err := client.Get(url)
			if err == nil {
				resp.Body.Close()
				if resp.StatusCode == http.StatusOK {
					close(ready)
					return
				}
			}
			time.Sleep(time.Second)
		}
	}()
	return ready
}

func paperclipHandler(proxy http.Handler, ready <-chan struct{}) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if !allowsEditorOrigin(r) {
			http.Error(w, "Paperclip requests must come from the workspace origin.", http.StatusForbidden)
			return
		}
		if r.URL.Path == "/quark8s/ready" && r.Method == http.MethodGet {
			w.Header().Set("Cache-Control", "no-store")
			select {
			case <-ready:
				w.WriteHeader(http.StatusOK)
			default:
				w.WriteHeader(http.StatusServiceUnavailable)
			}
			return
		}
		proxy.ServeHTTP(w, r)
	})
}

func loopbackProxy(port string) *httputil.ReverseProxy {
	return &httputil.ReverseProxy{
		Rewrite: func(r *httputil.ProxyRequest) {
			r.Out.URL.Scheme = "http"
			r.Out.URL.Host = "127.0.0.1:" + port
			// Both apps need the browser's Host. VSCodium also consults proxy headers
			// when building its remote authority, so use Host as the sole source.
			r.Out.Host = r.In.Host
			r.Out.Header.Del("X-Original-Host")
			r.Out.Header.Del("X-Forwarded-Port")
		},
	}
}

func workspaceWeb(quark, editor http.Handler) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/code" && !strings.HasPrefix(r.URL.Path, "/code/") {
			quark.ServeHTTP(w, r)
			return
		}
		if !allowsEditorOrigin(r) {
			http.Error(w, "Editor requests must come from the workspace origin.", http.StatusForbidden)
			return
		}
		editor.ServeHTTP(w, r)
	})
}

// The editor can change files and run terminals using the workspace's SSO session.
// Browser WebSockets must carry the workspace origin. Ordinary same-origin GETs
// and navigations may omit Origin.
func allowsEditorOrigin(r *http.Request) bool {
	origins := r.Header.Values("Origin")
	if len(origins) == 0 {
		isRead := r.Method == http.MethodGet || r.Method == http.MethodHead
		return isRead && r.Header.Get("Upgrade") == ""
	}
	if len(origins) != 1 {
		return false
	}
	origin, err := url.Parse(origins[0])
	if err != nil || origin.User != nil || origin.Host == "" || origin.Path != "" ||
		origin.RawQuery != "" || origin.ForceQuery || origin.Fragment != "" {
		return false
	}
	switch origin.Scheme {
	case "http", "https":
		return strings.EqualFold(origin.Host, r.Host)
	default:
		return false
	}
}
