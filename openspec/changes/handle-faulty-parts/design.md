# Design

## One state, one decider

`faults.py` holds `FaultBook`. A detector calls `observe(part, detector, ok, kind, detail, ...)`; it never fences.
`ok=None` means "I could not tell", and changes nothing. Adding a kind of fault is a detector (and, if it can clear by
itself, what it must see to say ok). Placement asks one question, `out(part)`: the reason the part takes no new work,
or None.

    healthy --bad evidence--> suspect --confirmed--> fenced --evidence gone--> proving --steady--> healthy
                                 \--evidence gone--> healthy         ^---- bad evidence ----/

- **Confirmed** is three bad readings over the detector's own time, or one `sure` reading (a fatal Xid). A suspect part
  still takes work: one failed probe never removes a card.
- **Hard** faults (a fatal Xid, a driver that asks for a reset, a card that is gone, a wrong result) never clear by
  themselves. zz-dragon's card passed enumeration, a small product and three passes over 30 GiB, then gave a wrong
  answer after a minute at 320 W. A quick proof is therefore not evidence, and the long one can crash the card again.
  A person runs it (`faults prove`), on a fenced card only, and then returns the card.
- **Soft** faults (the driver did not answer, a host was unreachable) clear after steady good readings, 5 to 60 s by
  kind (`RULES`), and a card also owes one small known-answer computation. The time doubles with each fence in 24 h.
  The fourth fence in 24 h waits for a person.
- **Limit.** At most max(2, a third) of the fleet's parts of one kind are fenced automatically. Past that the part stays
  suspect with `held_back`, and the alert says so. The count comes from what the other brokers publish, so brokers
  fencing in the same few seconds can pass it by one each.

Records live in `faults-<host>.json` beside the lease store. Each transition is logged, kept (last 20) and sent to
`LIVESTACK_FAULT_NOTIFY_CMD`.

## How a fault ends

`RULES` gives each kind what brings it back, for how long that must be seen, and how long its evidence lives.

- **Exact measurements** (free disk space, the loaded driver, whether a card has been read) clear on one more good
  reading, 3 to 5 s later. They have a return mark apart from the fencing mark (5 GiB against 1), which stops flapping, so
  neither the doubling nor the "fourth waits for a person" rule counts them.
- **Noisy ones** keep a steady time. A driver gets 60 s: zz-dragon's answered between its failed starts, which came
  every 5 s. A host or a hung broker gets 30 s, a refused connection 10 s (a restart), memory 30 s (its pressure figure
  is itself a one-minute average).
- **Lifetime.** Evidence older than 60 s (links 90 s) makes the part `unknown`. It stays out and says since when nobody
  has read it. It never becomes "healthy" by age, and it is never silently "broken". A broker that starts reads
  everything it had recorded first. Good readings age too: a card not read for 90 s is fenced as `not-read`, within the
  fleet limit. Each detector has its own thread, so one stuck reading does not age the others.
- **Reading pace.** 15 to 30 s while healthy, 5 s while in doubt or out, 3 s while a direct reading waits to be confirmed.
- **Service restarts.** A facade says when its process started (`started_at`). Failed loads from before that do not count.

`recheck` runs the detectors now, and once more when one more reading decides. It feeds the same `observe`, so it cannot
heal. Rounds are 2 s apart; callers that wait for the same round share it; more than eight get 429.

A change goes out as `POST /harmony/faults/changed {"host": <me>}` to each linked broker, which then reads `GET /peers` from
the address it has for that name. The message carries no state, so it cannot be forged into one, and its order does not
matter. A `/peers` answer that was asked for before a newer one is dropped. The five-second link round is the fallback.
The change also wakes the reconcile loop, exclusive waiters, and `GET /harmony/faults/wait?rev=`, on which `gpu_run` waits.
Adverts are rebuilt if the record changed since the last plan. In a fleet plan a host's fresh advert outranks what that
host published earlier.

Caches that can outlive a fault, outside this change: the LLM router's fleet view (refreshed every 5 s) and the speech
router's target cooldown (45 s, by design: it steers to another node and never refuses the last one).

## What each fence takes out

| Part | Takes out | Leaves |
|---|---|---|
| device | grants, leases and loads on that card; its residents stop counting as copies | other cards, CPU work |
| service (`service:<card>/<model>`) | that model on that card | the card, other models |
| host | every card there, and `host_run` there | what is running |
| host, kind disk or memory; card, kind driver-replaced | new loads and jobs | models already loaded go on answering |

## People and agents

`retire`, `repair`, `reboot`, `return` carry `by` and `why`. They are last-writer-wins by time, published in
`GET /peers` and adopted by every broker, so a host that is down can be retired from any broker and learns of it when
it comes back. `repair` and `reboot` are claims: a second one by somebody else is refused with the holder's name unless
it says `take_over`. A `reboot` carries an expected return. Until then an unreachable host is planned, not faulty. It
ends when the host answers with a new boot id. A `repair` ends only with `return`.

## Calling a host down

Each broker times the others already (`measure_links`). It says a host is down only if all hold: it has not answered
for 3 minutes; this broker reaches more than half of the other hosts; at least one of those also cannot reach it; and
none of them can. Otherwise the reading is "could not tell". A broker that lost its own network therefore fences
nobody. A refused connection comes from a living kernel, so it is the broker service that is down, not the host.

Unreachable is not stopped. Nothing here starts a second copy. `gpu_run` reports a lost connection and does not run
the program again. The workload authority requeues only after the attempt's lease has expired, and its fence number
stops the old attempt from writing.

## Bad job or bad node

Outcomes are (job signature, part, ok), from loads and from `exclusive_run`. A job that fails on two parts and succeeds
on none is a bad job, and its failures count against no part.

- A card is accused when two different jobs failed there in a row and each worked on another card in the last day.
  Programs under development fail often and always on the card that ranks best, so a program that has worked nowhere
  says nothing about a card.
- A model's service on a card is accused after three failed loads in a row. It is tried again after 30 minutes, doubling
  with each fence. When no other node can serve the model it stays in, as suspect, with the reason.

## Silent corruption

Kind `wrong-result`, hard. Realistic cheap signals: Xids for uncorrected memory errors, where the card has ECC (consumer
cards do not); a job that knows its answer and reports a mismatch (`faults report`); the explicit proof. Nothing cheap
finds a card that only miscomputes under load. That is stated, not solved. On a hard fence the broker lists the work
the card did in the 48 h before, for its owners to recheck. It is only a list.

## What existed, and where it went

| Mechanism | Decision |
|---|---|
| `host_health.py` file gate | Read by the same question; shown as `host:` held by its owner. Harmony still never writes it. |
| `/devices/<id>/hold`, `hold` in config | Left alone: a reservation for a person, not a fault. |
| fleet reservations, drains, device leases | Left alone: planned. |
| membership `suspect`/`mia` | Left alone: it says whether a node's report is current, and feeds placement already. |
| speech router cooldowns, circuit breakers | Left alone: seconds long, per caller, and they relax so that a single engine is never cut off. They avoid; they do not say a part is broken. |
| workload authority: worker liveness, attempt leases, worker losses, failure-signature avoidance | Left as the only owner of workload jobs. It already requeues after a lost lease, avoids a worker for a job that failed there, and offers no disk when the disk is full. |
| workload `host-hold` | Left alone. It stops workload jobs on a host; a `host:` fault stops Harmony placements. A person who retires a whole host sets both. |
| zzops | Owns releases and trains, no host liveness. |
