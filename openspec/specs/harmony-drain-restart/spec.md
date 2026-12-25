# harmony-drain-restart Specification

## Purpose
Let a service finish admitted work before a restart. Harmony coordinates ownership of the drain, directs new requests away from the service and verifies that it is ready before lifting the fence.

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

### Requirement: A broker restart accounts for linked services

The guarded broker restart SHALL determine which local services would stop with the broker. It SHALL verify that all active linked facades are observable and idle before opening a drain and immediately before activation. It SHALL refuse an unknown service, changed identity or missing activity evidence. It SHALL close its own drain on a refused handover and verify the linked services after a successful restart.

#### Scenario: Work between admissions

- **WHEN** a linked facade reports a request in progress while the broker has no admissions in progress
- **THEN** no broker restart is dispatched and the facade is allowed to finish its work

#### Scenario: A dependent changes mid-drain

- **WHEN** the broker reports drained but a linked process has changed or acquired new work
- **THEN** the command does not restart the broker and cancels its own drain

#### Scenario: Healthy handover

- **WHEN** the dependency set is stable and idle through the drain and the broker restarts
- **THEN** the command succeeds only after both the broker and its affected facades are observable and healthy
