#!/usr/bin/env bash
# Tests for ./setup on Linux and macOS, run with: bash tests/setup_test.sh
#
# Each case runs setup with --yes and --dry-run or --no-start in a fresh
# temporary copy of the repository, against a stub OpenAI-compatible backend
# on a free local port. HOMECOOKED_OS selects the platform, so both platforms
# are tested on either machine. Nothing here calls a real model server or
# starts containers.

set -u

REPO=$(cd "$(dirname "$0")/.." && pwd)
WORK=$(mktemp -d "${TMPDIR:-/tmp}/homecooked-setup-test.XXXXXX")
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

# --- Stub backend -----------------------------------------------------------

cat > "$WORK/stub.py" <<'EOF'
import http.server, json, socket, sys

class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/v1/models":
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
  cp "$REPO/setup" "$REPO/compose.yaml" "$dir/"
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

printf '\n%d passed, %d failed\n' "$PASS" "$FAIL"
[ "$FAIL" -eq 0 ]
