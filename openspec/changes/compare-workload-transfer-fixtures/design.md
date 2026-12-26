## Comparison (diagnostic vs workload transfer)

| Property | Diagnostic / benchday transfer (`uploads.ts`, `granted_upload.dart`) | Workload transfer (Livestack CAS + `upload_grants.py` + resumable routes) |
|---|---|---|
| Object identity & key | Hub-chosen opaque key `uploads/<account>/<purpose>/<suffix>` | Content-addressed SHA-256 `digest` (`objects/<digest>`) in `blob_owners` owner scope |
| Namespace boundary | Account prefix in key + `purpose` segment (`phone-log`, `transfer`); claim requires account prefix and matching live grant | `owner` column + principal `upload_grants` flag; `issue` rejects explicit `owner` field 403; capability URL bound to grant digest |
| Transport | Single signed PUT + claim; `openSource` factory gives fresh stream per retry; client falls back to hub direct | Resumable `Content-Range` chunks with `X-Chunk-Digest` sha256 and offset acks (resume after offset, lost-ack resync) OR one-shot capability PUT |
| Grant expiry | `GRANT_TTL_SEC = 900` (15 min); claim after expiry -> `410 grant_expired` | Default `900` s, max `3600` s; PUT after expiry -> `410 upload_grant_expired` |
| Revocation / single-use | Claim consumes grant (`grants.delete`); consent `DiagnosticConsentStore` revision fences support publish | Completed grant state `uploaded` (idempotent receipt); rotation moves old capability to `previous_verifier` (`403 upload_grant_revoked`); lost reply reconciles from CAS `_owned` |

### Shared vs not shared

- Shared (matching transport logic only): client upload cancellation primitive (`UploadCancellationToken` in Dart blob/diagnostic uploaders) and pure byte-stream/size/SHA-256 verification rules; Livestack HTTP dial seam for PUT transport (`test_transfer_put_routes_through_dial`).
- NOT shared: grant authorities, key/URL grammars, claim/expiry state machines, resumable offset protocols and storage namespaces. Merging them would mix one-shot opaque storage keys with content-addressed CAS digests and widen write scope.
