- [x] Ranker, endpoints, runner and their tests
- [x] HARMONY.md and the runbook name the interface
- [x] Brokers on xc-tower-ubuntu and zz-leaky run 8693b86f (2026-12-19)
- [ ] Brokers on zz-whitby and zz-tower0, once their histo training leases end; xc-mac-studio and zz-tower2
- [x] Prove real jobs placed by need: the same 2 GiB command ran on xc-tower-ubuntu with
      `--disk-gib 50` and on zz-leaky with `--disk-gib 500`, saw only its own card, returned its exit code
- [ ] histo launches training through `gpu_run`
- [x] `--before`/`--after` move code and data once the host is known, so one host holding them is not the only candidate
- [x] A machine with no broker, or an old one, asks the brokers in the fleet list
