# Timed dispatch comparison

## Scope

The original and revised public routers received identical synthetic requests through the actual request app against two isolated loopback HTTP servers. In each refusal the server waits for the smaller of the configured interval and the wait offered by the router. The first request used a ten-second allowance and a first admission willing to spend all ten seconds. The second used two seconds and a first refusal after 700 ms. In the success control the second server answered immediately after a 180 ms refusal. The first two scenarios model unavailable capacity and cannot establish increased availability.

| Request | Old elapsed | Revised elapsed | Attempts before and after | Result in both |
| --- | ---: | ---: | ---: | --- |
| Exhausted first admission | 20.249 s | 10.088 s | 2 to 1 | HTTP 503 |
| Partial first admission | 2.715 s | 2.018 s | 2 to 2 | HTTP 503 |
| Answer available | 0.198 s | 0.196 s | 2 to 2 | HTTP 200 |

Each number is a single run including transport and app overhead. The queue allowance does not set a bound on transfer or response time. In the partial case the second server was offered 1.293 seconds. For exhausted admission a waiting second request was avoided entirely.

## Regression checks

Before implementation, an attempt taking 150 ms still left the next receiver with a full two seconds, and an expired admission started a new load. Both failed the new assertions. The ten checks after implementation exercise the router, a forwarding node, the all-saturated path, an existing spare with a free slot, saved refusals, request identity, immediate and unspecified waits, nested data and a stream that exceeds its wait allowance. No trained model, service or public endpoint was used for these trials.

The combined router, queue, ranking, regional forwarding, disconnect, WebSocket and rollout-guard checks passed 469 tests with no skips. The private environment used a compiled residency planner from the same source revision and the optional WebSocket dependency. The public router source on the deployed revision matched the comparison baseline before this patch.
