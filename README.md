# homecooked-ai

homecooked-ai is a small gateway that sits in front of a model server you
already run (Ollama, llama.cpp's `llama-server`, or any OpenAI-compatible
server) and gives each caller its own key, a fair queue and a safe way in from
your tailnet or the internet. Any OpenAI SDK works with it by changing
`base_url`.

> **Status: early release (0.1).** Tested end to end on Linux (NVIDIA, Ollama);
> macOS (Apple silicon, Colima) testing is under way. Issues welcome.

## Contents

- [Who it is for](#who-it-is-for)
- [Quick start](#quick-start)
- [Using it](#using-it)
- [Front doors](#front-doors)
- [macOS](#macos)
- [Without Docker](#without-docker)
- [Managing keys](#managing-keys)
- [Configuration reference](#configuration-reference)
- [API reference](#api-reference)
- [Queue, lock file and limits](#queue-lock-file-and-limits)
- [Logs](#logs)
- [Troubleshooting](#troubleshooting)
- [How it compares](#how-it-compares)
- [Licence](#licence)

## Who it is for

- You have one machine with a GPU, or a fast CPU, running a local model
  server, and you want your other machines, scripts or agents to use it.
- You want each caller to have its own key you can revoke, without running a
  database.
- You want jobs to wait their turn when the machine is busy, rather than
  overload it or fail.
- You sometimes need the hardware to yourself, for example for benchmarks, and
  want the gateway to pause while you have it.

It is not a router between models or providers, it does not download or run
models, and it has no web UI or billing. See
[What it does not do](#what-it-does-not-do).

## Quick start

You need Linux or macOS, Docker with the Compose plugin, `curl`, and a model
server already running on this machine (for example Ollama). On macOS the
model server runs natively and only the gateway and front door run in Docker;
see [macOS](#macos). No Docker? Use [`uv`](https://docs.astral.sh/uv/) and
`./setup --no-docker` instead; see [Without Docker](#without-docker).

```sh
git clone https://github.com/ishangodawatta/homecooked-ai.git
cd homecooked-ai
./setup
```

`./setup` checks Docker, finds your model server, asks which
[front door](#front-doors) you want, writes `.env`, creates your first caller
key, starts the containers, waits for the gateway to be healthy and makes one
test call. It ends with something like:

```text
== Summary
Local base URL:  http://127.0.0.1:8642/v1
Remote base URL: https://homecooked-ai.example-tailnet.ts.net/v1
Front door:      Tailscale Serve (your tailnet only)

Caller key 'default' (shown once; store it now, it cannot be shown again):

  hck_3q0V...
```

The key is shown once. Store it in your password manager or in an environment
variable on the calling machine:

```sh
export HOMECOOKED_KEY=hck_...
curl http://127.0.0.1:8642/v1/models -H "Authorization: Bearer $HOMECOOKED_KEY"
```

### Setup without questions

Every question has a flag, so setup can run from a script:

```sh
./setup --yes --backend http://127.0.0.1:11434/v1 --front-door none
./setup --yes --front-door tailscale --ts-authkey-file ~/ts-authkey.txt
./setup --yes --front-door tailscale --funnel --ts-authkey-file ~/ts-authkey.txt
./setup --yes --front-door tailscale-host
./setup --yes --no-docker --front-door tailscale-host
./setup --yes --front-door cloudflare --cf-token-file ~/cf-token.txt --cf-hostname llm.example.com
```

| Flag | Meaning |
|---|---|
| `--yes` | Ask nothing; use flags and defaults. Also the behaviour when input is not a terminal. |
| `--backend URL` | OpenAI-compatible base URL of the model server. `/v1` is added if missing. Default: the first of `127.0.0.1:11434` (Ollama) and `127.0.0.1:8080` (llama-server) that answers. |
| `--front-door NAME` | `none`, `tailscale`, `tailscale-host` or `cloudflare`. Default: `none`. |
| `--ts-authkey-file PATH` | File holding a Tailscale auth key. Copied to `secrets/ts-authkey`. |
| `--funnel` | Use Tailscale Funnel (public internet) instead of Serve. Implies `--front-door tailscale` unless `tailscale-host` is given. |
| `--cf-token-file PATH` | File holding a Cloudflare Tunnel token. Copied to `secrets/cf-tunnel-token`. |
| `--cf-hostname NAME` | Public hostname of the tunnel; used only to print the URL. |
| `--lock-file PATH` | Absolute host path of a [lock file](#lock-file). |
| `--key-name NAME` | Name of the first caller key. Default: `default`. |
| `--force` | Rewrite `.env` from `.env.example` and replace the keys file. Both are backed up first (`.env.bak.<time>`, `state/keys.json.bak.<time>`). |
| `--no-docker` | Run the gateway as a service of this machine instead of in Docker: launchd on macOS, a systemd user service on Linux. Needs `uv`. Front door `none` or `tailscale-host` only. See [Without Docker](#without-docker). |
| `--no-start` | Write the files but do not start the gateway. |
| `--dry-run` | Print what would be done and change nothing. Only read-only checks run. |

Setup is safe to rerun. Without `--force` it keeps the existing `.env`, the
existing keys and any saved front-door secret, and flags that would change
`.env` are ignored with a warning. Detection only lists models
(`GET /v1/models`); it never loads one.

## Using it

The gateway speaks the OpenAI chat completions API. Use the base URL setup
printed: `http://127.0.0.1:8642/v1` on the machine itself, or the remote URL
from elsewhere. The examples assume a model called `gemma3:4b`; use any name
from `GET /v1/models`.

### curl

```sh
curl "$BASE_URL/chat/completions" \
  -H "Authorization: Bearer $HOMECOOKED_KEY" \
  -H "Content-Type: application/json" \
  -d '{"model": "gemma3:4b", "messages": [{"role": "user", "content": "Say hello."}]}'
```

### Python (openai SDK)

```python
import os
from openai import OpenAI

client = OpenAI(
    base_url=os.environ["BASE_URL"],          # for example http://127.0.0.1:8642/v1
    api_key=os.environ["HOMECOOKED_KEY"],
    timeout=900,                               # jobs may wait in the queue
)

reply = client.chat.completions.create(
    model="gemma3:4b",
    messages=[{"role": "user", "content": "Say hello."}],
)
print(reply.choices[0].message.content)

# Streaming works the same way.
for chunk in client.chat.completions.create(
    model="gemma3:4b",
    messages=[{"role": "user", "content": "Count to five."}],
    stream=True,
):
    print(chunk.choices[0].delta.content or "", end="")
```

### JavaScript (openai SDK)

```js
import OpenAI from "openai";

const client = new OpenAI({
  baseURL: process.env.BASE_URL,
  apiKey: process.env.HOMECOOKED_KEY,
  timeout: 900_000,
});

const reply = await client.chat.completions.create({
  model: "gemma3:4b",
  messages: [{ role: "user", content: "Say hello." }],
});
console.log(reply.choices[0].message.content);
```

Images (`image_url` content parts) and structured output
(`response_format` with `json_schema`) are passed to the backend unchanged, so
they work when the backend and model support them.

The OpenAI SDKs retry 429 and 5xx responses on their own and honour
`Retry-After`, which suits the gateway's [queue errors](#errors).

### Calling from a web page

A web app can call the gateway straight from the browser, with each person's
own key, so the key never passes through the app's server. Browsers allow
this only for pages the gateway names, so list the app's origin in `.env`
and restart the gateway:

```sh
CORS_ORIGINS=https://receipts.example.com
```

- Use exact origins (scheme, host and port, no path). Wildcards are refused:
  a page you do not control could otherwise read the answers.
- The key is still checked on every call. CORS only decides which pages'
  scripts may send requests and read the answers; anything outside a browser
  ignores it.
- The browser must reach the gateway, so outside your tailnet it needs a
  public front door ([Tailscale Funnel](#tailscale-funnel) or
  [Cloudflare Tunnel](#cloudflare-tunnel--access)). Cloudflare Access login
  pages do not work for these calls; rely on the key.
- Give the app's users their own keys, limited to the models the app needs and
  to a request rate (`./homecooked keys add NAME --models MODEL --rpm 10`).
- The app's own content security policy must allow the gateway's URL in
  `connect-src`.

### Behind a router (NVIDIA NeMo Switchyard, LiteLLM)

homecooked-ai does not choose between models or providers. A router does that,
and homecooked-ai is one OpenAI-compatible provider the router can send
requests to. Give the router a provider entry with the base URL, a key made for
it (`./homecooked keys add router`) and the model names from `GET /v1/models`.

For the LiteLLM proxy, in its `config.yaml`:

```yaml
model_list:
  - model_name: local-gemma
    litellm_params:
      model: openai/gemma3:4b        # "openai/" means any OpenAI-compatible server
      api_base: https://homecooked-ai.example-tailnet.ts.net/v1
      api_key: os.environ/HOMECOOKED_KEY
```

For NVIDIA NeMo Switchyard or any other router, add an OpenAI-compatible
provider with the same three values. If the router runs behind Cloudflare
Access, it must also send the Access headers described under
[Cloudflare Tunnel](#cloudflare-tunnel--access).

Set the router's timeout to at least `MAX_WAIT_SECONDS` plus the longest run
you expect, or the router will give up on jobs that are still queued.

## Front doors

The gateway is reachable on this machine's `127.0.0.1` only. (On macOS it
listens on all addresses inside its container, and that port is published on
the Mac's `127.0.0.1` only; see [macOS](#macos).) A front door brings traffic
from outside to it: a second container in the same Compose project, or this
machine's own Tailscale. You choose one with `COMPOSE_PROFILES` and
`TS_ON_HOST` in `.env` (setup does this for you).

| Front door | `COMPOSE_PROFILES` | Reachable from | What filters traffic before it reaches your machine | Choose it when |
|---|---|---|---|---|
| None | empty | This machine only | Nothing is exposed | Callers run on the same machine, or you will add your own proxy. |
| Tailscale Serve | `tailscale` | Devices on your tailnet | Tailscale: only your tailnet's devices can connect | Your callers are your own devices or servers. The usual choice. |
| Tailscale Funnel | `tailscale` and `TS_FUNNEL=true` | The public internet | Nothing: every request reaches the gateway, which checks the key | A caller cannot join your tailnet (for example a hosted service) and you accept a public endpoint. |
| This machine's Tailscale (Serve or Funnel) | empty and `TS_ON_HOST=true` | As Serve or Funnel above | As Serve or Funnel above | The machine is already on your tailnet and you want its own name, with no auth key and no extra node. Usual on a Mac. |
| Cloudflare Tunnel + Access | `cloudflare` | The public internet, filtered | Cloudflare Access: requests without a valid service token are refused at Cloudflare | You need public reach but want requests filtered before they reach the machine. |

Security trade-off in one line: with Funnel the gateway key is the only
protection, so anyone who finds the URL can make the gateway check keys and
return 401s; with Cloudflare Access, unauthenticated requests never reach your
machine, at the cost of a Cloudflare account, a domain on Cloudflare and two
extra headers on every call. In every case the gateway still checks its own
key.

### Tailscale Serve

1. In the Tailscale admin console, enable MagicDNS and HTTPS certificates.
2. Create an auth key (Settings, Keys). A reusable or one-off key both work;
   the node's state is kept in `state/tailscale/`, so the key is needed only
   for the first login. Tagging the key (for example `tag:homecooked-ai`) keeps
   the node independent of your user account.
3. Run `./setup --front-door tailscale --ts-authkey-file PATH`, or choose
   `tailscale` when asked.

The node joins your tailnet as `TS_HOSTNAME` (default `homecooked-ai`) and the
base URL is `https://homecooked-ai.<your-tailnet>.ts.net/v1`. Setup prints the
exact URL once the node is up.

The container uses userspace networking: it needs no `/dev/net/tun`, no
`NET_ADMIN` and changes no host routes, and it runs alongside a Tailscale
client already installed on the host.

### This machine's Tailscale

If Tailscale already runs on this machine, logged in to your tailnet, it can
be the front door itself: no container, no auth key and no extra node.

1. In the Tailscale admin console, enable MagicDNS and HTTPS certificates.
2. Run `./setup --front-door tailscale-host` (add `--funnel` for the public
   internet), or choose `tailscale-host` when asked.

After the gateway is healthy, setup runs
`tailscale serve --bg --https=TS_HTTPS_PORT http://127.0.0.1:GATEWAY_PORT`
(`tailscale funnel` with `TS_FUNNEL=true`). The base URL is
`https://<this-machine>.<your-tailnet>.ts.net/v1`; setup prints it, and the
command that turns it off, `tailscale serve --https=TS_HTTPS_PORT off`.

Setup changes this machine's Tailscale only when nothing is served yet. If it
already serves the gateway, setup keeps it. If it serves anything else, setup
leaves it alone and prints the command to run; `--force` lets setup run it.
That command changes only the handler for `TS_HTTPS_PORT`. With `--no-start`
setup only prints the command. Tailscale keeps serving after
`docker compose down`, until you turn it off.

### Tailscale Funnel

As Serve, plus:

1. Allow Funnel in your tailnet policy, once per tailnet. In the admin
   console open [Access controls](https://login.tailscale.com/admin/acls/file)
   and add this to `"nodeAttrs"` (create the list if it is missing):

   ```json
   {"target": ["autogroup:member"], "attr": ["funnel"]},
   ```

   That lets your own devices use Funnel; use your user or a tag instead of
   `autogroup:member` to narrow it. HTTPS certificates must be on too (DNS,
   HTTPS Certificates). With `--front-door tailscale-host`, setup checks this
   first and, if it is missing, prints these steps and stops before changing
   anything.
2. Set `TS_FUNNEL=true` (or `./setup --funnel`). `TS_HTTPS_PORT` must be 443,
   8443 or 10000.

The URL is the same as with Serve, now reachable from anywhere. Funnel requests
carry no Tailscale identity, so the gateway key is the only check on them. Make keys for
public callers with tight limits (`--models`, `--rpm`).

### Cloudflare Tunnel + Access

1. In the Cloudflare dashboard (Zero Trust, Networks, Tunnels), create a
   tunnel and copy its token.
2. Add a public hostname to the tunnel, for example `llm.example.com`, with
   service `http://127.0.0.1:8642` (your `GATEWAY_PORT`).
3. In Zero Trust, Access, create a self-hosted application for that hostname
   with a Service Auth policy, and create a service token for each caller.
4. Run `./setup --front-door cloudflare --cf-token-file PATH --cf-hostname llm.example.com`.

Callers send the Access service token as two extra headers, plus the gateway
key as usual:

```python
client = OpenAI(
    base_url="https://llm.example.com/v1",
    api_key=os.environ["HOMECOOKED_KEY"],
    default_headers={
        "CF-Access-Client-Id": os.environ["CF_ACCESS_CLIENT_ID"],
        "CF-Access-Client-Secret": os.environ["CF_ACCESS_CLIENT_SECRET"],
    },
)
```

Cloudflare closes a request that sends no response within 125 seconds (its
default proxy read timeout).
A job that waits in the queue sends nothing until it starts, so for long waits
or long non-streaming runs use [`POST /v1/jobs`](#post-v1jobs) and collect the
result later.

## macOS

On macOS, Docker runs containers in a Linux virtual machine, and that machine
has no access to the Apple GPU. So the model server (Ollama, LM Studio,
`mlx_lm.server`) runs natively on the Mac, and only the gateway and the
front door run in Docker. Any Docker runtime with the Compose plugin works:
Docker Desktop, OrbStack or Colima. With Colima and Homebrew's `docker`,
also install `docker-buildx`, or Compose builds the gateway image with the
older builder and prints a warning.

The usual front door on a Mac is the Mac's own Tailscale
(`--front-door tailscale-host`); see
[This machine's Tailscale](#this-machines-tailscale).

`./setup` detects macOS and:

- writes `COMPOSE_FILE=compose.yaml:compose.macos.yaml` to `.env`, so
  `docker compose up -d` uses the macOS override without extra flags;
- writes `BACKEND_URL` as the gateway container sees it: `127.0.0.1` or
  `localhost` on the Mac becomes `host.docker.internal`. The model server can
  keep listening on `127.0.0.1`;
- points the front-door containers at the gateway service (`http://gateway:PORT`)
  instead of `127.0.0.1`.

`compose.macos.yaml` replaces host networking with the Compose project's
bridge network. The gateway listens on `0.0.0.0` inside its container, which
is needed for a published port to reach it, and the port is published on the
Mac's `127.0.0.1` only. For the Cloudflare front door, route the tunnel's
hostname to `http://gateway:8642` (your `GATEWAY_PORT`) instead of `127.0.0.1`.

Keep the checkout inside your home folder. Bind mounts (`state/`, `config/`,
the lock file) only work for folders the Docker VM shares with the Mac, and
Colima shares only the home folder by default. Elsewhere the container sees
empty folders.

Limits on macOS:

- **The lock file only excludes other containers.** Docker's virtual machine
  shares the file with the Mac, but not its locks: a program on the Mac that
  holds `LOCK_FILE` does not pause the gateway, and the other way round.
  Setup warns when `LOCK_FILE` is set on macOS. If you need the lock, run the
  gateway [without Docker](#without-docker).
- **The Mac must be awake.** A sleeping Mac answers no requests, through any
  front door. Keeping it awake is not handled by homecooked-ai yet.

An `.env` written by an older setup has no `COMPOSE_FILE`. Setup warns about
it; add the line, or rerun `./setup --force`.

## Without Docker

`./setup --no-docker` runs the gateway as a service of this machine instead
of in a container. It needs [`uv`](https://docs.astral.sh/uv/) and nothing
else; uv fetches a suitable Python if the machine has none. Use it when Docker
is not installed or not wanted, or on macOS when the [lock file](#lock-file)
must also keep out programs running on the Mac itself.

```sh
./setup --no-docker                               # asks the usual questions
./setup --yes --no-docker --front-door tailscale-host
```

Setup then:

- installs the gateway and its dependencies, at the versions in
  `gateway/uv.lock`, into `state/venv` (`uv sync`);
- writes `RUN_MODE=native` to `.env`, so reruns and `./homecooked` know;
- leaves `BACKEND_URL` as given: `127.0.0.1` means this machine, also on macOS;
- writes and starts a service that runs
  `state/venv/bin/homecooked-ai --env-file .env serve` from the checkout and
  restarts it if it stops:

| | macOS | Linux |
|---|---|---|
| Service | launchd agent `ai.homecooked.gateway`, in `~/Library/LaunchAgents/` | systemd user service `homecooked-ai.service`, in `~/.config/systemd/user/` |
| Starts | at login | at login (see below) |
| Logs | `state/gateway.log` | `journalctl --user -u homecooked-ai` |
| Stop | `launchctl bootout gui/$(id -u)/ai.homecooked.gateway` | `systemctl --user disable --now homecooked-ai` |

On macOS nothing trims `state/gateway.log`. It grows by 200 to 300 bytes per
[logged request](#logs), so about 250 MB per million. When it is too large,
empty it in place, from the checkout; the gateway can keep running:

```sh
: > state/gateway.log
```

Do not move or delete the file instead: the gateway would go on writing to the
old one until it restarts. `LOG_LEVEL=warning` in `.env`, then `./setup`, stops
the request lines altogether, including those of refused calls. On Linux the
journal limits its own size.

On Linux a user service stops when you log out. Setup warns if so; to keep
the gateway running, run `sudo loginctl enable-linger $USER` once.

The front door is `none` or `tailscale-host`: the `tailscale` and
`cloudflare` front doors are containers. Everything else, including keys,
`config/config.toml` and the API, is the same as with Docker.

After `git pull`, rerun `./setup` to reinstall and restart the gateway. An
existing `.env` decides the mode: to move between Docker and `--no-docker`,
stop the running gateway (`docker compose down`, or the stop command above),
then rerun setup with `--force`, adding `--no-docker` for the native route.
Setup refuses to start one while the other holds the port.

## Managing keys

Each caller gets its own key. Keys are stored in `state/keys.json` as SHA-256
hashes; the key itself is shown once, when it is made, and cannot be shown
again. Changes take effect without a restart.

```sh
./homecooked keys add laptop                                   # all models, no limit
./homecooked keys add ci --models gemma3:4b,qwen3:8b --rpm 30  # two models, 30 requests a minute
./homecooked keys add batch --priority -1                      # runs after other keys' jobs
./homecooked keys list                                         # names, prefixes, limits; never keys
./homecooked keys revoke laptop
```

`./homecooked` runs `docker compose exec gateway homecooked-ai ...`, so the gateway
must be running. [Without Docker](#without-docker) it runs
`state/venv/bin/homecooked-ai --env-file .env ...` instead.

| Option | Default | Meaning |
|---|---|---|
| `--models a,b` | `*` (all) | Model names (including aliases and recipes) the key may use. Others get 403. |
| `--rpm N` | `DEFAULT_RPM` | Requests per minute for this key. `0`: no limit. Over the limit: 429. |
| `--priority N` | `0` | Higher numbers are taken from the queue first. Equal priorities run in arrival order. A running job is never interrupted. |

Lost a key? Revoke it and add a new one. Keys look like `hck_` followed by 43
random characters; `keys list` shows the first eight characters so you can
tell them apart.

## Configuration reference

### Files

| Path | Tracked | What it holds |
|---|---|---|
| `.env.example` | yes | Every setting, with defaults and comments. |
| `.env` | no | This machine's settings. Written by setup from `.env.example`. |
| `config/config.example.toml` | yes | Example of the optional model configuration. |
| `config/config.toml` | no | Optional: backends, models, aliases and recipes. |
| `state/keys.json` | no | Caller keys as hashes. Mode 600. |
| `state/tailscale/` | no | Tailscale node state and the generated `serve.json`. |
| `state/venv/` | no | [Without Docker](#without-docker): the installed gateway. |
| `state/gateway.log` | no | Without Docker, on macOS: the gateway's log. It grows until you [empty it](#without-docker). |
| `gateway/uv.lock` | yes | Exact dependency versions, for the image and for the installs without Docker. |
| `secrets/ts-authkey`, `secrets/cf-tunnel-token` | no | Front-door credentials. Mode 600. Passed to containers as Compose secrets, not environment variables. |

### `.env`

| Variable | Default | Meaning |
|---|---|---|
| `COMPOSE_PROFILES` | empty | Front-door container: empty (none, or this machine's Tailscale), `tailscale` or `cloudflare`. Docker Compose reads it directly. |
| `COMPOSE_FILE` | unset | On macOS setup sets it to `compose.yaml:compose.macos.yaml`; see [macOS](#macos). Docker Compose reads it directly. Leave it unset on Linux: an empty `COMPOSE_FILE=` makes Compose fail. |
| `RUN_MODE` | `docker` | `native`: the gateway runs [without Docker](#without-docker), as a service of this machine. Written by setup. |
| `GATEWAY_HOST` | `127.0.0.1` | Address the gateway listens on. Keep the default; see [Front doors](#front-doors). On macOS `compose.macos.yaml` sets `0.0.0.0` inside the container. |
| `GATEWAY_PORT` | `8642` | Port the gateway listens on. |
| `BACKEND_URL` | `http://127.0.0.1:11434/v1` | OpenAI-compatible base URL of the model server, including `/v1`, as the gateway container sees it. On macOS setup writes `host.docker.internal` for a server on the Mac. Ignored when `config.toml` has `[[backends]]`. |
| `BACKEND_API_KEY` | empty | Key sent to the backend, if it needs one. |
| `CORS_ORIGINS` | empty | Web pages allowed to call the API from a browser, as exact origins separated by commas, for example `https://receipts.example.com`. Empty: none. No wildcards. See [Calling from a web page](#calling-from-a-web-page). |
| `BACKEND_TIMEOUT_SECONDS` | `900` | Longest the backend may send nothing during a call, before 504. Anything it sends starts this time again. |
| `MAX_RUN_SECONDS` | empty | Longest one backend call may run in all, even if data keeps coming, before 504 or, once a stream has begun, before it is cut short. Time in the queue does not count. Empty: 1800, or `BACKEND_TIMEOUT_SECONDS` if that is larger. A number below 1 is an error, and the gateway does not start. See [Limits](#limits). |
| `MAX_CONCURRENCY` | `1` | Jobs run at once on each backend (unless `config.toml` sets `concurrency`). |
| `MAX_QUEUE` | `32` | Jobs that may wait, across all backends. Beyond this: 503 `queue_full`. |
| `MAX_WAIT_SECONDS` | `300` | Longest a job may wait for its turn, including waiting for the lock file. Beyond this: 503 `queue_timeout`. |
| `MAX_BODY_MB` | `20` | Largest request body, in MiB. Beyond this: 413. |
| `MAX_HELD_MB` | empty | Request bodies held at once, in MiB: arriving, waiting and running together. Beyond this: 503 `queue_full`. Empty: 256, or `MAX_BODY_MB` if that is larger. A number below `MAX_BODY_MB` is an error, and the gateway does not start: if your `.env` says `MAX_HELD_MB=256`, empty it before you raise `MAX_BODY_MB` above 256. See [Limits](#limits). |
| `DEFAULT_RPM` | `0` | Requests per minute for keys without their own `rpm`. `0`: no limit. |
| `JOB_TTL_SECONDS` | `3600` | How long a finished `/v1/jobs` result is kept. |
| `LOCK_FILE` | empty | Absolute host path of a lock file held around each job. Empty: no lock. |
| `LOG_LEVEL` | `info` | `debug`, `info`, `warning` or `error`. |
| `LOG_FORMAT` | `text` | `text` or `json`. |
| `TS_HOSTNAME` | `homecooked-ai` | Tailscale node name. |
| `TS_FUNNEL` | `false` | `true`: Tailscale Funnel (public). `false`: Serve (tailnet only). |
| `TS_ON_HOST` | `false` | `true`: the front door is this machine's own Tailscale (`--front-door tailscale-host`), set up by setup; `COMPOSE_PROFILES` is then empty. |
| `TS_HTTPS_PORT` | `443` | HTTPS port on the tailnet. Funnel allows 443, 8443 or 10000. |
| `CF_HOSTNAME` | empty | Public hostname of the Cloudflare tunnel. Used only to print the URL. |

A comment goes on its own line, or after a value with a space before the `#`
(`MAX_QUEUE=8 # small machine`). Write `NAME=value` without `export` and
without spaces round the `=`. Put a value that contains a `$`, or a space and a
`#`, in single quotes: elsewhere Docker Compose replaces `$NAME`, but setup and
the gateway [without Docker](#without-docker) do not. Never put a comment after
an empty value: Docker Compose, and so the gateway and setup, take
`LOCK_FILE=   # none` to mean the value `# none`.

After changing `.env`, apply it with `docker compose up -d`, or with `./setup`
if the gateway runs [without Docker](#without-docker) or the front door is
[this machine's Tailscale](#this-machines-tailscale).

With the `tailscale` container, if you change `GATEWAY_PORT`, `TS_HTTPS_PORT`
or `TS_FUNNEL`, rerun `./setup --no-start` first so it regenerates
`state/tailscale/serve.json`. `docker compose up -d` does not restart the
container when only that file changed; the container watches the file and loads
it by itself. If the old address or port stays in use, which can happen on
macOS, where Docker's VM may not pass the change on, run
`docker compose restart tailscale`.

### `config.toml`

Optional. Without it the gateway has one backend (`BACKEND_URL`) and offers
every model that backend lists, under the backend's own names. Copy
`config/config.example.toml` to `config/config.toml` to start.

`[[backends]]`, one per model server:

| Key | Required | Meaning |
|---|---|---|
| `name` | yes | Name used by `[[models]]` and in logs and `/status`. |
| `url` | yes | OpenAI-compatible base URL, including `/v1`. |
| `concurrency` | no | Jobs run at once on this backend. Default `MAX_CONCURRENCY`. |
| `api_key_env` | no | Name of a `.env` variable holding the backend's key. |

`[[models]]`, one per model name callers may use:

| Key | Required | Meaning |
|---|---|---|
| `name` | yes | Name callers send as `model`. |
| `backend` | yes | A `[[backends]]` name. |
| `backend_model` | no | Name the backend knows. Default: `name`. |
| `aliases` | no | Other names for the same model. |

If a backend has no `[[models]]` entries, every model it lists is offered
under its own name.

`[[recipes]]`, a model name that fills in part of the request:

| Key | Required | Meaning |
|---|---|---|
| `name` | yes | Name callers send as `model`. |
| `model` | yes | A `[[models]]` name or alias. |
| `system_prompt` | no | Added as the first message. |
| `schema` or `schema_file` | no | JSON schema, inline or as a path relative to `config/`. Sent as `response_format` `json_schema`, replacing any `response_format` from the caller. |

### `state/keys.json`

Written by `./setup` and `./homecooked keys`. You should not need to edit it; if
you do, the gateway rereads it on change and keeps the last valid copy if the
new one does not parse.

```json
{
  "version": 1,
  "keys": [
    {
      "name": "laptop",
      "sha256": "<hex SHA-256 of the whole key>",
      "prefix": "hck_3q0V",
      "models": ["*"],
      "rpm": 0,
      "priority": 0,
      "created": "2026-01-01T00:00:00Z"
    }
  ]
}
```

## API reference

All endpoints except `/health` need `Authorization: Bearer <key>`.
Every response carries `X-Request-Id`; responses to queued work also carry
`X-Queue-Wait-Ms`, the time the job waited for its turn.

| Method and path | Key | Purpose |
|---|---|---|
| `POST /v1/chat/completions` | yes | OpenAI chat completions, streaming or not. |
| `POST /v1/responses` | yes | OpenAI Responses API, streaming or not, where the backend offers it. |
| `GET /v1/models` | yes | Models this key may use. |
| `POST /v1/jobs` | yes | Submit a chat completion to run in the background. |
| `GET /v1/jobs/{id}` | yes | Status and result of a background job. |
| `GET /status` | yes | Queue, backends and lock state. |
| `GET /health` | no | Liveness. |

Other `/v1/...` paths return 404 `not_found`.
`GET /v1/models`, `GET /v1/jobs/{id}`, `/status` and `/health` never wait in
the queue.

### `POST /v1/chat/completions`

Request and response follow the OpenAI chat completions API. The gateway
checks the key and model, waits for a slot, then forwards the body unchanged
except for:

- `model`, replaced by the backend's model name when `config.toml` maps it;
- for a recipe, the system prompt and `response_format` it defines.

The backend's response (status, body and, when `stream` is true, the
server-sent events) is returned unchanged. Errors the backend returns, such as
400 for a bad parameter, are passed through with their status.

The gateway asks the backend for uncompressed answers. If one comes compressed
with gzip or deflate all the same, it is decompressed. Cookies a backend sets are
not kept, so they cannot reach the backend with another caller's request.

A streaming request holds its slot until the stream ends or the caller
disconnects, takes none of the answer for 30 seconds while more is ready, or the
call has run for `MAX_RUN_SECONDS` (see [Limits](#limits)). Nothing is sent while
the request waits in the queue.

### `POST /v1/responses`

The same as [`POST /v1/chat/completions`](#post-v1chatcompletions) for the
OpenAI Responses API, the newer of OpenAI's two APIs: the same key and model
checks, the same queue, lock and limits, and the body and response passed
through unchanged except for `model` and recipes. A recipe sets the Responses
API's fields: its system prompt goes first in `instructions` (followed by any
`instructions` in the request), and its schema becomes `text.format`. The log
line reads `usage.input_tokens` and `usage.output_tokens`.

The backend must offer `/v1/responses` itself; the gateway does not translate
between the two APIs. Recent Ollama versions do. A backend without it answers
404, which is passed through.

### `GET /v1/models`

```json
{
  "object": "list",
  "data": [
    {"id": "gemma3:4b", "object": "model", "created": 1767225600, "owned_by": "ollama"}
  ]
}
```

Lists the models, aliases and recipes the key may use. `owned_by` is the
backend name. A backend's model whose id is not printable text is left out.

### `POST /v1/jobs`

Body: a chat completions request. `stream` must be absent or false.
Response `202 Accepted`, with `Location: /v1/jobs/{id}`:

```json
{"id": "job_8fK2...", "object": "job", "status": "queued", "created": 1767225600, "model": "gemma3:4b"}
```

The job counts towards `MAX_QUEUE` and `MAX_WAIT_SECONDS` like any other. Once
accepted it runs whether or not the caller stays connected.

### `GET /v1/jobs/{id}`

```json
{
  "id": "job_8fK2...",
  "object": "job",
  "status": "succeeded",
  "created": 1767225600,
  "started": 1767225640,
  "finished": 1767225702,
  "model": "gemma3:4b",
  "result": { "id": "chatcmpl-...", "object": "chat.completion", "choices": [ ... ], "usage": { ... } },
  "error": null
}
```

`status` is `queued`, `running`, `succeeded` or `failed`. When `failed`,
`result` is null and `error` holds an [error object](#errors) with an extra
`status` field giving the HTTP status the request would have had. If the backend
gave no error object, or an answer that cannot be passed on as a JSON object
(one that holds `NaN`, say, or is nested thousands of levels deep), `code` is
`backend_error` and `status` is the backend's. If the gateway itself failed,
`code` is `internal_error` and `status` is 500. Only the key
that submitted a job can read it; other keys get 404. Results are kept in
memory for `JOB_TTL_SECONDS` after the job finishes and are lost if the gateway
restarts; after that the job returns 404 `job_not_found`. Poll every few
seconds.

### `GET /status`

```json
{
  "busy": true,
  "queue": {"length": 3, "max": 32},
  "backends": [
    {"name": "ollama", "up": true, "running": 1, "concurrency": 1}
  ],
  "lock": {"enabled": true, "held_elsewhere": false}
}
```

`up` is the result of the gateway's last `GET /models` on the backend, checked
every 30 seconds. It is false if the backend sends nothing for 5 seconds or its
whole answer takes more than 10. `held_elsewhere` is true when another program
holds the lock file. The response contains no prompts and no other callers' key names.

### `GET /health`

`200 {"status": "ok"}` while the gateway process is serving. It does not check
backends, so a stopped backend does not take the front door down; use
`/status` for that.

### Errors

Errors use the OpenAI error shape, so SDKs raise their usual exceptions:

```json
{
  "error": {
    "message": "Model 'qwen3:8b' is not allowed for this key.",
    "type": "permission_error",
    "param": "model",
    "code": "model_not_allowed"
  }
}
```

| Status | `type` | `code` | When | `Retry-After` |
|---|---|---|---|---|
| 400 | `invalid_request_error` | `invalid_request` | Body is not valid JSON or is nested too deeply (thousands of levels), `model` is missing, or `stream` is true on `/v1/jobs`. | no |
| 401 | `invalid_request_error` | `invalid_api_key` | Key missing, unknown or revoked. | no |
| 403 | `permission_error` | `model_not_allowed` | The key may not use this model. | no |
| 404 | `invalid_request_error` | `model_not_found` | No backend offers this model. | no |
| 404 | `invalid_request_error` | `job_not_found` | Unknown, expired or another key's job. | no |
| 404 | `invalid_request_error` | `not_found` | Unknown path. | no |
| 408 | `invalid_request_error` | `upload_timeout` | The request body stopped arriving for 30 seconds, or took more than 5 minutes. | no |
| 413 | `invalid_request_error` | `request_too_large` | Body larger than `MAX_BODY_MB`, or than `MAX_HELD_MB` once encoded for the model server. | no |
| 429 | `rate_limit_error` | `rate_limit_exceeded` | The key passed its requests per minute. | yes |
| 500 | `server_error` | `internal_error` | Only in a job's `error`: the gateway failed unexpectedly, for example because it could not open the lock file. | no |
| 502 | `server_error` | `backend_unavailable` | The backend refused the connection, its address is not valid, or it sent a malformed response. | yes |
| 503 | `server_error` | `queue_full` | `MAX_QUEUE` jobs are already waiting, or requests already hold `MAX_HELD_MB`. | yes |
| 503 | `server_error` | `queue_timeout` | The job waited `MAX_WAIT_SECONDS` without starting. | yes |
| 504 | `server_error` | `backend_timeout` | The backend sent nothing for `BACKEND_TIMEOUT_SECONDS`, or the call ran for `MAX_RUN_SECONDS`. | no |

`Retry-After` is in seconds: for 429, until the key's window has room; for 502
and 503, an estimate from recent run times.

## Queue, lock file and limits

### Queue

Each backend has `concurrency` slots (default 1). A request that finds every
slot busy waits in the queue instead of being rejected. When a slot frees, the
waiting job with the highest key priority goes next; equal priorities go in
arrival order. A job leaves the queue with 503 if `MAX_QUEUE` jobs are already
waiting when it arrives (`queue_full`) or if it waits longer than
`MAX_WAIT_SECONDS` (`queue_timeout`). A caller that disconnects while waiting
loses its place; a caller that disconnects while running frees the slot and
the gateway closes its backend request.

The queue lives in memory. Restarting the gateway drops waiting jobs and
unfinished `/v1/jobs`.

### Lock file

Set `LOCK_FILE` to an absolute host path, such as `/var/lock/infer.lock`, and
every job holds an exclusive `flock` on that file while it runs. Any other
program can take the same lock to stop the gateway starting jobs: running jobs
finish, new ones wait until the lock is released, and waiting counts towards
`MAX_WAIT_SECONDS`.

```sh
# Run a benchmark with the gateway paused. flock waits for the running job to finish.
flock /var/lock/infer.lock ./run-benchmark.sh
```

The lock does not unload models or free GPU memory: the model server may keep
its model loaded while another program holds the lock. If that program needs
the memory, unload the model once it has the lock, for example with
`ollama stop gemma3:4b`.

The lock is advisory: only programs that take it are kept out. The file must
exist before the gateway starts (setup creates it), and the gateway's user
must be able to open it. Compose mounts it into the container, so host and
container share one lock. On macOS they do not; see [macOS](#macos). Without
Docker the gateway uses the file directly, so on macOS too every program
shares one lock.

### Limits

| Limit | Setting | Result |
|---|---|---|
| Requests per minute per key | `--rpm`, `DEFAULT_RPM` | 429 |
| Request body size | `MAX_BODY_MB` | 413 |
| Time for the request body to arrive | fixed: 5 minutes, and 30 seconds without any of it | 408 `upload_timeout` |
| Time an answer waits for the caller to read on | fixed: 30 seconds | the connection is closed |
| Jobs waiting | `MAX_QUEUE` | 503 `queue_full` |
| Request bodies held at once, all callers together | `MAX_HELD_MB` | 503 `queue_full` |
| Time waiting | `MAX_WAIT_SECONDS` | 503 `queue_timeout` |
| Time running without data from the backend | `BACKEND_TIMEOUT_SECONDS` | 504 `backend_timeout`, or the stream is cut short |
| Time running in all | `MAX_RUN_SECONDS` | 504 `backend_timeout`, or the stream is cut short |
| Jobs running per backend | `concurrency`, `MAX_CONCURRENCY` | the queue |

Rate limits count requests over a sliding 60-second window, kept in memory.

A key over its rate is refused without keeping its body, and so is any request
while the queue is full and every backend is busy. `MAX_HELD_MB` limits the
bodies of requests that are still arriving, waiting or running, so many large
uploads at once cannot use up the machine's memory. In all three cases the
gateway reads the rest of the body and drops it before it answers, so that the
caller can read the 429 or 503. It gives up after 30 seconds or `MAX_BODY_MB`,
and a caller still sending then may see a reset connection.

A body counts at the size it is sent to the model server, once it has all
arrived. That can be several times what the caller sent, as text outside ASCII
becomes `\u` escapes and numbers such as `9E15` are written out. If the larger
size does not fit at that moment, the caller gets the same 503. If it is over
`MAX_HELD_MB` by itself, it can never fit and the caller gets 413. This
cannot happen with the defaults, only when `MAX_HELD_MB` is set close to
`MAX_BODY_MB`.

A body that is still arriving counts towards `MAX_HELD_MB`, so a caller that
stalls, such as a laptop that goes to sleep, must not hold its part for ever.
After 30 seconds without data, or 5 minutes in all, the gateway drops the body,
answers 408 and closes the connection. A 20 MiB body needs about 0.6 Mbit/s to
arrive in time.

A model that repeats itself without end, or a backend that only sends keep-alives,
must not hold a slot for ever. `MAX_RUN_SECONDS` limits each call from when it gets
its slot (and the lock) until its answer has all arrived or, if it is streamed, has
been passed on. The gateway then closes its connection to the backend and frees the
slot. The caller gets 504 `backend_timeout`, and a background job fails with the same
code. Once a stream has begun, its status has already been sent, so the gateway closes
the connection instead: the answer is cut short, without the end that marks a whole
one. `BACKEND_TIMEOUT_SECONDS` cuts a stream short in the same way. For answers that
need longer, raise `MAX_RUN_SECONDS`.

If you set `BACKEND_TIMEOUT_SECONDS` above 1800 and leave `MAX_RUN_SECONDS` empty,
the same figure is also the limit on the whole call. If answers may run for longer
than that, set `MAX_RUN_SECONDS` higher.

A streaming caller that stops reading but stays connected must not hold its slot
and the lock for ever either. Once the buffers on the way are full and the caller
takes nothing for 30 seconds, the gateway closes the connection and frees the
slot. The answer is then cut short, without the end that marks a whole one. A
slow model does not count.

The same limit applies to answers that are not streamed, including job results.
They hold no slot while they are sent, but they do hold memory. The limit is on
each wait, not on the whole answer, which may take as long as it needs. An answer
that fits in the buffers on the way, up to a few hundred kilobytes, is never cut
off: it counts as sent, though the caller may not have read it.

On a direct connection, a caller that reads slowly but steadily, at about 10 kB a
second or more, is not cut off by this limit. A front door (Tailscale or
Cloudflare) has buffers of its own, which it may refill only now and then, so the speed needed can be
higher there. That matters only for answers of roughly a megabyte or more;
ordinary chat answers are too small to be affected.

With large bodies, `MAX_HELD_MB` is reached before `MAX_QUEUE`: with the
defaults, 12 jobs of 20 MiB fit. The gateway uses more memory than
`MAX_HELD_MB`: its own, about 40 MiB, and working copies of the bodies it is
reading or sending.

## Logs

```sh
docker compose logs -f gateway
```

One line per request, with time, request id, path, key name, model, backend,
status, whether it streamed, queue wait, run time, request and response sizes,
token counts when the backend reports them, and `cut` if the answer was cut short:

```text
2026-01-01T12:00:05Z info request id=req_5Tg1 path=/v1/chat/completions key=laptop model=gemma3:4b backend=ollama status=200 stream=false queue_ms=1200 run_ms=5300 bytes_in=812 bytes_out=1540 tokens_in=42 tokens_out=180
```

These lines cover every call to `/v1/chat/completions` and `/v1/responses`, and
refused calls to `/v1/models`, `/status` and `/v1/jobs`, so repeated wrong keys
show up as `status=401` whichever of these they try. A job that is accepted gets
a `job` line instead, with its id. Successful reads, `/health` and unknown paths
are not logged.

For a streamed Chat Completions request most backends report token counts only
if the caller asks, with `"stream_options": {"include_usage": true}`. The
gateway does not add that, because it would change the stream. A single stream
event over 1 MiB is relayed but not searched for counts.

`status=499` means that the caller disconnected before the gateway answered; no
caller receives it.

The line of an answer, streamed or whole, is written when the answer ends, also if
it is cut short because the caller leaves or stops reading. It then has the status
already sent, and `bytes_out` is usually smaller than the whole answer, but can
still be the full size if only the end was lost. For a whole answer, `bytes_out`
is what the gateway handed to the caller's connection, and `run_ms` does not
include the sending.

Such a line ends with `cut=` and who ended the answer:

| `cut` | Meaning |
|---|---|
| `caller` | The caller left, or read nothing for 30 seconds, before the end was sent |
| `backend` | The backend broke off a stream |
| `limit` | `MAX_RUN_SECONDS` or `BACKEND_TIMEOUT_SECONDS` ran out during a stream |
| `shutdown` | The gateway was stopped without waiting for the answer |
| `gateway` | The gateway itself failed; an `error` line says where |

A line without `cut` does not prove that the caller got the answer. It means that
the gateway handed all of it to the caller's connection, of which the caller may
not have read the last few hundred kilobytes. Nor can the gateway tell if the
backend ended an answer early but in the normal way.

A complete stream may show `cut=caller`. Some common clients, among them the
official OpenAI Python client (unless its async version is used), hang up once they
have read `data: [DONE]`, which can be just before the gateway sends the stream's end.

`cut` is only for answers that had begun. If a whole answer fails at the backend,
the caller gets a 502 or 504 instead, and the line has that status and no `cut`.
Background jobs have no request line, so no `cut` either: a job whose answer is
broken off or runs out of time is `failed`, and collecting a result is not logged.

When asked to stop, the gateway first finishes the answers it is sending. If it is
killed before that, as Docker does after 10 seconds, those answers get no line. So
neither produces `cut=shutdown`: it needs a stop that cancels answers but lets the
gateway write their lines.

An unexpected failure gets an `error` line, for example when a background job
fails for no documented reason, when the backend breaks off a streamed answer, or when a time limit on the backend cuts one short
(`type=TimeoutError` for `MAX_RUN_SECONDS`, `type=httpx2.ReadTimeout` for
`BACKEND_TIMEOUT_SECONDS`). The caller's stream then ends without its proper end, and
the request keeps its own line, with the status already sent:

```text
2026-01-01T12:00:09Z error error source=uvicorn.error type=httpx2.RemoteProtocolError raised=_transports/default.py:112 at=homecooked_ai/app.py:652
```

`source` is the part that reported it, `type` the kind of exception (with its
`errno` name if it has one), `at` the last place in the gateway's code and
`raised` where the exception came from. The message and the traceback are left
out, because they can quote a request or an answer.

A backend address or key that cannot be used, such as one with a mistyped port,
gets an `error` line at each call that needs it, beside the request's own line
with `status=502`, and one from the health check. A backend that is only down
gets none. A backend host name that cannot be found is treated as a backend that is
down, so it gets no `error` line either.

If a line cannot be written, because the disk is full for example, it is lost and
the request goes on.

Logs never contain prompts, images, outputs or keys, at any `LOG_LEVEL`.
`LOG_FORMAT=json` gives the same fields as one JSON object per line.

## Troubleshooting

| Symptom | Likely cause and fix |
|---|---|
| Setup says no backend was found | Start the model server first, or pass `--backend URL`. Check with `curl http://127.0.0.1:11434/v1/models`. |
| 502 `backend_unavailable` | The backend is down or on another address. The gateway uses host networking, so `127.0.0.1` means this machine. If the backend runs in its own container, publish its port on the host. |
| 401 on every call | The header must be `Authorization: Bearer hck_...`. Check the key's prefix with `./homecooked keys list`. |
| 403 `model_not_allowed` | The key was made with `--models`. Make a new key or use an allowed model. |
| 404 `model_not_found` | Use a name from `GET /v1/models`. Without `config.toml` the names are the backend's own (for Ollama, `gemma3:4b`, not `gemma3`). |
| 503 `queue_timeout` while nothing seems to run | Another program may hold `LOCK_FILE`: `lslocks \| grep <file>`. Otherwise raise `MAX_WAIT_SECONDS` or lower the load. |
| Cloudflare returns 524 after about two minutes | The job waited or ran too long without sending data. Use `stream: true` or `POST /v1/jobs`. |
| Cloudflare returns 403 or a login page | The Access service token headers are missing or wrong. |
| The Tailscale URL does not resolve | Check `docker compose logs tailscale`. MagicDNS and HTTPS certificates must be on; a new name can take a few minutes to resolve. |
| Funnel URL works on the tailnet only | The tailnet policy must allow Funnel for the node, and `TS_FUNNEL=true`. Rerun `./setup --no-start` and `docker compose up -d`, then, if it stays that way, `docker compose restart tailscale`. |
| `docker compose up` says port 8642 is in use | Change `GATEWAY_PORT` in `.env` and rerun `./setup --no-start`. |
| 502 `backend_unavailable` on macOS | `BACKEND_URL` must use `host.docker.internal`, not `127.0.0.1`, for a server on the Mac. Rerun `./setup --force`, or edit `.env`. |
| macOS: the gateway runs but `127.0.0.1:8642` does not answer | `.env` lacks `COMPOSE_FILE=compose.yaml:compose.macos.yaml`, so host networking is used inside Docker's VM. Add it and run `docker compose up -d`. |
| macOS: the gateway restarts and cannot find its files | The checkout is outside the folders Docker's VM shares (Colima: the home folder only). Move it into your home folder. |
| Without Docker: setup says the port is already in use | Another gateway, often the Docker one, is running. Stop it (`docker compose down`) and rerun setup. |
| Without Docker: the gateway does not start | See its log: `state/gateway.log` on macOS, `journalctl --user -u homecooked-ai` on Linux. |
| Without Docker on Linux: the gateway stops when you log out | Run `sudo loginctl enable-linger $USER` once. |
| Neither Linux nor macOS | Not supported. |

## How it compares

Routers such as NVIDIA NeMo Switchyard and LiteLLM choose which model or
provider to call; homecooked-ai is one OpenAI-compatible provider behind them.
llama-swap starts and swaps model servers itself, and can also proxy to
servers it does not launch. Each part of homecooked-ai exists in some other
tool. What no tool we found offers together is: a wait queue with per-key
priority and a wait limit in front of any OpenAI-compatible backend it does
not launch; an optional host lock file shared with other programs; a hashed
keys file; and a Tailscale or Cloudflare front door chosen in `.env`.

The full, sourced comparison is in [docs/landscape.md](docs/landscape.md),
including [what only homecooked-ai does](docs/landscape.md#what-only-homecooked-ai-does)
and [what it leaves to others](docs/landscape.md#what-we-deliberately-leave-to-others).

### What it does not do

- Choose between models per request, or fail over between providers.
- Download, convert or manage model files, or start model servers.
- Billing, spend tracking, user accounts or a web UI.
- Persist the queue or job results across restarts.

## Licence

MIT. See [LICENSE](LICENSE).
