# Routed classifier timing

On 25 December 2026, two isolated checks reproduced direct traffic qualifying a routed prediction before there were 12 eligible routed completions. Mixed traffic advertised 15 observations with just 11 eligible. Both checks passed with scoped admission. The focused group passed 58 checks. The wider isolated suite passed 635 checks and 13 subtests with 49 warnings. The separate restart guard group passed 11 checks.

## Chronological comparison

For the 30 minutes ending 11:25 UTC, compare unqueued, single-question requests with at least 12 earlier completions in both histories. Use the preceding hour, at most 96 samples, a 250 ms separation, a newest sample within 15 minutes, and the existing five-second cap. History starts at 09:55:20 UTC.

| Worker | Comparable requests | Mean absolute error from mixed history | Error from routed history |
| --- | ---: | ---: | ---: |
| Slower | 15 of 27 | 11,836 ms | 7,572 ms |
| Faster | 192 of 192 | 865 ms | 700 ms |

The slower group had a median duration of 8,396 ms. Its median estimate moved from 310 to 5,000 ms. Underestimates exceeding three seconds fell from 15 to eight. The cap still limits accuracy. The smaller group only became eligible late in the interval.

Historical routed timings include transit and the classifier wrapper. They are a proxy for local service time. They cannot establish production route selection or changes in caller latency. Check successful receipt counts, actual quotes and subsequent completions after activation.
