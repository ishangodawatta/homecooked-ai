# AGENTS.md

Instructions for coding agents working on this repository. Read
[README.md](README.md) first: it is the user-facing contract, and the code is
built to match it. This file adds only what the README does not say.

## Where things are

- Design and scope: [docs/design.md](docs/design.md).
- Endpoints passed through to the backend: one row each in
  [endpoints.py](gateway/homecooked_ai/endpoints.py). To add one, see
  [docs/design.md](docs/design.md#adding-embeddings-speech-or-transcription).
- How other tools compare: [docs/landscape.md](docs/landscape.md).
- Settings: [README, Configuration reference](README.md#configuration-reference);
  every variable also appears, with its default, in [.env.example](.env.example).
- Endpoints, error codes and the error shape:
  [README, API reference](README.md#api-reference).
- Queue, lock and limit semantics:
  [README, Queue, lock file and limits](README.md#queue-lock-file-and-limits).
- Setup behaviour and flags: [README, Quick start](README.md#quick-start) and
  [setup](setup).
- Containers, profiles and mounts: [compose.yaml](compose.yaml).

## The README is the contract

- A change to behaviour, a setting, an endpoint, an error code, a flag or a
  file path changes `README.md` in the same commit. A new setting also goes in
  `.env.example`, and in `setup` if setup writes it.
- Do not add behaviour the README does not describe. If the contract is wrong,
  change the README first and say why.
- Scope is fixed by [docs/design.md, Non-goals](docs/design.md#non-goals):
  no model routing, no model management, no billing, accounts or web UI.

## Invariants

- **Never log or store request content.** Prompts, images, outputs and keys
  must not reach logs, error messages, `/status`, job metadata or exceptions,
  at any log level. Log only the fields listed in
  [README, Logs](README.md#logs). Job results are held in memory only for the
  caller that submitted them.
- **Keep the OpenAI-compatible surface pass-through.** Forward request bodies
  and backend responses (including streamed events and backend errors) unchanged,
  apart from the documented `model` rewrite and recipe fields. The gateway may
  parse the request to read and rewrite `model`, but must not drop, change
  or "fix" any other field; unknown fields must survive.
  Responses, including streamed events, are not parsed except to read `usage`
  for the log line. Gateway errors use the OpenAI error shape.
- **No new infrastructure.** No databases, message brokers, caches or extra
  services. State is `.env`, `config/config.toml`, `state/keys.json` and
  memory. A new container beyond the gateway and the front doors needs a
  design change first.
- **Keys are stored only as SHA-256 hashes.** A key is shown once, when made.
  Compare hashes in constant time. Secret files are written mode 600.
- **The gateway is reachable only on the host's 127.0.0.1.** Outside access
  goes through a front door. Do not change the default or add a published
  port. The one exception is `compose.macos.yaml`: on macOS the gateway
  listens on `0.0.0.0` inside its container so that its port, published on
  the Mac's `127.0.0.1` only, can reach it.
- **`setup` stays idempotent and safe.** Rerunning keeps `.env`, keys and
  secrets unless `--force`; `--dry-run` changes nothing; secrets never appear
  in output or on a command line, except the new key printed once at the end.
  Setup only lists models to detect a backend; it never loads one.

## Tests

- Tests use a fake OpenAI-compatible backend (an in-process or local stub
  server). Never call a real model server and never use a GPU in tests; a
  test that needs one is wrong.
- Isolate each test: temporary directories for state, keys and lock files; no
  reliance on an existing `.env`, `state/` or ports in use on the machine.
- Test `setup` only with `--dry-run` or `--no-start` in a temporary copy of the
  repository, and keep it passing `shellcheck`. `bash tests/setup_test.sh`
  does this for Linux and macOS; `HOMECOOKED_OS=Darwin` or `Linux` selects
  the platform setup assumes, and `HOMECOOKED_TAILSCALE` replaces the host's
  `tailscale` command with a stub (test hooks, not user settings). Never let
  a test change the real host's Tailscale. The `--no-docker` cases put stub
  `uv`, `systemctl` and `launchctl` first on `PATH` and point `HOME` at a
  temporary folder; never let a test install or start a real service.
- Gateway tests: `cd gateway && uv run pytest -q` (installs from `uv.lock`,
  dev tools included; in-process fake backend, no network).
- Container tests, Linux only: `tests/gateway_exposure_test.py` (unwanted
  traffic, about 2 minutes) and `tests/gateway_lock_test.py` (`LOCK_FILE` between
  host and container, and callers that disconnect, about 25 s) and
  `tests/gateway_refusal_test.py` (whether refused callers can read the answer;
  needs curl). They need an existing
  `homecooked-ai-gateway:local` image built from the same checkout, and use
  their own container, port, keys and lock file with a stub backend. Never
  point them at a running gateway or a lock file in use.
- `tests/gateway_image_test.py` builds the image under a temporary name and
  checks that it holds the versions in `gateway/uv.lock` (needs the internet).
- Cover the error table in the README: each status and `code` has a test.
- CI runs on pull requests and pushes to `main`, on GitHub-hosted runners only.
  [ci.yml](.github/workflows/ci.yml) runs the gateway tests, `shellcheck`,
  `tests/setup_test.sh` and the four container tests, all on Linux.
  [setup-macos.yml](.github/workflows/setup-macos.yml) runs `tests/setup_test.sh`
  on macOS, only when a file in its `paths` changes; without Docker there, its
  Compose cases are skipped. Add new shell scripts to the `shellcheck` step. Pin
  actions to full commit SHAs, and use no secrets, `pull_request_target` or
  self-hosted runners: anyone can open a pull request.

## Repository rules

- No personal details in tracked files: no names, email addresses, hostnames,
  tailnet names, domains other than `example.com` and `example-tailnet`, or
  home-directory paths. Check examples, fixtures and logs pasted into docs.
- Never commit `.env`, `state/`, `secrets/`, `keys.json` or
  `config/config.toml`; they are in `.gitignore`.
- British English in prose, comments and commit messages. Plain ASCII in code
  output and logs. No emojis.
- Conventional commit prefixes (`feat:`, `fix:`, `docs:`, ...).
- `CLAUDE.md` is a symlink to this file; edit `AGENTS.md`.
