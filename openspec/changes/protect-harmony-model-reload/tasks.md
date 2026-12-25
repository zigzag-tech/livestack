## 1. Reproduce and guard

- [x] 1.1 Reproduce a host memory shortfall despite an idle server, and a budget change during a drain. Keep the old process and verify fence ownership.
- [x] 1.2 Cover exact fit, independent credits, missing, stale, reserved, malformed and wrong-host evidence, check-only mode and a unit with no claim.
- [x] 1.3 Enforce the capacity prerequisite at both boundaries and document recovery evidence.

## 2. Verify

- [x] 2.1 Run the real HTTP guard cases, broader restart and routing checks, strict validation and a read-only comparison with active host budgets.
- [ ] 2.2 Merge and verify the pinned guard before any further worker handover. Record recovery and any failures.

All 19 original control cases exposed the unguarded restart before the change. Final checks include late reader admission and invalid time bounds. See [the recovery record](evidence.md) for aggregate impact, positive and negative controls and independent live measurements.

The combined guard, classifier, routing and placement suite passed 633 tests and 13 subtests. Strict validation passed for this change and all 22 existing capabilities.
