# Bounded generation timing evidence

## 15:45 to 16:45 UTC, December 28

The window includes its start and excludes its end. The preceding hour supplies history. There were 42 requester arrivals. The measurement required unique, direct, single-attempt warm requests on the same unit and declared model revision, each with a successful local reply, known elapsed and queue times and a completion count from 1 to 200. The recorded service proxy is worker elapsed time minus queue time. It includes some proxy overhead. Old records cannot verify the full JSON body, so the serving implementation checks that condition independently.

Worker coverage over both hours found 154 successful, routed, bounded 200-token records. All belonged to the feature being measured. 149 also had an explicit warm marker. Checking that marker, route and outcome again gave the same comparison. Each contributing unit ran continuously over the window. No text or identities are included.

| Arrival classification | Count |
| --- | ---: |
| Outside a direct single warm attempt | 3 |
| No positive service price recorded | 35 |
| HTTP 499 | 1 |
| Updated price | 3 |

For each arrival take the latest 96 eligible completions at least 250 milliseconds earlier and less than one hour old. Require at least 12 and a newest sample less than 15 minutes old. Use the nearest-rank 90th percentile only if twice its value is below the recorded service price. The comparable set includes prices left unchanged by this test. The full priced set also includes requests with insufficient history, with their existing price unchanged.

Absolute errors are in milliseconds. The last two columns count underestimates exceeding ten seconds. Workers without comparable observations do not contribute a row.

| Set | Worker | Count | Changed | Original mean | Proposed mean | Original p90 | Proposed p90 | Original misses | Proposed misses |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Comparable | Combined | 3 | 3 | 5398.6 | 857 | 5599.1 | 1035.1 | 0 | 0 |
| Comparable | A | 3 | 3 | 5398.6 | 857 | 5599.1 | 1035.1 | 0 | 0 |
| All priced | Combined | 3 | 3 | 5398.6 | 857 | 5599.1 | 1035.1 | 0 | 0 |
| All priced | A | 3 | 3 | 5398.6 | 857 | 5599.1 | 1035.1 | 0 | 0 |

The result is inconclusive because the minimum was 30 comparable prices. No live change qualifies on this evidence. This comparison measures error on the chosen worker. It cannot determine how an unchosen route would have completed or whether a person would use the result.

## Controls

All 790 checks in the isolated node, placement, ledger and routing selection passed. The suite included a two-listener comparison, a local HTTP engine, interruption at the streaming boundary, malformed and missing usage, a different limit, a mismatched revision, two matching residents, a cold target, a refused request and an expired observation. The old router selected the peer with the lower maximum-length quote. The new comparison chose the worker with the earlier measured completion and retained the request budget.

The independent chronological calculation passed 29 checks including the exact 250 millisecond boundary, a completion still in progress, repeated request and worker identities, an altered model, missing queue evidence, the strict half-price comparison, the 96-sample bound, expiry, reverse order, a large new underestimate and samples immediately above and below the minimum.
