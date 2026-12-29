# job-fabric-dart-client Specification

## Purpose
Livestack owns the pure-Dart Socket.IO client for the compute job fabric so transport/sharing packages do not carry it.

## Requirements

### Requirement: Dart job client lives in Livestack

Livestack SHALL provide `job_fabric_client` at `dart/job_fabric_client` with working tests and no dependency on KoiHop or Benchday repositories.

#### Scenario: Standalone Dart tests pass

- **WHEN** a developer runs `dart pub get` and `dart test` inside `dart/job_fabric_client` in a standalone Livestack checkout
- **THEN** all package tests pass using only pub.dev dependencies and local `lib/` sources

#### Scenario: Meshlink pin lock tracks canonical koihop revision

- **WHEN** Livestack validates `MESHLINK.lock` against its sibling mesh/koihop checkout
- **THEN** `MESHLINK_REV` matches the pinned checkout commit and lock comments name canonical repository `zigzag-tech/koihop`
