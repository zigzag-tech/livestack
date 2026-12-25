# Tasks

- [x] 1.1 Reproduce incorrect placement with two local HTTP peers. Assert the existing recorded token estimate and compare with chat.
- [x] 1.2 Price valid classifier branches consistently across attempts and own sends. Test unchanged chat, malformed requests, multi-question counts and receipt fields.
- [x] 1.3 Run the routing, queue and Jev suites and validate the change. Check production route records after a guarded rollout.

The saturated HTTP test reproduced a 512-token estimate for one question. The corrected run recorded one and three tokens in the route ledger and outstanding sends. Both classifications reached the idle peer. Ordinary chats reached the higher-throughput peer. Focused routing, ranking, queue and Jev checks passed 394 tests with one skip.

Guarded public-tokyo rollout of 6a9fcd4d7922 on 2026-12-22 confirmed the warm route and contract 1. From 12:41:14 to 12:45:46 UTC the router ledger recorded 33 requests priced at one token, all HTTP 200. One of two 200-token requests was refused with HTTP 429. These aggregates confirm the estimate in service. They provide no guarantee of queue availability or chip delivery.
