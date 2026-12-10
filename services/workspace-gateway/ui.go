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
)

// quark8s's own pages. Everything else on the host is the user's Quark, which owns /settings/* and friends.
const (
	platformPath  = "/quark8s"
	dashboardPath = platformPath + "/dashboard" // the signed-in user's home: their workspaces and updates (dashboard.go)
	updatePath    = dashboardPath + "/update"   // review and confirm a workspace update (dashboard.go)
	settingsPath  = platformPath + "/settings"  // the signed-in user's workspace setup
	advancedPath  = settingsPath + "/advanced"  // Quark app pairing, extra workspaces; quark8s_admins only (onboard.go)
	adminPath     = platformPath + "/admin"     // admin.go
	groupsPath    = adminPath + "/groups"       // groups.go (resourcesPath: resources.go)
	githubPath    = platformPath + "/github/connect"
	healthPath    = platformPath + "/healthz"
)

const logoSVG = `<svg viewBox="0 0 32 32" width="32" height="32" fill="none" aria-hidden="true"><defs><linearGradient id="lg" x1="0" y1="0" x2="1" y2="1"><stop offset="0" stop-color="#79c0ff"/><stop offset="1" stop-color="#d2a8ff"/></linearGradient></defs><rect width="32" height="32" rx="7" fill="#161b22"/><g transform="translate(16 16)" stroke="url(#lg)" stroke-linecap="round"><circle r="9.75" stroke-width="2"/><circle r="2.75" stroke-width="1.75"/><path stroke-width="1.75" d="M0-2.75V-14M0 2.75V14M-2.75 0H-14M2.75 0H14M-1.95-1.95-9.9-9.9M1.95 1.95 9.9 9.9M1.95-1.95 9.9-9.9M-1.95 1.95-9.9 9.9"/></g></svg>`

const pageCSS = `<style>
:root{color-scheme:dark;--bg:#0d1117;--bg-subtle:#161b22;--bg-inset:#010409;--border:#30363d;--border-muted:#21262d;
--fg:#e6edf3;--fg-muted:#8d96a0;--accent:#4493f8;--success:#3fb950;--attention:#d29922;--danger:#f85149;
--btn:#238636;--btn-hover:#2ea043;
--font:-apple-system,BlinkMacSystemFont,"Segoe UI","Noto Sans",Helvetica,Arial,sans-serif;
--mono:ui-monospace,SFMono-Regular,"SF Mono",Menlo,Consolas,"Liberation Mono",monospace}
*{box-sizing:border-box}html,body{margin:0;background:var(--bg);color:var(--fg);font:14px/1.5 var(--font)}
a{color:var(--accent);text-decoration:none}a:hover{text-decoration:underline}
code,.mono{font-family:var(--mono);font-size:12px}code{background:rgba(110,118,129,.4);padding:.2em .4em;border-radius:6px}
.top{display:flex;align-items:center;gap:16px;padding:16px 32px;background:var(--bg-inset);border-bottom:1px solid var(--border-muted)}
.brand{display:flex;align-items:center;gap:10px;color:var(--fg);font-weight:600;font-size:16px}.brand:hover{text-decoration:none}
.top .who{margin-left:auto;color:var(--fg-muted);font-size:12px}
.topnav{display:flex;flex-wrap:wrap;gap:4px}.topnav a{color:var(--fg);padding:4px 8px;border-radius:6px}
.topnav a:hover{background:rgba(177,186,196,.12);text-decoration:none}.topnav a[aria-current]{font-weight:600;background:rgba(177,186,196,.12)}
.wrap{max-width:1012px;margin:0 auto;padding:32px}.wrap.wide{max-width:1280px}
.layout{display:grid;grid-template-columns:240px 1fr;gap:24px;align-items:start}
.user{display:flex;align-items:center;gap:12px;margin-bottom:24px}
.avatar{flex:none;width:48px;height:48px;border-radius:50%;display:grid;place-items:center;font-weight:600;font-size:20px;
color:#0d1117;background:linear-gradient(135deg,#79c0ff,#d2a8ff)}
.user b{display:block;font-size:16px;overflow-wrap:anywhere}.user span{color:var(--fg-muted);font-size:12px}
.side{position:sticky;top:16px}.side a{display:block;padding:6px 8px;border-radius:6px;color:var(--fg)}
.side a:hover{background:rgba(177,186,196,.12);text-decoration:none}
.side h3{margin:16px 8px 4px;color:var(--fg-muted);font-size:12px;font-weight:600}
h1{font-size:24px;font-weight:400;margin:0 0 16px;padding-bottom:8px;border-bottom:1px solid var(--border-muted)}
section{margin-bottom:32px;scroll-margin-top:16px}
section>h2{font-size:20px;font-weight:400;margin:0 0 8px;padding-bottom:8px;border-bottom:1px solid var(--border-muted)}
.desc{color:var(--fg-muted);margin:0 0 16px}
.box{border:1px solid var(--border);border-radius:6px;background:var(--bg-subtle);padding:16px;margin-bottom:16px}
.box>:first-child{margin-top:0}.box>:last-child{margin-bottom:0}
.row{display:flex;flex-wrap:wrap;align-items:center;gap:8px}
.btn{display:inline-flex;align-items:center;gap:6px;padding:5px 16px;border-radius:6px;font:500 14px/20px var(--font);cursor:pointer;
color:var(--fg);background:#21262d;border:1px solid rgba(240,246,252,.1)}
.btn:hover{background:#30363d;border-color:#8b949e;text-decoration:none}
.btn.primary{background:var(--btn);color:#fff;border-color:rgba(240,246,252,.1)}.btn.primary:hover{background:var(--btn-hover)}
.btn.danger{color:var(--danger)}.btn.danger:hover{background:#da3633;color:#fff;border-color:#f85149}
form{margin:0}form.inline{display:inline}
label{display:block;font-weight:600;margin:0 0 6px}.field{margin-bottom:16px}
input,select,textarea{font:14px/20px var(--font);color:var(--fg);background:var(--bg);border:1px solid var(--border);border-radius:6px;
padding:5px 12px;width:100%;max-width:440px}
textarea{max-width:100%;min-height:96px;resize:vertical}
input[type=checkbox]{width:auto;max-width:none;margin:0;accent-color:var(--accent)}
.check{display:flex;align-items:center;gap:8px;font-weight:500;cursor:pointer;margin-bottom:12px}
input:focus,select:focus,textarea:focus{outline:2px solid var(--accent);outline-offset:-1px;border-color:var(--accent)}
select{width:auto}
.flash{padding:16px;border:1px solid;border-radius:6px;margin-bottom:24px}
.flash.err{color:#ffdcd7;background:rgba(248,81,73,.1);border-color:rgba(248,81,73,.4)}
.flash.ok{color:#aff5b4;background:rgba(46,160,67,.15);border-color:rgba(46,160,67,.4)}
.pill{display:inline-flex;align-items:center;gap:6px;padding:0 10px;border:1px solid;border-radius:999px;font-size:12px;font-weight:500;line-height:22px}
.pill::before{content:"";width:8px;height:8px;border-radius:50%;background:currentColor}
.pill.ready{color:var(--success)}.pill.creating{color:var(--attention)}.pill.failed{color:var(--danger)}
.pill.creating::before{animation:pulse 1.2s ease-in-out infinite}@keyframes pulse{50%{opacity:.25}}
.muted{color:var(--fg-muted)}.small{font-size:12px}
.step{display:inline-grid;place-items:center;width:24px;height:24px;margin-right:8px;border:1px solid var(--border);border-radius:50%;
font-size:13px;font-weight:600;color:var(--fg-muted);vertical-align:2px}.side .step{width:20px;height:20px;font-size:11px;vertical-align:1px}
.done{color:var(--success);font-weight:600;margin-left:6px}
.tag{margin-left:8px;padding:0 8px;border:1px solid var(--border);border-radius:999px;font-size:12px;color:var(--fg-muted);vertical-align:3px}
.pair{display:flex;flex-wrap:wrap;gap:24px;align-items:flex-start}
.qr{flex:none;background:#fff;padding:12px;border-radius:6px;line-height:0}.qr svg{width:200px;height:200px}
.pair .steps{flex:1;min-width:240px}.pair ol{margin:0 0 16px;padding-left:20px}.pair li{margin-bottom:6px}
.danger-zone{border-color:rgba(248,81,73,.4)}
ul.plain{margin:0 0 16px;padding-left:20px}ul.plain li{margin-bottom:8px}
footer{border-top:1px solid var(--border-muted);color:var(--fg-muted);font-size:12px;padding:24px 32px;text-align:center}
@media (max-width:760px){.layout{grid-template-columns:1fr}.side{position:static}.wrap,.top{padding-left:16px;padding-right:16px}}
</style>`

// A page is pageHead, its <title> (and any other head elements), pageBar, the content, pageEnd.
const pageHead = `<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="color-scheme" content="dark">` + pageCSS

const pageBar = `</head><body>
<header class="top"><a class="brand" href="` + dashboardPath + `">` + logoSVG + `quark8s</a>
<nav class="topnav" aria-label="quark8s"><a href="` + dashboardPath + `">Dashboard</a><a href="` + settingsPath + `">Settings</a></nav></header>
<main class="wrap">`

// adminBar is pageBar for admin pages: the admin nav and a wider column. Mark the current link with aria-current.
func adminBar(current string) string {
	nav := ""
	for _, l := range [][2]string{{dashboardPath, "Dashboard"}, {settingsPath, "Settings"}, {adminPath, "Workspaces"}, {resourcesPath, "Resources"}, {groupsPath, "Groups"}} {
		cur := ""
		if l[0] == current {
			cur = ` aria-current="page"`
		}
		nav += `<a href="` + l[0] + `"` + cur + `>` + l[1] + `</a>`
	}
	return `</head><body>
<header class="top"><a class="brand" href="` + dashboardPath + `">` + logoSVG + `quark8s</a>
<nav class="topnav" aria-label="Admin">` + nav + `</nav></header>
<main class="wrap wide">`
}

const pageEnd = `</main><footer><a href="/quark8s/dashboard">quark8s</a></footer></body></html>
`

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
	return template.HTML(b.String()) // only digits and fixed markup: s never reaches the output as text
}
