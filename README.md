# spark-llm-stack

A local LLM server for **NVIDIA DGX Spark** and other GB10 systems (Lenovo ThinkStation PGX, ASUS Ascent GX10, Dell Pro Max GB10 …). One setup script and one management tool turn it into something that feels as convenient as oMLX or LM Studio on a Mac:

- **one OpenAI-compatible API** for all models, selected via the `model` field
- **automatic loading and unloading**: requesting a different model swaps the loaded one
- **named API keys** for people, agents or apps – create, rotate and revoke at any time
- **install models from a menu**: all at once or pick with arrow keys + space, optionally throttled and in the background
- **new models** straight from Hugging Face, optionally using the community's optimized Spark recipes
- **updates** for the router, images, llama.cpp and the stack itself

```
Open WebUI · agents · scripts
        │   http://<host>:8080/v1      Bearer <API key>
        ▼
   llama-swap  (systemd, web UI at /ui)
        │   exactly ONE model loaded at a time
        ├── vLLM containers  (Spark images from eugr/spark-vllm-docker)
        └── llama.cpp        (built natively for sm_121, GGUF)

   llmctl  →  models · API keys · updates · firewall · status
```

> Not affiliated with NVIDIA, Lenovo or the projects below. A community project that grew out of setting up a GB10 machine for a small team.

---

## Quick start

Requirements: DGX OS (or Ubuntu 24.04 arm64) with the NVIDIA driver, Docker and the NVIDIA Container Toolkit, root access, plenty of free disk space.

```bash
git clone https://github.com/<user>/spark-llm-stack.git
cd spark-llm-stack
sudo ./setup.sh
```

Setup only asks what it needs: a directory for the models, names for the first API keys, which models to install (with optional download limit and background mode), and the firewall. It is safe to run again.

Afterwards:

```bash
sudo llmctl            # menu
sudo llmctl status     # overview
sudo llmctl watch      # live status: loading / autotuning 43/223 / ready / busy
sudo llmctl help       # all commands
```

### Adopting an existing manual installation

If llama-swap already runs with keys in `/etc/llama-swap/keys.env` (`LLAMA_SWAP_KEY_<NAME>=sk-…`), `setup.sh` imports those keys under their names, detects models already present in the model directory, replaces the systemd unit and restarts llama-swap. Images, weights and compile caches are kept.

---

## Usage

| Task | Command |
|---|---|
| Overview | `sudo llmctl status` |
| Live status (model phase, install progress, GPU) | `sudo llmctl watch` |
| Install models | `sudo llmctl install` · `install --all` · `install gpt-oss-120b --rate 700 --bg` |
| Re-attach to a running install | `sudo llmctl attach` |
| Add a model from Hugging Face | `sudo llmctl add` |
| Remove a model | `sudo llmctl remove [id]` |
| Default model | `sudo llmctl default [id]` |
| Create an API key | `sudo llmctl key add open-webui` · `key add hermes` · `key add anna` |
| Delete an API key | `sudo llmctl key remove anna` |
| Rotate an API key | `sudo llmctl key rotate hermes` |
| Show an API key | `sudo llmctl key show hermes` |
| Test request | `sudo llmctl test [id]` |
| Benchmark (concurrent users) | `sudo llmctl bench gpt-oss-120b --users 1,4,8` |
| Logs | `sudo llmctl logs [llama-swap\|id]` |
| Updates | `sudo llmctl update` |
| Firewall | `sudo llmctl firewall` |
| Hugging Face token | `sudo llmctl hf-token` |
| Settings | `sudo llmctl settings` |

Everything is also available in the menu (`sudo llmctl`).

### Benchmarks

`sudo llmctl bench <id> --users 1,4,8` loads the model (the start is not measured) and runs
`vllm bench serve` against llama-swap, the same path your clients use. Each user level gets its
own run; at the end you get a table:

```
Users     Total tok/s  Per user tok/s    TTFT mean     TTFT p99     Done
1                29.5            30.1     180.2 ms     310.4 ms    16/16
4                98.7            25.3     402.9 ms     950.1 ms    32/32
```

- **Total** = all users together, **per user** = what a single user sees (1000 / mean TPOT),
  **TTFT** = wait until the first token.
- `--dataset code` (default) uses real coding prompts (InstructCoder). Use it for models with
  MTP/speculative decoding – random tokens make them look much slower than they are.
  `--dataset random --in 1024 --out 512` gives fixed lengths for comparisons.
- Results and full logs: `/var/log/llmctl/bench/<time>-<id>/`. All options: `llmctl bench --help`.
- GGUF models (llama.cpp) need the base model's tokenizer: `--tokenizer Qwen/Qwen3.6-35B-A3B`.

### Installing models

`llmctl install` asks: **all** or **pick** (checklist), then a download limit in Mbit/s (empty = none) and whether to run **in the background**. Background jobs run in a **tmux session** with live progress bars and survive a dropped SSH session:

| | |
|---|---|
| Detach (job keeps running) | `Ctrl+B`, then `D` |
| Re-attach | `sudo llmctl attach` |
| Log file | `/var/log/llmctl/install-<timestamp>.log` |

Per model: build or pull the matching image (once per image) → download weights → enable → regenerate config. Anything already present is skipped. At the end, if no model is loaded yet, the **default model is loaded automatically** and its start is shown until it is ready – no manual restart needed.

> The download limit throttles **all** incoming traffic on the network interface (`tc` ingress police) and is removed automatically when the job ends.

### Adding a new model

`llmctl add` → enter the Hugging Face repo, then pick one of three ways:

1. **vLLM with a Spark recipe** (recommended): looks for a matching recipe in `eugr/spark-vllm-docker/recipes` and takes over image, environment variables, flags and mods. Cluster recipes are converted to a single machine (`-tp 1`, no Ray).
2. **vLLM, manual**: choose an image (vllm-node, -b12x, -mxfp4 or official vLLM) and enter arguments.
3. **llama.cpp (GGUF)**: enter a quantization (e.g. `Q4_K_M`); only those files are downloaded.

The result is a file `models/<id>.yaml` you can review and edit before downloading. Good entries are welcome as pull requests.

### API keys

- A key has **any name you like**: per person, per agent (`hermes`), per app (`open-webui`). That way each access can be revoked or rotated on its own.
- Keys are only stored in `/etc/llama-swap/keys.tsv` (root, 600) and in the generated config (root:llmsvc, 640).
- Changes apply immediately: llama-swap reloads its config by itself (`--watch-config`).
- The last key cannot be deleted – otherwise the API would be open.

### Updates

`llmctl update` with a checklist:

| Item | Effect |
|---|---|
| Repo | `git pull` of this stack |
| llama-swap | latest release, then restart |
| vLLM images | rerun `build-and-copy.sh` for all enabled models. **Each model re-runs autotuning on its next start (10–20 min).** Compare the recipes with your `models/*.yaml` first. |
| llama.cpp | rebuild |
| hf CLI | update the Hugging Face CLI |

---

## Connecting clients

| Client | Setting |
|---|---|
| Open WebUI | Admin → Connections → OpenAI API: `http://<host>:8080/v1`, its own key |
| Agents (Hermes, OpenClaw, …) | OpenAI-compatible provider, same URL, own key, model `default` |
| Anthropic API tools | vLLM also serves `/v1/messages` |
| Scripts | `base_url="http://<host>:8080/v1"`, `model="default"` |

- **Set `max_tokens` generously** (≥ 4096). Reasoning models think first; if the budget runs out, `content` is empty (`null`) and everything is in `reasoning_content`. To disable thinking: `"chat_template_kwargs": {"enable_thinking": false}`.
- **Point agents at `default`.** If someone switches to another model in a chat UI, running agents otherwise wait until it is swapped back.

## How it works

- **One model at a time.** With `--gpu-memory-utilization 0.8` the large models take about 100 GB of the 128 GB. A request for a different `model` unloads the current one and starts the new one; the request waits meanwhile.
- **Default model** (`default_model`): gets the alias `default`, is preloaded at start and stays loaded. Other models are unloaded after 30 min idle (`default_ttl`).
- **First start** of a model: autotuning (b12x), compilation and CUDA graph capture take 10–20 min. The results are stored in `<models_dir>/cache/` and survive restarts; afterwards a start takes a few minutes.
- **Containers** run with `--rm` and their ports are only bound to `127.0.0.1`. From outside, everything goes through llama-swap and therefore through a key.

## Included models

| ID | Engine | Size | Note |
|---|---|---|---|
| `qwen3.8-flash-next` | vLLM (b12x) | ~101 GB | default, multimodal, tested |
| `gpt-oss-120b` | vLLM | ~65 GB | standard image (driver 580), ~30 tok/s, tested |
| `muse-glimmer` | vLLM (official image) | ~26 GB | vision, tool calling |
| `qwen3.8-27b` | vLLM | ~18 GB | dense 27B model |
| `qwen3.6-35b-a3b` | llama.cpp | ~22 GB | starts in seconds |

## Files and paths

| Path | Content |
|---|---|
| `models/*.yaml` | model catalog |
| `templates/` | systemd unit, default settings |
| `state/settings.yaml` | local settings (not in git) |
| `state/enabled.txt` | enabled models (not in git) |
| `/etc/llama-swap/config.yaml` | **generated** llama-swap config – do not edit by hand |
| `/etc/llama-swap/keys.tsv` | API keys (root, 600) |
| `/etc/llama-swap/hf_token` | optional Hugging Face token |
| `<models_dir>/hf` · `gguf/<id>` · `cache/` | weights and compile caches |
| `/opt/spark-vllm-docker` | eugr repo: images, recipes, mods |
| `/opt/llama.cpp` · `/opt/llm-stack/venv` | llama.cpp build · Hugging Face CLI |

## Model file reference

```yaml
id: gpt-oss-120b                 # API name (a-z 0-9 . _ -)
name: gpt-oss 120B MXFP4 (vLLM)
description: …
engine: vllm                     # vllm | llamacpp
hf_repo: openai/gpt-oss-120b
size_gb: 65                      # display only
hf_exclude: ["original/*"]       # optional: files not to download
image: vllm-node-mxfp4           # vllm only
image_source: eugr               # eugr (build-and-copy.sh) | pull (docker pull)
image_build_args: [--exp-mxfp4]
mods: [fix-qwen3.6-chat-template]   # optional: eugr mods, run inside the container before start
aliases: [120b]
ttl: 1800                        # optional, otherwise default_ttl
env: {VLLM_USE_FLASHINFER_MOE_MXFP4_MXFP8: "1"}
args:                            # one option per line; the stack sets --host/--port/--served-model-name
  - --quantization mxfp4
  - --gpu-memory-utilization 0.8
filters: {setParams: {temperature?: 1.0}}   # optional llama-swap filters

# llama.cpp:
# engine: llamacpp
# gguf_include: ["*UD-Q4_K_XL*"]
# vision: false                  # true → the mmproj file is passed via --mmproj
```

After editing: `sudo llmctl genconfig`.

## Security

- Model containers run with `--security-opt seccomp=unconfined` (for io_uring) and `--ulimit memlock=-1`, but without `--privileged`. For mods that need more (e.g. `drop-caches`) set `docker_privileged: true` in the settings.
- The service user `llmsvc` is in the `docker` group and therefore effectively root-equivalent. It only starts images from the catalog.
- Expose the API only to allowed networks (`llmctl firewall`), use one key per access and delete keys you no longer need.

## Troubleshooting

| Symptom | Cause / fix |
|---|---|
| Model doesn't start, container vanishes | Because of `--rm` the log is gone → run `sudo llmctl logs <id>` during the start, or run the command from `/etc/llama-swap/config.yaml` by hand with `docker run` |
| `io_uring initialization failed: Operation not permitted` | seccomp blocks io_uring – handled by the stack; `sysctl kernel.io_uring_disabled` must be `0` |
| `io_uring bounce initialization failed: Cannot allocate memory` | memlock limit – handled by the stack (`--ulimit memlock=-1`) |
| `The model 'default' does not exist` | alias not translated – the stack sets `useModelName`; regenerate the config |
| Response `content: null` | `max_tokens` too low for reasoning → raise it or disable thinking |
| Health check timeout on first start | raise `health_check_timeout`, watch the log |
| `unrecognized arguments` | flag doesn't match the image version → compare with the current recipe |
| OOM while loading | another process holds memory (`nvidia-smi`, `docker ps`, Ollama?) or lower `--gpu-memory-utilization` |
| Web UI asks for a key | enter one of the API keys |
| Download slow or aborted | `sudo llmctl hf-token`; run `llmctl install <id>` again, it resumes |

Background on these issues: [docs/LESSONS-LEARNED.md](docs/LESSONS-LEARNED.md).

## Test status

- **Running on GB10 hardware:** Flash Next via llama-swap with API keys, web UI and agent integration; `setup.sh` incl. adopting a manual installation.
- **Checked in the repo:** config generator, recipe import against all 37 eugr recipes (as of 2026-12-17), mod startup script, syntax of all scripts.
- **Also running on GB10:** gpt-oss-120b (standard image), Muse Glimmer, background installs with live progress.
- **Not yet verified on hardware:** Qwen3.8-27B, the Qwen3.6 GGUF, firewall. Feedback and issues are welcome.

## Acknowledgements

Built on great projects:

- [llama-swap](https://github.com/mostlygeek/llama-swap) – router, keys, web UI
- [eugr/spark-vllm-docker](https://github.com/eugr/spark-vllm-docker) – vLLM images, recipes and mods for DGX Spark
- [vLLM](https://github.com/vllm-project/vllm) and [llama.cpp](https://github.com/ggml-org/llama.cpp)
- [huggingface_hub](https://github.com/huggingface/huggingface_hub)

## License

[MIT](LICENSE)
