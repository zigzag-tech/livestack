# harmony-llm — the reference Harmony LLM node

A local LLM (vLLM) served as one or more Harmony **units**, so the card it sits
on is a decision the planner makes rather than a line in a service file.

This lived only as an unversioned `server.py` on one machine, hand-edited in
place, with `.bak-<timestamp>` copies beside it as the entire safety net. Two
concurrent agents editing it on 2026-09-06/07 is what made that untenable: the
file is fleet infrastructure and belongs where changes are reviewable.

## Deployment — this checkout IS the deployed source

`node-a` runs it: the systemd units execute
`/home/ubuntu/harmony-llm/venv/bin/python /home/ubuntu/harmony-llm/server.py`,
where that `server.py` is a **symlink to this file**. The deployment directory
holds the venv and nothing else. An edit here is an edit in production after a
restart; there is no copy step and there must not be one.

**Do not `git init` in the deployment directory.** That happened on 2026-09-07 —
"chore: put harmony-llm under version control", of a file this repository had
already been versioning — and it forked the deployed copy away for a month.
Five commits of real work landed in a repo with no remote, on one machine's
disk, absent from node-d and node-e: the requirement grammar, the
resident-unit fix, `context_len` describing what a unit serves, two-sided
tool-calling derivation, and the 413 context refusal. `8a98b1e` among them is
the hash `benchday/docs/livestack-harmony.md` cites as the fix that made the
request language usable — a citation that resolved nowhere shared.

The work is reclaimed and that history is kept as an archive ref:

    git log refs/archive/harmony-llm-fork

The paragraph above about `.bak-<timestamp>` copies being the entire safety net
is why this file was moved here in the first place. The fork undid that, so the
symlink is the structural fix: the drift cannot reopen while the deployed path
cannot hold its own bytes.

**Restart only through `safe_restart.py`** (this directory): it refuses while anything is in
flight or loading, as the node itself reports it. See `HARMONY.md`, "Restarting harmony-llm".

## Shape

* vLLM runs as a **subprocess** per unit; the unit's loader/freer start and stop
  it. That is what makes eviction real — terminating the process is the only way
  to return VRAM to the driver.
* vLLM defaults to **priority request scheduling**. OpenAI-compatible requests
  can carry an integer `priority`; lower values run sooner among queued
  requests. Untagged vLLM requests default to `0`, so interactive callers should
  use a negative value and batch callers a positive value. This is execution
  priority within a resident model, separate from Harmony's unit/residency
  priority. Put `--scheduling-policy fcfs` in a unit's `extra_args` only when
  FIFO behavior is intentionally required.
* **One node process per card**, because a wrapper's CUDA meter reads the
  pressure the planner acts on, and a wrapper that saw both cards would report
  card 0's pressure for a model on card 1. The pin is a *metering* fact.
* **A node declares what it can actually serve.** Where a model is resident is
  the planner's answer, derived from queued demand: two models in one
  `spread_group` that cannot co-reside cost each other in proportion to the
  demand waiting for them, so alternating traffic settles them one per card.
  That reasoning only holds for units the node could hold *either* way — a node
  declaring a unit its card has no room for advertises capacity that does not
  exist, and Harmony ranks it warm for a kind it can only proxy. See
  "The deployed split" below.
* **Admission before load.** A request calls `livestack_node.client.admit()`
  first: the broker plans, evicts victims on their own nodes, warms the grant,
  and answers with the device. Loading straight off the request is how a node
  starts vLLM into whatever memory happens to be free —

      ValueError: Free memory on device cuda:0 (6.9/23.56 GiB) on startup is
      less than desired GPU memory utilization (0.62, 14.61 GiB)

  with 10 GB of idle ASR and TTS on that card that nobody had asked to move.
  Enable with `HARMONY_LLM_ADMIT=1` on any node that shares its card.
* **Residency is PER UNIT** (`"residency"` in the spec), falling back to the node
  default. One node serves models with different claims on the card: the hub's
  title model must stay warm because a cold start costs a title, while an eval
  model used a few times a day must not. With one policy for the whole node, the
  eval model's SOFT_PIN restore kept re-claiming a card that cannot hold both and
  evicted titles each cycle.
* **`coload` is on when a node declares several units.** `coload=False` means
  acquiring one unit evicts the others IN THIS PROCESS, which is right for a
  single-model node and wrong the moment one node holds several: the broker's
  restore of unit A then fights its demand-warm of unit B, each load evicting the
  other and neither finishing. With several units, eviction belongs to the
  planner, which knows the footprints and the whole card.
* **Admission is for LOADING, not for every request.** A unit already resident
  here has been through admission and is serving; re-asking the planner for
  permission to use what is on the card turns a working model into a 503 on
  every call.
* A node asked for a unit the planner placed elsewhere **forwards** to the node
  that holds it (peer URLs come from the broker's `/peers`; `/status` carries no
  address). Otherwise it would load a second copy on its own card and be
  choosing placement again.

## Routing a multipart alignment to a specific model

Clients that need one exact model can set their server base to
`http://127.0.0.1:8188/models/org/model-name` and upload to `/v1/align`.
The router limits every attempt to an `align` provider advertising
`inventory.align_model = org/model-name`. It forwards the original multipart
body to `/v1/align` and returns 503 if no matching provider can serve.
The form's `model` field alone cannot select the aligner loaded at a provider.
Plain `/v1/align` keeps its existing placement. Upload audio bytes because a
remote provider cannot open a local manifest.

## Resident-model classifier

`POST /v1/classifier` implements the open Simple Jev v1 text-classification
contract on top of the same model already served by Harmony. It does not load a
classifier checkpoint. Each question is compiled to an unfinished assistant
answer and scored from one-token log probabilities returned by the normal
`/v1/chat/completions` route, so admission, residency, forwarding, caller
identity, and the exact served model remain visible and shared with chat.

The endpoint accepts exactly one of `state` or text-only `messages`, plus
`choice`, `score`, or `noul` questions. This adapter currently supports at most
20 options per question because the deployed vLLM OpenAI surface returns at
most 20 top-token log probabilities. Responses include the actual model ID and
`template_version: "v1"`. Choice probabilities are conditional on the supplied
options; callers must calibrate thresholds and account for candidate-order
effects on their own data.

```json
{
  "model": "local",
  "state": "Mia owns a red bicycle.",
  "questions": {
    "color": {
      "type": "choice",
      "instructions": "What color is Mia's bicycle?",
      "criteria": {"red": null, "blue": null}
    }
  }
}
```

The compiler and scorer live in
`livestack_node.decisions.simple_jev`; applications should call the Harmony
endpoint rather than copy the prompt contract.

### Decision heads: a trained readout without an adapter

A model that cannot carry a decision LoRA (Flash-Next on Strata loads none) can
still have its readout trained. A unit registers label heads by name:

```json
{"name": "flash_next", "engine": "strata", "...": "...",
 "decision_heads": {"general-v1": "/var/lib/harmony/heads/flash-next-general-v1-head.npz"}}
```

and a classifier request picks one with `"options": {"head": "general-v1"}`.
Each choice question then also asks the engine for the hidden state at the
label position (Strata's `strata_hidden`, zigzag-tech/Strata `zz/logprobs`) and
adds the head's learned term to every candidate's logprob
(`livestack_node.decisions.label_head`); the reply carries `"head"`. A head
records the served model it was trained on and is refused (422) on any other
reply, on a reply without a hidden state (e.g. stock Strata), on a head this
node does not register, and on `score`/`noul` questions. Heads are trained by
`scripts/flash_label_head.py`.

A unit advertises each head it registers as the attribute `head.<name>`, so a
caller finds the node that serves one by describing it:
`require:class=llm,head=pane-status-v1`. The classifier adds the same clause to
the chat request a head question makes, so it is answered only by the unit that
registers the head.

A head is trained on ONE question shape and only means anything on that shape
(a head trained across tasks did not transfer: pane-status 0.907 -> 0.841).
Registered on node-g's `flash_next` (2026-10-19), each significantly better
than Simple Jev on the same model by an exact McNemar test on held-out data:

| head | question | Simple Jev -> head | fixed / broken, p |
|---|---|---|---|
| `pane-status-v1` | benchday's v1 pane status (six criteria, `conversation_tail`); trained by benchday `ml/eval/flash_hidden_probe.py head` | 0.888 -> 0.923 robust, 5-fold CV over 819 rows | 45 / 16, 0.0003 |
| `tool-routing-v1` | When2Call: state `{"user_request", "available_tools": {name: description}}`, instructions "Which response should the assistant give?", criteria = candidate replies keyed `direct` / `tool_call` / `request_for_info` / `cannot_answer`, in any order; `scripts/flash_label_head.py fit --set when2call` | 0.700 -> 0.827 on 150 held-out | 21 / 2, 7e-5 |

`tool-routing-v1` scores candidate REPLIES, as When2Call's are written; criteria
that describe the four behaviours instead of drafting them were not measured.

## Config

`HARMONY_LLM_UNITS_FILE` — a JSON array of unit specs (see
`llm-units.example.json`). Use a FILE, not an inline `Environment=`: systemd
processes quotes and strips the JSON's property-name quotes, which fails as
`Expecting property name enclosed in double quotes: line 1 column 3`.

A unit may opt into `short_slots` at the top level. With `max_concurrent`
of five in the engine attributes and two short slots, the queue can admit
at most five jobs and at most three ordinary jobs. Short jobs may borrow
idle ordinary slots. A background call still leaves the last slot for
higher urgency until it ages. This does not create slots or change the
engine's context pool. Check the real engine launch and test the proposed
concurrency on an isolated trial before enabling it.

The worker checks the chat body itself. Only non-streaming single text
answers with an explicit limit of 1–256 tokens, up to 32 messages and
8 KiB of text can use protected slots. Tools, media, extra generation
options and unknown fields use ordinary capacity. The exact accepted fields
are in `bounded_text.py`. There is no caller override. Queue snapshots
retain total occupancy and report the ordinary ceiling and both wait
estimates. The router quotes capacity for the actual request. The worker
makes the final admission decision, including the original wait budget.
Omitting the setting or using zero keeps the shared queue.

Unset, the node serves exactly one unit named `llm` from the single-model
variables, byte-for-byte as before units existed.

| variable | meaning |
|---|---|
| `HARMONY_LLM_UNITS_FILE` | path to the unit specs |
| `HARMONY_LLM_SPREAD_GROUP` | contention class (default `llm`) |
| `HARMONY_LLM_ADMIT` | ask Harmony for room before loading |
| `HARMONY_LLM_RESIDENCY` | node default: `SOFT_PIN` / `UNPINNED` / `HARD_PIN` |
| `HARMONY_LLM_COLOAD` | let several units be resident (implied by >1 unit) |
| `HARMONY_LLM_CUDA_DEVICE` | the card this node speaks for |
| `HARMONY_LLM_FLEET_TOKEN` | this engine's fleet bearer token, sent as `Authorization` on every `/admit` (unset = no header; right until the token rollout) |

### Who is asking — `X-Harmony-Owner`

A hub that authenticated a person relays who they are on every engine request:

    X-Harmony-Owner: benchday:acct_b

This node reads that header on its OpenAI surface (`/v1/chat/completions`,
`/v1/completions`, `/v1/embeddings`) and admits with the asserted owner,
marked `owner_asserted: true` in the ledger. A request **without** the header
is admitted as this node's own identity, `harmony-llm:<HOST_ID>`, marked
`owner_asserted: false`. The header is an assertion, not a credential: the
broker resolves the owner against this node's delegating fleet token
(`HARMONY_LLM_FLEET_TOKEN`), so a caller cannot pick an owner the node's
principal was not granted. See `HARMONY.md` → "Who is asking" for the full
contract, shared verbatim by polytts and polyasr.

### What NOT to offer

A unit that exists is a unit something will be given, and a caller that asked
for a 27B and silently received a 9B has no way to know. Measured on
node-a 2026-09-18: a request naming `llm_title` came back with
`"model": "cyankiwi/Qwen3.5-9B-AWQ-4bit"` in the response body, because the 27B
could not be placed and a smaller sibling could — while the 9B's 12 GB on a
24 GB card was itself why the 21 GB unit would not fit.

So the fleet does not offer a 9B at all: no application has a use for it that
the 27B does not serve better, and its only effect was to occupy the card the
27B needed. (`llm_tiny` went the same way on 2026-09-23, for the same reason —
see "The deployed split".) Removed from this host's units file on 2026-09-18,
after which `llm_title` loaded on start and
`require:class=llm,params_b=[20,30),refusals=abliterated` resolved to
`twolven/Qwen3.8-27B-abliterated-AWQ-MTP` again.

**Do not copy that requirement string.** Both the clause and the model in it are
retired: the fleet serves `dbirks/Qwen3.8-27B-W4A16-AutoRound`, a stock
quantization, and **no unit declares `refusals` at all** — so a clause naming it
matches nothing and 503s rather than relaxing. Ask
`require:class=llm,params_b=[20,30)`. `refusals` remains a legal attribute in the
grammar (`stock` / `abliterated` / `finetuned`, documented in `HARMONY.md`); it is
simply that nothing declares it, which is the correct behaviour for an open
vocabulary and not a bug. The line above is kept because it records what resolved
on 2026-09-18.

### The deployed split (2026-09-23)

`node-a` has two cards and one node process each. They read **disjoint
units files**:

| node | port | units file | units | card |
|---|---|---|---|---|
| `harmony-llm` | 8188 | `/etc/harmony/llm-units.json` | `llm_general` (27B, 21 GB) | 1 |
| `harmony-llm-gpu0` | 8190 | `/etc/harmony/llm-units-gpu0.json` | `embed_multi` (0.6B, 3 GB) | 0 |

`llm-units.example.json` and `llm-units-gpu0.example.json` are copies of those
two files, and `systemd/` holds the units that read them. Each node's
`HARMONY_LLM_UNITS_FILE` is stated once, in its own unit — the fix shipped as a
`70-embed-only.conf` drop-in and was folded back into the base unit the same day,
because a drop-in silently overriding a base unit that still named the shared
file is exactly the ambiguity this whole section is about.

It was not always so, and the cost is worth recording because the shape that
produced it is the one the bullet above used to recommend.

**Both nodes read the shared file.** The card-0 node therefore declared
the 27B too — on a card whose other tenants (polyasr x2, polytts, OCR) leave
about 4.4 GiB free, where a 21 GB unit cannot go. It never loaded one; it
*forwarded* to card 1, through its own `_busy` semaphore. Measured 2026-09-23
with the hub's own payload: card 1 direct answered **0.41 s at 50-way
concurrency**; card 0's proxy answered 0.94 s at x1 and **p50 7.46 s at x25**,
aborting 10 of 25. The hub's typed-decision client resolved to `:8190` and
**86% of its classifier calls hit the 8 s budget**. From the outside network,
endpoint, payload and client all looked healthy, because each of them was.

**They also shared PORTS.** Same file, no distinct `HARMONY_LLM_PORT_OFFSET`, so
each node's "is my vLLM up?" probe was answered by the *other* node's engine.
The card-0 node reported `serving llm_title, embed_multi` while running neither,
and won every `kind=llm` lookup on the strength of it. `_readiness` now excludes
foreign listeners and names `HARMONY_LLM_PORT_OFFSET` when it finds one — but
disjoint unit sets make the offset unnecessary in the first place, which is why
the split is the fix and the probe is the backstop.

Two more changes came with it:

- **`llm_tiny` is gone.** Across two cards the fleet wants exactly one 27B and
  no second general LLM: a smaller sibling's only demonstrated effect here was
  occupying the card the 27B needed (see "What NOT to offer", same failure one
  size down).
- **Card 0 is the embedder, permanently.** Not a placement decree — the 3 GB
  unit is the only declared unit that fits 4.4 GiB, so arithmetic decides it.
  Nothing pins a model to a card anywhere in these files.

Harmony-side fixes that keep this from recurring silently, both in
`node-py/livestack_node/`: `fleet_rank.warm_for(node, kind)` puts a node with a
classed unit set but nothing resident for that kind on the COLD list, and
`hostbroker.fleet_view()` now carries each unit's `attributes` so `warm_for` can
see the class at all. The benchday hub asks `/fleet/rank?kind=llm` instead of
deriving an endpoint itself. After both, the hub's abort rate went **86% → 6.6%**.

### The unit is `llm_general`, not `llm_title`

Renamed 2026-09-23. It had been the *title* unit when the fleet had several LLMs;
once it became the only one it served titles, chip ranking, the Simple Jev
classifier, asset curation, judging and bulk extraction, and the name said none
of that. A name that describes one caller invites the next reader to add a second
unit for their own caller, which is how a 24 GiB card ended up holding a 9B that
starved the 27B everything actually wanted ("What NOT to offer", above).

Named for the SLOT, deliberately, not the model. `tools/title-bakeoff` in
benchday rewrites this unit's `model` in place, so `qwen38_27b` would go stale
the first time the weights changed — the same dishonesty one axis over. What the
weights are belongs in `attributes` (`params_b`, `family`, `quant`, `context_len`,
`aa_index`), where a caller's requirement string can match on it.

**`aa_index` — how smart, as one number.** Every `class=llm` unit declares its model's
[Artificial Analysis Intelligence Index](https://artificialanalysis.ai/) score, so a caller
asks for capability instead of a size or a family: `require:class=llm,aa_index>=20`,
`aa_index=[15,25)`. Size is a poor stand-in for capability: Inkling 2 Mini (26.4B total,
5.4B active) ties Qwen3.8-27B (xhigh) on the index. The declaring rules:

- **The published score of the model**, the one AA prints. It is not a measurement of our
  quantization: our Q4 GGUF carries the vendor model's number.
- **One number for a model with several reasoning levels:** take the level that ranks
  highest (the first one in AA's ranking). The unit runs with reasoning on.
- **Scores are only comparable within one index version.** Today's values are v5.0.1.
  When AA moves to a new version, re-read every LLM unit's score at once, and update the
  callers' thresholds at the same time.
- **Not on AA:** leave `aa_index` out. An undeclared attribute never satisfies a
  requirement, so a caller asking `aa_index>=…` will never land on an unscored model.

Declared today (v5.0.1, read 2026-11-23): Inkling 2 Mini `20` (all `inkling_mini*` units).
AA moved to v5.0.2 by 2026-12-02; re-read then, Inkling 2 Mini is still `20`, and
Qwen3.8-Flash-Next is `28` (its own page and the Flash-Next vs Inkling comparison, both v5.0.2).

**A second family (2026-12-02).** xc-tower-ubuntu declares `flash_next` again (Strata,
Q2_0, `exclusive_device`, 22 GB VRAM + 45 GB host RAM, priority 110 like Inkling, not
`default`), with `family: qwen` and `aa_index: 28`, so a caller that needs a model other
than the writer's can say so: the Polity Shorts critic asks
`require:class=llm,family!=inkling,aa_index>=20`, which nothing satisfied while every LLM
unit was Inkling. Its card (gpu1) holds no speech tenant, and Inkling there sits idle
(generic demand is served warm by zz-whitby and zz-leaky), so the planner swaps them by
demand. Generic `require:class=llm` demand can now also land on it (`/fleet/units/plan`
warns so); a caller that needs Inkling's exact output says `family=inkling`. Config:
xc-setup `config/machines/xc-tower-ubuntu/harmony-brokers/llm-units.json`.

**Started into a full card, twice, the same day.** `require:class=llm,family!=inkling`
began answering 503 (`strata exited during startup (rc=1)`): Strata had been started on
GPU1 with 5-6 GiB free, shrank its expert cache to 0.41 GiB and died at
`cublasCreate: cuBLAS status 1`. Two holes, each fixed generally:

- **The planner counted memory held outside the plan as free for an exclusive claim.**
  A FLUX depth worker was 15+ min into a load, its facade reporting nothing resident;
  the broker's 900 s in-flight record lapsed, and 2 s later flash_next was LOADED there.
  An exclusive claim was fitted against the whole card once its tenants left; it now
  subtracts `_World.foreign` (capacity - measured free - the snapshot's placements),
  so it defers instead (livestack bcb4ef6f).
- **The broker granted flash_next "resident" from memory after this node evicted it**
  (its own idle sweep, or a direct evict), because a harmony-llm absence was only a
  probe sample. Each unit now reports `stopped` when it has no engine process and
  nothing listens on its port, and the broker believes that at once (31acf48d).

And a refusal is now a wait: admission carries the caller's `harmony_max_wait_s` as the
broker's `wait_s` (be51d407), so a briefly full card is planned again as it changes.
Proved through zz-whitby with an outside 18 GiB hold on GPU1: deferred 65 s with no
Strata start, loaded 46 s after the hold was released, HTTP 200.

**One prompt crashed a shared llama.cpp engine (2026-12-02 02:56:19, zz-whitby).** A
~50 KB test prompt with no whitespace segfaulted `llama-server` (kernel: segfault in
libc, fault 8 bytes above the stack pointer) and every request in flight on
inkling_mini got 502, another caller's long writer call among them. llama.cpp's
tokenizer splits text with a recursive regex, so a run with no whitespace boundary
costs stack per character: `llama-tokenize` (b12633, the Inkling GGUF) dies at ~26,000
characters of `x`, of spaces, or of plain Chinese under the default 8 MiB stack, about
320 B/char; prose with spaces is fine at any length. Fixed in 2a5d2450:

- llama.cpp units start through `prlimit --stack` (512 MiB; per-unit `stack_mb`), so
  anything that fits a 131072-token window tokenizes, and an over-long prompt reaches
  the existing 413 (`request (400013 tokens) exceeds the available context size`).
- `Engine.request_refusal`: an engine names the requests that would crash it, answered
  400 before a queue place. llama.cpp refuses an unbroken run over half what its stack
  holds (838,860 characters at 512 MiB).
- `require:class=nosuchthing` was answered 200: the path-derived `class=llm` overwrote
  the caller's clause. A caller clause the request contradicts is now a 503, nothing
  satisfies.

Verified on zz-whitby with a 700-token generation running alongside, engine pid
unchanged: 800 KB run 413, 50 KB run 200, 800 KB prose 413, 900 KB run 400,
`class=nosuchthing` 503. Deployed on zz-whitby and xc-tower-ubuntu (xc-setup 5b25983)
and zz-leaky (xc-setup, `config/machines/zz-leaky/harmony-llm.zzzzzzzzz-stackguard.conf`): a
50 KB run through zz-whitby to inkling_mini_long 200 beside a normal request, 900 KB 400.
zz-whitby's and zz-leaky's host brokers got bcb4ef6f and 31acf48d the same day (xc-setup,
`config/machines/<host>/hostd-placement-fixes.conf`, backported onto
livestack-e2bd4810-trial), and their harmony-llm the `stopped` report and the admission
wait; a request straight after the restart no longer meets a remembered residency floor.

**When to wait, and when to refuse (2026-12-02).** be51d407 offered the caller's
`harmony_max_wait_s` to every admission, so `require:class=llm,params_b=[100000,]` hung
120 s+ instead of a quick 503. The rules now:

- **Nothing ever declared meets the need: refuse at once** (503, nothing satisfies). Admission
  waits only for a need one of this node's own units meets (0a200438); another host's units
  are reached by fleet routing first.
- **A node that meets it is missing from the live fleet view** (restarting, re-announcing):
  `fleet_route` remembers every node row for REMEMBER_S (15 min), and when only a remembered
  node meets the need, the request waits for it within its budget, re-reading the view (647d42d6).
- **The view says warm, the node just restarted**: its `409 route_stale/not_resident` with no
  other target now sends it the request cold, so it may load (2b3ad041), instead of route_failed.
- **The card filled between grant and start**: Strata raises `NoRoom` instead of starting into
  it, and the request asks the broker for room again within its budget (6a8d8859).

Verified through zz-whitby: the impossible need 503 in 0.6 s; a need waiting for room on a
held card served after the hold ended (66 s); a request sent as zz-leaky restarted served in
8 s. Deployed on zz-whitby, zz-leaky and xc-tower-ubuntu (xc-setup 3619b3c).

**Open: GPU1 thrash on xc-tower-ubuntu.** flash_next (22 GB, exclusive) and
drama3_unconditioned (19 GB TTS, priority 25) both have only GPU1 and both are in demand during
a story run; the broker swaps them every minute or so (flash_next evicted 2 s after a 57 s
load, before serving). NoRoom stops the doomed starts, but each swap is a full reload.

**Almost nothing named it, which is the point of the requirement grammar.** The
benchday hub asks for
`require:class=llm,family=qwen,params_b=[20,30)` and never learned a unit name;
the same is true of jingway's provider chain and of every OpenAI-shaped caller
sending `"model": "local"`. What did name it: `policy_lab/profile_worker.py` and
`ui.html` here, and in benchday `ml/lora/chipgen` (`CHIPGEN_REMOTE_LLM_UNIT`),
`ml/lora/cs/judges.py` (`BENCHDAY_LOCAL_JUDGE_UNIT`),
`tools/title-bakeoff/set-unit-model.py`, and the `--served-model-name` lists in
`ml/lora/chip27b/`.

**A stale caller does not fail loudly, and that is a known gap.**
`_unit_for_model` resolves an unknown name to the FIRST declared unit rather than
refusing, so `"model": "llm_title"` still answers here — correctly today, because
card 1 declares exactly one unit. The moment it declares two, that fallback is
the "asked for a 27B, served a 9B" defect again. `_named_unit` already reports
the distinction; nothing yet refuses on it.

Historical passages in this file and in the archived OpenSpec changes that cite
`llm_title` are left as written: that was the name at the time, and rewriting
measurement narration to use a name that did not exist when it was measured makes
the evidence harder to trust, not easier.

### Native llama.cpp on Apple silicon

The broker must grant the local `/mlx0` device. Use a Metal-enabled binary and
one explicit `--device MTL0` in `extra_args`. The engine owns the loopback
address, port, context, parallelism and full offload setting. Automatic fitting
is disabled. Linux uses prlimit. Darwin uses a conservative tokenizer limit
based on the 512 KiB worker stack, including for tools and classifier inputs.

Set both `footprint_gb` and `ram_gb` to cover the working set. Check measured
host availability and the host reserve in addition to device fit. The startup
reader retains two placement flags. It must observe the Metal device and full
layer offload. The server uses the larger of the owned process's resident set
and its lifetime peak physical footprint from `proc_pid_rusage`. Missing
placement, unavailable process evidence or a measurement beyond the declared
bound stops the load and releases the child.

Stage the unit as a trial. Check generic route exclusion, a real admitted
response, classification, latency and memory under the intended concurrency
before enabling general service. A catalog dry run supplies no inference
evidence.

### One copy per host

When several nodes on one box DO declare the same unit — which the split above
no longer does here, but which is the general case — that must not mean every
node loads it.

Before loading a unit, a node asks whether a peer of its own kind already
**holds** it — resident, or still loading — and forwards there instead. Both the
request path and warm-on-start do this. Without it, a two-card host ran two
21.7 GB copies of one 27B, filled both cards, and had nowhere left to put a 3 GB
embedding unit.

The planner enforces the same thing one layer up, and that is where the real
fix lives: the host broker records every load it dispatches, and a unit whose
load is in flight is handed to the planner as a `Placement(loading=True)`. It
holds its card and cannot serve yet, so the SOFT_PIN restore and the pin floor
both count it as present and place nothing beside it, while a request waits for
it instead of loading a second copy elsewhere.

Two things that do NOT solve this on their own, and why:

- **`/admit`.** It answers "where may I put this?", and for a node with a free
  card the honest answer is "your own card", every time. Correct, and the wrong
  question — which is why warm-on-start does not route through it.
- **Checking residency.** A 27B is `resident: false` for the minutes it takes to
  load — long enough for a peer to look, see nothing, and load its own copy.
  `/health` therefore reports `loading` beside `resident`: a vLLM that is
  starting is a *claim* on that unit, and a claim nobody can see is no claim.

Which node warms is an operator decision, per node, via
`HARMONY_LLM_WARM_ON_START`. Nothing elects it — a node cannot infer another's
willingness to warm, and a node that warms nothing still serves, by forwarding.

### Embedding units

A node can serve embeddings alongside generation. Declare a unit whose launch
line starts vLLM for pooling and the rest follows on its own:

```jsonc
{ "name": "embed_multi", "model": "Qwen/Qwen3-Embedding-0.6B", "port": 8205,
  "footprint_gb": 3, "gpu_fraction": "0.12", "max_model_len": "8192",
  "extra_args": "--runner pooling --max-num-seqs 32", "residency": "UNPINNED",
  "attributes": { "params_b": 0.6, "family": "qwen", "dim": 1024 } }
```

Note what is NOT declared: `class`. It is DERIVED from `--runner pooling` (or
`--task embed`, the pre-v0.10 spelling — vLLM 0.28 rejects that one outright
with `unrecognized arguments`, so check which your build takes), because what kind of work a unit
serves is a launch-line fact like `thinking` and `tools` — a vLLM started for
pooling answers `/v1/chat/completions` with a 400 and vice versa, so a
hand-declared `"class": "llm"` beside `--task embed` is an attribute that lies:
it matches a chat request and the unit then refuses it.

Turning thinking OFF is a parameter every caller spells one way,
`chat_template_kwargs: {"enable_thinking": false}`, but not every model reads
that switch. A unit whose model spells it otherwise declares the spelling as
`thinking_off`: request fields Harmony adds to any request that turns thinking
off (`engines.model_dialect`). `chat_template_kwargs` in it merge into the
caller's; other fields are set unless the caller set them; the caller wins.
Inkling-2-Mini always reasons, and its template reads only `reasoning_effort`.
Effort "none" alone still reasoned past 16000 tokens on a long story prompt, so
its unit carries `"thinking_off": {"chat_template_kwargs": {"reasoning_effort":
"none"}, "thinking_budget_tokens": 1024}`. llama.cpp then ends the thinking
after 1024 tokens (the prompt answered in 45 s). A budget of 0 made the model
loop on empty thinking blocks, so it is never 0 (2026-11-30).
Cut off at the budget without a word, about one answer in four came back empty;
its unit also sets `"reasoning_budget_message": "Thinking time is over. Write
the final answer now."`, which llama.cpp injects before ending the thinking.

Callers say `require:class=embed`, or nothing at all — `class=embed` is derived
from the `/v1/embeddings` path exactly as `class=llm` is derived from
`/chat/completions`, so an ordinary OpenAI embeddings call routes correctly with
no requirement string. Health probes follow the unit: a pooling unit is probed
with `/v1/embeddings`, never a chat completion it would refuse.

`systemd/` holds the deployed units and drop-ins for this two-card host,
comments included: card 1 never idle-evicts (it has no other tenant, so evicting
frees memory nobody can use, and a reload costs ~50 s against a 35 s title
timeout), card 0 evicts after 15 minutes because it shares with the OCR and TTS
workers.

**This is a copy of a deployed file, not the deployment.** Changing it here does
not change the running service; sync deliberately.

## Engine units (2026-10-02): a non-vLLM engine on a card

`/etc/harmony/llm-units.json` on node-a now declares TWO units for
card 1: `llm_general` (vLLM, `default: true`) and `flash_next`
(Qwen3.8-Flash-Next through Strata, `exclusive_device: true`,
`engine: "strata"`, `ram_gb: 45`, `min_residency_s: 180`, `priority: 110`).
Deploy paths:

| What | Where |
|---|---|
| Strata checkout (rev pinned) | `~/strata/strata` (`STRATA_VERSION` = `e416ba57…`) |
| run config + engine log | `~/strata/strata/strata-q2_0.json`, `strata-q2_0.log` |
| model + pack + MTP | `~/strata/Strata-data/{models/Q2_0,packs/q2_0,mtp/rt}` |
| engine (prebuilt) | `~/strata/strata/engine/strata` |
| verification | `~/strata/strata/strata.sh verify` (`PORT=8191`) |
| units file | `/etc/harmony/llm-units.json` (backup `.bak-20261002`) |

The engine runs card 1 only (`--gpu 1` in the unit's `extra_args` — the setup's
default was a two-card layer split). **`HARMONY_LLM_COLOAD=0` must stay off**
on a multi-unit node (its drop-in is disabled as
`80-coload.conf.disabled-20261002`): acquiring one unit used to evict the
others in this process, stopping a just-loaded Flash-Next mid-request.
Full runbook: `HARMONY.md` "Engine units"; design record:
`_plans/harmony-engine-units.md`.

### node-g (2026-10-18): a Strata unit sized like any other, and speed routing

node-g's node declares one unit, `flash_next`, with `footprint_gb`, `ram_gb`
and `max_concurrent` and NO `exclusive_device`: the adapter holds the engine to
min(grant, footprint) through `--vram-reserve-mib`, and the planner evicts the
card's speech tenants because the space is needed. Copies of what is deployed:
`systemd/node-g/harmony-llm.service` and `llm-units-node-g.example.json`.
The node also measures every answer's decode rate and first token per unit,
publishes them as fleet `inventory`, routes a request whose `harmony_prefer`
names a speed metric to the fleet's measured-fastest node, and explains that
choice without executing it at `POST /harmony/route`. Full account and the
measured numbers: `HARMONY.md`, "Speed as evidence".

## Changing the classifier principal table: reload, don't restart

`/v1/classifier` authenticates against the principal file named by
`LIVESTACK_FLEET_TOKENS_FILE` (mode 0600, owned by the service user). Every node that
serves `/v1/classifier` to the same callers needs the same table: a principal added on one
node must be copied to the others, then `systemctl reload harmony-llm` on each. It used to be read once at import, so
adding a principal meant a restart, which kills in-flight requests and drops the
vLLM units. Now:

    systemctl reload harmony-llm        # = kill -HUP $MAINPID (ExecReload)
    journalctl -u harmony-llm -n 20 | grep 'principals reload'

SIGHUP re-reads the same source and swaps the table in one reference assignment
(a request sees the old table or the new, never a mix). Every reload logs one
`[classifier] principals reload: ...` line: `swapped: N principal(s) ... added/removed`
names (principal names only, never tokens), or `KEPT old table: <reason>` for an
unset source, empty/unreadable/malformed/group-readable file, or any rejected
entry (a partial table is refused). Startup keeps its fail-closed behaviour; only
the reload prefers the last good table. Unit-file note: hosts using a copy of
`systemd/harmony-llm.service` need `ExecReload=/bin/kill -HUP $MAINPID` (a
drop-in works); the process itself needs the new code once, i.e. one restart.
Scope: only the classifier table. `LIVESTACK_NODE_TOKENS*` (lease/model levers)
still needs a restart. Test: `node-py/tests/test_classifier_principals_reload.py`.

### Shared credit policy

Opted-in clients send one chat request with the usual Harmony requirements to
the mesh-only policy service. It matches explicit and derived needs before
requesting a GPU. When no supported provider can serve the request within
budget, the policy relays the original chat to the existing Harmony router on
loopback port 8188. The normal fleet admission, lease, queue and placement
rules apply there. Explicit model names, local-only constraints, region pins,
images and native grammars stay on the original router. Embeddings continue
to use that router directly. There are no synthetic GPU units for hosted models.

The [Luna](https://artificialanalysis.ai/models/gpt-6-luna/) and
[Haiku](https://artificialanalysis.ai/models/claude-haiku-5-5) profiles use
the Artificial Analysis Intelligence Index v5.1.1 at the selected effort
(2026-12-28). Compare vintages carefully with the local catalog above.

| Profile | Effort | Index | Preferred for |
| --- | --- | ---: | --- |
| `gpt-6-luna` | max | 24 | Text and JSON |
| `claude-haiku-5-5` | medium (default) | 22 | Function calls |

[Luna](https://developers.openai.com/api/docs/models/gpt-6-luna) uses stateless
Responses with `store: false` because Chat Completions rejects max effort.
[Anthropic's compatibility endpoint](https://platform.claude.com/docs/en/cli-sdks-libraries/libraries/openai-sdk)
ignores `reasoning_effort`. Eligibility includes each endpoint's schema and tool
limitations. Hosted responses are buffered and returned as chat JSON or SSE.
If an eligible attempt fails before emission, Harmony can try the other
provider before local admission. Local streams are relayed as they arrive.

#### Deployment

Install a pinned Livestack archive (directories `node-py/livestack_node` and
`node-py/examples/harmony-llm`) under `~/.local/share/harmony-credit-policy` on
the host in `systemd/harmony-credit-policy.service`. The user service runs one
process with the Harmony router virtualenv. Bind only to the mesh interface.
Keep `~/.config/harmony-credits` mode 0700 and files mode 0600. Only this
host holds `openai-key`, `claude-key`, `usage.sqlite` and `policy.json`.
Preserve the ledger when deploying. Read keys at startup. Install each
policy update by atomic rename in the same directory. The next request
reads the new grants and bearer tokens. Invalid configuration fails closed.

Provision a distinct random bearer token of at least 32 ASCII characters per
client. The policy's `clients` object maps service names to these tokens.
The two other required fields, `openai_cents` and `anthropic_cents`, each
accept an integer US-cent cap per UTC calendar month (zero disables calls)
or an allocation with a known expiry, for example

```json
{"remaining_cents": 1000, "expires_at": "2027-01-15T00:00:00Z"}
```

For subscription credits, use the grant form with the **verified portion**
allocated to Harmony, minus any reserve for outside use. For the same expiry,
the amount is a total allocation that includes prior Harmony spend. The
ledger deducts usage from it. A different expiry starts a new window.
Keep a single window per provider and update it only when the grant renews.
Admission stops two minutes before expiry. Do not use an automatic monthly
reset for a grant renewing on a different schedule.

When renewal dates are unknown, use `{"rolling_31d_cents": 1000}` for a
$10 limit over any 31 consecutive days. There is no calendar reset. SQLite
keeps the current UTC hour and up to 744 previous hours per model. An old
charge stops counting at the end of its hour plus 31 days. Switching into
rolling mode carries all prior spend and reservations into the first hour.
Switching back to a dated or calendar allocation starts a new window, so
confirm a fresh grant before doing that. A provider billing refusal stops
rolling requests to that provider until the next UTC day.

Run `credit_grant.py` as the policy service user to inspect the estimate,
install a verified grant or disable a provider. It preserves all credentials
and the other provider's budget. Use `rolling-31d` for a recurring allowance
or an ISO 8601 expiry with timezone for a dated grant. Update a dated grant
when the next allowance appears on the billing page.

```sh
cd ~/.local/share/harmony-credit-policy/node-py
harmony_credit_grant() { PYTHONPATH=. ~/.local/share/harmony-router/venv/bin/python examples/harmony-llm/credit_grant.py "$@"; }
harmony_credit_grant show
harmony_credit_grant openai "$OPENAI_CENTS" rolling-31d
harmony_credit_grant anthropic "$CLAUDE_CENTS" rolling-31d
```

Use `harmony_credit_grant openai 0` or `harmony_credit_grant anthropic 0` to stop new provider calls.
The estimate reflects existing reservations and any billing refusal.
Disabling and restoring the same grant preserves that accounting.

The [OpenAI](https://developers.openai.com/api/docs/guides/chatgpt-api-credits)
and [Claude](https://platform.claude.com/docs/en/about-claude/api-credits-for-subscribers)
billing pages show promotional credits. Turning off auto-recharge still
allows purchased credits to be spent. Neither inference key exposes the
promotional balance. Authenticated `GET /harmony/credits` reports the local
ledger estimate, spend including reservations, period, exhaustion latch,
minimum reservation and cooldown. Other applications' spend and changes
to the provider account are invisible to this ledger.

Before a network write, SQLite reserves a full context at long-context prices
and the requested output budget. Observed input and output usage, including
reasoning, replaces the reservation. Cached inputs count at full price.
Ambiguous charges stay reserved. For dated or calendar limits, a billing
refusal blocks the model for the window across clients and restarts.
Ordinary throttling pauses the
provider for one minute, authentication failures for one hour. An unavailable
ledger prevents cloud dispatch. Keep rates aligned with the model pricing.

The app receives only its own private JSON file containing `baseUrl` set
to `http://100.64.0.7:8191/v1` and `token` set to its scoped client token.
Use `attune.json` for the Attune server, `overlord.json` for a dedicated
Overlord host, and `overlord.<account_id>.json` for an authorized hub account.
Verify both clients with synthetic requests and an unauthorized 401 before
enabling production traffic. Inspect `x-harmony-route` (credit or local)
and `x-harmony-model` (hosted model). Never copy policy.json or a provider
key to a client. To opt out, remove the client file before starting the app.
