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
- **Soft** faults (the driver did not answer, a host was unreachable) clear after steady good readings: 5 minutes for a
  card plus one small known-answer computation, 2 minutes for a host or service. The time doubles with each fence in
  24 h. The fourth fence in 24 h waits for a person.
- **Limit.** At most max(2, a third) of the fleet's parts of one kind are fenced automatically. Past that the part stays
  suspect with `held_back`, and the alert says so. The count comes from what the other brokers publish, so brokers
  fencing in the same few seconds can pass it by one each.

Records live in `faults-<host>.json` beside the lease store. Each transition is logged, kept (last 20) and sent to
`LIVESTACK_FAULT_NOTIFY_CMD`.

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
