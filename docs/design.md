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

- `gateway` container: Python (Starlette or FastAPI, uvicorn, httpx2). Host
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
  limit; 503 with `Retry-After` when the queue is full or the wait limit passes;
  504 when the backend is silent, or its call runs, for too long.

## Queue and lock

- Concurrency per backend, default 1. Maximum queue length and maximum wait are
  configurable. Priority comes from the key.
- If `LOCK_FILE` is set, each job holds `flock` on it while it runs. A job waits
  while someone else holds it. Jobs running at the same time share the lock, so
  it does not limit how many run. It does not unload models or free GPU memory.
- Streaming jobs hold their slot until the stream ends, or until the caller has
  taken nothing for 30 seconds while more is ready.
- Every backend call, streamed, whole or a background job, has two limits: on
  silence (`BACKEND_TIMEOUT_SECONDS`) and on the whole run (`MAX_RUN_SECONDS`), as
  data that keeps coming would otherwise hold a slot without end.
- Every answer, streamed or not, is written in pieces of at most 64 KiB, and each
  write may wait 30 seconds for the caller. After that the connection is dropped,
  so a stalled caller cannot keep a large answer in memory.
- Jobs submitted through `/v1/jobs` have the same wait limit as live requests
  (`MAX_WAIT_SECONDS`).

## Logs

One line per request, including refused ones: time, path, key name, model,
status, queue wait, run time and sizes. Never prompts, images or outputs.

Python and the web server log through the same place (`capture` in
[logs.py](../gateway/homecooked_ai/logs.py)), which keeps the kind of an exception
and places in the code but never its text, as that can quote a request or an answer.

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

## Adding embeddings, speech or transcription

Not offered yet: each waits for somebody who will call it. Each is one row in the
table in `gateway/homecooked_ai/endpoints.py`, from which the routes are made:

| Field | Says | Chat, Responses | Embeddings | Speech | Transcription |
|---|---|---|---|---|---|
| `path` | path under `/v1` and the backend's URL | `chat/completions`, `responses` | `embeddings` | `audio/speech` | `audio/transcriptions` |
| `body` | reads the body, rewrites `model` | `JsonBody` | `JsonBody` | `JsonBody` | a new `FormBody` |
| `recipe` | applies a recipe; `None` refuses it with 400 | a function each | `None` | `None` | `None` |
| `relay` | passes the answer on as it arrives | `None`: if `stream` is true | `False`: never | `True`: always | `None` |

Keys, models, rates, sizes, the queue, the lock and the log line are shared and
need no change. `/v1/jobs` stays for chat. There is no plug-in system: three known
rows do not need one, and code from elsewhere would see private content.

**Off by default.** The first one added also adds a setting that lists the extra
endpoints to open, empty by default: read in `settings.py`, and used in
`create_app` to choose the rows it passes to `build_app`. Otherwise an upgrade
would open them to every key that allows all models. A path without a row gives
404 `not_found`.

**Embeddings**

- A reply can be over 100 MB, and `token_counts` parses the whole of it to log two
  numbers, which takes memory and holds up other callers. Over about 1 MiB, search
  only its start and end for `usage`: servers differ in where they put it.
- The whole reply is collected before it is sent, and stays in memory, outside
  `MAX_HELD_MB`, until the caller has taken it or has stalled for 30 seconds.
- Never change `encoding_format`: SDKs ask for base64 and decode it themselves.

**Speech**

- Always relayed, never collected: a long answer is many megabytes, and the caller
  wants the first sound at once. There is no `stream` field to go by.
- Look for token counts only in `text/event-stream` answers, not in audio.
- If the backend breaks off, the caller must see a broken connection, not a
  complete file.
- Before speech is added, decide what to do about players, and test it with a
  reader at playback speed. The 30-second limit on a write can cut off one that
  reads only as fast as it plays (a 64 kbit/s MP3 is 8 kB a second), or that
  pauses for longer. `MAX_RUN_SECONDS` counts the time spent sending too.

**Transcription**

- The body is `multipart/form-data`. `FormBody` goes in a new file, `multipart.py`,
  and has what `JsonBody` has: it is made from the body and its content type, and
  gives `model`, `stream`, `content_type` (the caller's, as it holds the boundary)
  and `encode`.
- `model` may follow the file, so the whole body is read first, in memory.
  `encode` replaces only the bytes of the `model` value; all others stay as sent.
- Never use Starlette's form parser (`request.form()`): it writes files over 1 MB
  to disk and loses the original bytes.
- Refuse with 400 a form without `model`, with two, or with one that has a filename
  or a transfer encoding. The backend might read another model from it than the one
  checked here. Error messages must not quote the form.
- Form fields are text: read `stream` as such, or "false" would count as true.
- Refuse with 400 a content type that has characters outside ASCII.
- Answers may be plain text or subtitles. Starlette adds `charset=utf-8` to a
  `text/` type that names none; decide then whether that must be avoided.

**Never log or store** text, token numbers, audio, voices, filenames, prompts,
transcripts or vectors (text can be recovered from them), nor a form's boundary.

**Tests each needs**, with a stub backend, over HTTP as in
`gateway/tests/test_endpoints.py`, whose made-up rows stand for these three:

- bytes and content types unchanged both ways, apart from `model`; unknown fields
  survive;
- each status in the README's error table, a recipe refused, and 404 when off;
- one queue with chat, and the slot, lock and memory freed after every ending;
- marked content in every private field, and in a backend error, never in a log;
- embeddings: a reply of several MB is not parsed whole, and its count is logged;
- speech: the first bytes arrive before the last are made; a backend that breaks off;
- transcription: `model` before and after the file, sent in small pieces; bytes in
  the audio that look like a boundary; every refused form.

Out of scope: `/v1/audio/translations`, and real-time audio over WebSockets.

Front-door secrets live in `secrets/` (mode 600); runtime state in `state/`.
