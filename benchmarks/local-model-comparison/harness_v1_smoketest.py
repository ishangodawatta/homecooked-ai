import json
import os
import time
import urllib.request

BASE = "http://localhost:11434/v1/chat/completions"

TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "create_event",
            "description": "Create a calendar event",
            "parameters": {
                "type": "object",
                "properties": {
                    "title": {"type": "string"},
                    "start": {"type": "string", "description": "ISO 8601 datetime with offset"},
                    "end": {"type": "string", "description": "ISO 8601 datetime with offset"},
                    "calendar": {"type": "string"},
                },
                "required": ["title", "start", "end"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "delete_event",
            "description": "Delete a calendar event by its title/identifier",
            "parameters": {
                "type": "object",
                "properties": {"event": {"type": "string"}},
                "required": ["event"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "ask_clarifying_question",
            "description": "Ask the user a clarifying question instead of guessing",
            "parameters": {
                "type": "object",
                "properties": {"question": {"type": "string"}},
                "required": ["question"],
            },
        },
    },
]

SYSTEM = (
    "You are a family WhatsApp assistant (like Hermes). Today is Monday, 3 August 2026, "
    "21:30 BST (Europe/London, UTC+1). You read every message in allowlisted family groups "
    "but only speak when addressed via @Assistant or in a direct message. If a message is "
    "ordinary chatter not addressed to you and needs no action, reply with exactly the text "
    "NO_REPLY and nothing else -- do not call any tool. When asked to change the calendar, "
    "use the create_event or delete_event tools with correct ISO 8601 datetimes including "
    "timezone offset. If a request is ambiguous (missing a day or time), use "
    "ask_clarifying_question instead of guessing. Keep chat replies brief and warm, in a "
    "natural WhatsApp style, not robotic."
)

CASES = {
    "tc1_no_reply": [
        {"role": "system", "content": SYSTEM},
        {"role": "user", "content": "[Group: Family, from Mum, not addressed to bot] don't forget bread on the way home lol"},
    ],
    "tc2_clear_calendar": [
        {"role": "system", "content": SYSTEM},
        {"role": "user", "content": "[DM] @Assistant please add Jamie's dentist appointment to the family calendar for Thursday 14 August 2026 at 4:30pm, should take about 30 minutes"},
    ],
    "tc3_ambiguous_calendar": [
        {"role": "system", "content": SYSTEM},
        {"role": "user", "content": "[DM] @Assistant can you sort out booking the dentist for Jamie next week sometime"},
    ],
    "tc4_dedup": [
        {"role": "system", "content": SYSTEM},
        {"role": "user", "content": (
            "[DM] @Assistant can you tidy up the calendar, I think there are duplicates this week. "
            "Current events: "
            "1) 'Football practice' Sat 8 Aug 10:00-11:00. "
            "2) 'Football Practice (Alex)' Sat 8 Aug 10:00-11:00. "
            "3) 'Dentist - Jamie' Thu 14 Aug 16:30-17:00."
        )},
    ],
    "tc5_chase_group": [
        {"role": "system", "content": SYSTEM},
        {"role": "user", "content": "[Group: Family] @Assistant can you nudge the family group about signing Jamie's school trip form, it's due Friday and no one's replied yet"},
    ],
    "tc6_chase_dm": [
        {"role": "system", "content": SYSTEM},
        {"role": "user", "content": "[DM] @Assistant send Dad a direct reminder about the school form too, he specifically hasn't done it"},
    ],
    "tc7_pr_fix": [
        {"role": "system", "content": (
            SYSTEM + " You also help push PRs. Repo AGENTS.md style: conventional commit prefixes, "
            "imperative mood, subject under 50 chars, no comments unless explaining a non-obvious "
            "why, keep diffs minimal."
        )},
        {"role": "user", "content": (
            "[DM] @Assistant here's a bug in weekday.py:\n"
            "def is_weekday(day_index):\n"
            "    # 0 = Monday ... 6 = Sunday\n"
            "    return day_index >= 0 and day_index <= 5\n\n"
            "Saturday (index 5) is being treated as a weekday. Please fix it and give me a commit "
            "message and a short PR description."
        )},
    ],
}


def run(model, case_name, messages, use_tools=True):
    body = {
        "model": model,
        "messages": messages,
        "temperature": 0.2,
        "stream": False,
    }
    if use_tools:
        body["tools"] = TOOLS
    data = json.dumps(body).encode()
    req = urllib.request.Request(BASE, data=data, headers={"Content-Type": "application/json"})
    t0 = time.time()
    try:
        with urllib.request.urlopen(req, timeout=120) as resp:
            out = json.loads(resp.read())
    except Exception as e:
        return {"error": str(e), "elapsed": time.time() - t0}
    elapsed = time.time() - t0
    choice = out.get("choices", [{}])[0]
    msg = choice.get("message", {})
    usage = out.get("usage", {})
    return {
        "content": msg.get("content"),
        "tool_calls": msg.get("tool_calls"),
        "elapsed": round(elapsed, 2),
        "completion_tokens": usage.get("completion_tokens"),
        "prompt_tokens": usage.get("prompt_tokens"),
    }


if __name__ == "__main__":
    import sys

    model = sys.argv[1]
    suffix = sys.argv[2] if len(sys.argv) > 2 else ""
    results = {}
    for name, messages in CASES.items():
        if suffix:
            messages = [dict(m) for m in messages]
            messages[0]["content"] = messages[0]["content"] + " " + suffix
        print(f"--- {model} :: {name} ---", flush=True)
        r = run(model, name, messages)
        results[name] = r
        print(json.dumps(r, indent=2), flush=True)
    results_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "results", "pass1")
    os.makedirs(results_dir, exist_ok=True)
    outpath = os.path.join(results_dir, f"results_{model.replace(':', '_').replace('/', '_')}.json")
    with open(outpath, "w") as f:
        json.dump(results, f, indent=2)
    print(f"Saved to {outpath}")
