## 1. Routing

- [x] 1.1 `slow_answer_s` and pricing in `fleet_rank.rank`. Tests: `test_cold_warm_tradeoff.py` (collapsed, merely slower, short, unmeasured).
- [x] 1.2 Trigger `slow` in both the proxy and `/harmony/route`. Test: `test_unit_queue.py::test_a_collapsed_unit_with_a_free_slot_sends_a_long_answer_to_the_fast_node`.
- [x] 1.3 Bounded background wait, charged to the caller. Tests: `test_background_work_waits_for_a_fast_node_that_is_coming_back`, `test_the_wait_for_a_fast_node_is_bounded_and_only_for_background_work`.
- [x] 1.4 `slow_units` in `/health` and the `FAULT slow_unit` line. Test: `test_a_collapsed_unit_is_named_in_health`.

## 2. Rollout

- [x] 2.1 xc-tower-ubuntu, restarted at idle 2026-12-23 21:42 EST with `harmony-llm-safe-restart`. The commit is layered on the running release (`00efb6f0-embed-ram-served-slow-d92427af`), so no other unreleased change went live. Read back with the tower's copy resident at 1.94 tok/s: `/harmony/route` answers `forward`, trigger `slow`, zz-leaky finish 96.5 s against 1288.7 s here; `/health` lists `slow_units: {qwen4_35b: 1.94}`; two live requests were forwarded with trigger `slow`. The background wait is covered by tests and has not been seen live.
- The regional routers (`harmony-router-*`) rank with their own release and get this rule at their next rollout.
