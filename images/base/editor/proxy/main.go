// workspace-web serves the browser applications on the workspace's HTTP port.
// WORKSPACE_UI selects the primary UI on "/": "quark" (default, :8082) or "t3" (:8083).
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
		Handler:           workspaceWeb(loopbackProxy(port), loopbackProxy("8787")),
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
	case "t3":
		return "8083", nil
	default:
		return "", fmt.Errorf("unsupported WORKSPACE_UI %q (want quark or t3)", ui)
	}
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
