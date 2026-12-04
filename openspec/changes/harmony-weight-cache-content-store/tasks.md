# Tasks

## 1. The content store as a weight source

Moved from harmony-fleet-units-measured-footprints-drain task 3.4 on 2026-12-04, when everything else in that
change was done. What 3.4 had already delivered stays recorded there; what is left is below.

- [ ] 1.1 A host broker fetches a placed unit's weights from the content store (CAS, by sha256) into the bounded,
  content-addressed weight cache, alongside the host-to-host fetch it has today. Blocked on unchain: its http-pull
  content bus (UNCHAIN_BLOB_TRANSPORT=http-pull, unchain 79e5e1b0d/7a7cc4f90) must become a service with a stable
  endpoint that any mesh host can call to GET a blob by sha256 (Range support wanted), plus a way to ask which blobs
  a host holds. Asked of unchain's owner via the benchday mailbox, role:unchain, 2026-12-03.
- [ ] 1.2 A fetch failure from the content store is a refusal with a reason; `test_weight_cache.py` covers the CAS
  source, its bounds and LRU with the existing host-to-host source.
