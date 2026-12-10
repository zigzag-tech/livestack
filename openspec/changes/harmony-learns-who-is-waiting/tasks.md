# Tasks

- [x] 1a. Process nodes log each request: wait budget, wait, purpose, outcome; probes stop
      lengthening keep-warm; broker grant and defer records carry `wait_budget_s`
- [ ] 1b. The speech monitor's probe says it is one (benchday `client asr`)
- [ ] 1c. Run it: new process-node release and `demand_log_age_days: 30` on xc-mac-studio and
      xc-tower-ubuntu
- [ ] 1d. HTTP callers that hang up while waiting are recorded as giving up
- [ ] 2. The estimator: pure function, gaps and waits in, probability and patience out
- [ ] 3. Replay over the real logs of xc-mac-studio and xc-tower-ubuntu: cold starts,
      people kept waiting (in patience), image time lost, idle hours, against today's rule
- [ ] 4. Keep-warm uses it on the node, replacing `observed_return_s`
- [ ] 5. `_protection` uses it in shadow, logging both answers
- [ ] 6. One week of shadow on both hosts; results here
- [ ] 7. Act, one host at a time, with a switch back to today's rule
- [ ] 8. Remove `keep_warm_after_use_s: 600` from the Mac once the learned window holds
- [ ] 9. `HARMONY.md`, "Eviction is priced in seconds"
