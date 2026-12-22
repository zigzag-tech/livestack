# Price each classifier branch as one output token

Simple Jev and its Jemm template build one one-token call per question. Routing currently uses the generic chat default when the classifier provides no output cap. Under saturation a worker decoding 100 tokens per second with three seconds of waiting appears preferable to an idle one decoding 10. A one-token job can finish sooner on the idle worker.

Use the request path and number of questions up to the classifier's own bound. The serving facade retains validation authority. Do not alter chat estimates or infer a classification from a chat payload. Test with two real loopback peers and an unchanged fleet snapshot. Preserve measured queue, load and first-token terms. This estimates output, and does not promise a wall time.

The router owns ephemeral outstanding sends. Its existing decision ledger records expected tokens, targets and duration estimates by request ID. The forwarded request keeps its ID. Host brokers remain the sole authority on admission. No new durable state or raw question logging. Restore the previous router revision if routing regresses.
