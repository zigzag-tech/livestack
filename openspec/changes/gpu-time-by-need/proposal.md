# Raw GPU time by need

## Why

An exclusive GPU job names its card (`exclusive_run --device-id`), so Harmony can only
accept or refuse. On 2026-12-19 a training run took the card serving every Benchday
classifier call; nothing compared it with the other cards. The workload authority places
jobs by OS, RAM and disk but has no GPU dimension, and the unit ranker places only
catalogued models.

## What changes

- `POST /harmony/gpu/plan`: a need in, every card ranked with a verdict out (read-only).
- `POST /harmony/gpu/facts`: a host's OS, architecture, CPUs, free disk, named paths.
- `python -m livestack_node.gpu_run`: runs a command on the chosen card under the existing
  fenced exclusive lease, and asks the fleet again when a card is lost.

## Not in this change

- Moving code or data by itself: the caller does it, with `--before` and `--after`.
- Jobs spanning several cards, preempting a running job, or learned displacement costs.
- Removing `--device-id`; it stays as the mechanism underneath.
