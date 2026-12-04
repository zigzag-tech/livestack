# harmony-drain-restart Specification

## Purpose
TBD - created by archiving change harmony-fleet-units-measured-footprints-drain. Update Purpose after archive.
## Requirements
### Requirement: Agents drain through Harmony, not systemctl

The host broker SHALL offer a drain operation with a scope (node, unit, card, or the broker itself), an action (restart, switch release, stop), a deadline and a reason. Drain records SHALL be durable and survive a broker restart.

#### Scenario: Restarting a node at idle

- **WHEN** an agent requests a restart of a node with nothing in flight
- **THEN** Harmony fences, restarts, verifies health, unfences, and reports `done` without the agent touching systemctl

### Requirement: Work in progress finishes first

A drain SHALL defer new admissions for its scope with the drain's reason, let in-flight requests and the batch already queued finish, and act only then. A drain that cannot reach idle by its deadline SHALL not act and SHALL report what blocked it.

#### Scenario: A painting in progress

- **WHEN** a drain of the image node is requested while a depth painting is generating
- **THEN** the painting finishes and is returned before the node restarts, and requests arriving meanwhile are deferred with the drain's reason

### Requirement: Affected owners are told

Before acting, Harmony SHALL notify the owners of in-flight and queued work in the scope, as named by their owner header, and SHALL report completion to them.

#### Scenario: Another agent's work is in scope

- **WHEN** a drain's scope holds work owned by another agent
- **THEN** that agent receives a message naming the drain, its reason and its expected duration, and a second message when the drain is done

### Requirement: A broker drain hands over its ledger

A drain of the broker itself SHALL write its reservations and releasing evictions to the drain record, and the restarted broker SHALL reload them before planning.

#### Scenario: Broker restart during a load

- **WHEN** the broker is drained while a split load is arriving
- **THEN** the restarted broker holds that load's reservation and does not grant its cards to anyone else

