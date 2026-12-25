# Add a model (or anything else) for Harmony to run

You are an agent on some fleet machine, and something new should be served by the
fleet: a model, an engine, or a job type. This runbook is served by the fleet
broker (MCP tool `harmony_runbook`, or `GET /runbooks/add-model`). Its source is
`livestack/node-py/livestack_node/runbooks/add-model.md`: edit it there, and
redeploy the broker to update every agent.

**The one rule: callers state a NEED and never name a host, card or unit.**
"Adding" therefore means declaring a unit whose attributes answer the needs
callers will write. Everything else (discovery, loading, eviction, leases,
routing) Harmony already does.

## 1. Pick the route

| What you are adding | Route | Where it is declared |
| --- | --- | --- |
| An LLM or embedder that vLLM or Strata can serve | **A. Units file** (config only, no code) | the unit catalog, generated to `/etc/harmony/generated/llm-units.json` on the GPU host and served by `harmony-llm` (`node-py/examples/harmony-llm/`) |
| Any other model behind a Python server (ASR, TTS, OCR, a custom engine) | **B. `attach()` node** | the server's own `units=[...]` passed to `livestack_node.attach(...)` |
| An image model (generation, editing, upscaling) on Diffusers or similar | **C. Image worker** | a worker config for `livestack_node.imagegen` (`node-py/examples/harmony-image/README.md`) |
| Your own GPU program (training, an experiment), not a served model | `python -m livestack_node.gpu_run` with the need; Harmony picks the card | nothing to declare (HARMONY.md, "Raw GPU time, asked for by need") |
| A CPU job (build, test, render, batch work), not a resident model | **D. Workload handler** | a handler on the workload authority's workers (benchday `docs/harmony-worker-enrolment.md`) |

A one-off program of your own is none of these: `gpu_run` (needs a GPU) and `host_run` (RAM and cores only) place it by need
(livestack `HARMONY.md`).

If more than one fits, prefer the higher row: it means less code and fewer moving parts.

## 2. Look before you write

Call these first, and paste what they return into your notes:

1. `harmony_vocabulary`: today's classes, attribute names and values, kinds per
   host, and every card's tenants and free memory.
2. `harmony_plan_unit` with your proposal:
   `{kind, host, attributes: {class, ...}, footprint: {vram_gb, ram_gb}, priority?, exclusive_device?, caller_need?}`.
   Fix every `error`. Read every `warning`, and either act on it or say why not.
   It reports:
   - current device fit (`fits_now`), a device lease (`blocked_by_lease`),
     candidate evictions (`fits_after_eviction`),
     measured pressure (`insufficient_room`), pins (`blocked_by_pins`), an impossible
     footprint (`never_fits`), or missing evidence (`unknown`);
   - kind collisions and new or misspelt attribute names;
   - whether generic demand would start landing on your unit.

Pass the actual unit priority (default 100). Only distinct, idle, lower-priority
residents with a usable footprint on that card count toward an ordinary eviction
estimate. An exclusive claim needs every resident to leave. Wait for active work
when the report shows pressure. The host checks leases, host memory, recent use
and other live constraints at admission. A fit estimate reserves no capacity.

A GPU can have free memory during a lease. A blocked row stays unavailable
through draining, exclusivity and expiry cleanup. Wait for a clean release.
If the row reports unverified lease evidence, check the operator's named
host broker link. Plan again after it responds. The vocabulary reports
physical measurements and does not authorize loading.

A measured, unblocked plan reports free GiB before the reserve. Each such row
also gives `assumed_reserve_bytes`. A proposed GPU load uses the host default
of 2,000,000,000 bytes, capped at the proposed bytes on an empty device.
With residents the estimate conservatively allows the full reserve. A host
can override it. Check its actual capacity before loading. Compare exact
bytes when a proposal is close to the limit.

Choosing attributes:

- **Reuse names that exist** (`class`, `family`, `params_b`, `context_len`,
  `thinking`, `tools`, `vision`, `structured_output`, `modality`, `task`, `quant`,
  `backend`, `model`). A new name is new vocabulary that callers have to learn. Add one only
  when no existing name says it.
- **`class` is required.** The localhost router forwards only `llm` (chat and
  completions) and `embed` (embeddings). A new class needs an ingress (route C
  has one), or a router path added in `examples/harmony-llm/router.py`.
- **Specialists must not catch generic demand.** If your unit answers general
  requests badly (OCR, depth guidance, inpainting), declare its specialist
  attribute. Only demand that names that attribute may reach it
  (`_SPECIALIST_ONLY_ATTRS` in `planner.py`; extend the list for a new
  specialist kind).
- **A model under evaluation declares `trial: true`** (also specialist-only): its
  honest attributes may meet production demand (a 26B LLM meets the hub's
  `class=llm,params_b>=20`), and being resident must not make it the answer.
  Test requests name `trial`, e.g. `require:class=llm,trial=true`. Remove the
  attribute when callers should reach it.
- **Thinking is two things.** `thinking: true` only if the engine separates
  reasoning (vLLM `--reasoning-parser`). Otherwise narration leaks into
  `content` (benchday `docs/livestack-harmony.md`).
- **`priority`: a LOWER number is MORE important** (ASR 10, `flash_next` 110). A unit
  may preempt only residents with a larger number. A trial or low-value unit needs a
  number above every production unit on its card, or production demand is refused
  "no device can fit even with preemption ... blocked by pins/priority" while it is
  resident (node-h, 2026-11-23: Inkling at 60 blocked `flash_next` at 110).
- **Bringing back a retired unit: check its runtime, not only its weights.** Retiring
  `flash_next` kept the weights, engine release and config on disk but not Strata's
  `.venv`, so its first load failed `No such file or directory: .../.venv/bin/python`
  (xc-tower-ubuntu, 2026-12-02). Run the engine's own setup, or rebuild the venv, first.
- **The footprint is weights plus peak activation, measured.** It is not the
  checkpoint size. Load the model once and read the peak.

## 3. Pick the host and card

- Use the `fit` rows. `fits_now` is best. Accept `fits_after_eviction` only if
  you are willing to evict what it names.
- **`exclusive_device: true` holds the whole card while resident.** On
  2026-11-04 a FLUX job holding both GPUs starved speech for a day. Do not put an
  exclusive unit on a card that serves speech (`polyasr` or `polytts` tenants)
  unless the owner agreed.
- Host RAM matters for engine units (Strata pages experts from RAM): `ram_gb` is
  planned against the host pool.
- On Apple silicon compare the unified working set against both the device
  limit and current host availability after reserve. A device-only fit is
  insufficient. Native llama.cpp needs `--device MTL0`, a broker grant for
  the local `/mlx0` device, and `ram_gb` covering `footprint_gb`. Require
  confirmed full offload and an owned-process measurement in the load
  evidence. Keep an inconclusive trial out of general service.
- GPU hosts and their roles: `~/.claude/docs/mesh.md` and `docs/mesh.md` in xc-setup.

## 4. Write it as tracked config, never only on the host

The host copy is applied FROM the repo. An untracked edit under `/etc/harmony`
is flagged `drift: unexplained`, which wakes the overlord.

- **Route A**: LLM units are generated from the unit catalog (since 2026-12-03).
  Never edit `/etc/harmony/generated/llm-units.json` by hand. On the GPU host:
  1. Copy the live file, change the unit, and declare it:
     `python -m livestack_node.unit_catalog --import-llm-units <file> --host <host> --node http://<mesh-ip>:8188/livestack`.
  2. Regenerate: `python -m livestack_node.catalog_node --host-id <host> --host-files --out <dir>`.
     Diff `<dir>/llm-units.json` against the live file; only your change should differ.
  3. Back up the live file to `/etc/harmony/backups/`, then
     `sudo install -m 644 <dir>/llm-units.json /etc/harmony/generated/llm-units.json`.
  4. Restart with `harmony-llm-safe-restart` (section 5). Commit the generated copy to
     `xc-setup/config/machines/<host>/harmony-llm-generated/llm-units.json`.
  The old `harmony-brokers/llm-units.json` files are no longer what runs.
- **Route B**: the server lives in its own repo (polytts, polyasr, ...). Its
  systemd unit goes in `xc-setup/config/machines/<host>/systemd-user/` and is
  applied with `scripts/machine-config.py apply --host <host>`. That tool never
  restarts anything.
- **Route C**: the worker JSON and systemd unit go under
  `xc-setup/config/machines/<host>/` like the existing `harmony-image*.json`.
- **Route D**: follow benchday `docs/harmony-worker-enrolment.md`. Its handler
  release and worker config are immutable artifacts, not checkouts.
- Credentials never go in the repo (`<redacted>`; `machine-config.py` restores
  the host's own value).

## 5. Deploy at idle

- Check that the card is not mid-request: `GET http://<host>:8188/health`, or
  the node's `/livestack/capability`, or the fleet view's `busy`.
- A node that serves steady traffic may never look idle. Fence it, so callers
  are sent elsewhere while it drains:
  `sudo harmony-llm-safe-restart --fence http://127.0.0.1:8799 --node-url http://<mesh-ip>:8188/livestack --wait-s 540`.
- Restart only the service you changed. A node announces itself to its broker
  on start, and every 30 s after, so membership needs no other step.
- Never restart the shared brokers (`livestack-hostd`, the fleet brokers) to
  pick up a unit. A restart is needed only for a broker code release.

## 6. Prove it

1. `harmony_match_need` with the need callers will send. Your unit must appear
   in `matches`, and `inexpressible` must be absent.
2. From a machine with a router, ask where the request would go, then send one
   real request:
   - `POST http://127.0.0.1:8188/harmony/route` with the request body returns
     the chosen node, without sending anything;
   - then send one real request and check the answer, not just the status code.
3. The first real request may cold-load the model. Expect the measured
   `load_s` to appear in the fleet view's `inventory` afterwards.

## 7. Record it

- Commit the config with a message that says what the unit is, its measured
  footprint, and the proof from step 6.
- If callers need to know (a new class, a new attribute), add one line to
  livestack `HARMONY.md` beside the units it joins.
- If this runbook was wrong or missing a step, fix it in the same change. That
  is how the next agent gets it right.
