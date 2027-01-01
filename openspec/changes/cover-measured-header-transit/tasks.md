## 1. Verify the delay envelope

- [x] 1.1 Reproduce a disconnect with `test_llm_relay_idle.py` before changing the listener. Confirm only one request reaches the worker.
- [x] 1.2 Cover a fifty-one-second transfer window, observe natural socket expiry, and verify two distinct worker demand rows with no replay or extra admission in `test_llm_relay_idle.py`.
- [x] 1.3 Run routing, disconnect, queue and stop checks in isolation. Preserve the route, demand and shutdown guards. Validate OpenSpec.

The previous listener produced a remote protocol error in 14.58 s. In an isolated network namespace the previous timeout delivered one request instead of two for both reconstructed delay pairs and the tail control. The amended real-worker integration passed the two refusal and demand assertions, delayed headers, and natural idle close. Another 618 checks across 41 routing, queue, disconnect and shutdown suites passed.
