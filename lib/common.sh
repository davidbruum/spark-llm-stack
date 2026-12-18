# shellcheck shell=bash
# Shared paths and helpers for setup.sh and llmctl.

STACK_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
export STACK_DIR

ETC_DIR=${LLM_ETC:-/etc/llama-swap}
CONFIG_OUT=$ETC_DIR/config.yaml
HF_TOKEN_FILE=$ETC_DIR/hf_token
SERVICE=llama-swap
SVC_USER=llmsvc
EUGR_DIR=/opt/spark-vllm-docker
LLAMA_CPP_DIR=/opt/llama.cpp
VENV=/opt/llm-stack/venv
LOG_DIR=/var/log/llmctl
STACK_PY=(python3 "$STACK_DIR/lib/stack.py")

# ------------------------------------------------------------- Output

# Accent color #529FF7 – truecolor where the terminal supports it, bright blue otherwise
if [[ -t 1 ]]; then
  C_RED=$'\e[31m' C_GRN=$'\e[32m' C_YEL=$'\e[33m' C_B=$'\e[1m' C_0=$'\e[0m'
  if [[ ${COLORTERM:-} == truecolor || ${COLORTERM:-} == 24bit ]]; then C_BLU=$'\e[38;2;82;159;247m'
  else C_BLU=$'\e[94m'; fi
else
  C_RED='' C_GRN='' C_YEL='' C_BLU='' C_B='' C_0=''
fi
info() { echo "${C_BLU}==>${C_0} $*"; }
ok()   { echo "${C_GRN} ✓${C_0} $*"; }
warn() { echo "${C_YEL} !${C_0} $*" >&2; }
err()  { echo "${C_RED} ✗${C_0} $*" >&2; }
die()  { err "$*"; exit 1; }

require_root() { [[ $EUID -eq 0 ]] || die "Please run with sudo: sudo $0 $*"; }

py() { "${STACK_PY[@]}" "$@"; }
setting() { py get "$1"; }

# ------------------------------------------------------ Dialogs (whiptail)
# Fall back to plain terminal prompts when whiptail is missing.

UI_TITLE="spark-llm-stack"

# Dialog color scheme. whiptail only knows the 16 terminal colors, no hex values:
# "blue" is rendered however the terminal defines blue. For exactly #529FF7, set
# blue (and "bright blue") to #529FF7 in your terminal profile.
# Custom scheme: set NEWT_COLORS before running.
if [[ -z ${NEWT_COLORS:-} ]]; then
  export NEWT_COLORS='
root=white,black
roottext=lightgray,black
helpline=white,black
window=black,white
border=blue,white
shadow=black,black
title=blue,white
label=black,white
textbox=black,white
acttextbox=white,blue
entry=black,white
disentry=gray,white
checkbox=black,white
actcheckbox=white,blue
listbox=black,white
actlistbox=white,blue
sellistbox=blue,white
actsellistbox=white,blue
button=black,lightgray
actbutton=white,blue
compactbutton=black,white
emptyscale=,lightgray
fullscale=,blue
'
fi
has_ui() { command -v whiptail >/dev/null 2>&1 && [[ -t 0 ]]; }

ui_msg() {   # ui_msg "Text"
  if has_ui; then whiptail --title "$UI_TITLE" --msgbox "$1" 20 78
  else echo; echo "$1"; echo; read -rp "[Enter] " _; fi
}

ui_yesno() { # ui_yesno "question" [default_no]
  if has_ui; then
    if [[ ${2:-} == default_no ]]; then whiptail --title "$UI_TITLE" --defaultno --yesno "$1" 14 78
    else whiptail --title "$UI_TITLE" --yesno "$1" 14 78; fi
  else
    local a; read -rp "$1 [y/n] " a; [[ $a =~ ^[yYjJ] ]]
  fi
}

ui_input() { # ui_input "question" "default"  -> stdout
  if has_ui; then whiptail --title "$UI_TITLE" --inputbox "$1" 12 78 "${2:-}" 3>&1 1>&2 2>&3
  else local a; read -rp "$1 [${2:-}]: " a; echo "${a:-${2:-}}"; fi
}

ui_password() {
  if has_ui; then whiptail --title "$UI_TITLE" --passwordbox "$1" 12 78 3>&1 1>&2 2>&3
  else local a; read -rsp "$1: " a; echo >&2; echo "$a"; fi
}

ui_menu() {  # ui_menu "text" tag1 "desc1" tag2 "desc2" …  -> stdout tag
  local text=$1; shift
  if has_ui; then
    whiptail --title "$UI_TITLE" --menu "$text" 22 90 12 "$@" 3>&1 1>&2 2>&3
  else
    echo "$text" >&2
    local i=1 tags=()
    while (($#)); do echo "  $i) $2" >&2; tags+=("$1"); shift 2; ((i++)); done
    local a; read -rp "Choice: " a
    [[ $a =~ ^[0-9]+$ ]] && ((a >= 1 && a <= ${#tags[@]})) || return 1
    echo "${tags[a-1]}"
  fi
}

ui_checklist() { # ui_checklist "text" tag "desc" ON|OFF …  -> stdout tags (space-separated)
  local text=$1; shift
  if has_ui; then
    whiptail --title "$UI_TITLE" --separate-output \
      --checklist "$text\n\n↑/↓ move · Space select · Enter confirm" \
      24 100 14 "$@" 3>&1 1>&2 2>&3 | tr '\n' ' '
  else
    echo "$text" >&2
    local i=1 tags=()
    while (($#)); do echo "  $i) [$3] $2" >&2; tags+=("$1"); shift 3; ((i++)); done
    local a out=(); read -rp "Numbers (space-separated): " a
    for n in $a; do [[ $n =~ ^[0-9]+$ ]] && ((n >= 1 && n <= ${#tags[@]})) && out+=("${tags[n-1]}"); done
    echo "${out[*]}"
  fi
}

# ------------------------------------------------------------ Helpers

port() { setting listen_port; }
models_dir() { setting models_dir; }

first_key() { py key-get 2>/dev/null; }

api() {  # api METHOD PFAD [JSON]
  local key; key=$(first_key) || return 1
  local args=(-s -X "$1" "http://localhost:$(port)$2" -H "Authorization: Bearer $key")
  [[ -n ${3:-} ]] && args+=(-H "Content-Type: application/json" -d "$3")
  curl "${args[@]}"
}

image_exists() { docker image inspect "$1" >/dev/null 2>&1; }

hf() {
  local token=""
  [[ -s $HF_TOKEN_FILE ]] && token=$(<"$HF_TOKEN_FILE")
  HF_HOME="$(models_dir)/hf" HF_TOKEN="$token" HF_HUB_DISABLE_TELEMETRY=1 "$VENV/bin/hf" "$@"
}

fix_model_perms() {
  local md; md=$(models_dir)
  setfacl -R -m "u:$SVC_USER:rwX" "$md/hf" "$md/gguf" "$md/cache" 2>/dev/null || true
  setfacl -R -d -m "u:$SVC_USER:rwX" "$md/hf" "$md/gguf" "$md/cache" 2>/dev/null || true
}

# Regenerate the config; llama-swap reloads it by itself (--watch-config).
apply_config() {
  local tmp=$CONFIG_OUT.new
  py genconfig "$tmp" "$@" || return 1
  chown root:"$SVC_USER" "$tmp" && chmod 640 "$tmp"
  mv -f "$tmp" "$CONFIG_OUT"
  if ! systemctl is-active --quiet "$SERVICE"; then
    systemctl is-enabled --quiet "$SERVICE" 2>/dev/null && systemctl start "$SERVICE"
  fi
  ok "Configuration updated ($CONFIG_OUT)"
}

# ------------------------------------------------- Download bandwidth limit
# Throttles all incoming traffic on the network interface (tc ingress police).
RATE_IF=""
rate_limit_on() {  # rate_limit_on 700  (Mbit/s)
  local mbit=$1
  [[ -z $mbit || $mbit == 0 ]] && return 0
  RATE_IF=$(ip route get 1.1.1.1 2>/dev/null | grep -oP 'dev \K\S+')
  [[ -n $RATE_IF ]] || { warn "Network interface not found – no limit"; return 0; }
  tc qdisc del dev "$RATE_IF" ingress 2>/dev/null || true
  tc qdisc add dev "$RATE_IF" handle ffff: ingress
  tc filter add dev "$RATE_IF" parent ffff: matchall action police rate "${mbit}mbit" burst 2m drop
  trap rate_limit_off EXIT
  ok "Download limit ${mbit} Mbit/s active on $RATE_IF (applies to all incoming traffic)"
}
rate_limit_off() {
  [[ -n $RATE_IF ]] || return 0
  tc qdisc del dev "$RATE_IF" ingress 2>/dev/null && ok "Download limit removed"
  RATE_IF=""
}
