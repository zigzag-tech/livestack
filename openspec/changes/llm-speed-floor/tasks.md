# Tasks

- [x] 1. `decode_tok_s>=` in the request language, ranker and facade (`tests/test_llm_speed_floor.py`; reason in the placement log)
- [x] 2. Recent speed published and priced (`tests/test_llm_speed_floor.py`, `tests/test_speed_evidence.py`)
- [x] 3. Uncapped classifier duration for the router (`tests/test_service_history.py`)
- [x] 4. One retry of a prompt 429 (`tests/test_llm_speed_floor.py`; both attempts on the route record)
- [x] 5. Replay against logged rounds (`evidence.md`)
- [x] 6. A floor cannot be passed by an unmeasured copy of a slow model or by the planner's grant (found on zz-leaky)
- [ ] 7. Roll out to the harmony-llm nodes, then the routers; set `HARMONY_ROUTER_MIN_DECODE_TOK_S=15` (owner, 2026-12-28) once zz-leaky serves from its GPU
