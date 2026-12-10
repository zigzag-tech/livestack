# Tasks

- [ ] 1. Record what is missing: `wait_budget_s`, purpose (real, probe, warm) and give-ups
      in the decision log; the speech monitor declares itself a probe
- [ ] 2. The estimator: pure function, gaps and waits in, probability and patience out
- [ ] 3. Replay over the real logs of xc-mac-studio and xc-tower-ubuntu: cold starts,
      people kept waiting (in patience), image time lost, idle hours, against today's rule
- [ ] 4. Keep-warm uses it on the node, replacing `observed_return_s`
- [ ] 5. `_protection` uses it in shadow, logging both answers
- [ ] 6. One week of shadow on both hosts; results here
- [ ] 7. Act, one host at a time, with a switch back to today's rule
- [ ] 8. Remove `keep_warm_after_use_s: 600` from the Mac once the learned window holds
- [ ] 9. `HARMONY.md`, "Eviction is priced in seconds"
