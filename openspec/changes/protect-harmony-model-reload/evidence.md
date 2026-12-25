# Reload admission evidence

## Incident

On 2026-12-25 a worker restarted at 09:48:47 UTC after a successful quiet period. It reported a healthy process with zero open requests and its previous units. Its resident model had gone cold. The OS reported 43.6 GiB available. The host ledger held four active attempts with 44 GiB of total claims. After deducting outstanding commitments and the host reserve, the broker offered about 11 GiB. A 24 GiB model could not reload.

Between 09:48:32 inclusive and 09:55:12 exclusive, 63 bounded routing records targeted the three serving hosts. Across all three, 49 requests succeeded, nine ended in HTTP 503 and five callers disconnected. Sixteen records involved the restarted worker. Of these, three succeeded, nine ended in 503 and four disconnected. The 503s included five requests for 200 output tokens, three for 140 and one for 24. Budgets do not prove the caller's purpose. Each route counts once regardless of attempted workers. Sixteen subsequent one-token classifications through 09:58:48 all succeeded and linked to their worker records.

No queued work was removed. When commitments subsided the original broker admitted the model and serving resumed. The OS reading by itself would have allowed the same mistake again.

## Controls

Nineteen new guard cases failed against the earlier version. The positive control uses an exact fit. In the negative control all activity counters are idle but the new command is refused before opening a fence. A separate control changes capacity or introduces an active reader while the guard awaits quiet and checks that the acquired fence is canceled. The restart and requester guards passed 69 tests.

At 10:05:57 UTC the updated guard's read-only check refused the recovered worker with exit 3. Its model required 18.11 GiB in addition to measured resident memory, the broker offered zero and the OS still showed 46.2 GiB. A separate cold worker with no resident model passed its read-only idle check. Neither check changed the serving process. A fresh guard decision is necessary before every restart. Actual service recovery remains a separate observation.
