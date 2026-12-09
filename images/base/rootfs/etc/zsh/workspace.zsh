# Interactive zsh defaults for every workspace user: completion, colors, history, a starship prompt, autosuggestions
# and syntax highlighting. Sourced at the end of /etc/zsh/zshrc (after 10-workspace.sh), so ~/.zshrc runs after it and
# can override any of it. Everything comes from the image (apt + mise): nothing is cloned or built at runtime.
# Same guard as 10-workspace.sh: agent shells (`zsh -ic` on a pipe) skip it.
[[ -t 0 ]] || return 0

# ---- History (Ubuntu's zshrc sets none; autosuggestions draw from it) ----
HISTFILE=${HISTFILE:-$HOME/.zsh_history}
HISTSIZE=50000
SAVEHIST=50000
setopt SHARE_HISTORY HIST_IGNORE_ALL_DUPS HIST_REDUCE_BLANKS HIST_VERIFY INTERACTIVE_COMMENTS

# ---- Colors and Ubuntu's default aliases (from /etc/skel/.bashrc; /home/dev is created without skel) ----
if [[ -r ~/.dircolors ]]; then eval "$(dircolors -b ~/.dircolors)"; else eval "$(dircolors -b)"; fi
alias ls='ls --color=auto' grep='grep --color=auto' fgrep='fgrep --color=auto' egrep='egrep --color=auto' \
  diff='diff --color=auto' ip='ip -color=auto'
alias ll='ls -alF' la='ls -A' l='ls -CF'

# ---- Completion (Ubuntu's /etc/zsh/zshrc already ran compinit) ----
zstyle ':completion:*' menu select
zstyle ':completion:*' list-colors ${(s.:.)LS_COLORS}
# exact, then case-insensitive, then match after . _ - separators
zstyle ':completion:*' matcher-list '' 'm:{[:lower:][:upper:]}={[:upper:][:lower:]}' 'r:|[._-]=* r:|=*'
zstyle ':completion:*:descriptions' format '%F{yellow}-- %d --%f'
zstyle ':completion:*' group-name ''

# ---- Prompt: starship ----
# The kernel hostname is always "actor"; the workspace label comes from /etc/machine-info (see 10-workspace.sh) and
# starship shows it through env_var.WORKSPACE_LABEL. Read without a subshell, before each prompt (the gateway can change it).
_ws_label() {
  local _k label
  { IFS='=' read -r _k label </etc/machine-info } 2>/dev/null
  export WORKSPACE_LABEL=${label:-quark8s}
}
autoload -Uz add-zsh-hook
add-zsh-hook precmd _ws_label
# A user's ~/.config/starship.toml wins over the image's.
[[ -n ${STARSHIP_CONFIG:-} || -e ${XDG_CONFIG_HOME:-$HOME/.config}/starship.toml ]] || export STARSHIP_CONFIG=/etc/starship.toml
if (( $+commands[starship] )); then
  eval "$(starship init zsh)"
fi

# ---- Plugins (apt packages); syntax highlighting must be sourced last ----
ZSH_AUTOSUGGEST_STRATEGY=(history completion)
[[ -r /usr/share/zsh-autosuggestions/zsh-autosuggestions.zsh ]] &&
  source /usr/share/zsh-autosuggestions/zsh-autosuggestions.zsh
[[ -r /usr/share/zsh-syntax-highlighting/zsh-syntax-highlighting.zsh ]] &&
  source /usr/share/zsh-syntax-highlighting/zsh-syntax-highlighting.zsh
