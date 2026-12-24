## Why

An observer can serve its first fleet view before its first scheduled snapshot. Registration already supplies addresses and a capability read can report ready. The unit identifiers and model attributes still come from the missing snapshot. A router can then cache a successful response with no matching model. An earlier activation coincided with missing classifications.

## What Changes

- Require a complete first residence observation before the HTTP fleet endpoint publishes a populated observer roster.
- Let the first read initiate that observation under the existing lock when the normal snapshot has not done it.
- Distinguish an outstanding first observation from an empty or failed roster. Leave host dispatch and later discovery alone.

## Impact

The first HTTP fleet read on a populated observer can issue one normal bounded residence snapshot. Concurrent or recursive access reports explicitly that discovery is pending. No request is admitted, moved or inferred from an earlier process.
