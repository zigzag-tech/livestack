# Evidence

Replay of 8,030 LLM rounds (every third) from the Tokyo router's placement log, about 31 hours to 2026-12-28. zz-leaky's recent
rate and classifier duration were rebuilt from its demand log, using only requests finished before each round. The unchanged ranker
reproduced the logged choice in 99.2% of rounds.

| Ranker | zz-leaky chosen | zz-whitby | xc-tower-ubuntu | refused |
| --- | ---: | ---: | ---: | ---: |
| before | 1,897 | 5,386 | 640 | 33 |
| new, no floor | 1,747 | 5,521 | 655 | 33 |
| floor 10 | 361 | 5,897 | 578 | 1,143 |
| floor 15 | 240 | 5,928 | 611 | 1,200 |
| floor 20 | 177 | 5,964 | 623 | 1,226 |

The owner chose 15. Of the 701 zz-leaky wins with a known outcome that it refuses, 348 had failed, 271 took over 10 s to the
first byte and 82 were quicker. This is open loop: work moved to zz-whitby does not lengthen its queue here, and callers that retry are not modelled.
