# Embedding cancellation verification

December 27, 2026 UTC

## Reproduction and result

A scoped chip ranking attempt lost its feature deadline after 12 seconds. Three embedding calls in the same interval took 23 to 39 seconds at the process boundary. No common request ID was available. These observations alone cannot prove which calls belonged to the failed attempt.

A loopback socket test against a broker and process node reproduced the issue independently. While an exclusive grant held capacity, a departed request remained queued. Relaying through either gateway also left an outgoing request alive. During worker inference and after a partial response, the request could be recorded as served even after the client left. The repaired cases remove the wait, avoid worker dispatch after observed departure, close the upstream request and distinguish abandonment. Connected requests still complete. The tests also cover a racing grant and a busy retry.

## Verification

- Eight socket and race checks passed, including both gateways and the direct facade.
- The development routing and process suites passed 530 tests and four subtests with 54 warnings. Isolation includes clearing test demand state and joining fixture servers. This prevents earlier tests from changing subsequent admission and event loop behavior.
- With Uvicorn 0.43.0, Starlette 1.10.0 and FastAPI 0.135.3 the focused set passed 41 tests. A broader run on those versions previously exposed an unrelated idle shutdown check. The unchanged base also failed it. No dependency pins changed.
- Both known inputs to the separate legacy backport produced identical output. Unknown sources and preexisting destinations were refused. Ten additional loopback checks compared the original and backport on Python 3.12.14 and Uvicorn 0.43.0. When a caller departed during admission, worker transfers fell from one to zero. After a partial response the leaked active count fell from one to zero. The connected response preserved its bytes and status 201. A refusal preserved status 503.
- The in-place process is unchanged. The candidate beginning with digest a200e3f1c1fc7cdf was staged separately with all sibling digests checked. The existing busy guard refused a restart. Activation and subsequent live observation remain outstanding.

These results establish cancellation and accounting behavior in isolation. They do not establish an increase in useful chip selections.
