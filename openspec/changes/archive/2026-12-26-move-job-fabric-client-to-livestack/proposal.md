# Move job_fabric_client into Livestack

## Why

`extract-benchday-stack` task 4.4 moves the Socket.IO job-fabric Dart client out of Meshlink/KoiHop into Livestack. KoiHop is the transport/sharing/authority repository and must not carry compute job-fabric clients.

## What Changes

- Place pure-Dart `job_fabric_client` at `dart/job_fabric_client` inside Livestack (`publish_to: none`, `name: job_fabric_client` unchanged so `package:job_fabric_client/...` imports and its existing tests run unchanged).
- Neutralize consumer-specific description in `pubspec.yaml` and document the package in Livestack `README.md` and package README.
- Update `MESHLINK.lock` pin revision and canonical repository URL (`zigzag-tech/koihop`) after the meshlink → koihop move lands on meshlink main.
