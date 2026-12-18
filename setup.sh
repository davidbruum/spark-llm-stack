#!/usr/bin/env bash
# One-click setup for spark-llm-stack on NVIDIA DGX Spark and other GB10 systems
# (e.g. Lenovo ThinkStation PGX, ASUS Ascent GX10, Dell Pro Max GB10).
#
#   sudo ./setup.sh
#
# Idempotent: safe to run again at any time (e.g. after an OS update).
# Adopts an existing manual installation (keys.env, downloaded models).
set -uo pipefail
cd "$(dirname "$(readlink -f "$0")")" || exit 1
# shellcheck source=lib/common.sh
source lib/common.sh
# shellcheck source=lib/components.sh
source lib/components.sh

require_root

cat <<EOF
${C_B}spark-llm-stack – setup${C_0}
llama-swap (one API, keys, web UI) · vLLM (Spark images by eugr) · llama.cpp
Stack directory: $STACK_DIR

EOF

# ------------------------------------------------------------ Preflight
[[ $(uname -m) == aarch64 ]] || die "Expected aarch64 (DGX Spark / GB10)."
command -v docker >/dev/null || die "Docker is missing."
command -v nvidia-smi >/dev/null || die "nvidia-smi is missing (NVIDIA driver)."
docker info 2>/dev/null | grep -qiE 'nvidia|cdi' || warn "NVIDIA container runtime not detected – containers may not get a GPU."
ok "System: $(. /etc/os-release; echo "$PRETTY_NAME"), $(nvidia-smi --query-gpu=name --format=csv,noheader | head -n1)"

# ---------------------------------------------------------------- Base
install_packages

# Choose the model directory on first setup
if [[ ! -f $STACK_DIR/state/settings.yaml && -z ${LLM_STATE:-} ]]; then
  suggest=/srv/llm-models
  [[ -d /data/shared/models ]] && suggest=/data/shared/models
  md=$(ui_input "Directory for models and caches (needs lots of space: 100 GB+ per large model)" "$suggest") || exit 1
  py init-settings >/dev/null
  py set models_dir "$md"
fi
py init-settings >/dev/null

p=$(port)
if ss -ltn "sport = :$p" 2>/dev/null | grep -q LISTEN && ! systemctl is-active --quiet "$SERVICE"; then
  warn "Port $p is already in use: $(ss -ltnp "sport = :$p" | awk 'NR==2{print $NF}')"
  p=$(ui_input "Choose another port for the API" "8090") || exit 1
  py set listen_port "$p"
fi

ensure_service_user
ensure_dirs
setup_venv
setup_eugr
if command -v llama-swap >/dev/null; then ok "llama-swap present ($(command -v llama-swap))"; else install_llama_swap; fi
if [[ -x $LLAMA_CPP_DIR/build/bin/llama-server ]]; then ok "llama.cpp present"; else build_llama_cpp; fi

if systemctl is-active --quiet ollama 2>/dev/null; then
  ui_yesno "Ollama is running and may occupy GPU memory. Disable it? (its models are kept)" \
    && systemctl disable --now ollama && ok "Ollama disabled"
fi

# ------------------------------------- Adopt an existing manual installation
# (llama-swap with EnvironmentFile /etc/llama-swap/keys.env: LLAMA_SWAP_KEY_<NAME>=sk-…)
if [[ -f $ETC_DIR/keys.env && ! -s $ETC_DIR/keys.tsv ]]; then
  info "Importing keys from $ETC_DIR/keys.env"
  while IFS='=' read -r k v; do
    [[ $k == LLAMA_SWAP_KEY_* && -n $v ]] || continue
    name=$(echo "${k#LLAMA_SWAP_KEY_}" | tr 'A-Z' 'a-z')
    py key-add "$name" --key "$v" >/dev/null && ok "API key $name imported"
  done < "$ETC_DIR/keys.env"
  mv "$ETC_DIR/keys.env" "$ETC_DIR/keys.env.imported"
fi

# ------------------------------------------------------------ API keys
if [[ -z $(py keys) ]]; then
  info "Create API keys – any name: a person, an agent or an app"
  name=$(ui_input "Name for the first API key (e.g. your name, open-webui, hermes)" "${SUDO_USER:-admin}") || exit 1
  "$STACK_DIR/llmctl" key add "$name"
  while ui_yesno "Create another API key?" default_no; do "$STACK_DIR/llmctl" key add; done
else
  ok "API keys: $(py keys | cut -f1 | tr '\n' ' ')"
fi

if [[ ! -s $HF_TOKEN_FILE ]] && ui_yesno "Add a Hugging Face token? (required for gated models, optional otherwise)" default_no; then
  "$STACK_DIR/llmctl" hf-token
fi

# --------------------------------------------------- Detect existing models
mapfile -t have < <(py models | awk -F'\t' '$4=="yes"{print $1}')
if ((${#have[@]})); then
  py enable "${have[@]}"
  ok "Already downloaded and enabled: ${have[*]}"
fi

# ------------------------------------------------------- Start the service
install_service
apply_config
systemctl restart "$SERVICE" && ok "llama-swap running on port $(port)"
ln -sf "$STACK_DIR/llmctl" /usr/local/bin/llmctl && ok "Command 'llmctl' installed"

# --------------------------------------------------------- Install models
if ui_yesno "Install models now?\n\n(All at once or pick with arrow keys + space; optionally with a download limit and in the background.)"; then
  "$STACK_DIR/llmctl" install
fi

# Make sure a default model is set
mapfile -t en < <(py enabled)
if ((${#en[@]})) && ! printf '%s\n' "${en[@]}" | grep -qx "$(setting default_model)"; then
  "$STACK_DIR/llmctl" default
fi

# ------------------------------------------------------------- Firewall
if ui_yesno "Set up the firewall (ufw) for port $(port)? (allow only specific networks/IPs)" default_no; then
  "$STACK_DIR/llmctl" firewall
fi

cat <<EOF

${C_GRN}${C_B}Setup complete.${C_0}

  API:         http://$(hostname):$(port)/v1     (model "default")
  Web UI:      http://$(hostname):$(port)/ui
  Management:  sudo llmctl          (menu)  ·  sudo llmctl help

  Show keys:           sudo llmctl key show
  Status:              sudo llmctl status
  First model start:   autotuning/compilation, 10-20 min – minutes afterwards.
EOF
