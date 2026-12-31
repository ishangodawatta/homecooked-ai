# Pass rule, written before the first run

One-off and temporary. Not for `main`, and not part of the test suite.

**Question:** does the gateway with HTTPX2 carry the answers of a real Ollama as
well as the gateway with httpx does?

**Set-up:** the images built from `main` and from the pull request, on the same
GitHub-hosted runner, with the same Ollama 0.32.5 and model `qwen2.5:0.5b` on the
CPU. Three rounds, each on a runner of its own with both images. Rounds 1 and 3
run `main` first, round 2 the pull request first. Prompts are fixed and made up.

**The pull request passes** if every check below passes in all three rounds with its
image. A check that fails with both images says nothing about the library: it is
reported, and looked into. A check that fails once counts as a failure and is not
run again until it passes. If the test itself is wrong, it is corrected, the
correction is reported and all rounds run again.

**What is judged** is how answers travel, not their wording. "As sent" means that
the body and the status that reach the caller are the bytes that Ollama sent, seen by
a recorder between the two. All other checks go to Ollama directly.

| Check | Passes if |
| --- | --- |
| model list | 200, and the model that Ollama lists is in it |
| whole answer | 200, as sent, with text |
| streamed answer | 200, as sent, `text/event-stream`, in at least 5 pieces over time, last event `[DONE]`, then the proper end of the HTTP body |
| tool call, whole and streamed | 200, as sent. Whether the model made a call is noted, not judged |
| responses, whole and streamed | 200, as sent; the stream ends with `response.completed` |
| embeddings | 404 `not_found` from the gateway, which does not offer them |
| background job | 202, then `succeeded` with a chat completion that has text |
| caller leaves mid-stream | within 5 s the slot is free and Ollama has ended the request, and its CPU use falls below 0.3 cores, from 0.8 or more. Control: the same request left alone still streams after 10 s |
| call after that | 200 within 30 s |
| wrong model, unknown to the gateway | 404 `model_not_found` |
| wrong model, unknown to Ollama | Ollama's own error, as sent, whole and streamed |
| Ollama killed mid-stream | the stream ends without its proper end, the slot is free within 5 s |
| Ollama stopped | 502 `backend_unavailable` within 15 s, whole and streamed; `/status` says it is down |
| Ollama started again | 200 without restarting the gateway |
| `MAX_RUN_SECONDS=3` mid-stream | text arrives, then the stream ends without its proper end 3 to 4.5 s after the request; the slot is free and Ollama has ended the request within 5 s; one `TimeoutError` line in the log; the next call works |
| `MAX_RUN_SECONDS=3`, whole answer | 504 `backend_timeout` after 3 to 4.5 s |
| log | no key, no prompt, no 16 characters in a row from any answer, no traceback; every line is a `start`, `request`, `job` or `error` line |

## Corrections to the test, after run 53048246195

Four checks failed in all three rounds with both images, so all rounds run again.
The table above has not changed.

- **"As sent", for streams.** The test also compared the `content-type` header,
  which the rule does not ask for. It now compares the body and the status, as the
  rule says, and prints both headers.
- **Long answers.** The model stopped by itself after about 50 to 150 tokens, so
  there was no control for the caller who leaves, and nothing to cut off for the
  whole answer. The long request now has a JSON schema of 300 required fields.
