## ADDED Requirements

### Requirement: An authority URL may name a meshlink service
A workload client SHALL accept `meshlink://<svc>@<label>` and `meshlink://<svc>`
as its authority URL and SHALL carry every request over a stream that the local
`meshlinkd` opens to that service, with the same request, response and error
contract as an `http://` authority.

#### Scenario: Submitter and worker over meshlink
- **WHEN** a submitter and a worker are configured with `meshlink://` authorities
- **THEN** the job is submitted, claimed, its input downloaded and its artifact uploaded through `meshlinkd`, and the authority sees the same requests it sees over HTTP

#### Scenario: Unpinned service is resolved from the roster
- **WHEN** the URL names a service without a host and exactly one roster host exposes it
- **THEN** the stream is opened to that host

#### Scenario: Unpinned service is ambiguous
- **WHEN** two roster hosts expose the named service
- **THEN** the dial fails as `meshlink_ambiguous` naming both hosts, and nothing is sent

### Requirement: meshlink failures are named
A dial that cannot reach `meshlinkd`, or that `meshlinkd` refuses, SHALL fail as a
connection error carrying `meshlink_unavailable` or `meshlink_refused` and the
reason, never as an empty response.

#### Scenario: No daemon
- **WHEN** the configured `meshlinkd` socket does not exist
- **THEN** the request fails with a `URLError` whose reason names `meshlink_unavailable` and the socket path

### Requirement: Object transfers prefer meshlink and keep the doors as fallback
When a worker's object authority is a `meshlink://` URL, object transfers SHALL
try the meshlink route first and SHALL fall back to configured `object_relay`
doors, resuming at the offset already moved; with an `http(s)` object authority
the route order SHALL be unchanged.

#### Scenario: meshlink stream refused mid-configuration
- **WHEN** `meshlinkd` refuses the stream and an `object_relay` door is configured
- **THEN** the object moves through the door and the transfer trail records the meshlink route as failed and the door as the fall-through
