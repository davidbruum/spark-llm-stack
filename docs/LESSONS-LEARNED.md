# Lessons learned

Notes from the initial setup of a GB10 machine (December 2026). This stack grew out of it, and every fix below is built into the config generator.

## Starting point

The goal was something as convenient as oMLX or exo on a Mac:

- **Must have:** download models, one API, and when a new model is requested via the API, unload the unused one automatically.
- **Nice to have:** web or terminal UI, API keys.
- **Use:** a small team with Open WebUI and agents.

## Decisions

| Question | Decision | Reason |
|---|---|---|
| Engine | **vLLM** for large models, **llama.cpp** for GGUF | vLLM was usually faster in Spark benchmarks and batches parallel requests (agents, several users); llama.cpp starts in seconds |
| vLLM images | **eugr/spark-vllm-docker** | community images with GB10 kernels (b12x, MXFP4); the official vLLM image didn't run cleanly on the Spark for a long time |
| Router | **llama-swap** | one API, keys, web UI, on-demand loading/unloading, TTL |
| LM Studio | no | no vLLM, only llama.cpp; auto-evict keeps only one model |
| Ollama | disabled | otherwise occupies extra memory and doesn't batch parallel requests |
| Memory | **one model at a time** | large models are tuned for `--gpu-memory-utilization 0.8` (~102 GB) |

## Problems and fixes

### Container vanishes immediately, no log
`docker run --rm` deletes the container including its log; llama-swap only reports "upstream command exited prematurely".
**Fix:** run the command from the config once by hand in the foreground and capture the output with `| tee`.

### `io_uring initialization failed: Operation not permitted`
Qwen3.8 Flash Next reads its PLE tables from disk via io_uring (`VLLM_PLE_TABLE_MEMORY=disk`). Docker's default seccomp profile blocks io_uring.
**Fix:** `--security-opt seccomp=unconfined`. The kernel needs `kernel.io_uring_disabled = 0`. eugr's own launcher even uses `--privileged`.

### `io_uring bounce initialization failed: Cannot allocate memory`
Happened while loading weights (shard 23/40). Not an actual memory shortage: Docker allows containers hardly any locked memory (memlock).
**Fix:** `--ulimit memlock=-1:-1`, plus `--ulimit stack=67108864` (NVIDIA recommendation) and `nofile` as in eugr's launcher.

### `The model 'default' does not exist`
llama-swap resolves the alias but passes the name `default` on to vLLM unchanged, and vLLM only knows its `--served-model-name`.
**Fix:** `useModelName: <id>` per model.

### Response `content: null`
Not an error: the model spent the whole token budget on reasoning, and the text is in `reasoning_content`.
**Fix:** `max_tokens` ≥ 4096 or `chat_template_kwargs: {enable_thinking: false}`.

### The first start takes long
On the first start, b12x searches for the fastest kernel variant for every matrix shape (GEMM ~5 min, plus GDN prefill and CUDA graphs) – about 14 min in total for Flash Next. Because the caches are mounted under `<models_dir>/cache`, later starts take minutes.
**Important:** don't request another model and don't change the config during the first start, as either one aborts it.

### Keys don't belong in chats or tickets
Logs pasted for troubleshooting contained API keys. Regenerate such keys before handing them out – in the stack with `llmctl key rotate`.

### gpt-oss-120b: `PTX was compiled with an unsupported toolchain`

The fast eugr variant (`--exp-mxfp4`) is built on `nvcr.io/nvidia/pytorch` with CUDA 13.1, which
driver 580 (CUDA 13.0) cannot run. The catalog now uses the standard `vllm-node` image: starts in
about 2.5 minutes, ~30 tok/s for one user (MoE on Marlin kernels instead of CUTLASS). Don't
upgrade to driver 590 for this – it has a CUDA graph capture deadlock on GB10.

### Times in container logs are UTC

vLLM logs in UTC, `journalctl` in local time. When matching both, shift by the time zone offset.

### `vllm bench serve`: `No module named 'datasets'`

The vLLM images lack the `datasets` package needed for Hugging Face benchmark datasets.
`llmctl bench` installs it in the throwaway client container.

## Numbers (Qwen3.8 Flash Next NVFP4)

| | |
|---|---|
| Download | ~101 GB, 17 min (~100 MB/s) |
| First start | ~14 min (autotuning and CUDA graphs) |
| Later starts | ~6 min |
| Memory | 0.8 of 128 GB for the model, the rest for the system |

## Open items

- Test Qwen3.8-27B and the Qwen3.6 GGUF on real hardware.
- Muse Glimmer uses the official image `vllm/vllm-openai:v0.28.0`; if it fails, switch to `vllm-node`.
- The eugr recipe for Flash Next was updated on 2026-12-17 (different repo, new variables). Compare before an image update.
- Optional: bring the default model back automatically after a model switch.
- Optional: a custom seccomp profile that only additionally allows io_uring instead of `unconfined`.
