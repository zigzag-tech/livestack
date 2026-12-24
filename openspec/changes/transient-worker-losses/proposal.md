# Proposal: a laptop going offline does not fail the job it held

## Why

Laptops can build (`zz-lion`, a Windows laptop, and `lappy`), but they sleep and leave the network without
notice. The authority counts each such loss as a failed attempt, and a job has two. Two
naps therefore fail a healthy job (owner request, 2026-12-24).

## What changes

- A worker declares `"transient": "true"` in its labels.
- When a transient worker is lost while holding a job, the job is requeued without
  spending an attempt, up to 8 losses.
- The reason names the worker and the loss count.

## Non-goals

- Resuming a build part-way: a requeued job starts again.
- Changing the retry of faults a worker reports, or of ordinary workers.
- Preferring stable workers over transient ones for a first attempt.
