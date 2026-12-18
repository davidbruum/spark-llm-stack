# shellcheck shell=bash
# Installation building blocks used by setup.sh and "llmctl update".

install_packages() {
  info "Installing packages"
  apt-get update -qq
  DEBIAN_FRONTEND=noninteractive apt-get install -y -qq \
    git cmake build-essential libcurl4-openssl-dev acl jq whiptail tmux \
    python3-yaml python3-venv curl openssl iproute2 ufw >/dev/null
  ok "Packages installed"
}

ensure_service_user() {
  id "$SVC_USER" &>/dev/null || useradd --system --create-home \
    --home-dir "/var/lib/$SVC_USER" --shell /usr/sbin/nologin "$SVC_USER"
  usermod -aG docker "$SVC_USER"
  ok "Service user $SVC_USER (group docker)"
}

ensure_dirs() {
  local md p; md=$(models_dir)
  mkdir -p "$md"/{hf,gguf} "$md"/cache/{vllm,flashinfer,b12x,triton} "$LOG_DIR"
  mkdir -p "$ETC_DIR"
  chown root:"$SVC_USER" "$ETC_DIR" && chmod 750 "$ETC_DIR"
  # Traverse permission on all parent directories
  p=$md
  while [[ $p != / ]]; do
    p=$(dirname "$p")
    sudo -u "$SVC_USER" test -x "$p" 2>/dev/null || setfacl -m "u:$SVC_USER:x" "$p"
  done
  fix_model_perms
  ok "Directories under $md"
}

setup_venv() {
  info "Hugging Face CLI (Python venv in $VENV)"
  [[ -x $VENV/bin/python ]] || python3 -m venv "$VENV"
  "$VENV/bin/pip" install -q -U pip "huggingface_hub[hf_xet]"
  ok "hf $("$VENV/bin/hf" version 2>/dev/null | head -n1)"
}

setup_eugr() {
  if [[ -d $EUGR_DIR/.git ]]; then
    git -C "$EUGR_DIR" pull --ff-only -q && ok "spark-vllm-docker updated"
  else
    git clone -q https://github.com/eugr/spark-vllm-docker "$EUGR_DIR" && ok "spark-vllm-docker cloned"
  fi
}

install_llama_swap() {
  info "llama-swap (latest release, linux arm64)"
  local url tmp
  url=$(curl -fsSL https://api.github.com/repos/mostlygeek/llama-swap/releases/latest \
    | jq -r '.assets[].browser_download_url' | grep -iE 'linux[_-](arm64|aarch64).*\.tar\.gz$' | head -n1)
  [[ -n $url ]] || die "No linux-arm64 release of llama-swap found"
  tmp=$(mktemp -d)
  curl -fsSL "$url" -o "$tmp/ls.tgz" && tar -xzf "$tmp/ls.tgz" -C "$tmp"
  install -m 0755 "$(find "$tmp" -type f -name llama-swap | head -n1)" /usr/local/bin/llama-swap
  rm -rf "$tmp"
  ok "llama-swap: $(basename "$url")"
}

build_llama_cpp() {
  info "Building llama.cpp (CUDA, sm_121) – takes 5-10 min"
  if [[ -d $LLAMA_CPP_DIR/.git ]]; then
    git -C "$LLAMA_CPP_DIR" pull --ff-only -q
  else
    git clone -q https://github.com/ggml-org/llama.cpp "$LLAMA_CPP_DIR"
  fi
  (
    cd "$LLAMA_CPP_DIR" || exit 1
    export PATH=/usr/local/cuda/bin:$PATH
    cmake -B build -DGGML_NATIVE=ON -DGGML_CUDA=ON -DGGML_CURL=ON -DGGML_RPC=ON \
      -DCMAKE_CUDA_ARCHITECTURES=121a-real >/dev/null
    cmake --build build --config Release --target llama-server -j"$(nproc)" 2>&1 | tail -n 2
  ) || die "llama.cpp build failed"
  ok "llama-server: $LLAMA_CPP_DIR/build/bin/llama-server"
}

install_service() {
  local p; p=$(port)
  sed "s/@PORT@/$p/" "$STACK_DIR/templates/llama-swap.service" > /etc/systemd/system/$SERVICE.service
  systemctl daemon-reload
  systemctl enable -q "$SERVICE"
  ok "systemd service $SERVICE (port $p)"
}

# Provide the image for a model: eugr build or docker pull
ensure_image() {  # ensure_image IMAGE SOURCE "BUILD_ARGS" [force]
  local image=$1 source=$2 build_args=$3 force=${4:-0}
  if [[ $force != 1 ]] && image_exists "$image"; then ok "Image $image present"; return 0; fi
  info "Image $image ($source ${build_args})"
  case $source in
    eugr)
      [[ -d $EUGR_DIR ]] || setup_eugr
      # shellcheck disable=SC2086
      (cd "$EUGR_DIR" && ./build-and-copy.sh $build_args) ;;
    pull) docker pull "$image" ;;
    *) err "Unknown image_source '$source'"; return 1 ;;
  esac
  image_exists "$image" || { err "Image $image missing after build"; return 1; }
}
