# Restart when the present work is done

## Why

On 2026-12-30 a rollout reached four hosts and stopped at zz-whitby. A training held the whole card, the speech services answered
503 `device_busy`, and the guard refused. A gap came once and the next training took the card first. The owner: "we should have an
automated mechanism in the sense that we send them a nudge, send harmony service a nudge saying when you are done with this request
take some time to restart".

## What changes

- A standing request at the broker: restart this broker, or a named service, once the work now running is done.
- The end of that work and the hold on new work are one step. Callers in line keep their turn across the restart.
- Leaseholders read of it in their heartbeat answer.
- `safe_restart.py` reads `device_busy` through the broker's lease list, and offers the request when a lease stops it.

## Not in this change

- Stopping, pausing or shortening any job.
- Restarts across hosts in order. Each broker keeps its own request.
