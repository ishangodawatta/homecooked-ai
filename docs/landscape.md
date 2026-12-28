# Landscape: tools close to homecooked-ai

Checked on 2026-12-23. This page records what similar tools can do, so that
homecooked-ai can borrow good conventions, say honestly how it differs, and
avoid rebuilding what already exists. Every claim links to a source in
[Sources](#sources). The figures for stars, releases and commits come from the
GitHub API on the same day. Berth, vhotseat and LM Studio were added on
2026-12-28, from sources read that day, and the statements about the lock file
and about limits across backends were corrected.

Main findings:

- **Per-caller keys with no database are no longer unusual.** llama-swap
  (`authFile`, `sha256:` keys, per-key model grants) and openziti/llm-gateway
  (`key_sha256` in a reloadable file) both offer them. homecooked-ai should not
  present hashed keys as a unique feature.
- **A queue in front of a backend the tool does not launch exists, but only for
  Ollama.** ollama-queue-proxy has priority tiers bound to each key and a
  maximum wait per tier. ollamaMQ has per-user queues, but it takes the user
  from an unverified header. llama-swap, LiteLLM and Olla answer 429 or have
  no queue when the backend is busy.
- **Backends already queue internally.** Ollama queues up to 512 requests and
  then returns 503. llama-server defers requests when all its slots are busy.
  What homecooked-ai adds is priority taken from the key, a wait limit, a
  visible status, and a lock that other tools on the machine can take. It does
  not hold the machine to one job across backends: each backend has its own
  slots, and jobs running at the same time share the lock.
- **Other tools let programs take turns on a GPU, and do more than our lock
  file.** Berth and vhotseat both make room in GPU memory before the next
  program loads; our lock only stops new jobs. No other gateway found holds a
  lock file, set by the user, around each request.
- **No tool found ships Tailscale Serve or Funnel as a front door.** kesor/ollama-proxy
  bundles Cloudflare Tunnel with one shared key, Harbor opens cloudflared
  tunnels, openziti/llm-gateway uses zrok, and llama-swap has its own Tailcat
  transport. LM Studio's LM Link is built on Tailscale's mesh VPN, but links
  only devices that run LM Studio.
- **Correction to design.md:** Cloudflare's documented proxy read timeout is
  now 125 seconds, not about 100 seconds.

In the tables, "not documented" means we did not find the feature in the
documentation or code we read; it does not prove the feature is absent.

## Feature matrix

### Interface, backends, auth and queueing

| Tool | OpenAI-compatible API | Anthropic API | Backends | Caller auth | When busy | Concurrency limit |
|---|---|---|---|---|---|---|
| homecooked-ai (planned) | yes | no | Ollama, llama-server, any OpenAI-compatible | per-caller keys, hashed file, no DB | queues (max length, max wait, then 503 + Retry-After) | yes, per backend, default 1 |
| [llama-swap](#llama-swap) | yes | yes | servers it launches from `cmd`; remote `peers` (any /v1 server) | none by default; shared `apiKeys`; per-caller keys in `authFile` (SHA-256 allowed), no DB | partial: queues while a model loads or swaps; over a concurrency limit, rejects with 429 | yes, per model (internal default 10) and optional global |
| [ollama-queue-proxy](#ollama-queue-proxy) | partial: Ollama's own /v1 paths passed through, /v1/embeddings translated | not documented | Ollama only | per-caller keys in config (literal, env or file), no DB; off by default | queues: 3 priority tiers; full queue 429/503 + Retry-After; expired wait 503 | yes, global and per key |
| [ollamaMQ](#ollamamq) | yes | not documented | Ollama, LM Studio | one optional shared key; users named by unverified `X-User-ID` | queues per user; over 100 waiting, 429 | yes, per model |
| [ModelGate](#modelgate) | yes (chat, completions, models) | not documented | Ollama, vLLM, llama.cpp, OpenAI, API3 | per-caller keys (SHA-256), needs Postgres | none | not documented |
| [LiteLLM proxy](#litellm-proxy) | yes | yes (`/v1/messages`) | 100+ providers; any OpenAI-compatible via `openai/` prefix | master key; virtual keys need Postgres | rejects 429 with retry-after; priority scheduler is beta | yes, `max_parallel_requests` per key |
| [openziti/llm-gateway](#openzitillm-gateway) | yes | no inbound (translates to Anthropic upstream) | OpenAI, Anthropic, any OpenAI-compatible | per-caller keys, `key_sha256` in reloadable file, no DB | none ("no message queue") | not documented |
| [kesor/ollama-proxy](#kesorollama-proxy) | partial: Ollama's /v1 passed through | not documented | Ollama only | one shared key | none | no |
| [gitmotion/ollama-api-server](#gitmotionollama-api-server) | not documented (Ollama /api routes) | not documented | Ollama only | list of equal keys in env | none | no |
| [Olla](#olla) | yes | yes | Ollama, llama.cpp, vLLM, SGLang, LM Studio, LiteLLM, generic OpenAI-compatible and more | not documented (its `auth` block is outbound only) | not documented | not documented |
| [Paddler](#paddler) | yes | not documented | only its own agents (built-in llama.cpp) | not documented | queues ("request buffering") | yes, slots per agent |
| [GPUStack](#gpustack) | yes | not documented | engines it runs (vLLM, SGLang, TensorRT-LLM, custom) | per-user keys from its UI | not documented | not documented |
| [LocalAI](#localai) | yes | yes | models it runs itself | shared admin keys, or users and per-user keys (SQLite default, Postgres optional) | not documented | not documented |
| [Open WebUI API](#open-webui-api) | partial: `/api/chat/completions`, not `/v1` | not documented | Ollama, OpenAI-compatible | per-user keys from account settings | not documented | not documented |
| [Berth](#berth) | yes (gateway, in preview) | yes (`/v1/messages`) | engines it starts or finds; any OpenAI-compatible server by URL | one node key for every client | queues programs for the GPU by the engine's priority; a start that fails or is refused answers 503 | by GPU memory: one holder per card, or several that fit together |
| [vhotseat](#vhotseat) | n/a (no gateway) | n/a | Strata and ComfyUI built in; others through a config entry or driver | n/a | LLM load refused with 503 while ComfyUI has work; ComfyUI waits for the LLM's answer | one workload at a time per GPU |
| [LM Studio](#lm-studio) (itself) | yes | yes (`/v1/messages`) | itself; LM Studio on linked devices | none by default; named API tokens with permissions | queues beyond its parallel limit | "Max Concurrent Predictions", set per model, default 4 (llama.cpp engine) |
| [NVIDIA NeMo Switchyard](#nvidia-nemo-switchyard) | yes (demo server only) | yes (demo server only) | whatever your gateway calls | not documented | n/a (library) | n/a |
| [Tailscale Aperture](#tailscale-aperture) | yes | yes | hosted providers; self-hosted LLMs reachable on the tailnet | Tailscale identity, no API keys | not documented | not documented |
| [Cloudflare AI Gateway](#cloudflare-ai-gateway) | yes | yes | hosted providers; custom providers with an HTTPS `base_url` | gateway tokens (per gateway or account) | not documented | not documented |
| [tsnsrv, tsnet-serve](#tsnsrv-and-tsnet-serve) | n/a (front door only) | n/a | any HTTP service | tailnet ACLs | n/a | n/a |
| [Ollama](#backends-own-auth-ollama-llama-server-vllm) (itself) | yes | yes (subset) | itself | none on the local API | queues up to `OLLAMA_MAX_QUEUE` (512), then 503 | `OLLAMA_NUM_PARALLEL` (default 1 on most backends) |
| [llama-server](#backends-own-auth-ollama-llama-server-vllm) (itself) | yes | yes | itself | `--api-key` (several, all equal) or `--api-key-file` | partial: defers requests when slots are busy (`requests_deferred`) | `--parallel` slots |
| [vLLM](#backends-own-auth-ollama-llama-server-vllm) (itself) | yes | not checked | itself | `--api-key` on /v1, /v2, /inference, /cohere only | not checked | not checked |
| [Harbor](#harbor) | n/a (stack launcher) | n/a | launches Ollama, llama.cpp, vLLM and others | per service | n/a | n/a |

### Limits, routing, logging, front door and project facts

| Tool | Per-key rate limit | Body size limit | Async jobs | Model routing / aliases | Logs content | Front door bundled | Extra infra | Licence | Activity (stars; last release; last commit) |
|---|---|---|---|---|---|---|---|---|---|
| homecooked-ai (planned) | yes | yes (413) | yes (`/v1/jobs`) | aliases and recipes | no, never prompts or outputs | Tailscale Serve/Funnel or Cloudflare Tunnel, Compose profiles | none | MIT | not released |
| llama-swap | no ("no per-key rate limiting") | yes, `maxRequestBodyMB` 250, 413 | partial (`/v1/videos` only) | yes (aliases, profiles, selectors, peers) | yes: request/response captures, `captureBuffer` default 5 MB; `skipCapture` grant | partial: built-in Tailcat listener (not Tailscale) | none (optional SQLite store) | MIT | 6,585; v286 2026-12-23; 2026-12-23 |
| ollama-queue-proxy | no (per-key concurrency cap instead) | yes, `max_request_body_mb`; queue bytes capped by `max_queued_mb` (512) | no | partial: picks a host that has the model | not documented | none | optional Valkey (embedding cache) | MIT | 3; v0.5.3 2026-11-06; 2026-11-06 |
| ollamaMQ | no | yes, 64 MiB default, 413 | no | partial: picks a backend that lists the model | not documented | none | none | MIT | 133; v0.5.0 2026-09-27; 2026-12-15 |
| ModelGate | yes, RPM (Redis) and token quota | yes, 5 MB | no | yes, model table | token usage per key | none | Postgres and Redis | no licence file | 2; v0.1.0 2026-02-28; 2026-03-11 |
| LiteLLM proxy | yes, rpm and tpm | yes, `max_request_size_mb` (default no limit) | not checked | yes | partial: messages go to callbacks unless `turn_off_message_logging`; prompts kept out of spend logs by default | none | Postgres for virtual keys; Redis to share counters across instances | MIT except `enterprise/` | 65,593; v1.115.0 2026-12-22; 2026-12-23 |
| openziti/llm-gateway | no ("Not Yet Implemented") | not documented | no | yes, by model prefix and semantic routing | opt-in `tracing` of truncated message text | zrok (OpenZiti) | none | Apache-2.0 | 111; v0.1.8 2026-10-14; 2026-12-18 |
| kesor/ollama-proxy | no | not documented | no | no (suggests `ollama cp` to rename) | not documented | Cloudflare Tunnel (cloudflared in the container) | none | MIT | 180; no releases; 2025-09-04 |
| gitmotion/ollama-api-server | no | not documented | no | no | not documented | none | none | GPL-3.0 | 3; no releases; 2025-04-21 |
| Olla | no; global and per-IP limits | yes, 100 MB default | no | yes, load balancing and model unification | not documented | none | none | Apache-2.0 | 358; v0.2.0 2026-11-24; 2026-12-11 |
| Paddler | not documented | not documented | no | dynamic model swapping | not documented | none | none | Apache-2.0 | 1,703; v4.1.0 2026-07-19; 2026-11-25 |
| GPUStack | not documented | not documented | not documented | yes | not documented | none | its own server | Apache-2.0 | 6,282; v2.3.1 2026-11-11; 2026-12-23 |
| LocalAI | partial: per-model quotas | not documented | not documented | yes | not documented | none (P2P and distributed modes exist) | SQLite for users (Postgres + NATS for distributed mode) | MIT | 51,097; v5.3.0 2026-12-18; 2026-12-23 |
| Open WebUI API | not documented | not documented | not documented | yes | not documented | none | its own user database | Open WebUI License (BSD-style plus branding clause) | 161,833; v0.14.3 2026-12-18; 2026-12-19 |
| Berth | not documented | yes, 256 MiB, 413 (from code) | partial (ComfyUI workflows only) | yes: starts the engine that serves the model, aliases, peers | no log line for an answered request; optional `kv_snapshots` keep prompt tokens on disk | none (docs show `tailscale serve`) | none | Apache-2.0 | 323; v0.8.1 2026-12-27; 2026-12-28 |
| vhotseat | n/a | n/a | n/a | n/a | n/a | none | none | MIT | 18; v0.2.0 2026-12-26; 2026-12-26 |
| LM Studio | not documented | not documented | not documented | yes: loads the named model on request | `lms log stream` shows prompts and outputs; storage not documented | LM Link (preview), between devices running LM Studio | not documented | proprietary | n/a |
| NVIDIA NeMo Switchyard | n/a | n/a | n/a | yes: chooses the model per request | not documented | none | none | Apache-2.0 | 3,926; v0.5.0 2026-12-18; 2026-12-22 |
| Tailscale Aperture | partial: quotas and spending limits | not documented | not documented | yes | yes by default: full request and response bodies; retention configurable | Tailscale (it lives in your tailnet) | Tailscale service | proprietary | GA 2026-08-26 |
| Cloudflare AI Gateway | partial: rate limits per provider, not per key | not documented | not documented | yes | not checked | Cloudflare (hosted) | Cloudflare account | proprietary | n/a |
| tsnsrv | n/a | n/a | n/a | n/a | n/a | Tailscale (tsnet), Funnel optional | none | MIT | 329; no releases; 2026-08-09 |
| Ollama | n/a | not documented | n/a | n/a | n/a | none (FAQ shows nginx, ngrok, cloudflared) | none | MIT | 191,165 |
| llama-server | n/a | not documented | n/a | router mode | n/a | none | none | MIT | 140,356 |
| Harbor | n/a | n/a | n/a | n/a | n/a | `harbor tunnel` (cloudflared), Traefik | Docker | Apache-2.0 | 3,310; v0.5.23 2026-12-21; 2026-12-21 |

## Per-tool notes

### llama-swap

- **What it is for:** running many local model servers on one machine and
  swapping between them on demand. It starts each server from a `cmd` line and
  unloads it after a `ttl`. It also proxies to remote `peers` and has a web UI.
- **Copy:** the three-line "minimum viable config" followed by "add settings one
  step at a time". A fully commented `config.example.yaml` that says "optional,
  default: X" for every key, with a JSON-schema modeline. A table mapping each
  `LLAMA_SWAP_*` variable to its flag. Precise, documented error strings
  (`403 forbidden: model not allowed: <id>`). The key-hashing recipe and its
  warning to use `printf %s`, not `echo`. An authFile that is re-read on change
  and refuses every key while invalid.
- **Gaps against our design:** busy models answer 429 "immediately, rather than
  being queued". Peer requests go straight through with no scheduler. No
  per-key rate limit. No host lock. Request/response captures are on by
  default (5 MB buffer). Its remote access is Tailcat, not Tailscale or
  Cloudflare.
- **Fit:** someone who already runs llama-swap can put homecooked-ai in front of
  it as one OpenAI-compatible backend.

### ollama-queue-proxy

- **What it is for:** admission control for a shared Ollama. Per-client keys
  carry a `max_priority` ceiling, a per-client concurrency cap and a scope
  (`read`, `inference`, `management`).
- **Copy:** the priority header is "a request, not a grant": it is capped to
  the key's ceiling. Keys come from `key`, `key_env` or `key_file`, and
  `key_file` strips the trailing newline. The response headers
  `X-Queue-Wait-Time`, `X-Queue-Position` and `Retry-After`. Metadata reads
  skip the queue. The queue memory is capped by bytes, not just depth. Startup
  errors name the client, never the key.
- **Gaps:** Ollama only. It polls `/api/tags` and fails at startup if no host
  answers. Auth is off by default. Keys sit in plain text in `config.yml`. A
  request that waits past `max_wait` gets 503 with no `Retry-After`. No front
  door, no host lock, no async jobs.

### ollamaMQ

- **What it is for:** fair-share queueing for several users across Ollama or
  LM Studio backends. Each user has a FIFO queue, with VIP and Boost modes and
  a TUI and web dashboard.
- **Copy:** per-user fair-share scoring. The body cap (64 MiB, 413). Fast 503
  when no backend could ever serve the request. Metadata reads never queue.
- **Gaps:** the user comes from the `X-User-ID` header, which nothing checks.
  There is one optional shared key. No per-key priority, no front door.

### ModelGate

- **What it is for:** a Go gateway with SHA-256 hashed per-key auth, Redis RPM
  limiting, token quotas, and an admin UI and CLI.
- **Copy:** `docker compose up -d --build` with `network_mode: host` on Linux,
  so that it reaches Ollama on 127.0.0.1. The same design choice as ours. Also
  the CLI shape `modelgate-cli key create -n NAME -q QUOTA -r RPM`.
- **Gaps:** no licence file, so it cannot legally be reused. Needs Postgres and
  Redis. No queue. Its Ollama adapter turns each message's content into a plain
  string and forwards only temperature, top_p, max tokens and stop, so images
  and `response_format` are dropped (code read on 2026-12-23; matches the
  earlier hands-on test).

### LiteLLM proxy

- **What it is for:** one OpenAI- and Anthropic-format API in front of 100+
  providers, with virtual keys, budgets, spend tracking, fallbacks and routing.
- **How it fits:** LiteLLM is a router. It can list homecooked-ai as one
  OpenAI-compatible deployment (`model: openai/<name>`,
  `api_base: http://host:port/v1`, `api_key: os.environ/VAR`).
- **Copy:** the OpenAI error envelope, and 429 with `retry-after` on its
  limits.
- **Gaps for our use:** virtual keys need Postgres. Per-key
  `max_parallel_requests`, rpm and tpm limits reject with 429 rather than wait.
  The `priority` scheduler is "Beta feature. Use for testing only." It does
  not hold one machine to one job across tools. Message logging to callbacks is
  on unless turned off.

### openziti/llm-gateway

- **What it is for:** an OpenAI-compatible proxy to OpenAI, Anthropic and local
  backends. It adds semantic routing, weighted load balancing, and zrok/OpenZiti
  networking so that it can reach GPU boxes behind NAT.
- **Copy:** `llm-gateway genkey` prints an `sk-gw-` key. Key sources are
  reloadable files with `key_sha256`, `expires_at` and `allowed_models` globs.
  Config parsing is strict: unknown fields fail at startup. There is an error
  table in the OpenAI envelope, and an honest "Not Yet Implemented" list.
- **Gaps:** no queue, no concurrency limit, no per-key rate limit. Inbound API
  is OpenAI only. Its front door is zrok, not Tailscale or Cloudflare.

### kesor/ollama-proxy

- **What it is for:** nginx and cloudflared in one Docker Compose project,
  checking one shared key in front of Ollama.
- **Copy:** the README layout: a table of contents, Prerequisites, Installation
  (`cp .env.secret-example .env.secret`), Configuration, Usage, and "Testing the
  Service" with a `/v1/chat/completions` curl. Secrets are kept in their own
  env file.
- **Gaps:** one key for everyone. No queue or limits. Ollama only. No commits
  since 2025-09-04.

### gitmotion/ollama-api-server

- **What it is for:** a small Node server that checks `API_KEYS` (a comma
  list) in front of Ollama.
- **Gaps:** all keys are equal, with no names, scopes or limits. No queue. GPL-3.0.
  No commits since 2025-04-21. Nothing in it is worth copying beyond the
  published image on two registries.

### Olla

- **What it is for:** a fast proxy and load balancer across many self-hosted
  backends, with health checks, circuit breakers, sticky sessions, Anthropic
  translation and a read-only dashboard.
- **Copy:** an install one-liner (`bash <(curl -s .../install.sh)`), a
  "Verification" block of curl commands after install, a backend support table,
  and loopback-only admin pages by default.
- **Gaps:** its `auth` block "has no bearing on how clients authenticate to
  Olla". Rate limits are global and per IP, not per key. No queue is
  documented.

### Paddler

- **What it is for:** a load balancer and serving platform whose agents run a
  built-in llama.cpp engine. It buffers requests and can scale from zero.
- **Gaps:** it serves only its own agents, so it cannot sit in front of an
  existing Ollama or llama-server. Inbound auth is not documented.

### GPUStack

- **What it is for:** a GPU cluster manager that deploys inference engines and
  issues API keys from its UI.
- **Gaps:** it runs the models itself. It is much heavier than a single-machine
  gateway.

### LocalAI

- **What it is for:** an all-in-one local engine for chat, images, speech and
  video, with OpenAI and Anthropic APIs, users, roles and quotas.
- **Gaps:** it runs models itself rather than fronting an existing server.
  Legacy keys "grant full admin access". Per-user keys come with the user
  system and its database.

### Open WebUI API

- **What it is for:** the chat UI's own API. Each user creates a key under
  Settings > Account and calls `POST /api/chat/completions`.
- **Gaps:** the path is `/api/...`, not `/v1`. Keys belong to UI user accounts.
  The licence has a branding clause. It is an application, not a gateway.

### Berth

- **What it is for:** making the GPU programs on one machine take turns: model
  servers, ComfyUI, games, renders and training. Each takes a lease. Berth
  queues them by priority and grants the next lease only after the GPU driver
  reports the memory free. Linux with NVIDIA is supported; the project calls
  itself beta.
- **What it does that our lock file does not:** it asks the program holding the
  GPU to finish, then waits until its memory is free. Our lock leaves the model
  loaded.
- **Gaps against our design:** its gateway is a preview with one node key for
  every client; a key per device is on its roadmap. Priority belongs to the
  engine, not the caller. No per-key rate limit is documented. It listens on
  loopback and bundles no front door.
- **Fit:** the better choice when games, ComfyUI or training share the GPU with
  a model server.

### vhotseat

- **What it is for:** making Strata (an LLM server) and ComfyUI take turns on
  GPU memory and RAM. It unloads one before the other loads, and never
  interrupts running work. Other programs join through a config entry or a
  small driver, and `vhotseat hold NAME -- COMMAND` keeps the GPU for one
  command. Linux with NVIDIA; Windows is experimental.
- **How it compares with our lock file:** it also uses `flock`, on its own lock
  file for each GPU, but a program normally takes it through the `vhotseat`
  command, which makes room first.
- **Gaps against our design:** it is not a gateway: no caller keys, limits or
  front door. For a server reached only over HTTP, such as Ollama, its docs
  explain how to build a proxy but it does not ship one.

### LM Studio

- **What it is for:** a desktop app, and a service without a window (`llmster`),
  that downloads, runs and serves local models.
- **Access:** API requests need no authentication by default. When it is turned
  on, each API token has a name and permissions. LM Link, in preview, lets a
  person's other devices use the models over an encrypted connection built on
  Tailscale. It opens no ports to the internet.
- **Gaps against our design:** no limit or priority per token is documented. LM
  Link joins only devices that run LM Studio, so it does not serve other
  callers. It is proprietary.
- **Fit:** it can be one of homecooked-ai's backends, or replace it for someone
  whose devices all run LM Studio.

### NVIDIA NeMo Switchyard

- **What it is for:** a library (`libsy`) that chooses a model for each agent
  request: Auto, Task, Execution and Composite algorithms. It is used through
  Agent Router (Envoy), LiteLLM, NeMo Relay or OpenRouter (`nvidia/switchyard`).
- **How it fits:** above homecooked-ai. A router picks "efficient" or "capable",
  and homecooked-ai can be the local efficient tier.
- **Gaps:** pre-1.0. The standalone server is "Demos and local evaluation only;
  not a supported production path". No caller auth or queue of its own.

### Tailscale Aperture

- **What it is for:** an AI gateway inside your tailnet. Access is tied to
  Tailscale identity rather than API keys. It has quotas, spending limits and
  capture of every interaction. It can proxy self-hosted LLMs on the tailnet.
- **Copy:** use Tailscale identity as the caller name. Serve adds the
  `Tailscale-User-Login` header, but Funnel traffic "does not include identity
  headers".
- **Gaps for us:** it is a Tailscale product, not self-contained open source.
  It captures request and response bodies by default. No queue or host lock is
  documented.

### Cloudflare AI Gateway

- **What it is for:** a hosted gateway with logs, caching and rate limits.
  Custom providers accept any HTTPS `base_url`, and an authenticated gateway
  requires a per-gateway or account token.
- **Gaps:** rate limits "apply globally to the provider, not per-model". No
  queue. You would still need a tunnel to reach the local machine. The 125 s
  proxy read timeout applies to Cloudflare-proxied hostnames.

### tsnsrv and tsnet-serve

- **What they are for:** joining the tailnet as their own node and proxying to a
  local service, with Funnel optional. tsnsrv can limit Funnel to path
  prefixes. tsnet-serve is winding down and points to tsnsrv.
- **Fit:** an alternative to the official Tailscale container for our front door.
  Neither does auth, queueing or limits.

### Backends' own auth: Ollama, llama-server, vLLM

- **Ollama:** "The local API at `http://localhost:11434` does not require
  authentication." `OLLAMA_API_KEY` is for calling ollama.com. Ollama binds
  127.0.0.1 by default, queues up to `OLLAMA_MAX_QUEUE` (512) and then returns
  503. Its FAQ shows nginx, ngrok and cloudflared set-ups with no auth.
- **llama-server:** `--api-key` takes several comma-separated keys, and
  `--api-key-file` reads one key per line. All keys are equal. Requests beyond
  the `--parallel` slots are deferred.
- **vLLM:** `--api-key` covers only `/v1`, `/v2`, `/inference` and `/cohere`.
  Its security guide says "Do not rely exclusively on `--api-key`" and
  recommends a reverse proxy.
- **Fit:** these are homecooked-ai's backends. Their built-in keys are shared
  secrets with no names, limits or priorities.

### Harbor

- **What it is for:** a CLI that brings up a whole local LLM stack (Ollama,
  llama.cpp, vLLM, Open WebUI, LiteLLM and more) with one command.
- **Copy:** `harbor tunnel` prints the URL and a QR code. `harbor doctor`. The
  short "one command" opening of its README.
- **Gaps:** it launches and wires services together. It does not authenticate
  callers or queue requests. Its README warns "Ensure to configure
  authentication for the service" before tunnelling.

### Others noticed, not assessed in depth

- **LoLLMs Hub** (ParisNeo/lollms_hub, Apache-2.0, 651 stars, v9.0.3
  2026-12-21): a multi-backend hub with key security, routers and a database.
- **Bifrost** (maximhq/bifrost, Apache-2.0, 10,629 stars): a hosted-provider
  gateway with virtual keys and budgets.
- **ollama-auth-sidecar** (TadMSTR, MIT): per-client auth for Ollama with no
  queue.

## What only homecooked-ai does

Each point is checked against the matrix above.

1. **A gateway that holds a host lock file, chosen by the user, around each
   job.** Other tools on the machine, such as a benchmarking harness, can stop
   new jobs with a plain `flock`. This is a small difference: the lock does not
   unload models or free GPU memory (Ollama keeps a model loaded for 5 minutes
   by default), and Berth and vhotseat, which are built to share a GPU, make
   room in its memory as well.
2. **A wait queue with key-bound priority and a wait limit, in front of any
   OpenAI-compatible backend it does not launch.** ollama-queue-proxy does this
   for Ollama only. ollamaMQ queues by an unverified header. llama-swap,
   LiteLLM and Olla reject with 429 or do not queue. Berth queues programs for
   the GPU by the engine's priority, not the caller's.
3. **Tailscale Serve or Funnel, or Cloudflare Tunnel, chosen in `.env` as
   Compose profiles of the same project.** kesor/ollama-proxy bundles
   Cloudflare only, with one key. Harbor opens cloudflared tunnels. llm-gateway
   uses zrok. llama-swap uses Tailcat. None of these offers Tailscale Serve or
   Funnel. LM Link uses Tailscale's mesh VPN, but only between devices running
   LM Studio.
4. **Async jobs for chat completions (`/v1/jobs`), for long jobs behind short
   proxy timeouts.** llama-swap has async only for `/v1/videos`. We found no
   other gateway reviewed with a submit-and-poll chat API. LiteLLM batch APIs
   were not checked.
5. **A stated guarantee that logs never hold prompts, images or outputs.**
   llama-swap captures bodies by default, Aperture captures them by default,
   and LiteLLM sends messages to callbacks unless told not to.

Not something homecooked-ai does: hold the machine to one job across several
backends. Each backend has its own slots, so Ollama and llama-server can each
run a job at once. The limits that cover all backends together are on waiting
jobs, on request bodies held in memory, and on each key's requests per minute.

Not unique, so do not claim it on its own: hashed per-caller keys without a
database (llama-swap, llm-gateway), per-key model limits (llama-swap,
llm-gateway, LiteLLM), body size limits, and the OpenAI error shape. The
differentiators section of `design.md` should drop item 3 as a stand-alone
point, or mention it only as part of the combination.

## What we deliberately leave to others

- **Choosing a model per request:** Switchyard, LiteLLM, llm-gateway semantic
  routing, OpenRouter.
- **Launching, swapping and unloading model servers:** llama-swap, Paddler,
  GPUStack, LocalAI, Harbor.
- **Sharing GPU memory between model servers and other programs:** Berth,
  vhotseat.
- **Load balancing and failover across many hosts:** Olla, ollama-queue-proxy,
  ollamaMQ, llama-swap peers.
- **Budgets, spend tracking, users and web UIs:** LiteLLM, ModelGate, Aperture,
  Open WebUI, LocalAI.
- **An Anthropic-format API:** llama-swap, Olla, LiteLLM, Ollama and
  llama-server already provide one.
- **Embedding caches and `keep_alive` defaults:** ollama-queue-proxy.

## Ideas worth borrowing

For the docs agent (README.md, AGENTS.md, `./setup`) and for the implementation.

Setup flow:

- Open with a four-command quick start, as ollama-queue-proxy does: clone,
  copy the example config, edit one value, `docker compose up -d`. `./setup`
  replaces the middle two steps but should print them for people who skip it.
- After install, print a block of verification curl commands, as Olla does:
  `/health`, `/status`, `/v1/models` and one chat call.
- At the end of setup, print the base URL and a QR code, as `harbor tunnel`
  does, plus a curl example and an OpenAI SDK snippet.
- Use `network_mode: host` and a gateway bound to 127.0.0.1 on Linux so that
  it reaches Ollama on loopback (ModelGate's compose). Explain why, as
  llama-swap's README does: "a container that binds its own loopback is not
  reachable through `-p`".
- When no auth is configured, warn loudly at startup and in the README, as
  ollama-queue-proxy does. Better still, refuse to start the public front door
  without keys.

Config conventions:

- Keep a "minimum viable config" of three lines, with every other setting
  marked "optional, default: X" in a fully commented example file (llama-swap).
- Parse config strictly: an unknown field or a duplicate key name fails at
  startup with a message that names the field and never the secret
  (llm-gateway, ollama-queue-proxy).
- Accept key material as `sha256:<hex>` (llama-swap's syntax) or `key_sha256`
  (llm-gateway's). Matching llama-swap's `sha256:` prefix lets users move keys
  between the two. Re-read the keys file on change. When the file is invalid,
  refuse every key in it rather than keep the last good set (llama-swap).
- Allow secrets from env or file (`key_env`, `key_file`), and strip the
  trailing newline from files (ollama-queue-proxy).
- Give the env-variable-to-flag mapping in one table (llama-swap).

API and errors:

- Return `X-Queue-Wait-Time`, `X-Queue-Position` and `Retry-After`, and add an
  `X-Request-ID` to every error body (ollama-queue-proxy).
- Let metadata reads (`/v1/models`, `/health`) skip the queue
  (ollama-queue-proxy, ollamaMQ).
- Cap queued bytes as well as queue length (ollama-queue-proxy `max_queued_mb`,
  ollamaMQ `max_body_bytes`).
- Document every error status with its exact message in a table (llama-swap,
  llm-gateway).
- Use 403 for a valid key that lacks a grant, and name the missing grant, not
  the one the caller holds (ollama-queue-proxy).
- Offer a `keys add` that prints the key once, in the style of
  `llm-gateway genkey` and the GPUStack UI ("you can only see it once").

README structure (best examples: llama-swap, ollama-queue-proxy, kesor):

1. One-sentence purpose and a short "what it does / does not do".
2. Quick start (setup script, then manual steps).
3. Verify it works (curl commands).
4. Connect clients (OpenAI SDK `base_url`, LiteLLM `openai/<name>` with
   `api_base .../v1`, Switchyard via LiteLLM).
5. Configuration (minimum, then a link to the commented example).
6. Keys, front doors, queue and lock.
7. Errors table.
8. How it compares (one paragraph, linking here).
9. Licence.

Front-door facts for the docs:

- Funnel "can only listen on ports `443`, `8443`, and `10000`", needs MagicDNS
  and HTTPS, and is "subject to non-configurable bandwidth limits".
- Serve adds `Tailscale-User-Login` and `Tailscale-User-Name`. Funnel traffic
  "does not include identity headers", so keys stay necessary on Funnel.
- Cloudflare returns 524 after "the default 125 seconds". Only Enterprise can
  raise it, up to 6,000 seconds. Use 125 s, not about 100 s, in the async jobs
  rationale.

## Sources

All sources were checked on 2026-12-23, except those marked 2026-12-28. GitHub
metadata (stars, licence, last push, latest release, last commit) comes from
`api.github.com/repos/<owner>/<repo>`, `/releases/latest` and
`/commits?per_page=1`.

llama-swap
- README: https://github.com/mostlygeek/llama-swap/blob/main/README.md
- Commented config (apiKeys, auth, captureBuffer, globalConcurrencyLimit, maxRequestBodyMB, concurrencyLimit, scheduler, peers, tailcat): https://github.com/mostlygeek/llama-swap/blob/main/docs/config.example.yaml
- API keys and authFile: https://github.com/mostlygeek/llama-swap/blob/main/docs/kb/guides/api-integration/api-keys-and-auth.md
- Capacity and queues (429 "rather than queued"): https://github.com/mostlygeek/llama-swap/blob/main/docs/kb/guides/routing/capacity-and-queues.md
- Remote peers: https://github.com/mostlygeek/llama-swap/blob/main/docs/kb/guides/connectivity/remote-peers.md
- Tailcat: https://github.com/mostlygeek/llama-swap/blob/main/docs/kb/guides/operations/tailcat.md
- Concurrency middleware (429, no queue): https://github.com/mostlygeek/llama-swap/blob/main/internal/server/concurrency.go
- Peer proxy (no scheduler): https://github.com/mostlygeek/llama-swap/blob/main/internal/router/peer.go

ollama-queue-proxy
- README (keys, scopes, tiers, max_wait, max_queued_mb, headers, endpoints): https://github.com/TadMSTR/ollama-queue-proxy/blob/main/README.md

ollamaMQ
- README: https://github.com/Chleba/ollamaMQ/blob/main/README.md

ModelGate
- README: https://github.com/derekwin/ModelGate/blob/main/README.md
- Repository root (no licence file): https://github.com/derekwin/ModelGate
- Ollama adapter (`convertToOllamaMessages`, forwarded fields): https://github.com/derekwin/ModelGate/blob/main/internal/adapters/ollama.go
- Rate limit middleware (429): https://github.com/derekwin/ModelGate/blob/main/internal/middleware/middleware.go

LiteLLM
- Virtual keys ("Need a postgres database"): https://docs.litellm.ai/docs/proxy/virtual_keys
- Rate limits (429 with retry-after; Redis for multi-instance counters): https://docs.litellm.ai/docs/proxy/rate_limits
- Scheduler ("Beta feature"): https://docs.litellm.ai/docs/scheduler
- Config settings (master_key, max_request_size_mb, store_prompts_in_spend_logs, turn_off_message_logging): https://docs.litellm.ai/docs/proxy/config_settings
- Anthropic `/v1/messages`: https://docs.litellm.ai/docs/anthropic_unified/
- OpenAI-compatible providers (`openai/` prefix, `/v1` in api_base): https://docs.litellm.ai/docs/providers/openai_compatible
- Licence: https://github.com/BerriAI/litellm/blob/main/LICENSE

openziti/llm-gateway
- README: https://github.com/openziti/llm-gateway/blob/main/README.md
- Virtual API keys (Not Yet Implemented list): https://github.com/openziti/llm-gateway/blob/main/docs/current/api-keys.md
- Key sources (`key_sha256`): https://github.com/openziti/llm-gateway/blob/main/docs/current/key-sources.md
- Configuration (tracing): https://github.com/openziti/llm-gateway/blob/main/docs/current/configuration.md

kesor/ollama-proxy
- README: https://github.com/kesor/ollama-proxy/blob/main/README.md

gitmotion/ollama-api-server
- README: https://github.com/gitmotion/ollama-api-server/blob/main/README.md

Olla
- README: https://github.com/thushan/olla/blob/main/README.md
- Configuration reference (rate limits, body size): https://thushan.github.io/olla/configuration/reference/
- Endpoint auth ("no bearing on how clients authenticate"): https://thushan.github.io/olla/configuration/endpoint-auth/

Paddler
- README: https://github.com/intentee/paddler/blob/main/README.md
- OpenAI service crate notes: https://github.com/intentee/paddler/blob/main/.claude/rules/paddler-balancer-openai-service.md

GPUStack
- README (API keys, engines): https://github.com/gpustack/gpustack/blob/main/README.md

LocalAI
- README: https://github.com/mudler/LocalAI/blob/master/README.md
- Authentication (SQLite default, legacy keys full admin): https://localai.io/docs/administration/authentication/

Open WebUI
- API endpoints: https://docs.openwebui.com/reference/api-endpoints.md
- API keys: https://docs.openwebui.com/features/authentication-access/api-keys/
- Licence: https://github.com/open-webui/open-webui/blob/main/LICENSE

Berth (read on 2026-12-28)
- README (leases, memory check, platforms, status): https://github.com/T-Crypt/berth/blob/main/README.md
- Gateway (node key, routes, queue position, peers, logs): https://github.com/T-Crypt/berth/blob/main/docs/gateway.md
- Leasing (sharing a card, measured release): https://github.com/T-Crypt/berth/blob/main/docs/leasing.md
- Roadmap (a key per device): https://github.com/T-Crypt/berth/blob/main/docs/roadmap.md
- Request body limit (`maxRequestBody`): https://github.com/T-Crypt/berth/blob/main/internal/gateway/gateway.go

vhotseat (read on 2026-12-28)
- README: https://github.com/wandermyz/vhotseat/blob/main/README.md
- Reference (`hold`, gates, lock location): https://github.com/wandermyz/vhotseat/blob/main/docs/reference.md
- Lock (`flock`, one per GPU): https://github.com/wandermyz/vhotseat/blob/main/src/vhotseat/lock.py
- Proxy guide (no proxy shipped): https://github.com/wandermyz/vhotseat/blob/main/docs/guides/proxy-gate.md

LM Studio (read on 2026-12-28)
- API tokens (off by default, names, permissions): https://lmstudio.ai/docs/developer/core/authentication
- LM Link (preview, Tailscale, linked devices): https://lmstudio.ai/link
- LM Link and the local API: https://lmstudio.ai/docs/developer/core/lmlink
- Parallel requests (default 4): https://lmstudio.ai/docs/app/advanced/parallel-requests
- Loading on request: https://lmstudio.ai/docs/developer/core/ttl-and-auto-evict
- OpenAI-compatible API: https://lmstudio.ai/docs/developer/openai-compat
- Anthropic-compatible API: https://lmstudio.ai/docs/developer/anthropic-compat
- Log stream: https://lmstudio.ai/docs/cli/serve/log-stream
- Terms: https://lmstudio.ai/app-terms

NVIDIA NeMo Switchyard
- README (components and stability, gateways, OpenRouter): https://github.com/NVIDIA-NeMo/Switchyard/blob/main/README.md

Tailscale
- Aperture, how it works (identity, capture): https://tailscale.com/docs/aperture/how-aperture-works.md
- Aperture, what it is (self-hosted LLMs, quotas): https://tailscale.com/docs/aperture/what-is-aperture.md
- Aperture GA post: https://tailscale.com/blog/aperture-ga
- Funnel (ports, limits): https://tailscale.com/kb/1223/funnel
- Serve (identity headers): https://tailscale.com/kb/1312/serve

Cloudflare
- AI Gateway custom providers: https://developers.cloudflare.com/ai-gateway/configuration/custom-providers/
- AI Gateway authentication: https://developers.cloudflare.com/ai-gateway/configuration/authentication/
- Error 524 (125 s default): https://developers.cloudflare.com/support/troubleshooting/http-status-codes/cloudflare-5xx-errors/error-524/

tsnet proxies
- tsnsrv README: https://github.com/boinkor-net/tsnsrv/blob/main/README.md
- tsnet-serve README (winding down): https://github.com/shayne/tsnet-serve/blob/main/README.md

Backends
- Ollama authentication: https://docs.ollama.com/api/authentication.md
- Ollama FAQ (OLLAMA_MAX_QUEUE, OLLAMA_NUM_PARALLEL, bind address, proxies): https://docs.ollama.com/faq
- Ollama FAQ, read on 2026-12-28 (models stay loaded for 5 minutes by default; `ollama stop`): https://docs.ollama.com/faq
- Ollama Anthropic compatibility: https://docs.ollama.com/api/anthropic-compatibility
- llama-server README (`--api-key`, `--api-key-file`, `--parallel`, `requests_deferred`, Anthropic API): https://github.com/ggml-org/llama.cpp/blob/master/tools/server/README.md
- vLLM security (`--api-key` scope, reverse proxy advice): https://docs.vllm.ai/en/latest/usage/security/

Harbor
- README: https://github.com/av/harbor/blob/main/README.md
- CLI reference (`harbor tunnel` uses cloudflared): https://github.com/av/harbor/blob/main/docs/3.-Harbor-CLI-Reference.md

Others
- LoLLMs Hub: https://github.com/ParisNeo/lollms_hub
- Bifrost: https://github.com/maximhq/bifrost
- ollama-auth-sidecar: https://github.com/TadMSTR/ollama-auth-sidecar
