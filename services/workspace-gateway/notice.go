package main

// First-visit notice: before a browser sees /quark8s/settings (or is let through to Quark at /), the user acknowledges
// what usage data is collected. The acknowledgement is a
// cookie per browser, plus a row in the request log.

import (
	"html/template"
	"net/http"
)

const (
	noticeCookie = "t4_notice"
	// noticeVersion: bump it when the text below changes materially, and every browser sees the notice again.
	noticeVersion = "3"
)

var firstVisitPage = template.Must(template.New("n").Parse(pageHead + `<title>Before you start · quark8s</title>` + pageBar + `
<div style="max-width:640px;margin:0 auto">
<h1>Before you start</h1>
<div class="box">
<ul class="plain">
<li><b>Usage data is collected.</b> For workspaces using the Bedrock proxy, the platform records model usage and cost
and logs Claude prompts by default. Workspace images disable tool telemetry by default, including Paperclip analytics.</li>
</ul>
<form method="post" action="/quark8s/notice"><button class="btn primary">I understand, continue</button></form>
</div></div>` + pageEnd))

func noticeAcked(r *http.Request) bool {
	c, err := r.Cookie(noticeCookie)
	return err == nil && c.Value == noticeVersion
}

func showFirstVisitNotice(w http.ResponseWriter) {
	w.Header().Set("Content-Type", "text/html; charset=utf-8")
	w.Header().Set("Cache-Control", "no-store")
	_ = firstVisitPage.Execute(w, nil)
}

func (g *gateway) ackNotice(w http.ResponseWriter, r *http.Request, email string) {
	e := requestLog{Email: email, Action: "notice-ack", Result: "ok", Detail: "v" + noticeVersion}
	if ws, err := g.reg.Lookup(r.Context(), email); err == nil && ws != nil {
		e.User, e.Ref = ws.User, ws.Ref
	}
	g.log(e)
	http.SetCookie(w, &http.Cookie{Name: noticeCookie, Value: noticeVersion, Path: "/", MaxAge: 365 * 24 * 60 * 60,
		Secure: true, HttpOnly: true, SameSite: http.SameSiteLaxMode})
	http.Redirect(w, r, dashboardPath, http.StatusSeeOther)
}
