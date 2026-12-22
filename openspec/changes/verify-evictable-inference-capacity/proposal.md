## Why

While adding capacity for adaptive chips, both 24 GiB cards were suggested for a 21.5 GiB inference unit. One had 4.5 GiB free and only 1.5 GiB of idle residents. The other held a busy 40.9 GiB load spanning two cards. Neither suggestion was feasible. A cold unit can consume the same caller budget that a useful generation needs.

## What Changes

- Report a possible eviction only when observed free space plus distinct, eligible local residents covers the proposed footprint and the existing safety margin.
- Accept unit priority in the read-only planning call and describe the effect of protected residents.
- Exercise both advisory entry points and verify the result on an anonymized view of the measured capacity.

## Impact

- Affected capability is fleet-unit-placement.
- No placement intents, evictions, changes to actual priority or GPU reservations. No changes to inference models or caller requirements.
