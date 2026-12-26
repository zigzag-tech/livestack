# Design

- Package directory `dart/job_fabric_client` sits in Livestack's top-level language client layout alongside `node-py` and `shared-py`. Pubspec package name `job_fabric_client` stays unchanged (`package:job_fabric_client/job_fabric_client.dart` imports keep working). `publish_to: none` is retained (the move grants no publish permission).
