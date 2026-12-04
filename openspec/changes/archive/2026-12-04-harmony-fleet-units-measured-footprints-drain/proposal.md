# Fleet-level units, measured footprints, and a Harmony drain-and-restart

## Why

On 2026-12-02 xc-tower-ubuntu lost a morning of FLUX depth paintings and LLM critic
calls to three habits Harmony still has. The reservation ledger and cost-aware
eviction (livestack `agent/reservation-ledger`, HARMONY.md "The reservation ledger")
fixed how the broker spends memory it knows about. These three change what it knows
and who operates it:

1. **Units are declared per host.** Every node ships its own JSON file naming the
   units it serves, the cards it may use and a footprint. FLUX depth exists on
   xc-tower-ubuntu because someone wrote `harmony-image-flux2-depth-span.json` there;
   it cannot move to a host with free cards, and the fleet broker can only observe it.
   `_plans/fleet-broker.md` §1 ("host brokers are the sole residency authorities")
   and `_plans/resource-planner.md` assume this; the fleet-level picture in
   `fleet-broker.md` phase 4 ("place the unit where the fleet has room") was never built.
2. **Footprints are trusted from declarations.** FLUX depth declared 38 GB and needs
   ~43 GB; it was granted splits it could not use seven times in one night. In-process
   nodes already learn a footprint from their own allocator (`measure.py`, the
   activation store); process-managed workers, split units, host RAM and pinned memory
   do not. The worker-need report added on 2026-12-02 (`grant.GrantTooSmall`, HTTP 507)
   learns only after a failed load, and only the VRAM total.
3. **Agents restart Harmony with systemctl.** Every deploy on 2026-12-02 was an agent
   reading queues by hand, mailing other agents, and running `systemctl restart`; one
   earlier restart judged idle from a journal cut a live run. `safe_restart.py` guards
   harmony-llm only. Nothing guards the broker, the process-node facades, or a
   release switch.

## What changes

- **Fleet unit catalog** (capability `fleet-unit-placement`): units are declared once for
  the fleet — needs (class, task, attributes), weights (a content address), footprint
  priors, host requirements — and Harmony picks the host. A host advertises cards,
  RAM, disk and engines; the fleet broker places a unit on a host, that host's broker
  starts a generic process node for it, and weights are fetched on demand into a
  bounded, content-addressed cache. Per-host unit files become a cache of the catalog.
- **Measured footprints** (capability `measured-footprints`): every load is measured —
  VRAM per card (per-process, from the driver), host RAM (cgroup peak, resident +
  swap), pinned host memory — keyed by unit identity and placement shape (card count,
  quantization, engine revision). The measured figure replaces the declared one once
  it exists; a declaration is a prior for the first load only, and a refusal's stated
  need is one more measurement. Discrepancies are ledger events.
- **Drain and restart** (capability `harmony-drain-restart`): `POST /harmony/drain`
  on the host broker takes a scope (a node, a unit, a card, the broker itself) and an
  action (restart, switch release, stop). Harmony fences new admissions for the
  scope, lets in-flight work and queued batches finish within a bound, tells the
  agents whose work is affected (owner header, mailbox), performs the action, verifies
  health, and unfences. Agents call it instead of systemctl; the safe-restart guard
  becomes one implementation of its idle check.

## Boundaries

No code in this change. It builds on the reservation ledger (reservations, commit,
foreign tenants) and keeps its invariants: host brokers remain the only ones that
start and stop processes on their cards; the fleet broker decides placement. External
processes are never killed. Cloud provisioning (`fleet-provisioning-operations`) is out
of scope; a placed unit may only land on a host that exists.

Design records: realises `_plans/fleet-broker.md` phase 4 and `_plans/resource-planner.md`
§"measured footprints"; `fleet-broker.md` §1's "a unit is declared by the node that
serves it" is what becomes stale.
