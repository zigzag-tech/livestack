## Context

A native Metal process shares system memory with other workloads. The device's recommended working set is only one constraint. The broker also needs a current host reading. The launch must keep the child PID and loopback engine binding, and preserve a conservative bound on recursive tokenizer input even on a platform without prlimit.

## Goals / Non-Goals

- Verify the existing model on the admitted Metal host if capacity permits. Preserve the same caller contract, typed output and measured queue policy.
- Keep uncertainty explicit and avoid a second placement path. Do not change other services, existing Linux argv, global shell settings or broker configuration.

## Decisions

1. The host probe uses in-process Mach page statistics when native reporting is needed. Free plus inactive pages gives the same host signal as the existing psutil convention. Count speculative pages only once. Reject impossible counts and deallocate the host send right on every call. No subprocess is forked by the meter.
2. The Darwin engine runs the configured executable directly and uses a fixed conservative bound for worker thread tokenization. Require the explicit Metal device and a matching broker placement. Keep Linux stack and launch behavior intact.
3. The child process reports Metal placement through its startup messages. Retain only bounded parsed counters. Inspect the owned child's resident size and lifetime physical footprint through Darwin rusage. Unified resident memory and the device budget overlap. Never add those measurements together. Missing evidence stays named and cannot qualify the trial.
4. The catalog owns unit identity and launch configuration. The node owns process and in-memory startup measurements. The host broker owns admission and its existing ledger. Trial attributes separate explicit probes from ordinary requests before and after warm-up. No new durable store.
5. Check staged trial routing, output and capacity with bounded inputs. Use the deployed broker's decision even if the host cannot fit the model. No manual load or eviction. Remove trial membership if the trial fails. Only consider general availability after real capacity, correctness, latency and resource checks.

## Risks / Trade-offs

Model shards exceed a single device's nominal allocation. Sparse, file-backed token tables may have smaller working sets. Keep host and device constraints, reserves and real measurements. Leave ordinary selection unchanged if the answer is inconclusive.
