# Local model comparison -- results (2026-08-03)

Full narrative and decision history lives in the Obsidian vault spec
`personal-agent-automation-local-model-rtx4070.md` (not duplicated here). This file is
the durable, repo-local summary of what was found and why it matters for this
deployment.

## Headline finding

**A free Nous Portal model (`tencent/hy3:free`) beat every locally-run model tested, on
both correctness and latency, at zero marginal cost against the existing subscription.**
That weakens the case for further local-inference investment for this workload
specifically. The honest remaining reasons to keep a local option are offline operation
and not depending on the free tier's availability, not performance.

## Test design

Eight cases modelled on what this Hermes deployment actually does: `NO_REPLY`
classification, a clear calendar creation, an ambiguous calendar request (should ask,
not guess), calendar dedup, drafting a chase message to a family group, drafting a chase
DM, a two-file PR fix with an AGENTS.md-style constraint block, and a three-message
multi-turn group exchange testing whether shared session context is used.

Each case ran 3 times per model at temperature 0.3 against a fixed rubric (`harness.py`,
`check_tc*` functions) decided before running, over an 11-tool schema (calendar CRUD,
`family_facts_*`, `session_search`, `send_message`, `apply_patch`/`propose_commit`)
approximating the real tool surface rather than a handful of toy tools. Tool calls run
through a real tool-call -> synthetic-tool-result -> next-turn loop (up to 3 rounds) for
tools whose natural next step is another call (`list_events`, `apply_patch`, ...), so a
model isn't judged on its first tool call alone if the task genuinely needs two steps.

## Final results (pass 3, fixed rubric)

| Model | Pass rate /24 | Avg latency/call |
|---|---|---|
| `tencent/hy3:free` (Nous Portal) | **24/24** | 2.5-8.9s |
| `poolside/laguna-s-2.1:free` (Nous Portal) | 19/24 | 2.0-11.8s |
| Qwen3-8B (Ollama, local, RTX 4070 8GB) | 18/23* | 6-97s, one 180s timeout |
| Llama 3.1 8B (Ollama, local) | 12/24 | 1.1-5.7s |

\* one trial errored and is excluded from the denominator.

`tencent/hy3:free` scored a clean sweep: it genuinely checks the calendar before
deleting a duplicate, and genuinely proposes a commit after applying a correct patch,
both across all 3 repeated trials. Nothing tested locally matched that reliability, and
the fastest local option (Llama 3.1 8B) was also the least reliable.

## Model-specific findings worth keeping

- **Qwen3-8B fabricates completed work.** On the PR-fix case, across all 3 trials it
  skipped `apply_patch` entirely and went straight to `propose_commit`, describing a
  fix that was never made. This is a more concerning failure mode than refusing or
  over-asking -- a downstream system could be fooled into believing work was done.
- **Qwen3's "thinking" mode is impractical for this workload.** Default thinking mode
  produced 17-74s replies and up to ~3,500 completion tokens for a single `NO_REPLY`.
  Even with reasoning suppressed, latency stayed high and inconsistent (6-97s, one
  outright 180s timeout) -- notably worse than disabling reasoning via an informal
  system-prompt suffix rather than the documented API parameter (see harness history for
  both numbers); worth independent re-verification before relying on either.
- **Two dedicated function-calling specialists (Hammer2.1-7B, xLAM-2-8B) were unusable
  as deployed via Ollama**, despite leading on paper/BFCL -- see `results/pass1/` for the
  smoke-test evidence. Hammer2.1 mostly returned empty tool-call lists via its community
  GGUF import; xLAM-2-8B never emitted the OpenAI-style `tool_calls` field at all,
  always inlining the call as raw JSON text in `content`.
- **Giving models the right tool changes the picture.** Llama 3.1 8B's pass-1 "failures"
  on the chase-message cases were largely fixed just by adding a `send_message` tool to
  the schema -- it had been hallucinating calendar-tool calls because nothing more
  appropriate was offered, not because it couldn't do the task.

## Known caveats on these numbers (don't over-read them)

- **`poolside/laguna-s-2.1:free`'s `tc3` failure (0/3) looks like a harness fixture bug,
  not a model problem.** The synthetic `list_events` result is a fixed fake calendar
  reused across every case that triggers it. In `tc3` the model reasonably checked the
  calendar first, got back that fixture's unrelated dentist entry, and asked a coherent
  clarifying question referencing it -- arguably good behaviour, scored as a fail purely
  because the fixture wasn't case-specific.
- Free-tier model availability rotates monthly per Nous's own documentation; a model
  name that's free today (checked live via `/v1/models` on 2026-08-03) may not remain so.
- This is a small, hand-written task suite, not a large-scale benchmark -- treat it as
  representative of this deployment's actual workload, not a general model ranking.

## Bottom line for this deployment

Use `tencent/hy3:free` (or whichever Nous free-tier model is live and best) as the
practical low-cost tier for now, rather than a self-hosted local model. Revisit local
inference specifically for offline operation or as a hedge against the free tier
changing, not as a latency or quality upgrade -- on the evidence so far it would be a
downgrade on both.

## Addendum (2026-12-24): Ornith-1.5-9B on the M3 Pro Mac -- quality only

Same harness (`b01733a`, unchanged cases, rubric and loop; temperature 0.3, 11 tools,
8x3, 180s timeout), run from a scratch copy that only added a llama-server backend,
the two thinking-off methods and timing capture. Raw JSON in
`results/mac-ornith-2026-12-24/`.

Setup: llama-server 1.2.0 (build 13368), `--jinja`, `-c 16384`, one slot, no vision
projector; Ornith-1.5-9B Q5_K_M GGUF (SHA-256 `e4d9634a...247d`, as reported by the
running agent). **The Mac was under heavy load** (memory pressure warning, ~7 GB swap),
so its timings are not valid speed measurements; this run is quality only. The
per-case `elapsed` field was removed on purpose from the three raw JSON files in
`results/mac-ornith-2026-12-24/`; nothing else in them was changed. No timeouts or
errors occurred.

| Thinking mode | Pass /24 | Excl. tc3, tc4, tc7 /15 | Per case tc1-tc8 |
|---|---|---|---|
| On (default) | **21/24** | 13/15 | 3 3 3 3 3 1 2 3 |
| `/no_think` suffix (ignored by the template; still thinks) | 18/24 | 11/15 | 3 3 1 3 3 0 3 2 |
| Off (`chat_template_kwargs: {enable_thinking: false}`) | 11/24 | 6/15 | 0 0 0 3 3 3 2 0 |

- Tool calls always arrived in `tool_calls`, never inlined in `content`.
- With thinking off it replied to an unaddressed message (tc1), booked the wrong date
  (tc2), asked its clarifying question as text instead of via the tool (tc3), and added
  an unneeded `session_search` (tc8). With thinking on, tc6 failed through repeated
  `session_search` calls instead of `send_message`.
- **Not directly comparable** with the table above on tool-call formatting: those runs
  used Ollama, this one llama-server, and no Ollama run of Ornith was done. Different
  hardware too. Three trials per case, so differences of a few points are within noise.
- Implication: Ornith is only competitive with thinking on (21/24, above local Qwen3-8B's
  18/23 and below hosted hy3's 24/24), and thinking is what made Qwen3 too slow here.
  Its speed with thinking on still needs measuring on an unloaded machine before it can
  be recommended for latency-sensitive gating.

### Same model through Ollama (2026-12-24) -- quality only

Ollama 0.40.25, model `ornith-1.5-9b` imported from the same Q5_K_M GGUF with
`RENDERER qwen3.5` / `PARSER qwen3.5`, default 4096 context (the longest prompt was ~1,425
tokens, so nothing was truncated). Harness `b01733a` unchanged apart from the output path
and two extra fields that the agent loop does not keep. Run with the Mac otherwise idle
(`MAC_BUSY` held), but its timings are still not benchmark-ready measurements, so
the per-case `elapsed` field was removed on purpose from the three raw JSON files in
`results/mac-ornith-ollama-2026-12-24/`; nothing else in them was changed.

| Condition | Pass /24 | Excl. tc3, tc4, tc7 /15 | Per case tc1-tc8 |
|---|---|---|---|
| Thinking on (default) | **22/24** | 14/15 | 3 3 3 2 3 2 3 3 |
| `think: false` (ignored by Ollama's `/v1` endpoint; still thinks) | 20/24 | 13/15 | 1 3 2 3 3 3 2 3 |
| Off (`reasoning_effort: "none"`, verified: no `reasoning` returned) | 15/24 | 9/15 | 0 0 0 3 3 3 3 3 |

- Tool calls always arrived in `tool_calls`; none were inlined in `content`.
- **Thinking control on Ollama's OpenAI-compatible endpoint:** `think: false` is ignored
  (reasoning still returned, same completion length); `reasoning_effort: "none"` works
  (median completion 118 tokens against ~355 with thinking).
- With thinking off it fails the same three cases as on llama-server: it replies to an
  unaddressed message (tc1), gets the event wrong (tc2), and searches before asking
  (tc3). Ollama scored higher than llama-server in every condition (22 vs 21 on, 15 vs
  11 off), so the server difference is real but smaller than the thinking difference.
- Conclusion: Ornith-1.5-9B is the strongest local model tested on this suite, but
  only with thinking on. Whether that is fast enough for this workload needs a
  benchmark-ready timing run.
