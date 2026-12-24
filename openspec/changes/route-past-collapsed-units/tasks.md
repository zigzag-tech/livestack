## 1. Routing

- [x] 1.1 `slow_answer_s` and pricing in `fleet_rank.rank`. Tests: `test_cold_warm_tradeoff.py` (collapsed, merely slower, short, unmeasured).
- [x] 1.2 Trigger `slow` in both the proxy and `/harmony/route`. Test: `test_unit_queue.py::test_a_collapsed_unit_with_a_free_slot_sends_a_long_answer_to_the_fast_node`.
- [x] 1.3 Bounded background wait, charged to the caller. Tests: `test_background_work_waits_for_a_fast_node_that_is_coming_back`, `test_the_wait_for_a_fast_node_is_bounded_and_only_for_background_work`.
- [x] 1.4 `slow_units` in `/health` and the `FAULT slow_unit` line. Test: `test_a_collapsed_unit_is_named_in_health`.

## 2. Rollout

- [ ] 2.1 xc-tower-ubuntu, restarted at idle with `harmony-llm-safe-restart`; live route record shows trigger `slow`.
