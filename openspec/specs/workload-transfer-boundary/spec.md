# workload-transfer-boundary Specification

## Purpose
Defines workload transfer namespace and fixture boundaries so upload/download grants, resume offsets and expiry behavior are verified independently of Benchday-specific transport fixtures.

## Requirements

### Requirement: Workload upload namespaces stay isolated from blob key namespaces

Workload CAS upload capabilities SHALL authorize only one digest, one exact size and the caller's own owner namespace until grant expiry, and SHALL never authorize storage-key paths or cross-digest writes.

#### Scenario: Expired workload grant refuses runtime upload

- **WHEN** a holder PUTs bytes with a capability whose grant TTL has elapsed
- **THEN** the authority refuses with HTTP 410 and stores no object and the grant stays expired on retry

#### Scenario: Owner namespace injection refused

- **WHEN** an authorized caller includes another owner's identifier in an upload grant request
- **THEN** the request is refused with HTTP 403 and no grant is recorded under either namespace
