# Delta input delivery for a worker on a slow path

Consecutive captured sources are almost the same file. Measured 2026-12-10: two release sources of 323 MB and 311 MB,
51 KB apart as a patch, 131 MB each when compressed. A worker in Nanjing spent 12-32 minutes per build downloading the
whole object from an authority in Canada (about 0.1-0.3 MB/s, worst in the evening peak), and 5 minutes compiling.

`tools/delta-input-fetch.py` is an `input_mirror` command: it keeps the last object it fetched and lets rsync send only
the changed blocks over ssh. The worker still verifies the digest, and any failure falls back to the normal routes.

```json
"input_cache_bytes": 4294967296,
"input_cache_retained_seconds": 3600,
"input_cache_retention_seconds": 86400,
"input_mirror": {"argv": ["/usr/bin/python3", "/path/delta-input-fetch.py", "--source", "user@host:/authority/objects",
                          "--state", "/path/delta-input"], "max_seconds": 300}
```

- The mirror runs only when the input cache is on. The cache reserves the worker's whole transfer ceiling (2 GiB by
  default) before a fetch, so `input_cache_bytes` must be larger than that. Keep `input_cache_retained_seconds` short:
  release jobs are `retain: true`, and a cache full of protected entries refuses the next attempt.
- Seed `<state>/basis` once with any recent object. Without a basis the first fetch is a full one and will usually hit
  `max_seconds` on such a path.
- `--state` must be on a disk the service may write (on macOS a launchd job cannot write an external volume). Workers on
  one host may share it; the basis is replaced atomically.
- ssh runs without the user's `~/.ssh/config`: default key and `known_hosts`, real host name or address. Prove it as the
  service (a launchd or systemd job), not from a login shell.
- It reads the object store over ssh, outside the authority's per-request authorization, so use it only between hosts
  of one owner.
