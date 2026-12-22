## ADDED Requirements

### Requirement: Serving queues honor host drains

A Harmony LLM node SHALL defer new tickets at its local serving queues for an open matching node or unit drain. The node SHALL preserve existing queued and in-flight tickets. It SHALL identify the deferral by drain ID in the response and demand ledger, and SHALL distinguish an invalid persisted snapshot from an absent first ledger.

#### Scenario: New arrival during a node restart

- **WHEN** a direct or warm-routed request reaches a resident unit fenced by its node's drain
- **THEN** it receives a temporary refusal with the drain ID and retry interval before a ticket is issued
- **AND** tickets already admitted can finish

#### Scenario: Unaffected service

- **WHEN** a drain is closed, is for a different node or kind, or fences only broker admissions
- **THEN** the ordinary local queue admits requests as before

#### Scenario: Snapshot unreadable

- **WHEN** a present local drain ledger cannot be read or validated within its byte limit
- **THEN** the node names the invalid evidence and withholds new tickets until a valid snapshot is available
