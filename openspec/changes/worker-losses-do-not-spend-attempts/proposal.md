# Proposal: a worker going dark does not fail the job it held

## Why

Any worker can go dark: a laptop sleeps, a server reboots, a network drops. The authority counted each loss as a
failed attempt, and a job has two, so two losses failed a healthy job (owner request, 2026-12-24). The first version
of this change excused only workers labelled `transient`. The owner rejected that split the same day: every worker is
treated the same.

## What changes

- When any worker is lost while holding a job, the job is requeued without spending an attempt, up to 4 losses.
- The reason names the worker and the loss count.
- The `transient` label and `Limits.transient_losses` are removed. No production authority ran them.

## Non-goals

- Resuming a build part-way: a requeued job starts again.
- Changing the retry of faults a worker reports.
