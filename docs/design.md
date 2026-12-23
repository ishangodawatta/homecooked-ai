# infer-butler design (draft)

Working name: `infer-butler`. The name is not final.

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
  LiteLLM or OpenRouter do that; infer-butler is one OpenAI-compatible provider
  they can route to.
- Downloading, converting or managing model files. The backend does that.
- Running models itself. It only forwards to a backend that is already running.
- Billing, spend tracking, user accounts or a web UI.

## What makes it different

1. A queue in front of backends it does not launch: jobs wait their turn instead
   of being rejected when the machine is busy.
2. An optional lock file held around each job (`flock`), so other tools on the
   machine (for example a benchmarking harness) can take the hardware for a while.
3. Per-caller keys with no database: a hashed keys file.
4. The front door (Tailscale Serve or Funnel, or a Cloudflare Tunnel) ships in
   the same Compose project, chosen in `.env`.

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

- `.env`: machine-specific settings (backend URLs, front door, auth keys,
  limits, lock file path). `.env.example` is tracked; `.env` is ignored.
- `config.toml` (optional): models and backends, aliases, and recipes (a model
  name that fills in a backend model, a system prompt and a JSON schema).
- `keys.json`: per-caller keys stored as SHA-256 hashes, with per-key allowed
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
    (Cloudflare drops responses after about 100 s).
- Errors use the OpenAI error shape. 401 for a missing or bad key; 403 for a
  model the key may not use; 413 for too large a body; 429 for a per-key rate
  limit; 503 with `Retry-After` when the queue is full or the wait limit passes.

## Queue and lock

- Concurrency per backend, default 1. Maximum queue length and maximum wait are
  configurable. Priority comes from the key.
- If `LOCK_FILE` is set, each job holds `flock` on it while it runs. A job waits
  while someone else holds it.
- Streaming jobs hold their slot until the stream ends.

## Logs

One line per request: time, key name, model, status, queue wait, run time and
sizes. Never prompts, images or outputs.

## CLI

`infer-butler keys add NAME [--models ...] [--rpm N] [--priority N]` prints a
key once; `keys list`; `keys revoke NAME`. Run through
`docker compose exec gateway infer-butler ...` or a `./butler` wrapper.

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
