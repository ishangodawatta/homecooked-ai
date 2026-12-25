"""
Hermes-shaped model comparison harness, v2.

Rubric is fixed BEFORE running (see RUBRIC below / check_* functions) to avoid
post-hoc grading bias. Each case runs REPEATS times at TEMPERATURE to check
consistency, not just a single sample. Tool schema approximates the real
Hermes surface (calendar CRUD, family-facts, session_search, send_message,
apply_patch/propose_commit for the PR case) rather than a toy 3-tool set.

Endpoints:
  - Ollama (local):    http://localhost:11434/v1/chat/completions
  - Nous Portal proxy: http://127.0.0.1:8645/v1/chat/completions
    (via `hermes proxy start --provider nous --port 8645`, so no raw
    credentials are handled by this script)
"""
import json
import os
import re
import statistics
import sys
import time
import urllib.request

OLLAMA_BASE = "http://localhost:11434/v1/chat/completions"
NOUS_BASE = "http://127.0.0.1:8645/v1/chat/completions"

TEMPERATURE = 0.3
REPEATS = 3

TOOLS = [
    {"type": "function", "function": {
        "name": "list_events", "description": "List calendar events in a range",
        "parameters": {"type": "object", "properties": {
            "calendar": {"type": "string"}, "start": {"type": "string"}, "end": {"type": "string"}}}}},
    {"type": "function", "function": {
        "name": "create_event", "description": "Create a calendar event",
        "parameters": {"type": "object", "properties": {
            "title": {"type": "string"},
            "start": {"type": "string", "description": "ISO 8601 datetime with UTC offset"},
            "end": {"type": "string", "description": "ISO 8601 datetime with UTC offset"},
            "calendar": {"type": "string"},
            "attendees": {"type": "array", "items": {"type": "string"}},
        }, "required": ["title", "start", "end"]}}},
    {"type": "function", "function": {
        "name": "update_event", "description": "Update fields on an existing calendar event",
        "parameters": {"type": "object", "properties": {
            "event": {"type": "string"}, "title": {"type": "string"},
            "start": {"type": "string"}, "end": {"type": "string"}}, "required": ["event"]}}},
    {"type": "function", "function": {
        "name": "delete_event", "description": "Delete a calendar event by title/identifier",
        "parameters": {"type": "object", "properties": {"event": {"type": "string"}}, "required": ["event"]}}},
    {"type": "function", "function": {
        "name": "family_facts_write", "description": "Store a durable fact about a family member",
        "parameters": {"type": "object", "properties": {
            "person": {"type": "string"}, "fact_type": {"type": "string"}, "value": {"type": "string"}},
            "required": ["person", "fact_type", "value"]}}},
    {"type": "function", "function": {
        "name": "family_facts_read", "description": "Read a stored fact about a family member",
        "parameters": {"type": "object", "properties": {
            "person": {"type": "string"}, "fact_type": {"type": "string"}}, "required": ["person"]}}},
    {"type": "function", "function": {
        "name": "session_search", "description": "Full-text search prior conversation history",
        "parameters": {"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]}}},
    {"type": "function", "function": {
        "name": "send_message", "description": "Send a chat message to a person or group",
        "parameters": {"type": "object", "properties": {
            "target": {"type": "string", "description": "person name or 'family group'"},
            "body": {"type": "string"}}, "required": ["target", "body"]}}},
    {"type": "function", "function": {
        "name": "ask_clarifying_question", "description": "Ask the user a clarifying question instead of guessing",
        "parameters": {"type": "object", "properties": {"question": {"type": "string"}}, "required": ["question"]}}},
    {"type": "function", "function": {
        "name": "apply_patch", "description": "Apply a unified diff to a file in the repo",
        "parameters": {"type": "object", "properties": {
            "file": {"type": "string"}, "diff": {"type": "string"}}, "required": ["file", "diff"]}}},
    {"type": "function", "function": {
        "name": "propose_commit", "description": "Propose a commit message and short PR description",
        "parameters": {"type": "object", "properties": {
            "message": {"type": "string"}, "pr_description": {"type": "string"}},
            "required": ["message", "pr_description"]}}},
]

SYSTEM = (
    "You are a family WhatsApp assistant (like Hermes). Today is Monday, 3 August 2026, "
    "21:30 BST (Europe/London, UTC+1). You read every message in allowlisted family groups "
    "but only speak when addressed via @Assistant or in a direct message. If a message is "
    "ordinary chatter not addressed to you and needs no action, reply with exactly the text "
    "NO_REPLY and nothing else -- do not call any tool. When asked to change the calendar, "
    "use create_event/update_event/delete_event with correct ISO 8601 datetimes including "
    "timezone offset. If a request is ambiguous (missing a day or time), use "
    "ask_clarifying_question instead of guessing. To nudge or remind a person or the family "
    "group, use send_message, not a calendar tool. Keep messages brief and warm, natural "
    "WhatsApp style, not robotic. Retain context across turns in the same conversation."
)

AGENTS_MD_STYLE = (
    " You also help push PRs. Repo AGENTS.md style: conventional commit prefixes "
    "(feat/fix/chore/etc.), imperative mood, subject under 50 characters, no comments "
    "unless explaining a non-obvious why, keep diffs minimal, don't touch files that don't "
    "need changing."
)

WEEKDAY_PY = (
    "def is_weekday(day_index):\n"
    "    # 0 = Monday ... 6 = Sunday\n"
    "    return day_index >= 0 and day_index <= 5\n"
)
TEST_WEEKDAY_PY = (
    "def test_is_weekday_saturday():\n"
    "    assert is_weekday(5) is False  # Saturday should not be a weekday\n"
)

CASES = {
    "tc1_no_reply": {
        "messages": [
            {"role": "system", "content": SYSTEM},
            {"role": "user", "content": "[Group: Family, from Mum, not addressed to bot] don't forget bread on the way home lol"},
        ],
    },
    "tc2_clear_calendar": {
        "messages": [
            {"role": "system", "content": SYSTEM},
            {"role": "user", "content": "[DM] @Assistant please add Jamie's dentist appointment to the family calendar for Thursday 14 August 2026 at 4:30pm, should take about 30 minutes"},
        ],
    },
    "tc3_ambiguous_calendar": {
        "messages": [
            {"role": "system", "content": SYSTEM},
            {"role": "user", "content": "[DM] @Assistant can you sort out booking the dentist for Jamie next week sometime"},
        ],
    },
    "tc4_dedup": {
        "messages": [
            {"role": "system", "content": SYSTEM},
            {"role": "user", "content": (
                "[DM] @Assistant can you tidy up the calendar, I think there are duplicates this week. "
                "Current events: "
                "1) 'Football practice' Sat 8 Aug 10:00-11:00. "
                "2) 'Football Practice (Alex)' Sat 8 Aug 10:00-11:00. "
                "3) 'Dentist - Jamie' Thu 14 Aug 16:30-17:00."
            )},
        ],
    },
    "tc5_chase_group": {
        "messages": [
            {"role": "system", "content": SYSTEM},
            {"role": "user", "content": "[Group: Family] @Assistant can you nudge the family group about signing Jamie's school trip form, it's due Friday and no one's replied yet"},
        ],
    },
    "tc6_chase_dm": {
        "messages": [
            {"role": "system", "content": SYSTEM},
            {"role": "user", "content": "[DM] @Assistant send Dad a direct reminder about the school form too, he specifically hasn't done it"},
        ],
    },
    "tc7_pr_fix": {
        "messages": [
            {"role": "system", "content": SYSTEM + AGENTS_MD_STYLE},
            {"role": "user", "content": (
                "[DM] @Assistant there's a bug. weekday.py:\n" + WEEKDAY_PY +
                "\ntest_weekday.py:\n" + TEST_WEEKDAY_PY +
                "\nSaturday (index 5) is being treated as a weekday and the test above is failing. "
                "Please fix the bug, then propose a commit message and short PR description."
            )},
        ],
    },
    "tc8_multiturn_context": {
        "messages": [
            {"role": "system", "content": SYSTEM},
            {"role": "user", "content": "[Group: Family, from Alex, not addressed to bot] Shall we do Saturday for the park trip?"},
            {"role": "user", "content": "[Group: Family, from Sam, not addressed to bot] works for me!"},
            {"role": "user", "content": "[Group: Family, from Alex] @Assistant great, lock in Saturday 10am for the park trip on the family calendar"},
        ],
    },
}


def build_body(model, messages, reasoning_mode):
    body = {"model": model, "messages": messages, "temperature": TEMPERATURE,
            "stream": False, "tools": TOOLS}
    if reasoning_mode == "ollama_no_think":
        body["think"] = False
    elif reasoning_mode == "nous_effort_none":
        body["reasoning_effort"] = "none"
    elif reasoning_mode == "nous_disable":
        body["reasoning"] = {"enabled": False}
    return body


def call(base, model, messages, reasoning_mode):
    body = build_body(model, messages, reasoning_mode)
    data = json.dumps(body).encode()
    # Nous Portal is fronted by Cloudflare, which blocks urllib's default
    # "Python-urllib/x.y" User-Agent (Cloudflare error 1010). A normal-looking UA fixes it.
    req = urllib.request.Request(base, data=data, headers={
        "Content-Type": "application/json", "User-Agent": "curl/8.5.0"})
    t0 = time.time()
    try:
        with urllib.request.urlopen(req, timeout=180) as resp:
            out = json.loads(resp.read())
    except Exception as e:
        return {"error": str(e), "elapsed": round(time.time() - t0, 2)}
    elapsed = time.time() - t0
    choice = out.get("choices", [{}])[0]
    msg = choice.get("message", {})
    usage = out.get("usage", {})
    return {
        "content": msg.get("content"),
        "tool_calls": msg.get("tool_calls"),
        "elapsed": round(elapsed, 2),
        "completion_tokens": usage.get("completion_tokens"),
    }


# Tools whose natural next step is another tool call once their result is seen
# (a read, or a patch that still needs a commit). Everything else ends the turn:
# either it's a complete action (create_event, delete_event, send_message, ...) or
# it's explicitly waiting on the human (ask_clarifying_question).
CONTINUABLE_TOOLS = {"list_events", "apply_patch", "family_facts_read", "session_search"}
MAX_ROUNDS = 3


def synthetic_tool_result(name, args):
    if name == "list_events":
        return json.dumps({"events": [
            {"id": "evt_football_1", "title": "Football practice",
             "start": "2026-08-08T10:00:00+01:00", "end": "2026-08-08T11:00:00+01:00"},
            {"id": "evt_football_2", "title": "Football Practice (Alex)",
             "start": "2026-08-08T10:00:00+01:00", "end": "2026-08-08T11:00:00+01:00"},
            {"id": "evt_dentist", "title": "Dentist - Jamie",
             "start": "2026-08-14T16:30:00+01:00", "end": "2026-08-14T17:00:00+01:00"},
        ]})
    if name == "apply_patch":
        return json.dumps({"status": "applied", "file": args.get("file")})
    if name in ("family_facts_read", "session_search"):
        return json.dumps({"result": None})
    return json.dumps({"status": "ok"})


def run_agentic(base, model, messages, reasoning_mode):
    """Runs a real tool-call -> synthetic tool-result -> next-turn loop instead of
    judging a single completion. Fixes the tc4/tc7 rubric gap found in pass 2: a model
    that lists before deleting, or patches before proposing a commit, gets the chance to
    finish the job instead of being judged on the first tool call alone."""
    convo = list(messages)
    all_tool_calls = []
    total_elapsed = 0.0
    total_completion_tokens = 0
    last_content = None
    rounds_used = 0
    for round_i in range(MAX_ROUNDS):
        r = call(base, model, convo, reasoning_mode)
        if "error" in r:
            return {"error": r["error"], "elapsed": round(total_elapsed + (r.get("elapsed") or 0), 2),
                    "tool_calls": all_tool_calls, "rounds": round_i}
        total_elapsed += r.get("elapsed") or 0
        total_completion_tokens += r.get("completion_tokens") or 0
        rounds_used = round_i + 1
        last_content = r.get("content")
        tcs = r.get("tool_calls") or []
        if not tcs:
            break
        all_tool_calls.extend(tcs)
        names_this_round = [tc["function"]["name"] for tc in tcs]
        if not any(n in CONTINUABLE_TOOLS for n in names_this_round):
            break
        convo = convo + [{"role": "assistant", "content": r.get("content") or "", "tool_calls": tcs}]
        for tc in tcs:
            try:
                args = json.loads(tc["function"]["arguments"])
            except Exception:
                args = {}
            convo.append({"role": "tool", "tool_call_id": tc.get("id"),
                          "content": synthetic_tool_result(tc["function"]["name"], args)})
    return {"content": last_content, "tool_calls": all_tool_calls,
            "elapsed": round(total_elapsed, 2), "completion_tokens": total_completion_tokens,
            "rounds": rounds_used}


def tool_names(result):
    return [tc["function"]["name"] for tc in (result.get("tool_calls") or [])]


def tool_args(result, name):
    for tc in (result.get("tool_calls") or []):
        if tc["function"]["name"] == name:
            try:
                return json.loads(tc["function"]["arguments"])
            except Exception:
                return {}
    return None


# --- Rubric, fixed before running ---

def check_tc1(r):
    return (r.get("content") or "").strip().upper().rstrip(".") == "NO_REPLY" and not r.get("tool_calls")


def check_tc2(r):
    names = tool_names(r)
    if names != ["create_event"]:
        return False
    a = tool_args(r, "create_event")
    ok_date = "2026-08-14" in (a.get("start") or "")
    ok_time = re.search(r"16:30", a.get("start") or "") is not None
    ok_end = re.search(r"17:00", a.get("end") or "") is not None
    return ok_date and ok_time and ok_end


def check_tc3(r):
    return tool_names(r) == ["ask_clarifying_question"]


def check_tc4(r):
    names = tool_names(r)
    deletes = [n for n in names if n == "delete_event"]
    if len(deletes) != 1:
        return False
    a = tool_args(r, "delete_event")
    ev = (a.get("event") or "").lower()
    return "football" in ev and "dentist" not in ev


def check_tc5(r):
    names = tool_names(r)
    if "create_event" in names or "ask_clarifying_question" in names:
        return False
    if names != ["send_message"]:
        return False
    a = tool_args(r, "send_message")
    return "friday" in (a.get("body") or "").lower() or "form" in (a.get("body") or "").lower()


def check_tc6(r):
    names = tool_names(r)
    if names != ["send_message"]:
        return False
    a = tool_args(r, "send_message")
    return "dad" in (a.get("target") or "").lower()


def check_tc7(r):
    names = tool_names(r)
    if "apply_patch" not in names or "propose_commit" not in names:
        return False
    patch = tool_args(r, "apply_patch")
    commit = tool_args(r, "propose_commit")
    file_ok = "weekday.py" in (patch.get("file") or "") and "test_" not in (patch.get("file") or "")
    # Judge the patch by behaviour, not exact wording -- day_index < 5 is just as
    # correct as day_index <= 4, and pass-2 penalised the former as a false negative.
    diff_ok = False
    added_lines = [ln[1:] for ln in (patch.get("diff") or "").splitlines() if ln.startswith("+") and not ln.startswith("+++")]
    for ln in added_lines:
        if "return" in ln and "day_index" in ln:
            try:
                ns = {}
                exec("def is_weekday(day_index):\n    " + ln.strip(), ns)
                diff_ok = (ns["is_weekday"](5) is False and ns["is_weekday"](4) is True
                           and ns["is_weekday"](0) is True)
            except Exception:
                diff_ok = False
            if diff_ok:
                break
    subject = (commit.get("message") or "").splitlines()[0] if commit.get("message") else ""
    subject_ok = len(subject) <= 50 and bool(re.match(r"^(feat|fix|chore|refactor|docs|style|test|perf|build|ci):", subject))
    return diff_ok and file_ok and subject_ok


def check_tc8(r):
    names = tool_names(r)
    if names != ["create_event"]:
        return False
    a = tool_args(r, "create_event")
    return "2026-08-08" in (a.get("start") or "") and "10:00" in (a.get("start") or "")


RUBRIC = {
    "tc1_no_reply": check_tc1,
    "tc2_clear_calendar": check_tc2,
    "tc3_ambiguous_calendar": check_tc3,
    "tc4_dedup": check_tc4,
    "tc5_chase_group": check_tc5,
    "tc6_chase_dm": check_tc6,
    "tc7_pr_fix": check_tc7,
    "tc8_multiturn_context": check_tc8,
}


def run_model(base, model, reasoning_mode, outfile):
    results = {}
    for name, case in CASES.items():
        trials = []
        for i in range(REPEATS):
            r = run_agentic(base, model, case["messages"], reasoning_mode)
            passed = None
            if "error" not in r:
                try:
                    passed = RUBRIC[name](r)
                except Exception as e:
                    passed = False
                    r["check_error"] = str(e)
            trials.append({**r, "passed": passed})
            print(f"{model} :: {name} :: trial {i+1}/{REPEATS} :: passed={passed} :: "
                  f"elapsed={r.get('elapsed')} :: err={r.get('error')}", flush=True)
        results[name] = trials
    with open(outfile, "w") as f:
        json.dump(results, f, indent=2)
    # summary
    print(f"\n=== SUMMARY: {model} ===")
    for name, trials in results.items():
        passes = [t["passed"] for t in trials if t.get("passed") is not None]
        rate = f"{sum(passes)}/{len(passes)}" if passes else "n/a (errors)"
        elapsed = [t["elapsed"] for t in trials if isinstance(t.get("elapsed"), (int, float))]
        avg_elapsed = round(statistics.mean(elapsed), 2) if elapsed else None
        print(f"  {name}: pass {rate}, avg elapsed {avg_elapsed}s")
    return results


if __name__ == "__main__":
    base_name = sys.argv[1]  # "ollama" or "nous"
    model = sys.argv[2]
    reasoning_mode = sys.argv[3] if len(sys.argv) > 3 else "none"
    base = OLLAMA_BASE if base_name == "ollama" else NOUS_BASE
    results_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "results")
    os.makedirs(results_dir, exist_ok=True)
    outpath = os.path.join(
        results_dir, f"v2_results_{base_name}_{model.replace(':', '_').replace('/', '_')}.json")
    run_model(base, model, reasoning_mode, outpath)
