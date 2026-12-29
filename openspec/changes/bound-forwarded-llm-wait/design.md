# Shared dispatch wait

## Evidence

Five scoped refusals between 11:28 and 11:37 UTC on December 29, 2026 matched unique router arrivals. Three forwarded to the only warm candidate, with predicted waits of 25.73, 78.38 and 99.75 seconds. Each returned a prompt HTTP 429. Those estimates give no evidence that another provider was available. The two remaining requests used cold admission. One failed after 10.848 seconds. The other took 21.071 seconds with two attempts. Its second worker alone spent 10.049 seconds before returning unsatisfied. These are metadata joins and do not disclose input, revision or content. They establish the budget defect, not that a response could have been generated successfully.

## Decisions

Start a monotonic clock at dispatch and use a single deadline for all existing pre-response attempts, including retained-view re-picks. Preserve the initial body. Send at most the remaining allowance in a later request's top-level wait field. Preserve the caller's model, requirement, authorization, owner and request identity. Never enter a second waiting admission once the allowance has elapsed. Keep the most specific observed refusal including a saved 429. Apply the same rule to an existing all-saturated retry. Stop before a new selection or send when there is no time left. Never interrupt an accepted decode or a response stream.

Immediate-only and unspecified budgets keep the existing semantics. Node forwarding uses the current budget after any local wait, with no clock shared across hosts. The allowance covers dispatch waiting and is independent of response, transport and decoding timeouts. A network round trip can still exceed the nominal allowance.

## Verification and rollout

Reproduce with the real dispatch loop against isolated HTTP targets. Cover immediate refusals, partial and exhausted budgets, a saturated final attempt, a successful slow response, queue refusal replay and non-LLM requests. Compare before and after on the same controlled sequence. Use guarded updates and observe future arrivals. Revert to the prior revision through normal guards if control paths regress.
