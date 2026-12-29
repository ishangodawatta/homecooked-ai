#!/usr/bin/env bash
# Tests for ./setup on Linux and macOS, run with: bash tests/setup_test.sh
#
# Each case runs setup with --yes and --dry-run or --no-start in a fresh
# temporary copy of the repository, against a stub OpenAI-compatible backend
# on a free local port. HOMECOOKED_OS selects the platform, so both platforms
# are tested on either machine. The tailscale-host cases run the start path
# with stub docker and tailscale commands (HOMECOOKED_TAILSCALE), and the
# --no-docker cases with stub uv, systemctl and launchctl and a throwaway
# HOME, the stub backend standing in for the gateway's /health. The results do
# not depend on whether this machine runs the gateway itself. Nothing here
# calls a real model server, starts containers or services, or changes this
# machine's Tailscale.

# The checks with sh -c '...' expand their variables in that inner shell.
# shellcheck disable=SC2016
set -u

REPO=$(cd "$(dirname "$0")/.." && pwd)
# Resolve the path as setup's own pwd will see it: TMPDIR ends in a slash
# on macOS, and /var there is a link to /private/var.
WORK=$(cd "$(mktemp -d "${TMPDIR:-/tmp}/homecooked-setup-test.XXXXXX")" && pwd -P)
PASS=0
FAIL=0
STUB_PID=""

cleanup() {
  if [ -n "$STUB_PID" ]; then
    kill "$STUB_PID" 2>/dev/null
    wait "$STUB_PID" 2>/dev/null
  fi
  rm -rf "$WORK"
}
trap cleanup EXIT
# A regular file: a here-string on /dev/stdin is a pipe in newer bash, not a file.
TS_KEY_FILE=$WORK/tskey
printf 'tskey-test\n' > "$TS_KEY_FILE"

# --- This machine's own services ---------------------------------------------

# Stand-ins for the machine's own commands, as if the gateway and Tailscale
# were installed and running on it. Cases put their stubs before these on PATH;
# a call that gets this far is logged, and fails the last check.
mkdir -p "$WORK/host"
export HOST_LOG="$WORK/host.log"
: > "$HOST_LOG"
for c in launchctl systemctl loginctl tailscale; do
  # $* and $HOST_LOG are expanded when the stand-in runs.
  printf '#!/bin/sh\nprintf "%%s %%s\\n" %s "$*" >> "$HOST_LOG"\n' "$c" > "$WORK/host/$c"
done
chmod +x "$WORK/host/"*
export PATH="$WORK/host:$PATH"

# --- Stub backend -----------------------------------------------------------

cat > "$WORK/stub.py" <<'EOF'
import http.server, json, socket, sys

class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/health":
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"ok")
        elif self.path == "/v1/models":
            body = json.dumps({"object": "list", "data": [{"id": "stub-model", "object": "model"}]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_response(404)
            self.end_headers()

    def log_message(self, *args):
        pass

server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
with open(sys.argv[1], "w") as f:
    f.write(str(server.server_address[1]))
server.serve_forever()
EOF

python3 "$WORK/stub.py" "$WORK/port" &
STUB_PID=$!
for _ in $(seq 1 50); do [ -s "$WORK/port" ] && break; sleep 0.1; done
STUB_PORT=$(cat "$WORK/port")
STUB_URL="http://127.0.0.1:$STUB_PORT/v1"

# --- Helpers ----------------------------------------------------------------

# fresh_copy NAME: a clean copy of the tracked files, printed as a path.
fresh_copy() {
  local dir="$WORK/$1"
  mkdir -p "$dir"
  git -C "$REPO" ls-files -z | (cd "$REPO" && xargs -0 tar -cf -) | tar -xf - -C "$dir"
  # Include uncommitted copies of the files under test.
  cp "$REPO/setup" "$REPO/compose.yaml" "$REPO/homecooked" "$dir/"
  [ -f "$REPO/compose.macos.yaml" ] && cp "$REPO/compose.macos.yaml" "$dir/"
  printf '%s' "$dir"
}

ok() { PASS=$((PASS + 1)); printf 'ok   %s\n' "$1"; }
not_ok() { FAIL=$((FAIL + 1)); printf 'FAIL %s\n' "$1"; [ -n "${2:-}" ] && printf '%s\n' "$2" | sed 's/^/     /'; }

check() {
  local name=$1; shift
  if "$@"; then ok "$name"; else not_ok "$name" "${OUT:-}"; fi
}

env_is() { [ "$(sed -n "s/^$2=//p" "$1/.env" | tail -n 1)" = "$3" ]; }
not_set() { ! grep -q "^$2=" "$1/.env"; }
contains() { printf '%s' "$1" | grep -qF -- "$2"; }

# --- Cases ------------------------------------------------------------------

# 1. macOS, --no-start: .env selects the override and the container's view
#    of the backend; serve.json proxies to the gateway service.
d=$(fresh_copy mac-no-start)
OUT=$(cd "$d" && HOMECOOKED_OS=Darwin bash ./setup --yes --no-start \
  --backend "$STUB_URL" --front-door tailscale --ts-authkey-file "$TS_KEY_FILE" 2>&1)
check "macOS: setup exits 0" [ $? -eq 0 ]
check "macOS: COMPOSE_FILE selects the macOS override" env_is "$d" COMPOSE_FILE compose.yaml:compose.macos.yaml
check "macOS: BACKEND_URL uses host.docker.internal" env_is "$d" BACKEND_URL "http://host.docker.internal:$STUB_PORT/v1"
check "macOS: setup lists the backend's models through 127.0.0.1" contains "$OUT" "stub-model"
check "macOS: serve.json proxies to the gateway service" grep -q '"Proxy": "http://gateway:8642"' "$d/state/tailscale/serve.json"
check "macOS: GATEWAY_HOST in .env stays 127.0.0.1" env_is "$d" GATEWAY_HOST 127.0.0.1
check "macOS: .env is mode 600" [ "$(stat -c %a "$d/.env" 2>/dev/null || stat -f %Lp "$d/.env")" = 600 ]

# 2. macOS, rerun: .env is kept and no warning about COMPOSE_FILE appears.
OUT=$(cd "$d" && HOMECOOKED_OS=Darwin bash ./setup --yes --no-start 2>&1)
check "macOS rerun: .env is kept" contains "$OUT" "Existing .env found: keeping it"
check "macOS rerun: no COMPOSE_FILE warning" sh -c '! printf "%s" "$1" | grep -q "no COMPOSE_FILE"' _ "$OUT"

# 3. macOS, kept .env written before macOS support: warn about COMPOSE_FILE.
sed -i.orig '/^COMPOSE_FILE=/d' "$d/.env" && rm -f "$d/.env.orig"
OUT=$(cd "$d" && HOMECOOKED_OS=Darwin bash ./setup --yes --no-start 2>&1)
check "macOS old .env: warns that COMPOSE_FILE is missing" contains "$OUT" "no COMPOSE_FILE=compose.yaml:compose.macos.yaml"

# 2z. Compose falls back to Docker's older builder where buildx is missing, and
#     that builder has no RUN --mount.
check "Dockerfile: builds without BuildKit" sh -c '! grep -Eq "^[^#]*--mount" "$1"' _ "$REPO/gateway/Dockerfile"

# 3a. setup's get_env gives what `docker compose config` (v5.4.0) gives, also
#     where that is surprising: a comment after an empty value is the value.
eval "$(sed -n '/^get_env() {/,/^}/p' "$REPO/setup")"
while IFS='|' read -r written value; do
  printf 'KEY=%s\n' "$written" > "$WORK/one.env"
  OUT=$(get_env "$WORK/one.env" KEY)
  check ".env value as in Compose: KEY=$written" [ "$OUT" = "$value" ]
done <<'EOF'
   # only|# only
# only|# only
   # one # two|# one
plain   # note|plain
has#hash|has#hash
"a # b" # note|a # b
'a # b' # note|a # b
"" # note|
"a\"b" # note|a"b
"a\"b # c"|a"b # c
"a\\" # note|a\
'a\'b' # note|a'b
'a\\'|a\\
'a$HOME'|a$HOME
EOF

# 3b. Values in a kept .env may be quoted or have a comment after them, as in
#     Docker Compose; a # inside a value stays.
sed -i.orig -e 's/^GATEWAY_PORT=.*/GATEWAY_PORT=9123 # not the default/' \
  -e "s/^TS_HTTPS_PORT=.*/TS_HTTPS_PORT='8443' # Funnel allows it/" \
  -e 's/^COMPOSE_PROFILES=.*/COMPOSE_PROFILES="tailscale"/' \
  -e 's/^TS_HOSTNAME=.*/TS_HOSTNAME=a#b/' "$d/.env" && rm -f "$d/.env.orig"
OUT=$(cd "$d" && HOMECOOKED_OS=Linux bash ./setup --yes --no-start 2>&1)
check ".env comments: setup exits 0" [ $? -eq 0 ]
check ".env comments: comment after GATEWAY_PORT dropped" sh -c 'printf "%s\n" "$1" | grep -qx "Local base URL:  http://127.0.0.1:9123/v1"' _ "$OUT"
check ".env comments: serve.json has clean ports" grep -q '"Proxy": "http://127.0.0.1:9123"' "$d/state/tailscale/serve.json"
check ".env comments: quoted TS_HTTPS_PORT" grep -q '"8443"' "$d/state/tailscale/serve.json"
# The Tailscale container loads serve.json again when it changes, so a rerun
# with --no-start must put all three settings in it.
sed -i.orig -e 's/^GATEWAY_PORT=.*/GATEWAY_PORT=9124/' -e 's/^TS_HTTPS_PORT=.*/TS_HTTPS_PORT=10000/' \
  -e 's/^TS_FUNNEL=.*/TS_FUNNEL=true/' "$d/.env" && rm -f "$d/.env.orig"
(cd "$d" && HOMECOOKED_OS=Linux bash ./setup --yes --no-start >/dev/null 2>&1)
check "changed ports and Funnel: --no-start rewrites serve.json" sh -c '
  grep -q "\"Proxy\": \"http://127.0.0.1:9124\"" "$1" && grep -q "\"10000\": { \"HTTPS\"" "$1" &&
  grep -q "AllowFunnel.*:10000\": true" "$1" && ! grep -q 8443 "$1"' _ "$d/state/tailscale/serve.json"
check ".env comments: # inside a value kept" contains "$OUT" "https://a#b."

# 4. macOS with a lock file: warn that Mac processes are not excluded.
d=$(fresh_copy mac-lock)
OUT=$(cd "$d" && HOMECOOKED_OS=Darwin bash ./setup --yes --dry-run \
  --backend "$STUB_URL" --lock-file "$WORK/gpu.lock" 2>&1)
check "macOS lock file: warns about the VM boundary" contains "$OUT" "does not pass file locks"
check "macOS dry run: nothing written" [ ! -e "$d/.env" ] && [ ! -e "$d/state" ]

# 5. macOS, remote backend: a non-loopback URL is left unchanged.
d=$(fresh_copy mac-remote)
OUT=$(cd "$d" && HOMECOOKED_OS=Darwin bash ./setup --yes --no-start --backend http://192.0.2.10:8080 2>&1)
check "macOS remote backend: URL kept" env_is "$d" BACKEND_URL http://192.0.2.10:8080/v1

# 6. Linux, --no-start: unchanged behaviour.
d=$(fresh_copy linux-no-start)
LINUX_DIR=$d
OUT=$(cd "$d" && HOMECOOKED_OS=Linux bash ./setup --yes --no-start \
  --backend "$STUB_URL" --front-door tailscale --ts-authkey-file "$TS_KEY_FILE" 2>&1)
check "Linux: setup exits 0" [ $? -eq 0 ]
# An empty COMPOSE_FILE= makes Docker Compose fail, so it must not be set at all.
check "Linux: .env does not set COMPOSE_FILE" not_set "$d" COMPOSE_FILE
check "Linux: BACKEND_URL unchanged" env_is "$d" BACKEND_URL "$STUB_URL"
check "Linux: serve.json proxies to 127.0.0.1" grep -q '"Proxy": "http://127.0.0.1:8642"' "$d/state/tailscale/serve.json"

# --- tailscale-host: stub docker and tailscale --------------------------------

mkdir -p "$WORK/bin"
cat > "$WORK/bin/docker" <<'EOF'
#!/bin/sh
# Stub docker: every command succeeds and starts nothing.
exit 0
EOF
# Stub launchctl: the gateway is not installed as a service. Without it, setup
# would ask this machine's launchd, and refuse to start if the gateway runs.
cat > "$WORK/bin/launchctl" <<'EOF'
#!/bin/sh
exit 1
EOF
cat > "$WORK/tailscale" <<'EOF'
#!/bin/sh
# Stub tailscale. TS_STUB_CFG: file with the "serve status --json" output.
# TS_STUB_STATUS_RC: exit status of "status". Calls are appended to TS_STUB_LOG.
case "$1 $2" in
  "status "*)
    [ "${TS_STUB_STATUS_RC:-0}" -eq 0 ] || exit "$TS_STUB_STATUS_RC"
    if [ "${TS_STUB_FUNNEL:-1}" = 1 ]; then
      printf '{"Self": {"DNSName": "node.example-tailnet.ts.net.", "CapMap": {"funnel": null, "https": null}}}\n'
    else
      printf '{"Self": {"DNSName": "node.example-tailnet.ts.net.", "CapMap": {"https": null}}}\n'
    fi
    ;;
  "serve status"|"funnel status") cat "$TS_STUB_CFG" ;;
  *)
    printf '%s\n' "$*" >> "$TS_STUB_LOG"
    if [ -n "${TS_STUB_SERVE_ERR:-}" ]; then printf '%s\n' "$TS_STUB_SERVE_ERR" >&2; exit 1; fi
    ;;
esac
EOF
chmod +x "$WORK/bin/"* "$WORK/tailscale"
export TS_STUB_LOG="$WORK/ts.log" TS_STUB_CFG="$WORK/ts.cfg"

# ts_setup DIR ARGS...: run setup with the stubs, the stub backend standing in
# for the gateway. The first run writes .env with --no-start; the gateway port
# is then pointed at the stub and the real run keeps that .env.
ts_setup() {
  local dir=$1; shift
  : > "$TS_STUB_LOG"
  (cd "$dir" && PATH="$WORK/bin:$PATH" HOMECOOKED_TAILSCALE="$WORK/tailscale" \
    HOMECOOKED_OS=Darwin bash ./setup --yes "$@" 2>&1)
}
ts_prepare() {
  local dir=$1; shift
  ts_setup "$dir" --no-start --backend "$STUB_URL" "$@" >/dev/null
  sed -i.orig "s/^GATEWAY_PORT=.*/GATEWAY_PORT=$STUB_PORT/" "$dir/.env" && rm -f "$dir/.env.orig"
}
SERVE_CALL="serve --bg --https=443 http://127.0.0.1:$STUB_PORT"
OURS_CFG="{\"TCP\": {\"443\": {\"HTTPS\": true}}, \"Web\": {\"node.example-tailnet.ts.net:443\": {\"Handlers\": {\"/\": {\"Proxy\": \"http://127.0.0.1:$STUB_PORT\"}}}}}"
log_is() { [ "$(cat "$TS_STUB_LOG")" = "$1" ]; }

# 8. Nothing served yet: setup turns on Serve to the gateway.
printf '{}\n' > "$TS_STUB_CFG"
d=$(fresh_copy ts-host)
ts_prepare "$d" --front-door tailscale-host
check "tailscale-host: COMPOSE_PROFILES is empty" env_is "$d" COMPOSE_PROFILES ""
check "tailscale-host: TS_ON_HOST=true" env_is "$d" TS_ON_HOST true
check "tailscale-host --no-start: tailscale not called" log_is ""
OUT=$(ts_setup "$d")
check "tailscale-host: setup exits 0" [ $? -eq 0 ]
check "tailscale-host: runs tailscale serve to the gateway" log_is "$SERVE_CALL"
check "tailscale-host: prints the remote URL" contains "$OUT" "Remote base URL: https://node.example-tailnet.ts.net/v1"
check "tailscale-host: prints how to turn it off" contains "$OUT" "tailscale serve --https=443 off"

# 9. Already serving the gateway: kept, not run again.
printf '%s\n' "$OURS_CFG" > "$TS_STUB_CFG"
OUT=$(ts_setup "$d")
check "tailscale-host rerun: existing gateway serve is kept" contains "$OUT" "already serves the gateway: kept"
check "tailscale-host rerun: tailscale serve not called" log_is ""

# 10. Something else is served: left alone without --force.
printf '{"TCP": {"443": {"HTTPS": true}}, "Web": {"node.example-tailnet.ts.net:443": {"Handlers": {"/": {"Proxy": "http://127.0.0.1:3000"}}}}}\n' > "$TS_STUB_CFG"
OUT=$(ts_setup "$d")
check "tailscale-host other config: setup exits 0" [ $? -eq 0 ]
check "tailscale-host other config: left alone" log_is ""
check "tailscale-host other config: warns and prints the command" contains "$OUT" "setup left it alone"

# 11. ... and changed with --force.
d=$(fresh_copy ts-host-force)
ts_prepare "$d" --front-door tailscale-host
# --force rewrites .env from .env.example: point the example at the stub too.
sed -i.orig "s/^GATEWAY_PORT=.*/GATEWAY_PORT=$STUB_PORT/" "$d/.env.example" && rm -f "$d/.env.example.orig"
OUT=$(ts_setup "$d" --force --front-door tailscale-host --backend "$STUB_URL")
check "tailscale-host --force: changes the existing config" log_is "$SERVE_CALL"
check "tailscale-host --force: warns that it changes it" contains "$OUT" "replacing what this machine's Tailscale serves on port 443"

# 12. Funnel uses tailscale funnel, and a Serve-only config is not taken as ours.
printf '%s\n' "$OURS_CFG" > "$TS_STUB_CFG"
d=$(fresh_copy ts-host-funnel)
ts_prepare "$d" --front-door tailscale-host --funnel
OUT=$(ts_setup "$d")
check "tailscale-host funnel: TS_FUNNEL=true" env_is "$d" TS_FUNNEL true
check "tailscale-host funnel: Serve-only config is not reused" contains "$OUT" "setup left it alone"
printf '{}\n' > "$TS_STUB_CFG"
OUT=$(ts_setup "$d")
check "tailscale-host funnel: runs tailscale funnel" log_is "funnel --bg --https=443 http://127.0.0.1:$STUB_PORT"

# 12a. Another app on another port (443) and our port (8443) free: setup
#      adds its own port without --force and leaves the other alone.
printf '{"TCP": {"443": {"HTTPS": true}}, "Web": {"node.example-tailnet.ts.net:443": {"Handlers": {"/": {"Proxy": "unix:/run/other.sock"}}}}}\n' > "$TS_STUB_CFG"
d=$(fresh_copy ts-host-other-port)
ts_prepare "$d" --front-door tailscale-host
sed -i.orig "s/^TS_HTTPS_PORT=.*/TS_HTTPS_PORT=8443/" "$d/.env" && rm -f "$d/.env.orig"
OUT=$(ts_setup "$d")
check "tailscale-host, other app on 443: serves 8443 without --force" log_is "serve --bg --https=8443 http://127.0.0.1:$STUB_PORT"
check "tailscale-host, other app on 443: prints the 8443 URL" contains "$OUT" "https://node.example-tailnet.ts.net:8443/v1"

# 12c. Tailscale needs root to change the serve configuration: setup prints
#      the exact sudo command instead of a bare error.
printf '{}\n' > "$TS_STUB_CFG"
OUT=$(TS_STUB_SERVE_ERR="sending serve config: 401 Unauthorized: must be root, or be an operator and able to run 'sudo tailscale' to serve a path or Unix socket" ts_setup "$d")
check "serve needs root: setup fails" [ $? -ne 0 ]
check "serve needs root: prints the sudo command" contains "$OUT" "sudo tailscale serve --bg --https=8443 http://127.0.0.1:$STUB_PORT"

# 12b. Funnel not allowed in the tailnet policy: setup stops before writing
#      anything and prints the one-time policy change.
d=$(fresh_copy ts-host-no-funnel)
OUT=$(TS_STUB_FUNNEL=0 ts_setup "$d" --no-start --front-door tailscale-host --funnel --backend "$STUB_URL")
check "Funnel not allowed: setup fails" [ $? -ne 0 ]
check "Funnel not allowed: prints the policy change" contains "$OUT" '{"target": ["autogroup:member"], "attr": ["funnel"]}'
check "Funnel not allowed: says where to make it" contains "$OUT" "https://login.tailscale.com/admin/acls/file"
check "Funnel not allowed: no .env" [ ! -e "$d/.env" ]
check "Funnel not allowed: tailscale funnel not called" log_is ""
OUT=$(TS_STUB_FUNNEL=0 ts_setup "$d" --no-start --front-door tailscale-host --backend "$STUB_URL")
check "Serve without Funnel permission: setup exits 0" [ $? -eq 0 ]

# 13. The host's Tailscale is not logged in: setup stops before writing .env.
d=$(fresh_copy ts-host-down)
OUT=$(TS_STUB_STATUS_RC=1 ts_setup "$d" --no-start --front-door tailscale-host --backend "$STUB_URL")
check "tailscale-host, Tailscale down: setup fails" [ $? -ne 0 ]
check "tailscale-host, Tailscale down: says why" contains "$OUT" "'tailscale status' failed"
check "tailscale-host, Tailscale down: no .env" [ ! -e "$d/.env" ]

# 14. Dry run: says what it would run, runs nothing.
d=$(fresh_copy ts-host-dry)
OUT=$(ts_setup "$d" --dry-run --front-door tailscale-host --backend "$STUB_URL")
check "tailscale-host dry run: shows the command" contains "$OUT" "would run, if this machine serves nothing yet: tailscale serve --bg"
check "tailscale-host dry run: tailscale serve not called" log_is ""

# --- --no-docker: stub uv, systemctl, launchctl and a throwaway HOME ----------

mkdir -p "$WORK/nbin"
# Stub docker that records calls, to show the native route never uses it.
cat > "$WORK/nbin/docker" <<'EOF'
#!/bin/sh
printf 'docker %s\n' "$*" >> "$NATIVE_LOG"
exit 0
EOF
# Stub uv: "sync" makes a fake gateway command in UV_PROJECT_ENVIRONMENT.
cat > "$WORK/nbin/uv" <<'EOF'
#!/bin/sh
printf 'uv %s\n' "$*" >> "$NATIVE_LOG"
if [ "$1" = sync ]; then
  mkdir -p "$UV_PROJECT_ENVIRONMENT/bin"
  printf '#!/bin/sh\nprintf "gateway %%s\\n" "$*"\n' > "$UV_PROJECT_ENVIRONMENT/bin/homecooked-ai"
  chmod +x "$UV_PROJECT_ENVIRONMENT/bin/homecooked-ai"
fi
EOF
# Stub systemctl and launchctl. NATIVE_ACTIVE=1: the service counts as running.
cat > "$WORK/nbin/systemctl" <<'EOF'
#!/bin/sh
printf 'systemctl %s\n' "$*" >> "$NATIVE_LOG"
case "$*" in *is-active*) [ "${NATIVE_ACTIVE:-0}" = 1 ] ;; esac
EOF
cat > "$WORK/nbin/launchctl" <<'EOF'
#!/bin/sh
printf 'launchctl %s\n' "$*" >> "$NATIVE_LOG"
# Like launchd, bootout returns before the agent is gone: print still finds
# it twice more, and bootstrap fails with error 5 until it is gone.
gone="$NATIVE_LOG.bootout"
case "$1" in
  bootout) echo 2 > "$gone" ;;
  print)
    if [ -f "$gone" ]; then
      n=$(cat "$gone"); [ "$n" -gt 0 ] || exit 1
      echo $((n - 1)) > "$gone"; exit 0
    fi
    [ "${NATIVE_ACTIVE:-0}" = 1 ] ;;
  bootstrap)
    if [ -f "$gone" ] && [ "$(cat "$gone")" -gt 0 ]; then
      echo "Bootstrap failed: 5: Input/output error" >&2; exit 5
    fi
    rm -f "$gone" ;;
esac
EOF
cat > "$WORK/nbin/loginctl" <<'EOF'
#!/bin/sh
echo yes
EOF
chmod +x "$WORK/nbin/"*
export NATIVE_LOG="$WORK/native.log"

# native_setup DIR OS ARGS...: setup with the stubs and HOME in the work folder.
native_setup() {
  local dir=$1 os=$2; shift 2
  : > "$NATIVE_LOG"; rm -f "$NATIVE_LOG.bootout"
  (cd "$dir" && env -u XDG_CONFIG_HOME PATH="$WORK/nbin:$PATH" HOME="$dir.home" \
    HOMECOOKED_OS="$os" bash ./setup --yes "$@" 2>&1)
}
# native_prepare DIR OS ARGS...: write .env with --no-start, then point the
# gateway port at the stub backend, which stands in for /health.
native_prepare() {
  local dir=$1 os=$2; shift 2
  native_setup "$dir" "$os" --no-start --no-docker --backend "$STUB_URL" "$@" >/dev/null
  sed -i.orig "s/^GATEWAY_PORT=.*/GATEWAY_PORT=$STUB_PORT/" "$dir/.env" && rm -f "$dir/.env.orig"
}
called() { grep -qF -- "$1" "$NATIVE_LOG"; }

# 15. Linux, --no-start: .env records the mode; nothing is installed or started.
d=$(fresh_copy native-linux)
OUT=$(native_setup "$d" Linux --no-start --no-docker --backend "$STUB_URL")
check "no-docker Linux --no-start: setup exits 0" [ $? -eq 0 ]
check "no-docker: RUN_MODE=native" env_is "$d" RUN_MODE native
check "no-docker Linux: .env does not set COMPOSE_FILE" not_set "$d" COMPOSE_FILE
check "no-docker --no-start: uv, systemctl and docker not called" [ ! -s "$NATIVE_LOG" ]
check "no-docker --no-start: says to rerun setup" contains "$OUT" "Start later with: ./setup"

# 16. Linux start: installs from the lock file, writes and starts the unit.
sed -i.orig "s/^GATEWAY_PORT=.*/GATEWAY_PORT=$STUB_PORT/" "$d/.env" && rm -f "$d/.env.orig"
OUT=$(NATIVE_ACTIVE=1 native_setup "$d" Linux)
check "no-docker Linux start: setup exits 0" [ $? -eq 0 ]
check "no-docker Linux start: uv sync from the lock file, no dev tools" called "uv sync --project $d/gateway --locked --no-dev --no-editable"
UNIT="$d.home/.config/systemd/user/homecooked-ai.service"
check "no-docker Linux start: unit file written" [ -f "$UNIT" ]
check "no-docker Linux start: unit runs the gateway with the .env" grep -qF "ExecStart=\"$d/state/venv/bin/homecooked-ai\" --env-file \"$d/.env\" serve" "$UNIT"
check "no-docker Linux start: unit runs from the repository root" grep -qxF "WorkingDirectory=$d" "$UNIT"
check "no-docker Linux start: service enabled and restarted" sh -c 'grep -q "systemctl --user enable homecooked-ai.service" "$1" && grep -q "systemctl --user restart homecooked-ai.service" "$1"' _ "$NATIVE_LOG"
check "no-docker Linux start: docker never called" sh -c '! grep -q "^docker" "$1"' _ "$NATIVE_LOG"
check "no-docker Linux start: health check passed" contains "$OUT" "Gateway is healthy."
check "no-docker Linux start: summary names the service and how to stop it" contains "$OUT" "systemctl --user disable --now homecooked-ai.service"

# 17. ./homecooked runs the installed command with the .env, not docker.
OUT=$(cd "$d" && PATH="$WORK/nbin:$PATH" sh ./homecooked keys list 2>&1)
check "no-docker: ./homecooked uses state/venv and --env-file" [ "$OUT" = "gateway --env-file .env keys list" ]

for v in 'native # as a service' '"native"'; do
  sed -i.orig "s/^RUN_MODE=.*/RUN_MODE=$v/" "$d/.env" && rm -f "$d/.env.orig"
  OUT=$(cd "$d" && PATH="$WORK/nbin:$PATH" sh ./homecooked keys list 2>&1)
  check "no-docker: ./homecooked understands RUN_MODE=$v" [ "$OUT" = "gateway --env-file .env keys list" ]
done
sed -i.orig "s/^RUN_MODE=.*/RUN_MODE=native/" "$d/.env" && rm -f "$d/.env.orig"

# 18. Something else holds the port (the stub, standing in for the Docker
#     gateway) and our service is not running: refuse to start.
OUT=$(NATIVE_ACTIVE=0 native_setup "$d" Linux)
check "no-docker, port taken: setup fails" [ $? -ne 0 ]
check "no-docker, port taken: says why" contains "$OUT" "is already in use"
check "no-docker, port taken: nothing installed" sh -c '! grep -q "^uv sync" "$1"' _ "$NATIVE_LOG"

# 19. macOS start: the backend stays on 127.0.0.1 and a launchd agent is loaded.
d=$(fresh_copy native-mac)
native_prepare "$d" Darwin
check "no-docker macOS: BACKEND_URL stays on 127.0.0.1" env_is "$d" BACKEND_URL "$STUB_URL"
check "no-docker macOS: .env does not set COMPOSE_FILE" not_set "$d" COMPOSE_FILE
OUT=$(NATIVE_ACTIVE=1 native_setup "$d" Darwin --lock-file "$WORK/gpu.lock")
check "no-docker macOS start: setup exits 0" [ $? -eq 0 ]
PLIST="$d.home/Library/LaunchAgents/ai.homecooked.gateway.plist"
check "no-docker macOS start: plist written" [ -f "$PLIST" ]
check "no-docker macOS start: plist passes the .env" grep -qF "<string>$d/.env</string>" "$PLIST"
# The README says how to empty this file; keep the two in step.
check "no-docker macOS start: logs go to the file the README empties" sh -c '
  grep -qF "<key>StandardOutPath</key><string>$1/state/gateway.log</string>" "$2" &&
  grep -qF "<key>StandardErrorPath</key><string>$1/state/gateway.log</string>" "$2" &&
  grep -qxF ": > state/gateway.log" "$1/README.md"' _ "$d" "$PLIST"
check "no-docker macOS start: agent loaded" called "launchctl bootstrap gui/"
check "no-docker macOS: no warning about the Docker VM and locks" sh -c '! printf "%s" "$1" | grep -q "does not pass file locks"' _ "$OUT"
if command -v plutil >/dev/null 2>&1; then
  check "no-docker macOS start: plist is valid" plutil -lint -s "$PLIST"
fi
# The agent is loaded: setup unloads it, waits for launchd to let it go,
# then loads it again (a bootstrap straight after bootout fails).
OUT=$(NATIVE_ACTIVE=1 native_setup "$d" Darwin)
check "no-docker macOS rerun while loaded: setup exits 0" [ $? -eq 0 ]
check "no-docker macOS rerun: agent unloaded, then loaded again" \
  sh -c 'grep -q "^launchctl bootout" "$1" && tail -n 3 "$1" | grep -q "^launchctl bootstrap"' _ "$NATIVE_LOG"

# 20. Container front doors need Docker.
d=$(fresh_copy native-ts)
OUT=$(native_setup "$d" Linux --no-start --no-docker --backend "$STUB_URL" --front-door tailscale --ts-authkey-file "$TS_KEY_FILE")
check "no-docker with a container front door: setup fails" [ $? -ne 0 ]
check "no-docker with a container front door: says why" contains "$OUT" "without Docker the front door must be none or tailscale-host"
check "no-docker with a container front door: no .env" [ ! -e "$d/.env" ]

# 21. A kept Docker .env wins over --no-docker, with a warning.
d=$(fresh_copy native-kept-docker)
native_setup "$d" Linux --no-start --backend "$STUB_URL" >/dev/null
OUT=$(native_setup "$d" Linux --no-start --no-docker)
check "kept Docker .env: --no-docker ignored with a warning" contains "$OUT" "--no-docker is ignored"
check "kept Docker .env: RUN_MODE stays docker" env_is "$d" RUN_MODE docker

# 22. Docker mode while the native service runs: refuse to start.
sed -i.orig "s/^GATEWAY_PORT=.*/GATEWAY_PORT=$STUB_PORT/" "$d/.env" && rm -f "$d/.env.orig"
OUT=$(NATIVE_ACTIVE=1 native_setup "$d" Linux)
check "Docker mode, native service running: setup fails" [ $? -ne 0 ]
check "Docker mode, native service running: says how to stop it" contains "$OUT" "already runs without Docker"
OUT=$(NATIVE_ACTIVE=0 native_setup "$d" Linux --no-docker)
check "kept Docker .env, --no-docker: starts with Docker" called "docker compose up -d --build"
check "kept Docker .env, --no-docker: no native install" sh -c '! grep -q "^uv sync" "$1"' _ "$NATIVE_LOG"

# 23. Dry run: says what it would do, changes nothing.
d=$(fresh_copy native-dry)
OUT=$(native_setup "$d" Linux --dry-run --no-docker --backend "$STUB_URL")
check "no-docker dry run: shows the install" contains "$OUT" "would run: uv sync"
check "no-docker dry run: nothing written or run" sh -c '[ ! -e "$1/.env" ] && [ ! -e "$1.home" ] && [ ! -s "$2" ]' _ "$d" "$NATIVE_LOG"

# 7. The macOS override merges with compose.yaml (needs the docker CLI only).
if command -v docker >/dev/null 2>&1 && docker compose version >/dev/null 2>&1; then
  d=$(fresh_copy compose-config)
  mkdir -p "$d/secrets" "$d/state" && : > "$d/secrets/ts-authkey" && : > "$d/secrets/cf-tunnel-token" && : > "$d/state/lock.unused"
  cp "$d/.env.example" "$d/.env"
  cfg=$(cd "$d" && COMPOSE_FILE=compose.yaml:compose.macos.yaml COMPOSE_PROFILES=tailscale,cloudflare \
    docker compose config --format json 2>&1)
  rc=$?
  OUT=$cfg
  check "compose: macOS override is valid" [ "$rc" -eq 0 ]
  check "compose: no service uses host networking" sh -c '! printf "%s" "$1" | grep -q "\"network_mode\": \"host\""' _ "$cfg"
  check "compose: gateway published on 127.0.0.1 only" sh -c 'printf "%s" "$1" | python3 -c "
import json, sys
p = json.load(sys.stdin)[\"services\"][\"gateway\"][\"ports\"]
sys.exit(0 if p and all(x[\"host_ip\"] == \"127.0.0.1\" for x in p) else 1)"' _ "$cfg"
  check "compose: gateway listens on all addresses inside its container" sh -c 'printf "%s" "$1" | grep -q "\"GATEWAY_HOST\": \"0.0.0.0\""' _ "$cfg"
  check "compose: host.docker.internal is mapped" sh -c 'printf "%s" "$1" | grep -q "host.docker.internal=host-gateway"' _ "$cfg"
  # The .env that setup wrote on Linux must be one Compose accepts as it is.
  mkdir -p "$LINUX_DIR/secrets" "$LINUX_DIR/state"
  [ -e "$LINUX_DIR/secrets/cf-tunnel-token" ] || : > "$LINUX_DIR/secrets/cf-tunnel-token"
  [ -e "$LINUX_DIR/state/lock.unused" ] || : > "$LINUX_DIR/state/lock.unused"
  OUT=$(cd "$LINUX_DIR" && env -u COMPOSE_FILE -u COMPOSE_PROFILES docker compose config -q 2>&1)
  check "compose: Linux .env from setup is accepted" [ $? -eq 0 ]
else
  printf 'skip compose: docker compose is not available\n'
fi

OUT=$(cat "$HOST_LOG")
check "isolation: this machine's own services and Tailscale never called" [ -z "$OUT" ]

printf '\n%d passed, %d failed\n' "$PASS" "$FAIL"
[ "$FAIL" -eq 0 ]
