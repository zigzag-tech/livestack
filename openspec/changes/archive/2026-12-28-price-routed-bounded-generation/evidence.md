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

## 17:00 to 21:00 UTC, December 28

The window includes its start and excludes its end. The preceding hour supplies history. The router recorded 324 arrivals. The measurement required unique, direct, single-attempt warm requests on the same unit and declared model revision, each with a successful local reply, known elapsed and queue times and a completion count from 1 to 200. Measured service time is worker elapsed time minus queue time. It includes some proxy overhead. Old records cannot verify the full JSON body, so the serving implementation checks that condition independently.

Five hours of worker history contained 341 successful routed requests with a 200-token limit. All belonged to the feature being measured. Of those, 336 also had an explicit warm marker. Checking that marker, route and outcome again gave the same comparison. Each contributing unit ran continuously over the window. No text or identities are included.

| Arrival classification | Count |
| --- | ---: |
| Insufficient recent observations | 15 |
| Updated price | 62 |
| No positive service price recorded | 135 |
| HTTP 503 | 19 |
| Outside a direct single warm attempt | 38 |
| Kept price under the half-price rule | 23 |
| HTTP 429 | 24 |
| HTTP 499 | 8 |

For each arrival take the latest 96 eligible completions at least 250 milliseconds earlier and less than one hour old. Require at least 12 and a newest sample less than 15 minutes old. Use the nearest-rank 90th percentile only if twice its value is below the recorded service price. The comparable set includes prices left unchanged by this test. The full priced set also includes requests with insufficient history, with their existing price unchanged.

Absolute errors are in milliseconds. The last two columns count underestimates exceeding ten seconds. A row requires observations in its own set. Only worker A had enough recent observations for a comparison. Workers B and C kept their original estimates throughout the window.

| Set | Worker | Count | Changed | Original mean | Proposed mean | Original p90 | Proposed p90 | Original misses | Proposed misses |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Comparable | Combined | 85 | 62 | 2523.9 | 1204.9 | 2940.5 | 2781.1 | 0 | 0 |
| Comparable | A | 85 | 62 | 2523.9 | 1204.9 | 2940.5 | 2781.1 | 0 | 0 |
| All priced | Combined | 100 | 62 | 4123.2 | 3002.1 | 3101.1 | 3101.1 | 5 | 5 |
| All priced | A | 87 | 62 | 2489 | 1200.3 | 2940.5 | 2781.1 | 0 | 0 |
| All priced | B | 12 | 0 | 10866.8 | 10866.8 | 29983.7 | 29983.7 | 5 | 5 |
| All priced | C | 1 | 0 | 65380.6 | 65380.6 | 65380.6 | 65380.6 | 0 | 0 |

The combined comparison meets the registered timing thresholds for both sets. The only worker that contributed to the improvement is the first candidate for a guarded deployment. This comparison measures error on the chosen worker. It cannot determine how an unchosen route would have completed or whether a person would use the result.

## Controls

All 790 checks in the isolated node, placement, ledger and routing selection passed. The suite included a two-listener comparison, a local HTTP engine, interruption at the streaming boundary, malformed and missing usage, a different limit, a mismatched revision, two matching residents, a cold target, a refused request and an expired observation. The old router selected the peer with the lower maximum-length quote. The new comparison chose the worker with the earlier measured completion and retained the request budget.

The independent chronological calculation passed 29 checks including the exact 250 millisecond boundary, a completion still in progress, repeated request and worker identities, an altered model, missing queue evidence, the strict half-price comparison, the 96-sample bound, expiry, reverse order, a large new underestimate and samples immediately above and below the minimum.

## Guarded release and live observations on December 28, 2026

[Change 99](https://github.com/zigzag-tech/livestack/pull/99) merged as `46bf2c1f7384`. The public router kept its listening socket through the guarded update to `da5bd2a3432c`. The one worker that qualified in the prospective comparison received `15b2a88a1a3f`. The normal checks deferred the change while requests were active and while reload capacity was insufficient. It passed after the unit cooled, with a warm peer, an admission fence and a quiet interval. The worker returned healthy and the drain was lifted. The other workers retained their existing code.

The following measurements cover regular chip generation traffic from 21:54:20 inclusive to 22:33:00 exclusive UTC. The reader used bounded, content-free router and local receipts. It checked that the retained interval covered the start of the window. This is descriptive release evidence.

- The router saw 64 arrivals. Of the 61 successful responses, local receipts attributed 40 to the updated worker and 21 to a peer. Two requests received HTTP 429 after their ten-second waits. One request disconnected. One successful route initially selected the updated worker, which returned HTTP 409. The peer completed the second attempt. Counting initial selections alone would credit the wrong worker.
- Across all successful routes the median elapsed time was 1,515 ms and the 90th percentile was 11,597 ms. This includes waiting and cold service.
- The updated worker recorded 40 qualifying warm successes on a single revision. Its remaining three receipts were HTTP 429, 409 and 499. The median elapsed service time for qualified samples was 675 ms and the 90th percentile was 1,361 ms after subtracting queue time.
- Thirteen ranked comparisons reported 20 to 40 samples on the updated worker. Eleven selected it. In the other two, the estimates still included queue delays of 23.354 and 33.868 seconds and the peer was selected.
- Nine successful direct, warm, single-attempt comparisons joined uniquely to qualified local responses. All nine retained a 200-token allowance. Eight had ten-second wait budgets and one had a thirty-second budget. The ranked service estimate was 1.594 seconds in these nine. The worker’s prior service estimate agreed with the quote to the precision of the two logs. The actual median elapsed service time was 780 ms. The median absolute forecast error was 814 ms.

These observations verify that the worker publishes measurements and the router consumes them while accounting for queue pressure. The sample excludes other request types, has no randomized comparison and cannot establish an improvement in display latency or useful actions. That requires device and interaction measurements.
