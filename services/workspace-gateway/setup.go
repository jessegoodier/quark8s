package main

import (
	"embed"
	"html/template"
	"log/slog"
	"net/http"
	"strings"
	"time"
)

const setupPath = "/quark8s/setup"
const orchestratorPath = "/quark8s/settings/orchestrator"

//go:embed static/quark.svg static/paperclip.svg static/t3.png static/*-preview.png
var productAssets embed.FS

var productFiles = http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
	if strings.HasSuffix(r.URL.Path, "/") {
		http.NotFound(w, r)
		return
	}
	http.StripPrefix("/quark8s/", http.FileServerFS(productAssets)).ServeHTTP(w, r)
})

const choiceCSS = `
.setup{max-width:980px;margin:16px auto}
.setup h1{border:0;font-size:30px;font-weight:600;margin:6px 0 0;letter-spacing:-.025em}
.choices{container-type:inline-size;border:0;min-width:0;padding:0;margin:20px 0}
.choices legend{padding:0;margin-bottom:12px;font-size:17px;font-weight:600}
.options{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:16px}
@container(max-width:630px){.options{grid-template-columns:1fr}}
.option{display:flex;flex-direction:column;gap:12px;padding:16px;background:var(--bg-subtle);border:1px solid var(--border);border-radius:10px;cursor:pointer;margin:0;transition:border-color .15s}
.option:hover{border-color:var(--fg-muted)}
.option:has(:checked){border-color:var(--accent);box-shadow:0 0 0 1px var(--accent);background:color-mix(in srgb,var(--accent) 8%,var(--bg))}
.option:has(:focus-visible){outline:2px solid var(--accent);outline-offset:4px}
.option .row{font-size:18px;gap:10px}
.option input{width:18px;height:18px;margin:0 0 0 auto;accent-color:var(--accent)}
.option .muted{font-weight:400;flex:1}
.preview{width:100%;height:auto;aspect-ratio:110/68;border:1px solid var(--border);border-radius:6px}
.kit{padding:16px 0;border-top:1px solid var(--border-muted)}
.kit select{width:auto}
.tools{display:flex;gap:6px;flex-wrap:wrap;margin-top:10px}
.tools span{font-size:12px;border:1px solid var(--border);border-radius:20px;padding:3px 10px}
.kit:has(select) .cloud{display:none}
.kit:has(option[value=sre]:checked) .cloud{display:inline}
.setup .actions{justify-content:space-between;border-top:1px solid var(--border-muted);padding-top:20px;margin-top:6px}
.setup .primary{padding:9px 18px}
@media(max-width:640px){.options{grid-template-columns:1fr}.setup h1{font-size:24px}.option .preview{max-height:160px;object-fit:contain;background:var(--bg-inset)}}
`

const choices = `<fieldset class="choices"><legend>Choose your orchestrator</legend>
<div class="options">
<label class="option"><span class="row"><img src="/quark8s/static/quark.svg" width="28" height="28" alt="">Quark<input type="radio" name="orchestrator" value="quark" required></span>
<span class="muted">Organize work by project and coordinate agents across tasks.</span>
<img class="preview" src="/quark8s/static/quark-preview.png" alt="Quark project list with a sidebar for projects and the library"></label>
<label class="option"><span class="row"><img src="/quark8s/static/t3.png" width="28" height="28" alt="">T3 Code<input type="radio" name="orchestrator" value="t3" required></span>
<span class="muted">Start a conversation with a coding agent, with or without a project.</span>
<img class="preview" src="/quark8s/static/t3-preview.png" alt="T3 Code start screen with project and conversation options"></label>
<label class="option"><span class="row"><img src="/quark8s/static/paperclip.svg" width="28" height="28" alt="">Paperclip<input type="radio" name="orchestrator" value="paperclip" required></span>
<span class="muted">Build a team of agents, assign issues and schedule recurring work.</span>
<img class="preview" src="/quark8s/static/paperclip-preview.png" alt="Paperclip organization setup"></label>
</div></fieldset>`

const toolList = `<div class="tools"><span>Claude Code</span><span>Codex</span><span>Kiro</span><span>Bob</span><span>VSCodium</span>
{{if or (eq .Persona "sre") .Selectable}}<span class="cloud">Pi</span><span class="cloud">AWS CLI</span><span class="cloud">Google Cloud CLI</span><span class="cloud">Azure CLI</span>{{end}}</div>`

const createButton = `<button class="btn primary" data-create>Create workspace</button>
<script>const createButton=document.querySelector('[data-create]');
createButton.form.addEventListener('change',()=>{const ui=createButton.form.elements.orchestrator.value;
if(ui)createButton.textContent='Create '+({t3:'T3 Code',quark:'Quark',paperclip:'Paperclip'})[ui]+' workspace'})</script>`

type setupView struct {
	Nav                   template.HTML
	Email, Error, Persona string
	Selectable            []string
	Bedrock               bool
}

var setupPage = template.Must(template.New("setup").Parse(pageHead + `<title>Create workspace · quark8s</title><style>` + choiceCSS + `</style>{{.Nav}}
<div class="setup"><span class="muted">{{.Email}}</span>
<h1>Create your workspace</h1>
<p class="desc">Your orchestrator opens when you launch your workspace. You can switch later and keep your files.</p>
{{if .Error}}<div class="flash err" role="alert">{{.Error}}</div>{{end}}
<form action="/quark8s/create" method="post">` + choices + `
<div class="kit"><div class="row"><b>Persona</b>
{{if .Selectable}}<select aria-label="Persona" name="persona">{{range .Selectable}}<option value="{{.}}" {{if eq . $.Persona}}selected{{end}}>{{.}}</option>{{end}}</select>
{{else}}<span>{{.Persona}}</span><span class="muted small">Assigned by your organization</span>{{end}}</div>` + toolList + `
{{if .Bedrock}}<p class="muted">Your organization provides Amazon Bedrock access for Claude Code.</p>{{end}}</div>
<div class="row actions"><span class="muted">Setup takes about a minute.</span>` + createButton + `</div></form></div>` + pageEnd))

func (g *gateway) renderSetup(w http.ResponseWriter, r *http.Request, email, msg string) {
	groups := r.Header.Values(g.groupsHeader)
	v := setupView{Nav: navBar("", g.admin != nil && g.isAdmin(r), false), Email: email, Error: msg, Persona: g.teams.pick(groups, g.personas.def), Bedrock: g.bedrockGroups.member(groups)}
	if g.isAdmin(r) {
		v.Selectable = g.personas.primaryNames()
	}
	w.Header().Set("Cache-Control", "no-store")
	w.Header().Set("Content-Type", "text/html; charset=utf-8")
	if err := setupPage.Execute(w, v); err != nil {
		slog.Error("setup", "err", err)
	}
}

func (r workspaceRow) Selectable() bool { return false }
func (r workspaceRow) Alternatives() []workspaceConfig {
	var out []workspaceConfig
	for _, ui := range []string{"quark", "t3", "paperclip"} {
		if !r.isCurrent(ui) {
			out = append(out, workspaceConfig{Orchestrator: ui})
		}
	}
	return out
}

func (r workspaceRow) isCurrent(ui string) bool {
	return ui == r.Orchestrator || (ui == "quark" && r.Orchestrator == "")
}

const switchForm = `<details><summary>Switch orchestrator</summary>
<form method="post" action="` + orchestratorPath + `">
<input type="hidden" name="name" value="{{.Name}}">
<input type="hidden" name="confirm" value="1">
<input type="hidden" name="to" value="{{.Latest}}">
<p>Save your work first. Switching stops running tasks and restarts {{.Label}} on the latest {{.Persona}} version. Your files stay in place. Each app keeps its own conversations.</p>
{{range .Alternatives}}<button class="btn" name="orchestrator" value="{{.Orchestrator}}">Switch to {{.UIName}}</button> {{end}}</form></details>`

func (g *gateway) switchOrchestrator(w http.ResponseWriter, r *http.Request, email string) {
	owner, ws, c, problem := g.updateTarget(r, email)
	ui, valid := selectedUI(r)
	if problem != "" {
		g.renderDashboard(w, r, email, owner, problem, "")
		return
	}
	if g.upgrader == nil || !valid || c.isCurrent(ui) || r.PostFormValue("confirm") != "1" || r.PostFormValue("to") != c.Latest {
		g.renderDashboard(w, r, email, owner, "Review the current workspace before switching orchestrators.", "")
		return
	}
	next := workspaceConfig{Orchestrator: ui}
	ok, err := g.reg.BeginUpdate(r.Context(), ws.User, ws.Name, "Switching to "+next.UIName(), time.Now().Add(-staleUpdate))
	if err != nil || !ok {
		if err != nil {
			slog.Error("switch orchestrator", "err", err)
		}
		g.renderDashboard(w, r, email, owner, "Could not start the switch. Refresh and try again.", "")
		return
	}
	target := *ws
	target.Orchestrator = ui
	go g.runUpdate(owner, &target, c.Persona, c.UIName()+" -> "+next.UIName(), true) //nolint:gosec // async orchestrator switch intentionally outlives the HTTP redirect
	http.Redirect(w, r, dashboardPath, http.StatusSeeOther)
}
