## Decision

Use the urgency-adjusted, local-send-corrected queue from the selected unit. Restrict the preference to existing finish-time comparisons among warm LLM targets. Keep the original ordering if an eligible cold target competes, a required estimate is unmeasured, the winning target fits the wait allowance, or no measured worker can start immediately. Use raw seconds at the boundary. An empty queue requires positive capacity, an observed count below it, zero waiters and zero quoted wait. A saturated queue with a zero estimate can occur after a burst and does not prove capacity. Do not guess queue time by subtracting the quoted decode rate from total time.

Pass the optional wait value from the JSON request for both the explanation and live route. Retain it in the replay problem. Keep the existing ordering and the same candidates for all other traffic. Preserve the caller body. On an explicit 429 return the exact refusal once. Store the status as an attempt result and never issue another send. Keep only bounded numeric estimates, in the existing bounded route records.

## Verification

Use isolated HTTP routing against two local workers and the original ranker and placement replay. Force a faster but inadmissible queue, the exact allowance, a saturated sibling, missing evidence and the all-busy case. Verify the selected worker receives the original request, and receipt, explanation and final result agree. Live use requires a guarded deployment and a new observation window. Do not credit a counterfactual success.
