# yakgrid-llm-routing Specification

## Purpose
How YakGrid routes an LLM request across hosts and regions: which targets are eligible,
from whose vantage they are ranked, what a routed request may and may not cause at its
target, and how routing behaves when the control plane is far away or unreachable.

## Requirements

### Requirement: Region eligibility precedes readiness
Ranking SHALL remove every target outside the request's allowed regions before it
applies warm-before-cold, the finish-time rule, preferences, distance or load. A target
whose node declares no region SHALL be ineligible under any region restriction. Every
removed target SHALL appear in the ranking record with the clause that removed it.

#### Scenario: Warm forbidden target does not suppress cold allowed target
- **WHEN** a request allowed only in `cn` is ranked over a fleet where a `na` node is warm
  for it and a `cn` node is cold for it
- **THEN** the `cn` node is the chosen target and the `na` node is listed as filtered by
  region

#### Scenario: Unknown region is not allowed
- **WHEN** a request allowed only in `na` is ranked and a satisfying node declares no region
- **THEN** that node is filtered and never chosen

### Requirement: Ranking uses the caller's vantage
Fleet routing SHALL rank distance from the caller's vantage: the entry node's own region
(`region:<r>`) unless the request states a narrower one. It SHALL NOT rank from the fleet
broker's own probes when the broker is in a different region from the entry node.

#### Scenario: Nanjing entry prefers Nanjing
- **WHEN** a `cn` entry node routes a request that a warm `cn` node and a warm `na` node
  both satisfy equally, and the fleet broker it reads runs in `na`
- **THEN** the `cn` node ranks first, and the route record names the vantage used

### Requirement: Region policy comes from the principal
A principal's allowed regions SHALL come from the fleet principal table. A request MAY
narrow them with `yakgrid_regions`; a request that names a region outside its principal's
allowance SHALL be refused with a 403 naming the region and the allowance. A principal
with no allowance configured SHALL be unrestricted.

#### Scenario: Narrowing is honoured
- **WHEN** a principal allowed `na,cn` sends `yakgrid_regions: ["cn"]`
- **THEN** only `cn` targets are eligible

#### Scenario: Widening is refused
- **WHEN** a principal allowed `cn` sends `yakgrid_regions: ["na"]`
- **THEN** the response is 403 naming `na` and the allowance `cn`, and nothing is routed

### Requirement: A request routed to a warm target is served resident-only
A routed request SHALL carry the routing node's id and the expectation it was routed
under (`warm` or `cold`). A receiver of a `warm`-routed request SHALL serve it only from
a unit that is resident, satisfies the request's requirement, and has an execution slot;
the satisfaction check and slot acquisition SHALL be one step, and the unit SHALL NOT be
evicted while the request holds the slot. Otherwise the receiver SHALL answer
`409` with `{"error": "route_stale", "reason": "not_resident" | "unsatisfied" |
"saturated" | "policy", "unit": …}` before sending any body byte. A receiver SHALL NOT
admit, load, swap, or forward a `warm`-routed request, and SHALL NOT route any routed
request again.

#### Scenario: Unit evicted since the view
- **WHEN** a `warm`-routed request reaches a node whose satisfying unit was evicted
- **THEN** it answers 409 `route_stale` / `not_resident` and no load starts on that node

#### Scenario: Saturated target
- **WHEN** a `warm`-routed request reaches a unit at `max_concurrent` with its queue full
- **THEN** it answers 409 `route_stale` / `saturated` without queueing the request

### Requirement: A request routed to a cold target may load through its host broker
A `cold`-routed request (chosen by the finish-time rule) SHALL be admitted by the
receiver's own host broker exactly as a local request is, and SHALL NOT be routed again.

#### Scenario: Cold route loads locally at the target
- **WHEN** a request is routed `cold` to a node with no satisfying unit resident
- **THEN** that node's host broker admits the load and the node serves the request

### Requirement: Stale routes are retried once, never mid-stream
On a `route_stale` refusal, a connection failure before any response byte, or a 429, the
routing node SHALL try the next eligible candidate once, then fail with the refusals of
both attempts. It SHALL NOT retry after any response byte has reached the caller, and a
streaming response SHALL hold its execution slot until it completes or the caller
disconnects, regardless of view age.

#### Scenario: One retry then an explained failure
- **WHEN** the first and second candidates both answer `route_stale`
- **THEN** the caller gets an error carrying both targets and both reasons, and no third
  target is tried

#### Scenario: No replay after streaming began
- **WHEN** a target fails after streaming the first chunk
- **THEN** the caller's stream ends with an error and the request is not sent elsewhere

### Requirement: Routed requests travel as asked
Every forward — fleet-routed or to a same-host peer — SHALL carry the caller's
requirement (`model: "require:…"` and/or `yakgrid_requires`), preferences, region
restriction, owner and authorization headers unchanged; only the receiver resolves the
requirement to a unit.

#### Scenario: Peer forward keeps the requirement
- **WHEN** a request `require:class=llm,context_len>=131072` is forwarded to a same-host peer
- **THEN** the peer receives the same requirement, not a unit name

### Requirement: The peer shortcut is same-host and resident only
On the request path, a node SHALL defer to a peer without asking a broker only when the
peer is on the same host, has a resident (not loading) unit whose attributes satisfy the
requirement, and answers its health probe. Cross-host deferral SHALL go through fleet
ranking.

#### Scenario: Remote holder is not probed per request
- **WHEN** the only holder of a satisfying unit is on another host
- **THEN** the request path makes no health probe to that host and the decision comes
  from the fleet ranking

### Requirement: Requests with no warm local option are ranked over the fleet
When the entry node has no resident, unsaturated unit that satisfies a request within its
allowed regions, it SHALL rank the request over its regional view before admitting a
local load, whether or not the request states a preference. A local load SHALL win only
when the ranking chooses this node.

#### Scenario: Warm in-region peer beats a local load
- **WHEN** an indifferent request enters a node with nothing resident and a warm,
  satisfying node exists in the same region
- **THEN** the request is routed `warm` to that node and no local load starts

### Requirement: Router mode
A router (a yakgrid-llm facade with no units) SHALL route every request by the rules above
and serve none itself. It SHALL expose the OpenAI-compatible `chat/completions`,
`completions` and `embeddings` endpoints and the `/yakgrid/route` dry run, parse the
request language with the same code as the facade, and refuse (404, naming the path) any
other `/v1` endpoint, which only specific nodes serve. An embeddings need SHALL be routed
by the facade's one-embedding-space rule: a need met by embedders of different models is a
400, never a choice by distance.

#### Scenario: Localhost router
- **WHEN** a caller sets `base_url` to a router-mode node on its own machine
- **THEN** its requests are served by the ranked target and the response is the target's,
  byte for byte

### Requirement: A router is never a routing target
A router-mode node SHALL NOT register with any host or fleet broker as a serving node,
and SHALL NOT appear as a target in any fleet view or ranking. It MAY report its own
liveness and version on a local health endpoint.

#### Scenario: Router absent from the fleet view
- **WHEN** a router-mode node is running on a requester machine
- **THEN** no fleet broker's `/fleet` view lists it, and no ranking chooses it

### Requirement: A router holds no fleet credential
A router-mode node SHALL forward the caller's `Authorization` and owner headers unchanged
and SHALL NOT attach a fleet or delegating token of its own. A request the caller sent
without credentials SHALL reach the target without credentials.

#### Scenario: Anonymous caller stays anonymous
- **WHEN** a caller with no `Authorization` header sends a request through a localhost router
- **THEN** the target receives no `Authorization` header and records the request as unowned

### Requirement: Router and serving nodes share the routing contract version
A router SHALL send its routing-contract version with every routed request. A target
that does not support that version SHALL refuse with a 409 naming both versions rather
than serve under a contract the router did not expect.

#### Scenario: Skewed router
- **WHEN** a router on contract version 2 routes to a target that supports only version 1
- **THEN** the target answers 409 naming versions 2 and 1, and the router's record shows it

### Requirement: Bounded use of a stale view
A routing node SHALL refresh its regional view on the view's TTL. If the fleet broker is
unreachable, it MAY keep routing on the last view until the view reaches the configured
maximum stale age; past it, it SHALL use only local and same-host options, as a node
without a fleet broker does. Each route record SHALL carry the view's age. A view SHALL
never authorise anything: identity, policy and capacity are checked at the target.

#### Scenario: Broker partition within bound
- **WHEN** the fleet broker becomes unreachable and the cached view is younger than the
  maximum stale age
- **THEN** requests keep being routed and their route records show the view age

#### Scenario: Broker partition beyond bound
- **WHEN** the cached view is older than the maximum stale age
- **THEN** the node stops routing across hosts and says so in the route record

### Requirement: Route records join across hops
Every routed request SHALL carry a request id (the caller's `x-request-id` if present,
else one minted by the first routing node), unchanged across hops. The routing node's
record SHALL name the vantage, view age, regions applied, candidates with reasons, the
chosen target and expectation, and any `route_stale` refusals; the target's demand record
SHALL carry the same id.

#### Scenario: Join entry and target records
- **WHEN** a request is routed from a `cn` router to a `cn` GPU node
- **THEN** the router's route record and the GPU node's demand record share one request id

### Requirement: One requirement evaluator
The facade, the fleet ranking and the planner SHALL evaluate requirements with one
implementation, including negation: `{"not": v}` is satisfied when the attribute is
declared and not equal to `v`; `{"not": [a, b]}` when it is declared and not any of them.
An undeclared attribute SHALL satisfy no clause, negated or not.

#### Scenario: Negation excludes
- **WHEN** a request requires `family: {"not": "gemma"}` and units of families `gemma`
  and `qwen` are resident
- **THEN** only the `qwen` unit can serve it

#### Scenario: Undeclared attribute fails negation
- **WHEN** a request requires `refusals: {"not": "stock"}` and no unit declares `refusals`
- **THEN** nothing satisfies it

### Requirement: Classifier output estimates follow the question contract

For a classification request with a nonempty bounded question map the request router SHALL price one output token per question. It SHALL pass that estimate to initial and subsequent placement, outstanding sends and the route record. This estimate SHALL NOT alter the request body, queue eligibility, regions or model constraints. The normal chat estimate SHALL remain unchanged.

#### Scenario: A saturated fast worker competes with an idle worker
- **WHEN** a one-question classifier request can finish sooner on the idle compatible worker
- **THEN** placement prices one output token and the route receipt records that count
- **AND** the backlog estimate for the chosen worker accounts for that same request

#### Scenario: Several decisions are transported together
- **WHEN** a classifier request contains three questions
- **THEN** its output estimate is three regardless of how many choices each question offers

#### Scenario: An ordinary chat shares the endpoint family
- **WHEN** a chat completion supplies an output limit or leaves it unspecified
- **THEN** its estimate follows the existing chat contract, even if its body contains a questions field

### Requirement: Guarded requester router archive activation

A guarded archive upgrade SHALL stage the selected revision independently of the running installation and verify the requested prior revision, unchanged launcher and routing settings, local loopback listener ownership and zero-unit role. It SHALL require a bounded quiet period and a fresh check for pending and connected inbound clients at cutover. Any missing evidence, concurrent change or busy deadline SHALL leave the prior installation active. A successful upgrade SHALL demonstrate a matching contract and revision and a route selecting a target.

#### Scenario: A reader is still connected
- **WHEN** a requester has an open HTTP or WebSocket connection or a pending accept through the deadline
- **THEN** the guarded update reports busy and leaves the source and service unchanged

#### Scenario: A reader timed out
- **WHEN** only upstream sockets remain on a verified zero-unit requester and the listener is quiet for the required interval
- **THEN** the installer may switch to the pinned revision
- **AND** the same guard cannot be used for a serving node or a broker

### Requirement: Independent fleet readiness observations

For the observe-only fleet broker, unrelated residence probes SHALL progress independently up to a fixed worker limit. Only a successful reading of a current peer SHALL certify its liveness. Overlapping observations SHALL preserve canonical peer and placement order and existing eligibility, age and backoff rules. A host broker that can dispatch actions SHALL retain its serialized snapshot behavior.

#### Scenario: A slow peer cannot hold back a healthy node

- **WHEN** a fleet snapshot has a free worker and a slow peer is awaiting a response
- **THEN** an eligible independent peer can complete and record its own successful reading before the slow request returns
- **AND** the healthy peer receives only one residence request in that snapshot

#### Scenario: A late failure does not refresh a peer

- **WHEN** a probe fails while other observations succeed
- **THEN** it does not certify life and the ordinary membership, degradation and placement rules apply
- **AND** the result contains at most one placement per canonical node and kind as before

### Requirement: Readiness reporting is bounded independently

An observe-only fleet view SHALL issue at most six capability reads simultaneously across its concurrent requesters. Overlapping requests SHALL NOT start a second capability probe for an outstanding peer. They SHALL retain the peer row and never infer readiness from missing, failed or expired observations.

#### Scenario: A descriptor is still outstanding

- **WHEN** a view is waiting for a peer and a second view requests that peer
- **THEN** the second request starts no duplicate probe or recursive wait
- **AND** a different peer can report its successful observation during the same window

#### Scenario: A descriptor fails after its last value expired

- **WHEN** an expired descriptor cannot be refreshed
- **THEN** the peer remains visible with a named failure and the old descriptor cannot certify readiness

#### Scenario: Missing nodes occupy the front of the roster

- **WHEN** descriptors expire together for a full window of missing peers and a peer with current residence proof
- **THEN** the peer with current proof can refresh before the missing peers complete
- **AND** all eligible peers still receive their one descriptor read in that round

### Requirement: Capacity is measured for the requested unit

The router SHALL evaluate a candidate's measured free memory and reclaim against units that can serve the complete request, honoring specialist-only attributes. A resident or cold unit that cannot serve the request SHALL NOT establish warmth, waive a shortfall, or cause a refusal by its own size. Ranking SHALL prefer an eligible unit that fits without eviction over one needing reclaim at the same distance and SHALL retain a node with inconclusive memory evidence for host admission.

#### Scenario: Another model cannot fit

- **WHEN** a cold node has one eligible 9.1 GB unit, an unrelated 22.5 GB unit and 12.7 GB free
- **THEN** the node is eligible for cold routing regardless of unit declaration order

#### Scenario: A smaller resident cannot serve the request

- **WHEN** all eligible units would exceed measured free memory plus permitted reclaim
- **AND** an ineligible unit is already resident
- **THEN** ranking rejects the candidate and records the measured shortfall for an eligible unit

#### Scenario: Room is inconclusive

- **WHEN** one eligible cold unit is too large and another has no measured footprint
- **THEN** the router does not reject the node for a proven memory shortfall and does not count it as known to fit

### Requirement: Warm LLM placement observes an explicit wait allowance

For a request specifying a JSON queue budget the LLM router SHALL carry the budget through first placement, explanation and default placement replay. Where every candidate in the finish-time comparison is warm and measured, and the normal winner would exceed that budget, it SHALL prefer a worker with a measured immediately available slot under the caller's urgency. It SHALL preserve all hard filters, model requirements, payload, queue budget and attempt limits. The bound applies to queue delay alone. A refusal SHALL be recorded as such.

#### Scenario: A quicker decode cannot start in time

- **WHEN** a caller allows ten seconds in the queue, a warm target has twelve seconds of estimated waiting and a two-second service estimate, and a second warm target can start now but has a twenty-second service estimate
- **THEN** placement and its explanation pick the second target and distinguish the queue and service components

#### Scenario: A full worker reports zero seconds

- **WHEN** the alternative has no free slot for this urgency, lacks queue evidence, or the winning target exactly meets the wait budget
- **THEN** the existing ordering is preserved

#### Scenario: The chosen worker refuses admission

- **WHEN** a worker answers HTTP 429 during LLM dispatch
- **THEN** the router passes the refusal back once, records the attempt as 429 and does not try another worker or trigger a load

### Requirement: Bounded initial discovery for routing
When background refresh is enabled and a fleet source is configured, a requester SHALL report unavailable for routing until a valid fleet view is available. Incoming routing operations SHALL share one initial wait budget measured from startup of at most three seconds and no greater than the fetch timeout. They SHALL NOT perform discovery themselves, prolong that budget, or extend stale validity. A public health response SHALL conceal the source.

#### Scenario: Cold start with concurrent requests
- **WHEN** several requests arrive before the initial view is published and it arrives in budget
- **THEN** the requests proceed through normal selection using the background view and no extra discovery is issued

#### Scenario: Startup deadline and recovery
- **WHEN** no valid view has arrived within the shared budget
- **THEN** requests and readiness report an explicit failure without a fresh wait on every request and a later valid background refresh restores normal operation

### Requirement: A collapsed unit does not keep long answers

A resident unit whose measured decode rate is below the collapse floor SHALL NOT count as ready for an answer that would take longer than the short-answer limit there, even with a free slot. The request SHALL be ranked over the fleet by expected finish time, and SHALL stay when no eligible target finishes sooner. A unit without a measured rate SHALL NOT be treated as collapsed.

#### Scenario: Near, free and collapsed

- **WHEN** a request without a speed preference allows 2,500 tokens, the entry node's unit measured 1.6 tok/s and has a free slot, and another warm eligible node measured 67 tok/s
- **THEN** the request is forwarded to the other node with trigger `slow`

#### Scenario: Slower but healthy

- **WHEN** the entry node's unit measures above the floor, was never measured, or the answer is short
- **THEN** placement is unchanged

### Requirement: Background work waits briefly for a fast unit

When the best target is a collapsed unit and an eligible unit measured above the floor is only momentarily unavailable, a request with background urgency SHALL wait for it for a bounded time of at most half of its wait allowance, and SHALL then be served by the best target there is. The time waited SHALL be deducted from the allowance. Requests of any other urgency SHALL NOT wait.

#### Scenario: The fast unit comes back

- **WHEN** the fast node regains room during the wait
- **THEN** the request goes there with its remaining allowance

#### Scenario: It does not come back

- **WHEN** the bound passes
- **THEN** the collapsed unit serves the request

### Requirement: A collapsed unit is a named fault

A node SHALL name each resident unit whose measured decode rate is below the floor in its health answer, and SHALL log the fault at a bounded rate.

#### Scenario: Up but collapsed

- **WHEN** a resident unit measures 1.6 tok/s
- **THEN** `/health` lists it under `slow_units` with that rate

### Requirement: Reserved engine slots serve bounded text jobs

A worker MAY declare a bounded response reserve smaller than its engine slot count. The worker SHALL admit only validated single, non-streaming, text-only chat requests with explicit output and bounded input to this capacity. All requests SHALL count against the full engine maximum. Other requests SHALL also count against a separate ceiling equal to that maximum minus the reserve. Neither caller identity nor any client declaration SHALL confer eligibility. Missing configuration SHALL preserve existing capacity behavior. Invalid declarations SHALL be rejected.

#### Scenario: Long work saturates general capacity

- **WHEN** three long jobs occupy a five-slot unit with two reserved slots and another long job is waiting
- **THEN** a bounded background job can use the fourth slot and another unaged background job cannot take the last slot
- **AND** a bounded interactive job can use that last slot without resubmitting or changing any request

#### Scenario: Releasing capacity

- **WHEN** a slot is released or a waiting job is cancelled or expires
- **THEN** the highest-urgency eligible waiter is served first with FIFO among equals
- **AND** the original waiting bound, aging, cancellation and deadlines apply

#### Scenario: Ordinary traffic and misleading inputs

- **WHEN** a call streams, includes non-text content, lacks a single valid cap, requests multiple outputs or exceeds the input allowance
- **THEN** the worker cannot count it as bounded text work and ordinary background traffic still leaves room for a general interactive call

#### Scenario: A router compares different jobs

- **WHEN** a worker reports protected capacity, ordinary saturation and spare physical slots
- **THEN** the router and worker distinguish the offers for bounded and ordinary calls without changing the measured total, urgency, hard filters, attempt limit or request body

### Requirement: A disconnected completion releases local placement

After reading a completion or chat body the node SHALL cancel its pending broker admission connection and stop its admission retries when the caller disconnects. It SHALL also cut the connection on task cancellation. A disconnect observed before engine submission SHALL prevent new inference work and produce one HTTP 499 demand outcome with elapsed waiting time. A connected caller SHALL retain its existing refusal, grant and wait allowance.

#### Scenario: A disconnected caller is ahead of a live request

- **WHEN** the first caller leaves while a cold placement waits inside the broker
- **THEN** the broker observes the closed connection, releases the wait and lets the live request advance without waiting for the first caller's allowance

#### Scenario: The caller departs before a retry or another placement

- **WHEN** the caller disconnects during a retry delay or a new admission after an eviction
- **THEN** no further placement starts, any held queue slot is released and the request records abandonment

#### Scenario: A caller remains connected

- **WHEN** the broker gives a definitive refusal or an ordinary grant
- **THEN** the proxy handles that answer without extra attempts or a different target

### Requirement: Active readiness is renewed before expiry

An observe-only fleet broker with a positive descriptor lifetime SHALL allow an active peer with measured residence, fresh membership and an explicit ready descriptor to renew during the last third of its lifetime, at most five seconds early. The existing concurrency limit and single refresh owner SHALL apply. Scheduling SHALL NOT extend a descriptor lifetime. A missing, failed or negative observation SHALL NOT be advanced for renewal. A dispatching host SHALL retain its existing cadence.

#### Scenario: A second reader arrives during renewal

- **WHEN** an ordinary fleet read starts a renewal of an active peer before expiry and the response has not completed
- **THEN** a concurrent reader can see the original positive observation only for its remaining lifetime
- **AND** no duplicate read or wait is started

#### Scenario: Renewal cannot establish readiness

- **WHEN** the original deadline passes without a new proof or the renewal fails earlier
- **THEN** the observer reports pending or failed readiness respectively
- **AND** only a new positive observation from the current registration can supply readiness again

### Requirement: Cold observer publication requires an inventory

For an observe-only broker with registered or seeded peers, the first successful HTTP fleet response SHALL follow a completed residence snapshot in that process. The first reader MAY perform one such snapshot under the normal observation lock. A reader overlapping an incomplete first observation SHALL NOT wait on the owner or start another snapshot. It SHALL return a named temporary failure. This rule SHALL NOT cause additional observations on dispatching hosts, empty rosters or subsequent reads.

#### Scenario: A reader precedes the first reconcile

- **WHEN** a healthy peer provides its model attributes only through residence and the first read arrives before the periodic reconcile
- **THEN** the view includes its measured unit with normal membership and descriptor checks
- **AND** later reads use the ordinary observer state

#### Scenario: A cold peer is still being measured

- **WHEN** a second reader arrives before the initial observation completes
- **THEN** it gets HTTP 503 with a named pending condition and no further probe
- **AND** once the owner finishes a normal read can succeed

#### Scenario: A peer is not reporting

- **WHEN** a completed snapshot finds no usable units
- **THEN** the observer preserves the ordinary membership and failure information
- **AND** it does not probe again on every fleet read

### Requirement: Initial observer publication can require measured service classes

An observe-only broker configured with startup service classes SHALL publish its first complete discovery response only after every required class is present in one current view, or the 30-second registration window has expired. Each class SHALL be supported by an explicitly ready fresh peer with a measured unit declaring that class. This condition SHALL NOT trigger additional probes, authorize a target or extend the lifetime of an observation.

#### Scenario: Registration is incomplete

- **WHEN** a required class is missing before the startup deadline
- **THEN** the discovery response is HTTP 503 with a named pending reason and missing classes
- **AND** an overlapping partial read cannot claim a complete view from another reader

#### Scenario: All classes arrive together

- **WHEN** a current view meets all startup classes
- **THEN** it can be published and the gate opens
- **AND** a subsequent loss remains visible under the ordinary rules

#### Scenario: A registration never arrives

- **WHEN** the deadline passes with required classes missing
- **THEN** the observer returns the measured inventory with an explicit degradation naming the missing classes
- **AND** it publishes no substitute service

#### Scenario: No declaration applies

- **WHEN** the broker dispatches work or no startup classes are configured
- **THEN** it keeps the usual first inventory behavior

### Requirement: Active model warming protects a stopped dictation from post-stop timeout

While an upstream speech node on a dictation session reports fresh `warming` heartbeats, the router SHALL treat that load progress as activity rather than post-stop silence and SHALL NOT expire the session on the no-partial post-stop budget solely because wall time since stop exceeded it. This protection SHALL be bounded by the configured cold admission ceiling from attempt start; after heartbeats stop, any remaining post-stop budget SHALL be measured from the last heartbeat or from stop, whichever is later.

#### Scenario: User stops speaking during a cold load that is still heartbeating

- **WHEN** a client stops capture with no partial received yet and the upstream sends `warming` heartbeats at least every 2.5 s within the cold admission ceiling
- **THEN** the router keeps the same upstream session and stop alive until it serves a final or the cold ceiling is exceeded
- **AND** the router delivers the covered `final` from the same upstream placement instead of refusing with `upstream_final_timeout` after 4 s

#### Scenario: Heartbeats cease without producing a final

- **WHEN** an upstream that sent `warming` stops sending heartbeats and produces no partial
- **THEN** once the no-partial post-stop budget has elapsed since the last heartbeat, the session fails with `upstream_final_timeout` under the existing bounded policy

### Requirement: Slow cold-load warming is not gossiped as target failure

When a dictation session ends in a post-stop final timeout on an upstream that reported `warming` during that attempt, the router SHALL record the unsuccessful outcome in its route ledger and exclude that target for the remainder of the session, but SHALL NOT record a cross-session or peer-gossiped target failure cooldown for the warming event alone.

#### Scenario: Only target is still loading when budget expires

- **WHEN** a session's sole remaining target reported `warming` and a post-stop budget check expires past the cold ceiling or after heartbeats ceased
- **THEN** the route record carries the failure cause for diagnosis
- **AND** `_TARGET_COOLDOWNS`, `_SESSION_FAILURES` and peer `/yakgrid/speech-cooldown` gossip are not populated by that timeout

#### Scenario: Genuine non-warming stall still cools a target

- **WHEN** a target never reported `warming` on the attempt and fails a post-stop budget or stall check
- **THEN** the existing `report_target_failure` cooldown and gossip behavior applies unchanged

### Requirement: Router warming frames carry measured load estimate when known

Router-originated `warming` frames SHALL include `expectedMs` derived from the chosen node's measured fleet `cold_start_s` telemetry for its ASR unit kind when a positive measured value is available, and SHALL omit `expectedMs` when no such measurement exists.

#### Scenario: Cold target has measured cold-start telemetry

- **WHEN** the router places a session on a target that `_target_cold` reports non-resident and fleet `load.cold_start_s` holds a positive sample for its unit kind
- **THEN** the router-origin `warming` frame sent after `started` includes `expectedMs` in milliseconds matching that measured estimate (bounded to a sane positive range)

#### Scenario: Cold target has no telemetry

- **WHEN** the target is non-resident but fleet view has no `cold_start_s` sample for its kind
- **THEN** the router-origin `warming` frame omits `expectedMs` rather than fabricating one

### Requirement: Measured warm service for bounded generation

An LLM serving node MAY publish a 90th-percentile elapsed service estimate for bounded text chat with an output allowance of exactly 200 tokens. It SHALL use only locally completed warm routed requests of that shape, with successful status and a verified positive completion count within the limit. An observation SHALL represent 12 through 96 samples from the last hour in one serving process, expire before any included sample leaves that hour and no later than 15 minutes after its last sample, and carry its cohort and revision. The group SHALL share the existing 64-group bound.

#### Scenario: A short response finishes well before the allowed maximum

- **WHEN** an existing finish comparison prices a matching bounded request against a warm target with valid measurements for the same model revision
- **AND** twice its observed 90th percentile is strictly less than first token plus decode time
- **THEN** ranking may use that duration as service in place of first token plus decode, independently of measured queue wait
- **AND** the route and replay evidence identify the observation and the charge without storing content or changing the request

#### Scenario: Uncertain or ineligible observations

- **WHEN** an observation is missing, expired, mismatched, malformed, too small a sample, or derived from an interrupted, cold, remote or unbounded request
- **THEN** it cannot qualify for this service adjustment
- **AND** different requests, cold targets, classifiers and ordinary work retain their prices, eligibility, budgets and attempt limits

### Requirement: Short background waits may use observed remaining service

For validated bounded text arriving at an occupied unit the local queue MAY revise an excessive wait estimate using earlier completed service at that same unit. A revision SHALL be limited to a background request with a positive remaining budget of at most ten seconds, a multi-slot engine without a reserved subpool, no pending tickets and explicit active estimates. It SHALL retain the final interactive slot and at least one eighth of the caller's remaining allowance as forecast margin. The ticket SHALL use the original deadline, capacity and urgency order. Any comparison SHALL be observable with the original and revised waits in the request's demand record.

#### Scenario: Output allowance exceeds measured service

- **WHEN** two long requests are running on three slots and the predicted time to two free slots exceeds a short background request's ten-second allowance
- **AND** sufficient earlier service evidence supports two vacancies within 8.75 seconds
- **THEN** the request can wait once, consumes no slot until eligible, and starts only when two real slots are free

#### Scenario: Evidence belongs to other jobs

- **WHEN** a previous response was incomplete, forwarded, failed, from another unit, over an hour old or shorter than the elapsed time on the occupied slot
- **THEN** it supplies no support for reducing that slot's remaining wait
- **AND** a cohort holds at most 96 completions, with at least twenty applicable observations required for a reduction

#### Scenario: A forecast does not authorize execution

- **WHEN** another arrival keeps a waiting background request from starting until its deadline
- **THEN** the queue records the expiry, releases its pending place and starts no inference
- **AND** cancellation before the deadline also returns the place without a dispatch

#### Scenario: Unchanged refusal

- **WHEN** the caller has no wait budget, another ticket is queued, the work lacks bounded text proof or the revised estimate leaves insufficient margin
- **THEN** the existing refusal stands and no further attempt is made

### Requirement: LLM placement respects observed device reservations

The capability of a locally brokered LLM node SHALL report a placement hold when all candidate devices are held in draining, exclusive or expired draining states. The observation SHALL use only a bounded read of the configured local lease endpoint. It SHALL preserve readiness evidence, residency and in-flight counters, disclose no lease identity, and distinguish an unverifiable read from a verified free card. Load and reservation authority SHALL remain with the host broker.

#### Scenario: Only a reserved unloaded device matches
- **WHEN** the host reports an active reservation on the worker's only device
- **THEN** the fleet ranker excludes it even when it would otherwise be eligible to load
- **AND** after a verified release the worker becomes eligible under normal rules

#### Scenario: Reserved resident and unrelated devices
- **WHEN** the worker's device starts draining while its model is resident
- **THEN** the capability reports the hold while preserving load and residency evidence
- **AND** a reservation on a different device alone does not block this worker

#### Scenario: The local lease read fails
- **WHEN** the local lease endpoint is unavailable, slow or produces an unverifiable active set
- **THEN** discovery exposes an explicit unverified hold within its deadline
- **AND** simultaneous probes do not multiply outstanding lease reads or recurse through fleet discovery

### Requirement: The serving listener allows bounded connection reuse across delayed links

The language HTTP listener SHALL keep a completed connection available for a reused request whose next headers reach the worker after six seconds of idleness and SHALL expire idle connections with a configured timeout of twelve seconds. This SHALL NOT extend request or shutdown deadlines, change routing eligibility or add a second dispatch.

#### Scenario: The next request is already in transit

- **WHEN** a pooled router receives one response late, reuses the stream within its three-second pool interval and the worker receives the next request six seconds after the first response
- **THEN** the worker processes that request once and records its own request ID, including when the application returns a refusal

#### Scenario: The client leaves the connection empty

- **WHEN** the worker finishes a response and a connected client sends no further request
- **THEN** the listener closes the idle socket after the twelve-second interval without admitting any further work
