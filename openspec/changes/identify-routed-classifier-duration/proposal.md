## Why

Some serving workers still advertise one-token service from both direct and routed questions. Their existing label is indistinguishable from observations based solely on successful routed questions. A rolling upgrade could incorrectly accept a mixed estimate for its entire lifetime.

## What Changes

- Advertise a distinct cohort for completed routed single questions.
- Require an exact match in the common price reader. Ignore the old observation in route selection and pending dispatch accounting.
- Retain the existing request flag and the existing quote whenever a qualified observation is absent.

## Impact

Changes the observation value in the worker inventory and its route reader. No additional requests, services, placement targets or persistent history.
