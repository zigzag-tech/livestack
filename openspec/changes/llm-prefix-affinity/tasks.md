## 1. See it
- [x] 1.1 Demand log: cached and computed prompt tokens per request (`prompt_tokens_details.cached_tokens`, `timings.prompt_n`); unknown is null.
- [x] 1.2 Demand log: the prefix handle (a hash of the text) and what was done about it. No prompt text.
- [ ] 1.3 Teach the policy lab's `LLMEngine` the end-of-prompt checkpoint rule, and replay 1.1/1.2 through it.

## 2. Prime
- [x] 2.1 Request field `harmony_prefix: {"message", "chars"}`: where the stable part ends. Chat completions only; never reaches an engine.
- [x] 2.2 The node primes a handle once per engine process, inside the caller's own slot right before the request; bounded handles per unit; primed again when the engine reports it was not reused.
- [x] 2.3 Overlord's listener marks its answer prompt's rules (Jingway `withStablePrefix`). Check: the second answer reuses the rules. The routing prompt is not marked: its tail is usually shorter than the checkpoint distance, so it is reused already.

## 3. Place
- [x] 3.0 The router counts its own sends and answers since each node's load sample (`own_sends.py`), with today's ranker. Check: four concurrent calls over two free two-slot servers take two each (`test_harmony_router_own_sends.py`).
- [ ] 3.0a Live check on zz-overlord a day after rollout: calls that waited over 1 s, against 34 of 463 before (design.md, "The wait was the router's own burst").
- [ ] Decide on 2026-12-17, from a week of demand logs, whether the cache is worth placing by: count marked requests sent to a server without their prefix while the other held it. In the first 14 h it was 1 of 91 (1.1 s). If it stays that rare, drop 3.1 and the cache term of 3.2, and shadow only the measured wait.
- [ ] 3.1 Nodes report held handles in their inventory row (bounded, with age).
- [ ] 3.2 Ranker for kind `llm` with the cost in proposal.md. Unpriced: today's order. First step, without the cache: price a full server's wait by measured service time instead of token bounds (design.md, "Next candidate").
- [ ] 3.3 Run the four model variants in CI.
- [ ] 3.4 Shadow for a week; select it only if p95 is better and no caller's p99 is worse.
