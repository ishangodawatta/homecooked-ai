# Local model comparison

Compares candidate LLMs against the tasks this Hermes deployment actually does --
calendar CRUD, ambiguity handling, calendar dedup, drafting chase messages to family
members in groups and DMs, multi-turn group context, and a small PR fix -- rather than
generic benchmarks. Covers both locally-run Ollama models and the free-tier models
available through the existing Nous Portal subscription.

The cases were written for Hermes, a family assistant agent that is no longer
in use. They still serve as a realistic agent workload: tool calls, ambiguity
and multi-turn chat. The Nous Portal route needs Hermes' proxy, so only the
Ollama route works without Hermes installed. The harness is not part of the
gateway.

See `RESULTS.md` for findings; this file only covers how to reproduce them.

## Running it

Requires:
- Ollama running locally (`http://localhost:11434`) with the model(s) under test pulled.
- For the Nous Portal models: `hermes proxy start --provider nous --port 8645` running in
  another terminal. This is Hermes' own local OpenAI-compatible proxy over your existing
  OAuth login -- the harness never handles raw credentials.

```sh
# local Ollama model
python3 harness.py ollama qwen3:8b ollama_no_think

# Nous Portal free-tier model
python3 harness.py nous "tencent/hy3:free" nous_effort_none
```

Third argument selects how reasoning/thinking is suppressed, if the model supports it:
`ollama_no_think` (Ollama's `think: false`), `nous_effort_none` (`reasoning_effort: none`,
supported by some Nous Portal models), `nous_disable` (`reasoning: {enabled: false}`), or
omit it entirely.

Results are written to `results/v2_results_<base>_<model>.json` and a pass-rate/latency
summary is printed to stdout.

## Files

- `harness.py` -- the current harness: 3 repeated trials per case, a fixed rubric decided
  before running, a real tool-call -> synthetic-tool-result -> next-turn loop (so a model
  that lists before deleting, or patches before proposing a commit, gets the chance to
  finish), and a bigger, more realistic tool schema than a toy example.
- `harness_v1_smoketest.py` -- the original single-trial smoke test kept for the record.
  It over-simplified the tool schema and judged everything on one completion; several of
  its "failures" turned out to be schema/harness artefacts once `harness.py` fixed that.
  Superseded -- don't use for new comparisons.
- `results/` -- raw JSON output per model. `pass1/` holds the smoke-test's results;
  the top level holds the current harness's output.

## Known limitations (not yet fixed)

- `synthetic_tool_result()` for `list_events` returns the same fixed fake calendar for
  every case that triggers it, regardless of which test case asked. This produced at
  least one misleading result (see `RESULTS.md`) where a model correctly checked the
  calendar first and got back an unrelated fixture, then reasonably referenced it in a
  clarifying question that the rubric scored as wrong. Fix before trusting any case that
  can trigger `list_events` beyond the dedup case it was designed for.
- Nous Portal's free-model catalog rotates (checked live via `/v1/models`); a model
  name used here may not remain free or available indefinitely.
