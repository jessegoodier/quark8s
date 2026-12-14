package main

// Shared look for every quark8s page (AGENTS.md: all of them live under /quark8s/): the GitHub-dark (Primer) palette
// and wheel logo of the landing page (website/public/index.html, favicon.svg), laid out like GitHub's settings pages.

import (
	"fmt"
	"html"
	"html/template"
	"net/http"
	"strings"

	"rsc.io/qr"
	"workspace-gateway/internal/theme"
)

// quark8s's own pages. Everything else on the host is the user's Quark, which owns /settings/* and friends.
const (
	platformPath    = "/quark8s"
	dashboardPath   = theme.DashboardPath        // the signed-in user's home: their workspaces and updates (dashboard.go)
	updatePath      = dashboardPath + "/update"  // review and confirm a workspace update (dashboard.go)
	settingsPath    = theme.SettingsPath         // the signed-in user's workspace setup
	advancedPath    = settingsPath + "/advanced" // Quark app pairing, extra workspaces; quark8s_admins only (onboard.go)
	adminPath       = platformPath + "/admin"    // admin.go
	groupsPath      = adminPath + "/groups"      // groups.go (resourcesPath: resources.go)
	githubAdminPath = adminPath + "/github"      // github_app.go
	githubPath      = platformPath + "/github/connect"
	healthPath      = platformPath + "/healthz"
)

const (
	logoSVG  = theme.Logo
	pageHead = theme.Head
	pageBar  = theme.Bar
	pageEnd  = theme.End
)

// navBar renders the shared top header and <main> wrapper so every page under /quark8s/ shows the same navigation links
// (Dashboard and Settings for all users, plus Workspaces, Resources, and Groups for admins) with aria-current on the
// active section.
func navBar(current string, admin, wide bool) template.HTML {
	links := [][2]string{{dashboardPath, "Dashboard"}, {settingsPath, "Settings"}}
	if admin {
		links = append(links, [2]string{adminPath, "Workspaces"}, [2]string{resourcesPath, "Resources"}, [2]string{groupsPath, "Groups"}, [2]string{githubAdminPath, "GitHub"})
	}
	var nav strings.Builder
	for _, l := range links {
		cur := ""
		if l[0] == current {
			cur = ` aria-current="page"`
		}
		nav.WriteString(`<a href="` + l[0] + `"` + cur + `>` + l[1] + `</a>`)
	}
	cls := "wrap"
	if wide {
		cls = "wrap wide"
	}
	//nolint:gosec // static nav paths, labels, logoSVG and cls constants only
	return template.HTML(`</head><body>
<header class="top"><a class="brand" href="` + dashboardPath + `">` + logoSVG + `quark8s</a>
<nav class="topnav" aria-label="quark8s">` + nav.String() + `</nav></header>
<main class="` + cls + `">`)
}

// adminBar is navBar for admin pages: the full admin nav and a wider column.
func adminBar(current string) string { return string(navBar(current, true, true)) }

// shell writes a small standalone page (errors, GitHub connect results); bodyHTML must already be escaped.
func shell(w http.ResponseWriter, code int, title, bodyHTML string) {
	w.Header().Set("Content-Type", "text/html; charset=utf-8")
	w.Header().Set("Cache-Control", "no-store")
	w.WriteHeader(code)
	t := html.EscapeString(title)
	fmt.Fprintf(w, "%s<title>%s · quark8s</title>%s<div style=\"max-width:640px;margin:0 auto\"><h1>%s</h1>%s"+
		"<p class=\"muted\"><a href=\"%s\">Back to settings</a></p></div>%s",
		pageHead, t, pageBar, t, bodyHTML, settingsPath, pageEnd)
}

// qrSVG renders s as an inline SVG QR code, the same payload `quark pair` prints in the terminal.
func qrSVG(s string) template.HTML {
	c, err := qr.Encode(s, qr.M)
	if err != nil {
		return ""
	}
	var b strings.Builder
	q := 4 // quiet zone, in modules
	fmt.Fprintf(&b, `<svg viewBox="0 0 %d %d" shape-rendering="crispEdges" role="img" aria-label="Pairing QR code"><path fill="#000" d="`,
		c.Size+2*q, c.Size+2*q)
	for y := 0; y < c.Size; y++ {
		for x := 0; x < c.Size; x++ {
			if c.Black(x, y) {
				fmt.Fprintf(&b, "M%d %dh1v1h-1z", x+q, y+q)
			}
		}
	}
	b.WriteString(`"/></svg>`)
	return template.HTML(b.String()) //nolint:gosec // only digits and fixed SVG path markup; s never reaches output as text
}
