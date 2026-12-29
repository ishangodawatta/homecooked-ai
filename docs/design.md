# homecooked-ai design (draft)


## Purpose

Put a local model server (Ollama, llama.cpp's llama-server, or any
OpenAI-compatible server) behind a small gateway that:

- checks a key for each caller;
- queues requests so the machine runs a fixed number of jobs at once (default 1);
- can be reached from your tailnet or the public internet through a front-door
  container chosen in `.env`.

Setup is one command; any OpenAI SDK works by changing `base_url`.

## Non-goals

- Choosing between models per request. Routers such as NVIDIA NeMo Switchyard,
  LiteLLM or OpenRouter do that; homecooked-ai is one OpenAI-compatible provider
  they can route to.
- Downloading, converting or managing model files. The backend does that.
- Running models itself. It only forwards to a backend that is already running.
- Billing, spend tracking, user accounts or a web UI.

## What makes it different

No single part is new; the combination is (see docs/landscape.md):

1. A wait queue, with priority taken from the caller's key and a wait limit, in
   front of backends it does not launch, Ollama and llama-server alike. Each
   backend has its own slots, so two backends can each run a job at once.
   Others reject with 429 when busy (llama-swap, LiteLLM) or queue for Ollama
   only (ollama-queue-proxy).
2. An optional lock file held around each job (`flock`), so other tools on the
   machine (for example a benchmarking harness) can stop new jobs for a while.
   It does not unload models or free GPU memory. Berth and vhotseat also let
   programs take turns on a GPU, and do make room in its memory; neither has a
   key per caller.
3. The front door (Tailscale Serve or Funnel, or a Cloudflare Tunnel) ships in
   the same Compose project, chosen in `.env`. Only Cloudflare-only or zrok
   bundles were found elsewhere.
4. Submit-and-collect jobs for chat completions, and logs that never hold
   request content.

Per-caller keys in a hashed file, with no database, are part of the package
but not unique: llama-swap (`authFile`) and openziti/llm-gateway have them.
Accept llama-swap's `sha256:<hex>` key syntax so keys files are portable.

## Components

- `gateway` container: Python (Starlette or FastAPI, uvicorn, httpx). Host
  networking, so it can reach backends bound to 127.0.0.1 (Ollama binds to
  loopback by default). Listens on 127.0.0.1 only; the front door forwards to it.
- Front-door containers, as Compose profiles:
  - `tailscale`: the official tailscale image, host network, userspace
    networking, its own node name and auth key. Serve (tailnet only) by default;
    Funnel (public) when `TS_FUNNEL=true`. Funnel ports: 443, 8443 or 10000.
  - `cloudflare`: cloudflared with a tunnel token; protect it with Cloudflare
    Access service tokens.
  - none: local only.

## Configuration

- `.env`: machine-specific settings (backend URLs, front door via `COMPOSE_PROFILES`, auth keys,
  limits, lock file path). `.env.example` is tracked; `.env` is ignored.
- `config/config.toml` (optional): models and backends, aliases, and recipes (a model
  name that fills in a backend model, a system prompt and a JSON schema).
- `state/keys.json`: per-caller keys stored as SHA-256 hashes, with per-key allowed
  models, rate limit and priority. Ignored by git.

## API

- OpenAI-compatible:
  - `POST /v1/chat/completions` (streaming, `image_url` parts and
    `response_format` json_schema passed through unchanged);
  - `GET /v1/models`.
- Own:
  - `GET /health`: liveness, no key needed;
  - `GET /status`: queue length, busy or idle, backends up, lock state (key
    needed);
  - `POST /v1/jobs` and `GET /v1/jobs/{id}`: submit a chat completion and
    collect it later, for long jobs or callers behind short proxy timeouts
    (Cloudflare drops responses after 125 s; see docs/landscape.md).
- Errors use the OpenAI error shape. 401 for a missing or bad key; 403 for a
  model the key may not use; 413 for too large a body; 429 for a per-key rate
  limit; 503 with `Retry-After` when the queue is full or the wait limit passes.

## Queue and lock

- Concurrency per backend, default 1. Maximum queue length and maximum wait are
  configurable. Priority comes from the key.
- If `LOCK_FILE` is set, each job holds `flock` on it while it runs. A job waits
  while someone else holds it. Jobs running at the same time share the lock, so
  it does not limit how many run. It does not unload models or free GPU memory.
- Streaming jobs hold their slot until the stream ends, or until the caller has
  taken nothing for 30 seconds while more is ready.
- Jobs submitted through `/v1/jobs` have the same wait limit as live requests
  (`MAX_WAIT_SECONDS`).

## Logs

One line per request, including refused ones: time, path, key name, model,
status, queue wait, run time and sizes. Never prompts, images or outputs.

## CLI

`homecooked-ai keys add NAME [--models ...] [--rpm N] [--priority N]` prints a
key once; `keys list`; `keys revoke NAME`. Run through
`docker compose exec gateway homecooked-ai ...` or a `./homecooked` wrapper.

## Setup script

`./setup` does everything, interactively or with flags (`--yes`,
`--backend URL`, `--front-door none|tailscale|cloudflare`, ...):

1. Check Docker and Compose are installed and running.
2. Detect backends: probe `127.0.0.1:11434` (Ollama) and `127.0.0.1:8080`
   (llama-server), list their models.
3. Ask for the front door and its credentials; write `.env` from `.env.example`.
4. Create the first caller key.
5. `docker compose --profile <front-door> up -d`, wait for `/health`.
6. Make one test call and print the base URL, the key and a curl example.

It is safe to rerun: it keeps the existing `.env` and keys unless asked.

## Repository rules

- MIT licence; public; no personal details, hostnames, tailnet names or paths
  in tracked files.
- `README.md` for users; `AGENTS.md` for agents (links into the README, no
  duplication), with `CLAUDE.md` as a symlink to it.
- British English in prose. Plain ASCII in code output.

## Later: other kinds of model

Route by path as well as by `model`, so embeddings (`/v1/embeddings`),
speech to text (`/v1/audio/transcriptions`, multipart with `model` as a form
field) and text to speech (`/v1/audio/speech`) can be added as backends
through config, sharing the same keys, queue and lock. Not in the first
version; the first version serves chat models (LLMs and VLMs) only.

Front-door secrets live in `secrets/` (mode 600); runtime state in `state/`.
