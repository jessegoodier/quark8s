package main

import (
	"html/template"
	"net/http"

	"workspace-gateway/internal/theme"
)

var startup = template.Must(template.New("startup").Parse(theme.Head + `<title>Connecting · quark8s</title>
<meta http-equiv="refresh" content="3">
<style>
.startup{max-width:540px;margin:10vh auto;padding:28px}
.startup h1{border:0;padding:0;margin:0 0 8px;font-weight:600}
.startup ol{list-style:none;padding:0;margin:24px 0}
.startup li{display:flex;align-items:center;gap:12px;padding:10px 0;color:var(--fg-muted)}
.startup li::before{content:"";box-sizing:border-box;width:14px;height:14px;border-radius:50%;border:2px solid var(--border)}
.startup .active{color:var(--fg);font-weight:600}
.startup .active::before{border-color:var(--accent);border-right-color:transparent;animation:spin .9s linear infinite}
.startup .done-step::before{border:3px solid var(--bg-subtle);background:var(--success);outline:1px solid var(--success)}
.startup .row{border-top:1px solid var(--border-muted);padding-top:18px;justify-content:space-between}
@keyframes spin{to{transform:rotate(360deg)}}
@media(prefers-reduced-motion:reduce){.startup .active::before{animation:none}}
</style>` + theme.Bar + `
<section class="box startup" role="status">
<h1>Connecting to quark8s</h1>
<p class="desc">This page will open automatically when the services are ready.</p>
<ol>
<li class="{{if .}}done-step{{else}}active{{end}}" {{if not .}}aria-current="step"{{end}}>Connect to the cluster</li>
<li {{if .}}class="active" aria-current="step"{{end}}>Reach the workspace gateway</li>
<li>Open your page</li>
</ol>
<div class="row"><span class="muted small">Checking every 3 seconds</span><button class="btn" onclick="location.reload()">Retry now</button></div>
</section>` + theme.End))

func showStartup(w http.ResponseWriter, gateway bool) {
	w.Header().Set("Content-Type", "text/html; charset=utf-8")
	w.WriteHeader(http.StatusServiceUnavailable)
	_ = startup.Execute(w, gateway)
}
