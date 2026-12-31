import asyncio
import errno
import fcntl
import json
import os
import sys
from pathlib import Path

import pytest

from conftest import Caller, until
from homecooked_ai.endpoints import JsonBody
from homecooked_ai.errors import ApiError
from homecooked_ai.keys import KeyStore, hash_key

CHAT = "/v1/chat/completions"


def msg(model="m1", **extra):
    return {"model": model, "messages": [{"role": "user", "content": "SECRET-PROMPT"}], **extra}


async def test_health_needs_no_key(h):
    r = await h.client.get("/health")
    assert r.status_code == 200 and r.json() == {"status": "ok"}
    assert r.headers["x-request-id"].startswith("req_")


async def test_missing_and_bad_keys_get_401(h):
    r = await h.client.post(CHAT, json=msg())
    assert r.status_code == 401 and r.json()["error"]["code"] == "invalid_api_key"
    r = await h.client.post(CHAT, json=msg(), headers=h.auth("hck_wrong"))
    assert r.status_code == 401


async def test_chat_passes_body_through_and_returns_backend_response(h):
    key = h.key()
    body = msg(response_format={"type": "json_schema", "json_schema": {"name": "x", "schema": {}}},
               unknown_field={"kept": True})
    r = await h.client.post(CHAT, json=body, headers=h.auth(key))
    assert r.status_code == 200
    assert h.backend.received[-1] == body  # unchanged, unknown fields included
    assert r.json()["choices"][0]["message"]["content"] == "ok"
    assert "x-queue-wait-ms" in r.headers


async def test_logs_never_hold_content_or_keys(h):
    key = h.key()
    await h.client.post(CHAT, json=msg(), headers=h.auth(key))
    text = "\n".join(h.log_lines)
    assert "request" in text and "key=t" in text and "tokens_in=3" in text
    assert "SECRET-PROMPT" not in text and key not in text and '"ok"' not in text


async def test_streaming_is_relayed(h):
    key = h.key()
    r = await h.client.post(CHAT, json=msg(stream=True), headers=h.auth(key))
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/event-stream")
    assert "data: [DONE]" in r.text
    assert h.gw.scheduler.slots["backend"].running == 0


@pytest.mark.parametrize("method, path, logged", [
    ("GET", "/v1/models", "/v1/models"),
    ("GET", "/status", "/status"),
    ("POST", "/v1/jobs", "/v1/jobs"),
    ("GET", "/v1/jobs/SECRET-IN-PATH", "/v1/jobs/{id}"),
])
async def test_calls_with_a_bad_key_are_logged(h, method, path, logged):
    for headers in ({}, h.auth("hck_SECRET-KEY")):
        h.log_lines.clear()
        r = await h.client.request(method, path, json=msg(), headers=headers)
        assert r.status_code == 401
        [line] = h.log_lines
        assert f" request id={r.headers['x-request-id']} path={logged} status=401 " in line
        assert "key=" not in line and "SECRET" not in line


async def test_refused_jobs_are_logged(make):
    h = await make(max_queue=0)
    key = h.key()
    for body, status in ((msg(stream=True), 400), (msg("nope"), 404), (msg(), 503)):
        h.log_lines.clear()
        r = await h.client.post("/v1/jobs", json=body, headers=h.auth(key))
        assert r.status_code == status
        [line] = h.log_lines
        assert "path=/v1/jobs key=t" in line and f"status={status}" in line
        assert "SECRET" not in line and key not in line
    h.log_lines.clear()
    r = await h.client.get("/v1/jobs/SECRET-IN-PATH", headers=h.auth(key))
    assert r.status_code == 404
    [line] = h.log_lines
    assert "path=/v1/jobs/{id} key=t status=404" in line and "SECRET" not in line


async def test_successful_reads_are_not_logged(h):
    key = h.key()
    for path in ("/health", "/v1/models", "/status"):
        assert (await h.client.get(path, headers=h.auth(key))).status_code == 200
    r = await h.client.post("/v1/jobs", json=msg(), headers=h.auth(key))
    await h.client.get(r.headers["location"], headers=h.auth(key))
    assert [line.split()[2] for line in h.log_lines] == ["job"]


def sse(*events, end="\n\n") -> bytes:
    return "".join(f"data: {e if isinstance(e, str) else json.dumps(e)}{end}"
                   for e in events).encode()


CHAT_USAGE = {"choices": [], "usage": {"prompt_tokens": 42, "completion_tokens": 180}}
WORD = {"choices": [{"delta": {"content": 'SECRET-OUTPUT "usage": {'}}], "usage": None}
RESPONSE_DONE = {"type": "response.completed", "response": {
    "output": [{"text": "SECRET-OUTPUT"}], "usage": {"input_tokens": 42, "output_tokens": 180}}}


@pytest.mark.parametrize("path, stream", [
    (CHAT, sse(WORD, CHAT_USAGE, "[DONE]")),
    (CHAT, sse(WORD, CHAT_USAGE, "[DONE]", end="\r\n\r\n")),
    (CHAT, sse(CHAT_USAGE, WORD)),
    (CHAT, sse(WORD, CHAT_USAGE).rstrip()),  # ends without a newline
    ("/v1/responses", b"event: response.completed\n" + sse(RESPONSE_DONE)),
])
@pytest.mark.parametrize("size", [1, 7, 10_000])
async def test_streamed_token_counts_are_logged(h, path, stream, size):
    h.backend.stream = [stream[i:i + size] for i in range(0, len(stream), size)]
    r = await h.client.post(path, json=msg(input="x", stream=True), headers=h.auth(h.key()))
    assert r.content == stream  # relayed byte for byte
    assert "stream=true" in h.log_lines[-1]
    assert "tokens_in=42 tokens_out=180" in h.log_lines[-1]
    assert "SECRET" not in "\n".join(h.log_lines)


@pytest.mark.parametrize("stream", [
    sse(WORD, "[DONE]"),  # the backend reports no counts
    b'data: {"usage": {broken\n\n',
    b'data: {"usage": {"prompt_tokens": ' + b"[" * 100_000 + b"\n\n",
    b'data: {"usage": {"prompt_tokens": "SECRET", "completion_tokens": null}}\n\n',
    b'data: ["usage", {"usage": {}}]\n\n',
    b'data: {"usage": {"prompt_tokens": ' + b"9" * 4000 + b', "completion_tokens": -1}}\n\n',
    b'data: {"usage": {"prompt_tokens": 1000000000001, "completion_tokens": true}}\n\n',
    b"\xff\xfe not text",
])
async def test_streams_without_usable_token_counts_are_relayed(h, stream):
    h.backend.stream = [stream]
    r = await h.client.post(CHAT, json=msg(stream=True), headers=h.auth(h.key()))
    assert r.status_code == 200 and r.content == stream
    assert "tokens_" not in h.log_lines[-1] and "SECRET" not in h.log_lines[-1]


async def test_a_very_long_stream_event_is_relayed_but_not_kept(h):
    from homecooked_ai.usage import MAX_EVENT, StreamUsage
    piece = b"x" * (MAX_EVENT // 4)
    long = [b'data: {"usage": {}, "a": "', *[piece] * 6, b'"}\n\n']
    h.backend.stream = [*long, sse(CHAT_USAGE)]
    r = await h.client.post(CHAT, json=msg(stream=True), headers=h.auth(h.key()))
    assert r.content == b"".join(h.backend.stream)
    assert "tokens_in=42 tokens_out=180" in h.log_lines[-1]  # reads on after it
    usage = StreamUsage()
    for chunk in long[:-1]:
        usage.feed(chunk)
        assert usage.held <= MAX_EVENT


async def test_models_lists_backend_models_filtered_by_key(h):
    key = h.key(models=["m2"])
    r = await h.client.get("/v1/models", headers=h.auth(key))
    assert [m["id"] for m in r.json()["data"]] == ["m2"]
    assert r.json()["data"][0]["owned_by"] == "backend"


async def test_model_not_allowed_403_and_unknown_404(h):
    key = h.key(models=["m2"])
    r = await h.client.post(CHAT, json=msg("m1"), headers=h.auth(key))
    assert r.status_code == 403 and r.json()["error"]["code"] == "model_not_allowed"
    r = await h.client.post(CHAT, json=msg("nope"), headers=h.auth(key))
    assert r.status_code == 404 and r.json()["error"]["code"] == "model_not_found"


async def test_bad_json_and_missing_model_400(h):
    key = h.key()
    r = await h.client.post(CHAT, content=b"{not json", headers=h.auth(key))
    assert r.status_code == 400 and r.json()["error"]["code"] == "invalid_request"
    r = await h.client.post(CHAT, json={"messages": []}, headers=h.auth(key))
    assert r.status_code == 400 and r.json()["error"]["param"] == "model"


async def test_body_limit_413(make):
    h = await make(max_body_mb=1)
    key = h.key()
    big = msg(pad="x" * (1024 * 1024 + 10))
    r = await h.client.post(CHAT, json=big, headers=h.auth(key))
    assert r.status_code == 413 and r.json()["error"]["code"] == "request_too_large"


async def test_rate_limit_429_with_retry_after(h):
    key = h.key(rpm=2)
    for _ in range(2):
        assert (await h.client.post(CHAT, json=msg(), headers=h.auth(key))).status_code == 200
    r = await h.client.post(CHAT, json=msg(), headers=h.auth(key))
    assert r.status_code == 429 and int(r.headers["retry-after"]) >= 1


async def test_one_job_at_a_time_then_queue(h):
    key = h.key()
    h.backend.delay = 0.2
    rs = await asyncio.gather(*[h.client.post(CHAT, json=msg(), headers=h.auth(key))
                                for _ in range(3)])
    assert all(r.status_code == 200 for r in rs)
    assert h.backend.max_running == 1
    assert max(int(r.headers["x-queue-wait-ms"]) for r in rs) >= 300


async def test_priority_goes_first(h):
    low, high = h.key("low", priority=-1), h.key("high", priority=5)
    order = []
    h.backend.delay = 0.2

    async def call(key, tag, delay):
        await asyncio.sleep(delay)
        r = await h.client.post(CHAT, json=msg(), headers=h.auth(key))
        order.append(tag)
        return r

    await asyncio.gather(call(low, "first", 0), call(low, "low", 0.05), call(high, "high", 0.1))
    assert order == ["first", "high", "low"]


async def test_queue_full_and_timeout_503(make):
    h = await make(max_queue=1, max_wait=1)
    key = h.key()
    h.backend.delay = 1.5
    rs = await asyncio.gather(*[h.client.post(CHAT, json=msg(), headers=h.auth(key))
                                for _ in range(3)])
    codes = sorted((r.status_code, r.json().get("error", {}).get("code")) for r in rs)
    assert codes[0][0] == 200
    assert {c for s, c in codes[1:]} == {"queue_full", "queue_timeout"}
    assert all("retry-after" in r.headers for r in rs if r.status_code == 503)


async def test_backend_errors_pass_through(h):
    key = h.key()
    h.backend.fail_status = 400
    r = await h.client.post(CHAT, json=msg(), headers=h.auth(key))
    assert r.status_code == 400 and r.json()["error"]["code"] == "bad"


async def test_backend_down_502(make, tmp_path):
    h = await make(config={"backends": [{"name": "dead", "url": "http://127.0.0.1:9/v1"}],
                           "models": [{"name": "m1", "backend": "dead"}]})
    import httpx2
    h.gw.client = httpx2.AsyncClient()  # a real client, so the connection is refused
    key = h.key()
    r = await h.client.post(CHAT, json=msg(), headers=h.auth(key))
    assert r.status_code == 502 and r.json()["error"]["code"] == "backend_unavailable"


async def test_config_maps_names_aliases_and_recipes(make):
    h = await make(config={
        "backends": [{"name": "ollama", "url": "http://backend/v1"}],
        "models": [{"name": "vision", "backend": "ollama", "backend_model": "m1",
                    "aliases": ["v"]}],
        "recipes": [{"name": "colour", "model": "v", "system_prompt": "Say a colour.",
                     "schema": '{"type": "object"}'}],
    })
    key = h.key()
    r = await h.client.post(CHAT, json=msg("v"), headers=h.auth(key))
    assert r.status_code == 200 and h.backend.received[-1]["model"] == "m1"
    await h.client.post(CHAT, json=msg("colour"), headers=h.auth(key))
    sent = h.backend.received[-1]
    assert sent["messages"][0] == {"role": "system", "content": "Say a colour."}
    assert sent["response_format"]["json_schema"]["schema"] == {"type": "object"}
    ids = {m["id"] for m in (await h.client.get("/v1/models", headers=h.auth(key))).json()["data"]}
    assert ids == {"vision", "v", "colour"}  # m2 is hidden: the backend has [[models]]


async def test_status_shows_queue_and_backends(h):
    key = h.key()
    r = await h.client.get("/status", headers=h.auth(key))
    body = r.json()
    assert body["busy"] is False and body["queue"] == {"length": 0, "max": 32}
    assert body["backends"][0]["up"] is True
    assert body["lock"] == {"enabled": False, "held_elsewhere": False}


async def test_lock_file_held_elsewhere_makes_jobs_wait(make, tmp_path):
    lock = tmp_path / "gpu.lock"
    lock.touch()
    h = await make(lock_file=str(lock), max_wait=1)
    key = h.key()
    fd = os.open(lock, os.O_RDWR)
    fcntl.flock(fd, fcntl.LOCK_EX)
    try:
        st = (await h.client.get("/status", headers=h.auth(key))).json()
        assert st["lock"] == {"enabled": True, "held_elsewhere": True}
        r = await h.client.post(CHAT, json=msg(), headers=h.auth(key))
        assert r.status_code == 503 and r.json()["error"]["code"] == "queue_timeout"
        assert h.gw.scheduler.slots["backend"].running == 0
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)
    r = await h.client.post(CHAT, json=msg(), headers=h.auth(key))
    assert r.status_code == 200


async def test_lock_is_held_while_a_job_runs(make, tmp_path):
    lock = tmp_path / "gpu.lock"
    lock.touch()
    h = await make(lock_file=str(lock))
    key = h.key()
    h.backend.delay = 0.3
    task = asyncio.create_task(h.client.post(CHAT, json=msg(), headers=h.auth(key)))
    await asyncio.sleep(0.15)
    fd = os.open(lock, os.O_RDWR)
    try:
        with pytest.raises(BlockingIOError):
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert (await task).status_code == 200
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)  # free again
    finally:
        os.close(fd)


async def test_jobs_submit_and_collect_only_by_owner(h):
    key, other = h.key("a"), h.key("b")
    r = await h.client.post("/v1/jobs", json=msg(), headers=h.auth(key))
    assert r.status_code == 202 and r.headers["location"].startswith("/v1/jobs/job_")
    job_id = r.json()["id"]
    for _ in range(50):
        view = (await h.client.get(f"/v1/jobs/{job_id}", headers=h.auth(key))).json()
        if view["status"] in ("succeeded", "failed"):
            break
        await asyncio.sleep(0.02)
    assert view["status"] == "succeeded" and view["result"]["object"] == "chat.completion"
    r = await h.client.get(f"/v1/jobs/{job_id}", headers=h.auth(other))
    assert r.status_code == 404 and r.json()["error"]["code"] == "job_not_found"
    r = await h.client.post("/v1/jobs", json=msg(stream=True), headers=h.auth(key))
    assert r.status_code == 400


def nested(depth: int) -> bytes:
    return b'{"model": "m1", "messages": %s"SECRET-PROMPT"%s}' % (b"[" * depth, b"]" * depth)


@pytest.mark.parametrize("path", [CHAT, "/v1/responses", "/v1/jobs"])
async def test_body_nested_too_deeply_is_refused(h, path):
    r = await h.client.post(path, content=nested(100_000), headers=h.auth(h.key()))
    assert r.status_code == 400 and r.json()["error"]["code"] == "invalid_request"
    assert h.gw.memory.held == 0 and not h.gw.jobs
    assert h.gw.scheduler.slots["backend"].running == 0
    line, = h.log_lines
    assert f"path={path} key=t" in line and "status=400" in line and "SECRET" not in line


def test_body_just_shallow_enough_to_read_is_sent_or_refused():
    """Python may be able to read a level or two more than it can write."""
    low, high = 1, 100_000
    while high - low > 1:
        middle = (low + high) // 2
        try:
            json.loads(nested(middle))
            low = middle
        except RecursionError:
            high = middle
    for depth in range(max(1, low - 10), high + 10):
        try:
            assert JsonBody(nested(depth), "").encode("m1")
        except ApiError as e:
            assert e.status == 400


async def test_job_that_cannot_start_holds_nothing(make, tmp_path):
    h = await make(lock_file=str(tmp_path))  # a folder: it cannot be locked
    await h.client.post("/v1/jobs", json=msg(), headers=h.auth(h.key()))
    job, = h.gw.jobs.values()
    await until(lambda: job.task.done())
    assert job.status == "failed" and job.finished
    assert job.task.exception() is None  # its traceback would hold the request
    assert h.gw.memory.held == 0 and h.gw.scheduler.slots["backend"].running == 0


async def test_calls_work_when_the_log_cannot_be_written(h):
    class Full:
        def write(self, text):
            raise OSError(errno.ENOSPC, "no space")

        def flush(self):
            pass

    h.gw.log.stream = Full()
    auth = h.auth(h.key())
    for body in (msg(), msg(stream=True)):
        assert (await h.client.post(CHAT, json=body, headers=auth)).status_code == 200
    assert (await h.client.post(CHAT, json=msg("none"), headers=auth)).status_code == 404
    assert (await h.client.post("/v1/jobs", json=msg(), headers=auth)).status_code == 202


async def test_model_ids_that_are_not_text_are_left_out(h):
    h.backend.models = ["m1", ["a"], {"a": 1}, 5, None, "two\nlines", "m2"]
    await h.gw.poll_backends()
    r = await h.client.get("/v1/models", headers=h.auth(h.key()))
    assert [m["id"] for m in r.json()["data"]] == ["m1", "m2"]


async def test_health_check_reports_a_mistyped_address_once(make, caplog):
    h = await make({"backends": [{"name": "bad", "url": "http://localhost:port/v1"}]})
    for _ in range(3):
        await h.gw.poll_backends()
    record, = [r for r in caplog.records if r.name == "homecooked_ai"]
    assert record.exc_info


async def test_unknown_path_404(h):
    r = await h.client.get("/v1/nothing")
    assert r.status_code == 404 and r.json()["error"]["code"] == "not_found"


def test_keys_file_accepts_setup_format_and_sha256_prefix(tmp_path):
    path = tmp_path / "keys.json"
    key = "hck_" + "a" * 43
    path.write_text(json.dumps({"version": 1, "keys": [
        {"name": "setup", "sha256": hash_key(key), "prefix": key[:8], "models": ["*"],
         "rpm": 0, "priority": 0, "created": "2026-01-01T00:00:00Z"},
        {"name": "swap", "sha256": "sha256:" + hash_key("other")},
    ]}))
    store = KeyStore(str(path))
    assert store.lookup(key).name == "setup"
    assert store.lookup("other").name == "swap"
    assert store.lookup("nope") is None


def test_keys_cli_add_list_revoke(tmp_path, monkeypatch, capsys):
    from homecooked_ai.cli import main
    monkeypatch.setenv("KEYS_FILE", str(tmp_path / "keys.json"))
    assert main(["keys", "add", "laptop", "--models", "m1,m2", "--rpm", "30"]) == 0
    printed = capsys.readouterr().out
    key = printed.split()[-1]
    assert key.startswith("hck_") and len(key) == 47
    assert oct(os.stat(tmp_path / "keys.json").st_mode)[-3:] == "600"
    assert key not in (tmp_path / "keys.json").read_text()
    assert main(["keys", "add", "laptop"]) == 1
    main(["keys", "list"])
    listed = capsys.readouterr().out
    assert "laptop" in listed and key[:8] in listed and key not in listed
    assert main(["keys", "revoke", "laptop"]) == 0
    assert KeyStore(str(tmp_path / "keys.json")).lookup(key) is None


def test_bad_keys_file_keeps_last_valid_copy(tmp_path):
    path = tmp_path / "keys.json"
    store = KeyStore(str(path))
    key = store.add("a")
    assert store.lookup(key)
    path.write_text("{broken")
    assert store.lookup(key) is not None


async def test_backend_timeout_504(h):
    import httpx2

    def slow(request):
        if request.url.path.endswith("/models"):
            return httpx2.Response(200, json={"data": [{"id": "m1"}]})
        raise httpx2.ReadTimeout("timed out", request=request)

    h.gw.client = httpx2.AsyncClient(transport=httpx2.MockTransport(slow))
    key = h.key()
    r = await h.client.post(CHAT, json=msg(), headers=h.auth(key))
    assert r.status_code == 504 and r.json()["error"]["code"] == "backend_timeout"
    assert h.gw.scheduler.slots["backend"].running == 0


def test_env_file_sets_settings_like_compose(tmp_path, monkeypatch):
    from homecooked_ai.settings import Settings, load_env_file
    for name in ("GATEWAY_PORT", "BACKEND_URL", "LOCK_FILE", "LOG_FORMAT", "MAX_QUEUE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("LOG_FORMAT", "text")
    env = tmp_path / ".env"
    env.write_text(
        "# comment\n\n"
        "GATEWAY_PORT=9000\n"
        "export BACKEND_URL=\"http://127.0.0.1:1/v1\"\n"
        "LOCK_FILE=\n"
        "LOG_FORMAT='json'\n"
        "MAX_QUEUE = 7\n"
        "BACKEND_API_KEY=a=b$HOME\n"
    )
    monkeypatch.delenv("BACKEND_API_KEY", raising=False)
    load_env_file(str(env))
    s = Settings.from_env()
    assert s.port == 9000
    assert s.backend_url == "http://127.0.0.1:1/v1"
    assert s.lock_file == ""
    assert s.log_format == "json"  # the file wins, as in Compose
    assert s.max_queue == 7
    assert s.backend_api_key == "a=b$HOME"  # not expanded, split on the first =


@pytest.mark.parametrize("written, value", [
    # What `docker compose config` (v5.4.0) makes of the same lines.
    ("plain # note", "plain"), ("x  #two", "x"), ("has#hash", "has#hash"),
    ("#starts", "#starts"), (" # only", "# only"), ("   # only", "# only"), ("tab\t# note", "tab\t# note"),
    ('"quoted # kept" # note', "quoted # kept"), ("'single # kept' # note", "single # kept"),
    ('""', ""), ('"" # note', ""),
    (r'"a\"b" # note', 'a"b'), (r'"a\"b # c"', 'a"b # c'), (r'"a\\" # note', "a\\"),
    (r"'a\'b' # note", "a'b"), (r"'a\\'", r"a\\"), ("'a$HOME'", "a$HOME"),
])
def test_env_file_comments_after_values_are_dropped(tmp_path, monkeypatch, written, value):
    from homecooked_ai.settings import load_env_file
    monkeypatch.setenv("BACKEND_API_KEY", "")
    env = tmp_path / ".env"
    env.write_text(f"BACKEND_API_KEY={written}\n")
    load_env_file(str(env))
    assert os.environ["BACKEND_API_KEY"] == value


def test_env_file_rejects_bad_lines(tmp_path):
    from homecooked_ai.settings import load_env_file
    env = tmp_path / ".env"
    for bad in ("JUST_A_NAME\n", "BAD-NAME=1\n", "1X=1\n"):
        env.write_text(bad)
        with pytest.raises(ValueError, match=":1: expected KEY=VALUE"):
            load_env_file(str(env))


def test_cli_env_file_points_keys_at_the_file(tmp_path, monkeypatch, capsys):
    from homecooked_ai.cli import main
    monkeypatch.delenv("KEYS_FILE", raising=False)
    env = tmp_path / ".env"
    env.write_text(f"KEYS_FILE={tmp_path / 'k.json'}\n")
    assert main(["--env-file", str(env), "keys", "add", "mac"]) == 0
    assert (tmp_path / "k.json").exists()
    capsys.readouterr()
    assert main(["--env-file", str(tmp_path / "missing"), "keys", "list"]) == 1
    assert "error:" in capsys.readouterr().err


RESPONSES = "/v1/responses"


def resp_msg(model="m1", **extra):
    return {"model": model, "input": [{"role": "user", "content": [
        {"type": "input_text", "text": "SECRET-PROMPT"},
        {"type": "input_image", "image_url": "data:image/png;base64,SECRETIMAGE"}]}], **extra}


async def test_responses_passes_through_unchanged(h):
    key = h.key()
    body = resp_msg(text={"format": {"type": "json_schema", "name": "r", "schema": {}}},
                    store=False, unknown_field={"kept": True})
    r = await h.client.post(RESPONSES, json=body, headers=h.auth(key))
    assert r.status_code == 200
    assert h.backend.paths[-1] == "/v1/responses"
    assert h.backend.received[-1] == body
    assert r.json()["output"][0]["content"][0]["text"] == "ok"
    assert r.headers["x-request-id"].startswith("req_") and "x-queue-wait-ms" in r.headers
    line = h.log_lines[-1]
    assert "path=/v1/responses" in line and "tokens_in=5" in line and "tokens_out=2" in line
    joined = "\n".join(h.log_lines)
    assert "SECRET" not in joined and key not in joined


async def test_responses_streaming_is_relayed(h):
    key = h.key()
    r = await h.client.post(RESPONSES, json=resp_msg(stream=True), headers=h.auth(key))
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/event-stream")
    assert "event: response.output_text.delta" in r.text and "response.completed" in r.text


async def test_responses_shares_checks_with_chat(make):
    h = await make()
    key = h.key(models=["m1"])
    r = await h.client.post(RESPONSES, json=resp_msg())
    assert r.status_code == 401
    r = await h.client.post(RESPONSES, json=resp_msg("nope"), headers=h.auth(key))
    assert r.status_code == 404 and r.json()["error"]["code"] == "model_not_found"
    r = await h.client.post(RESPONSES, json=resp_msg("m2"), headers=h.auth(key))
    assert r.status_code == 403
    r = await h.client.post(RESPONSES, content=b"{", headers=h.auth(key))
    assert r.status_code == 400
    h.backend.fail_status = 422
    r = await h.client.post(RESPONSES, json=resp_msg(), headers=h.auth(key))
    assert r.status_code == 422 and r.json()["error"]["code"] == "bad"


async def test_responses_waits_in_the_same_queue_as_chat(make):
    h = await make(max_concurrency=1)
    key = h.key()
    h.backend.delay = 0.3
    await asyncio.gather(
        h.client.post(CHAT, json=msg(), headers=h.auth(key)),
        h.client.post(RESPONSES, json=resp_msg(), headers=h.auth(key)))
    assert h.backend.max_running == 1


async def test_responses_recipe_uses_instructions_and_text_format(make):
    h = await make(config={
        "backends": [{"name": "ollama", "url": "http://backend/v1"}],
        "models": [{"name": "v", "backend": "ollama", "backend_model": "m1"}],
        "recipes": [{"name": "colour", "model": "v", "system_prompt": "Say a colour.",
                     "schema": '{"type": "object"}'}]})
    key = h.key()
    r = await h.client.post(RESPONSES, json=resp_msg("colour", instructions="Be brief.",
                                                     text={"verbosity": "low"}),
                            headers=h.auth(key))
    assert r.status_code == 200
    sent = h.backend.received[-1]
    assert sent["model"] == "m1"
    assert sent["instructions"] == "Say a colour.\n\nBe brief."
    assert sent["text"] == {"verbosity": "low", "format": {
        "type": "json_schema", "name": "colour", "schema": {"type": "object"}, "strict": True}}
    assert "messages" not in sent and "response_format" not in sent



APP = "https://receipts.example.com"
PREFLIGHT = {"origin": APP, "access-control-request-method": "POST",
             "access-control-request-headers": "authorization, content-type"}


async def test_no_cors_headers_by_default(h):
    key = h.key()
    r = await h.client.post(CHAT, json=msg(), headers={**h.auth(key), "origin": APP})
    assert r.status_code == 200 and "access-control-allow-origin" not in r.headers
    r = await h.client.options(CHAT, headers=PREFLIGHT)
    assert "access-control-allow-origin" not in r.headers


async def test_cors_allows_listed_origins_only(make):
    h = await make(cors_origins=(APP,))
    key = h.key()
    r = await h.client.options(CHAT, headers=PREFLIGHT)
    assert r.status_code == 200
    assert r.headers["access-control-allow-origin"] == APP
    assert "authorization" in r.headers["access-control-allow-headers"].lower()
    assert "access-control-allow-credentials" not in r.headers
    r = await h.client.post(CHAT, json=msg(), headers={**h.auth(key), "origin": APP})
    assert r.status_code == 200 and r.headers["access-control-allow-origin"] == APP
    assert "x-request-id" in r.headers["access-control-expose-headers"].lower()
    # A page elsewhere gets no permission, so its browser blocks the call.
    r = await h.client.options(CHAT, headers={**PREFLIGHT, "origin": "https://evil.example.com"})
    assert r.status_code == 400 and "access-control-allow-origin" not in r.headers
    r = await h.client.post(CHAT, json=msg(), headers={**h.auth(key),
                                                       "origin": "https://evil.example.com"})
    assert "access-control-allow-origin" not in r.headers
    # The key is still required: CORS only decides what browsers may read.
    r = await h.client.post(CHAT, json=msg(), headers={"origin": APP})
    assert r.status_code == 401 and r.headers["access-control-allow-origin"] == APP


def test_cors_origins_setting_is_checked(monkeypatch):
    from homecooked_ai.settings import Settings
    monkeypatch.setenv("CORS_ORIGINS", " https://A.example.com/ , http://127.0.0.1:3000 ")
    assert Settings.from_env().cors_origins == ("https://a.example.com", "http://127.0.0.1:3000")
    for bad in ("*", "https://*.ts.net", "a.example.com", "https://a.example.com/path",
                "ftp://a.example.com"):
        monkeypatch.setenv("CORS_ORIGINS", bad)
        with pytest.raises(ValueError, match="CORS_ORIGINS"):
            Settings.from_env()


def test_cli_reports_a_bad_setting(monkeypatch, capsys):
    from homecooked_ai.cli import main
    monkeypatch.setenv("CORS_ORIGINS", "*")
    assert main(["keys", "list"]) == 1
    assert "bad setting" in capsys.readouterr().err


# --- Callers that disconnect ------------------------------------------------

PATHS = [CHAT, "/v1/responses"]


def slot(h):
    return h.gw.scheduler.slots["backend"]


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("path", PATHS)
async def test_caller_that_leaves_the_queue_loses_its_place(h, path, stream):
    key = h.key()
    first = Caller(h, CHAT, key, msg(delay=0.3, tag="first"))
    await until(lambda: h.backend.running == 1)
    leaver = Caller(h, path, key, msg(input="x", stream=stream, tag="leaver"))
    await until(lambda: slot(h).waiting == 1)
    behind = Caller(h, CHAT, key, msg(tag="behind"))
    await until(lambda: slot(h).waiting == 2)
    leaver.leave()
    await until(lambda: slot(h).waiting == 1)
    await asyncio.wait_for(leaver.task, 1)
    assert h.backend.running == 1  # it left before the first job finished
    await asyncio.wait_for(asyncio.gather(first.task, behind.task), 2)
    assert (first.status, behind.status) == (200, 200)
    assert [b["tag"] for b in h.backend.received] == ["first", "behind"]
    assert slot(h).running == 0
    assert any(f"path={path}" in line and "status=499" in line for line in h.log_lines)


@pytest.mark.parametrize("stream", [False, True])
async def test_caller_that_leaves_while_waiting_for_the_lock(make, tmp_path, stream):
    lock = tmp_path / "gpu.lock"
    lock.touch()
    h = await make(lock_file=str(lock))
    fd = os.open(lock, os.O_RDWR)
    fcntl.flock(fd, fcntl.LOCK_EX)
    try:
        leaver = Caller(h, CHAT, h.key(), msg(stream=stream))
        await until(lambda: slot(h).running == 1)
        leaver.leave()
        await asyncio.wait_for(leaver.task, 1)
        assert slot(h).running == 0
    finally:
        os.close(fd)
    await asyncio.sleep(0.4)  # longer than the gateway's 0.25 s between tries
    assert h.backend.received == []
    assert not h.gw.lock.held_elsewhere() and h.gw.lock._holders == 0


@pytest.mark.parametrize("stream", [False, True])
async def test_caller_that_leaves_while_running_frees_the_slot(make, tmp_path, stream):
    lock = tmp_path / "gpu.lock"
    lock.touch()
    h = await make(lock_file=str(lock))
    key = h.key()
    leaver = Caller(h, CHAT, key, msg(delay=30, stream=stream))
    await until(lambda: h.backend.running == 1)
    leaver.leave()
    await until(lambda: h.backend.running == 0)  # the backend request is closed
    await asyncio.wait_for(leaver.task, 1)
    assert slot(h).running == 0 and h.gw.lock._holders == 0
    r = await h.client.post(CHAT, json=msg(), headers=h.auth(key))
    assert r.status_code == 200
    assert "SECRET-PROMPT" not in "\n".join(h.log_lines)


@pytest.mark.parametrize("path", PATHS)
@pytest.mark.parametrize("stall", ["http.response.start", "http.response.body"])
async def test_stream_is_cleaned_up_once_if_the_caller_has_already_left(
        make, tmp_path, monkeypatch, path, stall):
    """The caller leaves just as the backend answers, so the disconnection is
    already pending when the streaming response starts. Stalled at its start,
    the response is cancelled before the first chunk is asked for."""
    lock = tmp_path / "gpu.lock"
    lock.touch()
    h = await make(lock_file=str(lock))
    key = h.key()
    send, answers = h.gw.send, []

    async def send_then_leave(p):
        answers.append(await send(p))
        leaver.leave()
        return answers[-1]

    monkeypatch.setattr(h.gw, "send", send_then_leave)
    leaver = Caller(h, path, key, msg(input="x", stream=True), stall=stall)
    await asyncio.wait_for(leaver.task, 2)
    assert leaver.status == 200  # the response had started: this is the case meant
    # Exactly zero: a second clean-up would take them below it.
    assert slot(h).running == 0 and h.gw.lock._holders == 0
    assert not h.gw.lock.held_elsewhere()
    assert answers[0].is_closed
    assert sum("stream=true" in line for line in h.log_lines) == 1
    assert h.gw.memory.held == 0

    monkeypatch.undo()
    r = await asyncio.wait_for(h.client.post(CHAT, json=msg(), headers=h.auth(key)), 2)
    assert r.status_code == 200


async def test_job_survives_its_submitter_leaving(h):
    key = h.key()
    submitter = Caller(h, "/v1/jobs", key, msg(delay=0.1))
    await until(lambda: h.backend.running == 1)
    submitter.leave()
    await asyncio.wait_for(submitter.task, 1)
    assert submitter.status == 202
    job, = h.gw.jobs.values()
    await until(lambda: job.finished is not None)
    assert job.status == "succeeded" and slot(h).running == 0


# --- Memory held by request bodies -------------------------------------------

MIB = 1024 * 1024


def send_in_pieces(caller, h, pieces, last=True):
    """Have this caller send its body as `pieces` of 1 KiB, and without `last`
    never finish it. Returns the bytes held by the gateway as each is read.
    Call it before the caller's task has started."""
    held = []

    class Messages(list):
        refs = []  # how many references the first piece has, as each is read

        def count_refs(self):
            return sys.getrefcount(self.first)

        def pop(self, *a):
            held.append(h.gw.memory.held)
            self.refs.append(self.count_refs())
            return super().pop(*a)

    messages = Messages({"type": "http.request", "body": bytes(bytearray(1024)),
                         "more_body": True} for _ in range(pieces))
    messages.first = messages[-1]["body"]  # they are taken from the end
    if last:
        messages[0]["more_body"] = False
    caller._messages = messages
    return held


async def test_large_bodies_are_refused_beyond_the_shared_limit(make):
    h = await make(max_body_mb=1, max_held_mb=2)
    key = h.key()
    h.backend.delay = 0.3
    big = msg(pad="x" * (MIB - 1000))
    rs = await asyncio.gather(*[h.client.post(CHAT, json=big, headers=h.auth(key))
                                for _ in range(5)])
    assert sorted(r.status_code for r in rs) == [200, 200, 503, 503, 503]
    for r in rs:
        if r.status_code == 503:
            assert r.json()["error"]["code"] == "queue_full" and "retry-after" in r.headers
    assert h.gw.memory.held == 0
    assert (await h.client.post(CHAT, json=big, headers=h.auth(key))).status_code == 200


async def test_body_without_a_declared_length_is_counted_as_it_arrives(make):
    h = await make(max_body_mb=1, max_held_mb=1)
    key = h.key()
    first = Caller(h, CHAT, key, msg(delay=0.3, pad="x" * (MIB // 2)))
    await until(lambda: h.backend.running == 1)
    assert MIB // 2 < h.gw.memory.held < MIB

    async def chunks():
        for _ in range(6):
            yield b" " * (MIB // 10)
        yield json.dumps(msg()).encode()

    r = await h.client.post(CHAT, content=chunks(), headers=h.auth(key))
    assert r.status_code == 503 and r.json()["error"]["code"] == "queue_full"
    await asyncio.wait_for(first.task, 2)
    assert first.status == 200 and h.gw.memory.held == 0
    r = await h.client.post(CHAT, content=chunks(), headers=h.auth(key))
    assert r.status_code == 200


async def test_full_queue_and_spent_rate_read_the_body_but_keep_none(make):
    h = await make(max_queue=1)
    key, limited = h.key(), h.key("limited", rpm=1)
    assert (await h.client.post(CHAT, json=msg(), headers=h.auth(limited))).status_code == 200
    over = Caller(h, CHAT, limited, msg())
    held = send_in_pieces(over, h, 5)
    await asyncio.wait_for(over.task, 1)
    assert over.status == 429 and held == [0] * 5

    running = Caller(h, CHAT, key, msg(delay=0.3))
    await until(lambda: h.backend.running == 1)
    waiting = Caller(h, CHAT, key, msg())
    await until(lambda: slot(h).waiting == 1)
    before = h.gw.memory.held
    for path in (CHAT, "/v1/jobs"):
        late = Caller(h, path, key, msg())
        held = send_in_pieces(late, h, 5)
        await asyncio.wait_for(late.task, 1)
        assert late.status == 503 and held == [before] * 5
    await asyncio.wait_for(asyncio.gather(running.task, waiting.task), 2)
    assert (running.status, waiting.status) == (200, 200)


async def test_body_refused_part_way_is_let_go_and_read_to_its_end(make):
    h = await make(max_body_mb=1, max_held_mb=1)
    key = h.key()
    first = Caller(h, CHAT, key, msg(delay=0.3, pad="x" * (MIB - 3000)))
    await until(lambda: h.backend.running == 1)
    before = h.gw.memory.held
    late = Caller(h, CHAT, key, msg())
    held = send_in_pieces(late, h, 10)
    messages = late._messages
    await asyncio.wait_for(late.task, 1)
    assert late.status == 503 and len(held) == 10
    assert max(held) > before and held[-1] == before
    # Let go in fact, not only in the count: only this test still has the first piece.
    assert messages.refs[-1] == messages.count_refs()
    await asyncio.wait_for(first.task, 2)
    assert first.status == 200 and h.gw.memory.held == 0


async def test_reading_a_refused_body_ends(make, monkeypatch):
    monkeypatch.setattr("homecooked_ai.app.DISCARD_SECONDS", 0.1)
    h = await make(max_body_mb=1)
    key = h.key(rpm=1)
    assert (await h.client.post(CHAT, json=msg(), headers=h.auth(key))).status_code == 200
    stalled = Caller(h, CHAT, key, msg())
    send_in_pieces(stalled, h, 3, last=False)
    await asyncio.wait_for(stalled.task, 1)
    assert stalled.status == 429

    monkeypatch.setattr("homecooked_ai.app.DISCARD_SECONDS", 30)
    endless = Caller(h, CHAT, key, msg())
    held = send_in_pieces(endless, h, 3000)
    await asyncio.wait_for(endless.task, 1)
    assert endless.status == 429 and len(held) == 1025

    for path in (CHAT, "/v1/jobs"):
        leaver = Caller(h, path, key, msg())
        send_in_pieces(leaver, h, 3, last=False)
        leaver.leave()
        await asyncio.wait_for(leaver.task, 1)
        assert f"path={path} " in h.log_lines[-1] and "status=499" in h.log_lines[-1]


async def test_refused_requests_do_not_use_up_the_rate(h):
    key = h.key(models=["m1"], rpm=1)
    r = await h.client.post(CHAT, json=msg("m2"), headers=h.auth(key))
    assert r.status_code == 403
    assert (await h.client.post(CHAT, json=msg(), headers=h.auth(key))).status_code == 200


async def test_full_queue_of_one_backend_leaves_an_idle_one_open(make):
    h = await make(max_queue=0, config={
        "backends": [{"name": "a", "url": "http://backend/v1"},
                     {"name": "b", "url": "http://backend/v1"}],
        "models": [{"name": "m1", "backend": "a"}, {"name": "m2", "backend": "b"}]})
    key = h.key()
    running = Caller(h, CHAT, key, msg("m1", delay=0.3))
    await until(lambda: h.backend.running == 1)
    assert (await h.client.post(CHAT, json=msg("m1"), headers=h.auth(key))).status_code == 503
    assert (await h.client.post(CHAT, json=msg("m2"), headers=h.auth(key))).status_code == 200
    await asyncio.wait_for(running.task, 2)


async def test_every_ending_gives_its_memory_back(make):
    h = await make(max_queue=1, max_wait=1)
    key = h.key()

    async def ending(path, body, status):
        r = await h.client.post(path, json=body, headers=h.auth(key))
        assert r.status_code == status, r.text
        assert h.gw.memory.held == 0

    await ending(CHAT, msg(), 200)
    await ending(CHAT, msg(stream=True), 200)
    await ending(CHAT, {"messages": []}, 400)
    await ending(CHAT, msg("nope"), 404)
    await ending("/v1/jobs", msg(stream=True), 400)
    h.backend.fail_status = 400
    await ending(CHAT, msg(), 400)
    h.backend.fail_status = None

    leaver = Caller(h, CHAT, key, msg(delay=30))
    await until(lambda: h.backend.running == 1)
    held = h.gw.memory.held
    assert held > 0
    r = await h.client.post(CHAT, json=msg(), headers=h.auth(key))
    assert r.json()["error"]["code"] == "queue_timeout" and h.gw.memory.held == held
    leaver.leave()
    await asyncio.wait_for(leaver.task, 1)
    assert h.gw.memory.held == 0

    r = await h.client.post("/v1/jobs", json=msg(delay=0.1), headers=h.auth(key))
    assert r.status_code == 202 and h.gw.memory.held > 0
    await until(lambda: all(j.finished for j in h.gw.jobs.values()))
    await until(lambda: h.gw.memory.held == 0)


def test_held_limit_must_fit_one_body(monkeypatch):
    from homecooked_ai.settings import Settings
    monkeypatch.setenv("MAX_HELD_MB", "")
    assert Settings.from_env().max_held_mb == 256
    monkeypatch.setenv("MAX_BODY_MB", "300")
    assert Settings.from_env().max_held_mb == 300
    monkeypatch.delenv("MAX_HELD_MB")
    assert Settings.from_env().max_held_mb == 300
    monkeypatch.setenv("MAX_HELD_MB", "256")
    with pytest.raises(ValueError, match="MAX_HELD_MB"):
        Settings.from_env()


def test_run_limit_setting(monkeypatch):
    from homecooked_ai.settings import Settings
    for name in ("MAX_RUN_SECONDS", "BACKEND_TIMEOUT_SECONDS"):
        monkeypatch.delenv(name, raising=False)
    assert Settings.from_env().max_run == 1800  # an .env from before the setting
    monkeypatch.setenv("MAX_RUN_SECONDS", "")
    assert Settings.from_env().max_run == 1800
    # Whoever allowed a longer silence keeps it.
    monkeypatch.setenv("BACKEND_TIMEOUT_SECONDS", "3600")
    assert Settings.from_env().max_run == 3600
    monkeypatch.setenv("MAX_RUN_SECONDS", "60")
    assert Settings.from_env().max_run == 60
    monkeypatch.setenv("MAX_RUN_SECONDS", "0")
    with pytest.raises(ValueError, match="MAX_RUN_SECONDS"):
        Settings.from_env()


def test_new_install_can_raise_one_limit_alone(monkeypatch):
    """setup copies .env.example to .env, so a number there would be a setting."""
    from homecooked_ai.settings import Settings, load_env_file
    monkeypatch.setattr(os, "environ", os.environ.copy())
    load_env_file(str(Path(__file__).parents[2] / ".env.example"))
    assert Settings.from_env().max_held_mb == 256
    os.environ["MAX_BODY_MB"] = "300"
    assert Settings.from_env().max_held_mb == 300
    os.environ["BACKEND_TIMEOUT_SECONDS"] = "3600"
    assert Settings.from_env().max_run == 3600


class Trickler(Caller):
    """Once its messages are sent, it goes on sending one byte at a time."""

    async def _receive(self) -> dict:
        if self._messages:
            return self._messages.pop()
        await asyncio.sleep(0.02)
        return {"type": "http.request", "body": b" ", "more_body": True}


@pytest.mark.parametrize("path", [CHAT, "/v1/jobs"])
@pytest.mark.parametrize("sender, idle, overall", [(Caller, 0.3, 30), (Trickler, 30, 0.3)])
async def test_upload_that_does_not_end_gives_up_its_share(
        make, monkeypatch, path, sender, idle, overall):
    monkeypatch.setattr("homecooked_ai.app.UPLOAD_IDLE_SECONDS", idle, raising=False)
    monkeypatch.setattr("homecooked_ai.app.UPLOAD_SECONDS", overall, raising=False)
    h = await make(max_body_mb=1, max_held_mb=1)
    key = h.key()
    slow = sender(h, path, key, msg())
    send_in_pieces(slow, h, 1023, last=False)
    await until(lambda: h.gw.memory.held >= 1023 * 1024)
    other = msg(pad="x" * 2000)
    assert (await h.client.post(CHAT, json=other, headers=h.auth(key))).status_code == 503
    await asyncio.wait_for(slow.task, 2)
    assert slow.status == 408 and h.gw.memory.held == 0
    assert f"path={path}" in h.log_lines[-1] and "status=408" in h.log_lines[-1]
    assert (await h.client.post(CHAT, json=other, headers=h.auth(key))).status_code == 200


async def test_slow_upload_is_told_why_and_a_steady_one_is_served(h, monkeypatch):
    monkeypatch.setattr("homecooked_ai.app.UPLOAD_IDLE_SECONDS", 0.2, raising=False)
    key = h.key()

    async def stalled():
        yield b'{"model": '
        await asyncio.sleep(1)
        yield b'"m1"}'

    r = await h.client.post(CHAT, content=stalled(), headers=h.auth(key))
    assert r.status_code == 408 and r.json()["error"]["code"] == "upload_timeout"
    assert r.headers["connection"] == "close"  # the rest of the body is not read

    async def steady():  # longer than the idle limit in all, but never idle for so long
        for byte in json.dumps(msg()).encode().split(b" "):
            yield byte
            await asyncio.sleep(0.05)

    r = await h.client.post(CHAT, content=steady(), headers=h.auth(key))
    assert r.status_code == 200


@pytest.mark.parametrize("pad", ['"' + "\u00e9" * 200_000 + '"',
                                 "[" + ",".join(["9E15"] * 80_000) + "]"])
async def test_body_that_grows_when_encoded_must_fit_too(make, pad):
    h = await make(max_body_mb=1, max_held_mb=2)
    key, once = h.key(), h.key("once", rpm=1)
    raw = ('{"model": "m1", "pad": ' + pad + "}").encode()
    first = Caller(h, CHAT, key, msg(delay=0.3, pad="x" * (MIB - 3000)))
    await until(lambda: h.backend.running == 1)
    before = h.gw.memory.held
    assert before + len(raw) < 2 * MIB  # it fits as sent, but not as encoded
    r = await h.client.post(CHAT, content=raw, headers=h.auth(once))
    assert r.status_code == 503 and r.json()["error"]["code"] == "queue_full"
    assert "retry-after" in r.headers and h.gw.memory.held == before
    await asyncio.wait_for(first.task, 2)
    # The refusal did not use up the rate, and the backend gets the same content.
    assert (await h.client.post(CHAT, content=raw, headers=h.auth(once))).status_code == 200
    assert h.backend.received[-1]["pad"] == json.loads(pad) and h.gw.memory.held == 0


async def test_body_that_can_never_fit_once_encoded_gets_413(make):
    h = await make(max_body_mb=1, max_held_mb=1)
    raw = ('{"model": "m1", "pad": "' + "\u00e9" * 200_000 + '"}').encode()
    r = await h.client.post(CHAT, content=raw, headers=h.auth(h.key()))
    assert r.status_code == 413 and r.json()["error"]["code"] == "request_too_large"
    assert "retry-after" not in r.headers and h.gw.memory.held == 0


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("cancels", [1, 2])
async def test_request_cancelled_as_it_gets_its_turn_gives_it_back(
        make, tmp_path, stream, cancels):
    h = await make(lock_file=str(tmp_path / "lock"))
    key = h.key()
    for steps in range(30):  # cancel it at each point around being given the slot
        await h.gw.scheduler.acquire("backend", 0, 1)
        caller = Caller(h, CHAT, key, msg(stream=stream, delay=0.2))
        await until(lambda: slot(h).waiting == 1)
        h.gw.scheduler.release("backend")
        for _ in range(steps):
            await asyncio.sleep(0)
        for _ in range(cancels):
            caller.task.cancel()
            await asyncio.sleep(0)
        await asyncio.wait({caller.task}, timeout=2)
        assert caller.task.cancelled(), steps
        assert (slot(h).running, h.gw.lock._holders, h.gw.memory.held) == (0, 0, 0), steps


async def test_request_cancelled_as_the_backend_answers_closes_the_answer(h, monkeypatch):
    closed = []

    class Answer:
        async def aclose(self):
            closed.append(self)

    async def answers_all_the_same(p):
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            return Answer()

    monkeypatch.setattr(h.gw, "send", answers_all_the_same)
    caller = Caller(h, CHAT, h.key(), msg(stream=True))
    await until(lambda: slot(h).running == 1)
    caller.task.cancel()
    await asyncio.wait({caller.task}, timeout=2)
    assert caller.task.cancelled() and len(closed) == 1
    assert slot(h).running == 0 and h.gw.memory.held == 0
