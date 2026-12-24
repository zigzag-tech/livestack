## Why

On 2026-12-23 `qwen4_35b` on xc-tower-ubuntu decoded 1.6 to 2 tok/s for hours: about a third of the model lives in host RAM and agent builds kept the six cores full. Harmony measured and published that rate, yet kept ordinary requests there, because a resident unit with a free slot counts as ready whatever its speed. The same model did 67 tok/s on zz-leaky. When zz-leaky lent its card to dictation for 2.5 minutes, background work settled into 25-minute answers on the tower instead of waiting; the model came back in 6 seconds. Nothing reported the collapse.

## What changes

- A resident unit whose measured decode rate has collapsed no longer keeps a long answer on being near and free: the request is ranked by finish time.
- Background work waits, within its own allowance, for a fast unit that is only momentarily unavailable.
- A collapsed unit is a named fault in `/health` and the journal.

## Capabilities

### Modified Capabilities

- `harmony-llm-routing`

## Impact

`fleet_rank.py`, `fleet_route.py`, `server.py`. Units over 10 tok/s, unmeasured units, short answers, region policy, credentials and residency are unchanged. Not covered: a caller-stated speed floor (`require llm.decode_tok_s >= N`).
