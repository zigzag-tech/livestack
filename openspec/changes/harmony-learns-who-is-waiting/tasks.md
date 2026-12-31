# Tasks

- [x] 1a. Process nodes log each request: wait budget, wait, purpose, outcome; probes stop
      lengthening keep-warm; broker grant and defer records carry `wait_budget_s`
- [x] 1b. The speech monitor's probe says it is one (benchday `client asr`, build 3825); the
      Mac's installed CLI must reach that build before its probes are labelled
- [x] 1c. Running since 2026-12-11 on polyasr at xc-mac-studio and xc-tower-ubuntu (release
      main-c56eeb42, `demand_log_age_days: 30`)
- [x] 1f. Residency decisions (load, unload, keep, with the state they were made on), request ids,
      entry region, and a 90-day archive of broker decisions. Broker snapshots still last about
      two days on busy hosts
- [ ] 1g. 1f running on every serving host, `demand_log_age_days: 90`
- [ ] 1e. The same on xc-tower-ubuntu's image nodes, whose callers are the patient half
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
- [x] 10. Nodes publish what a cold start costs a caller (`load.cold_start_s`, the median of
      the last 20, kept over a restart)
- [x] 11. `waiting-cost@1` ranks fleet targets by that price, with a replay over logged decisions
- [ ] 12. Shadow on the speech router; speech nodes rolled so that cold candidates are priced
- [ ] 13. A week of shadow compared with outcomes; then act for one kind, with the default as fallback
- [ ] 14. Harm uses the estimator (task 2) and the cheapest way back across the fleet
