## 1. See it
- [ ] 1.1 Demand log: cached and computed prompt tokens per request (`prompt_tokens_details.cached_tokens`, `timings.prompt_n`); unknown is null.
- [ ] 1.2 Demand log: the prefix handle, hashed. No prompt text.
- [ ] 1.3 Teach the policy lab's `LLMEngine` the end-of-prompt checkpoint rule, and replay 1.1/1.2 through it.

## 2. Prime
- [ ] 2.1 Request field for the handle and the end of the stable part; ignored for any kind but `llm`.
- [ ] 2.2 The node primes a handle once per engine process, only when a slot is free; bounded handles per unit.
- [ ] 2.3 Overlord's listener sends a handle for its answer and routing prompts. Check: the second answer reuses over 80%.

## 3. Place
- [ ] 3.1 Nodes report held handles in their inventory row (bounded, with age).
- [ ] 3.2 Ranker for kind `llm` with the cost in proposal.md, counting requests sent since the last view. Unpriced: today's order.
- [ ] 3.3 Run the four model variants in CI.
- [ ] 3.4 Shadow for a week; select it only if p95 is better and no caller's p99 is worse.
