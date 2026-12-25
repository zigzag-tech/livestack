# Service duration evidence

On 2026-12-25 from 07:26 to 09:16 UTC, three workers serving the same model recorded 1,333 completed single-token classifications with measured queue times. We reconstructed service history from completions on each worker, starting one hour before the interval. Only completions strictly before a start entered its estimate. Exclude the 205 starts where either history was too sparse or its count differed from the logged count by more than one.

Observed slot time is elapsed time less recorded queue time. The first estimate uses the service log's measured token-based duration as a proxy for what an unadjusted router knows. The second reconstructs the proposed bounded lower median from up to 96 earlier measurements on the same worker. Each estimate uses its own start time. Seconds in the table are mean absolute errors. Pooled means are approximate because worker summaries are rounded.

| Set | Count | Token estimate | Adjusted estimate |
| --- | ---: | ---: | ---: |
| Worker A | 560 | 1.061 | 0.456 |
| Worker B | 390 | 2.434 | 1.101 |
| Worker C | 178 | 11.863 | 9.676 |
| Combined | 1,128 | 3.24 | 2.13 |
| From 08:36 UTC | 572 | 3.49 | 2.36 |

Raising the cap from 5 to 30 seconds reduced the combined error to 1.98 seconds but increased the later error to 2.37 seconds. We retained the existing queue limit of five seconds. The remaining error on C is large. This is a chronological diagnostic on completions, including successful questions belonging to larger batches. A router may have an older snapshot and the worker may use a different timer. These results cannot predict completion time on another worker, effects on canceled requests, placement outcomes or user value.

The worker integration test showed that a warm-routed classifier could execute a local admission after its resident had disappeared. Inner request records also lost the outer request ID. The fixed path exercises the actual classifier and chat endpoints together. Staleness may only reach the routing authority as a new placement opportunity before any successful question. The regression set also reproduced divergent placement on opposite sides of a measurement's expiry, a lost version refusal and a malformed timestamp interrupting routing. The targeted run passed all 100 tests, including the optional label head checks.
