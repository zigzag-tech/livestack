## Why

Harmony places an LLM request by distance, load and speed. It does not know which server already holds the
request's prompt prefix. On 2026-12-10 three Overlord messages in 70 s went to two servers:

| Call | Server | Reused | What it cost |
|---|---|---|---|
| routing 1 | zz-leaky | 0 of 2,251 tokens | 1.4 s prefill (first use) |
| routing 2 | zz-whitby (zz-leaky was full) | 0 of 2,251 | 4.9 s prefill; zz-leaky held 94% of it |
| routing 3 | zz-whitby | 2,119 of 2,256 | 0.4 s prefill after ~6 s behind that host's own batch work |
| answers 1-3 | zz-leaky | 0 of ~2,680 each, though 94% of the text was the same | 1.6-3.2 s prefill each |

Two separate causes:

1. **Placement ignores the cache, and prices badly when a server is full.** `finish_estimate` assumes 512 output
   tokens (these calls write 15 to 90), and counts neither prompt length nor the network.
2. **The same server recomputes a prompt it mostly holds.** Measured on both servers (`evidence/probe2.py`): this model
   resumes only from a checkpoint ~132 tokens before the end of an earlier prompt. If two prompts first differ earlier
   than that, nothing is reused. `--checkpoint-min-step 512` does not change it (tested on a CPU copy). A server that has
   seen the stable prefix with a short tail does reuse it for any later tail (`evidence/probe.py`, "tail 400").

## What Changes

- A caller may send a **prefix handle**: an opaque id plus where the stable part of its prompt ends. A hint, never a pin.
- The serving node **primes** a handle once per engine process: the stable part alone, one output token.
- Nodes report which handles they hold (bounded, hashed, with age). The router prices an LLM request as
  `wait + network + uncached prompt / prefill rate + expected output / decode rate` and takes the cheapest.
- **LLM only.** Speech and embedding requests are ranked exactly as today, and a handle on one is ignored. An LLM engine
  that does not report reuse counts as holding nothing.
- It ships as a named ranker for kind `llm`, in shadow first (`HARMONY_PLACEMENT_SHADOW`), chosen by config.

## Not doing

Plain stickiness (same caller, same server). See design.md: it fails both the model and the replay.
