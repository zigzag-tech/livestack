# Handle faulty parts of the fleet

## Why

On 2026-12-30 at 03:59 zz-dragon's GPU halted (Xid 154, "PMU has halted"). Nothing in Harmony noticed. People held
the whole host by hand, stopped 11 services, and CPU work on it stopped too. The card had returned at least one wrong
result without an error. Two agents then repaired the same machine without knowing of each other, and a deliberate
reboot that hung looked the same as a dead host. The owner: "We need a generalized mechanism for faulty nodes to be
handled", and agents must not choose the card.

## What changes

- One record per part (`device:`, `service:`, `host:`) with one life: healthy, suspect, fenced, proving, healthy;
  `retired`, `repair` and `reboot` are set by a person or an agent acting for one, with who, why and since when.
- Detectors only report evidence. `FaultBook` alone decides. Placement, leases, adverts and the fleet view read it.
- Detectors: GPU (driver answers, card enumerates, fatal Xid), other hosts and their brokers, this host's disk and
  memory, services that fail their loads, and job outcomes.
- A queued job whose card is fenced is planned again. A job that ran there ends as `device-lost`.
- `gpu_run` keeps its standard input and gives it whole to every attempt.

## Not in this change

- Killing, rebooting, resetting, deleting or rerunning anything because of a fault.
- The workload authority's worker liveness, attempt leases and `host-hold`. See design.md.
