# job_fabric_client (Livestack Dart client distribution)

Moved here from the Meshlink/KoiHop transport repository (`packages/job_fabric_client`) in Group 4.4 so KoiHop carries no compute job-fabric dependency. Package import name `package:job_fabric_client/` is unchanged.


Pure-Dart client for the compute **job fabric** (socket.io) — the Dart
counterpart to jingway `adapters/jobfabric`. Lets a Flutter/Dart app submit named
jobs to a fabric gateway and await results, optionally streaming progress.

This is Phase 2 of the Livestack integration: it opens the job fabric (and, once
the native `@livestack/gateway` adapter lands, Livestack itself) to mobile/Flutter
clients. See `docs/livestack-integration.md` and jingway
`docs/compute_offload_port.md`.

## Usage

```dart
import 'package:job_fabric_client/job_fabric_client.dart';

final client = JobFabricClient(
  gatewayUrl: 'http://<gateway-host>:7790',
  authToken: '<shared-token>',
);

final result = await client.submit(
  'benchday.explain_output',
  {'paneKey': 'node:%1', 'scrollback': '...'},
  onProgress: (p) => print('progress: $p'),
);
// ... render result ...
await client.close();
```

Wire protocol mirrors the jingway adapter (`adapters/jobfabric/protocol.ts`):
client-generated `jobId`, `job.submit` (with ack) → `job.progress` /
`job.result` / `job.error`. Compatible with the socket.io v4 gateway.

## Test / smoke

```bash
dart pub get
dart test                       # unit tests (timeout + close paths; no server)
# integration smoke against a live gateway:
#   (start one, e.g. `npm run job-gateway` in ../../hub + a worker)
GATEWAY_URL=http://127.0.0.1:7790 TOKEN=... dart run bin/smoke.dart
```

## Status

Standalone + validated (unit tests + an end-to-end round-trip against a live
gateway). **Not yet wired into the Benchday app** — app integration (a phone
screen that dispatches a job, e.g. "explain this output", and the phone↔gateway
network/auth path) is the next step, deferred until the in-flight `lib/` refactor
settles.
