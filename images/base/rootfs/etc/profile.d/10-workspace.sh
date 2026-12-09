# Interactive shells: activate mise (per-project tool versions), set bash's
# prompt and show the MOTD. Non-interactive agent shells get the same tools
# through PATH/shims set in the image ENV.
if [ -n "${BASH_VERSION:-}${ZSH_VERSION:-}" ] && [ -t 0 ]; then
  if [ -n "${ZSH_VERSION:-}" ]; then eval "$(mise activate zsh)"; else eval "$(mise activate bash)"; fi
  # The kernel hostname is always "actor" (Substrate); workspace-entrypoint seeds "quark8s" and workspace-gateway pushes <github>@<node> into /etc/machine-info.
  _ws_host() {
    _ws_l=
    { IFS='=' read -r _ _ws_l </etc/machine-info; } 2>/dev/null
    printf '%s' "${_ws_l:-quark8s}"
  }
  # zsh's prompt is starship (/etc/zsh/workspace.zsh, sourced after this file).
  if [ -z "${ZSH_VERSION:-}" ]; then
    PS1='$(_ws_host):\w\$ '
  fi
  # Login banner once per terminal: nested shells and tmux panes inherit the variable.
  if [ -z "${WORKSPACE_MOTD_SHOWN:-}" ]; then
    export WORKSPACE_MOTD_SHOWN=1
    /usr/local/bin/workspace-motd
  fi
fi
