# Verification

On 2026-12-29 at 06:00 UTC a cold interactive chip request spent 30.36 s at a target whose sole card had been exclusively held since 04:45 UTC. The lease authority confirmed the hold and the worker returned HTTP 503. Its capability had no device_busy signal. A different caller could otherwise interpret this as a model or context failure.

An isolated loopback authority, actual attach handler and fleet ranker reproduced selection of the reserved target. Eleven of the initial twelve checks failed before the repair. A release and fresh observation restored eligibility after the change. Coverage also includes resident drains, other cards, incomplete and oversized responses, concurrent blocked probes, no recursive discovery and a missing endpoint.

The expanded isolated run passed 189 tests across lease visibility, capability, placement, queues, cold routing and restart guards. The source change requires normal guarded activation. No override is authorized by this measurement.
