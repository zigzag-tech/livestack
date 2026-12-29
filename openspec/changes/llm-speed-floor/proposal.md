# A speed floor, and prices that use the speed of now

## Why

`_plans/fleet-broker.md` has the fleet choose where a request finishes first. That choice read a unit's SOLO decode
rate. On 2026-12-28 zz-leaky, whose 35B MoE keeps its experts in host RAM, published 17-22 tok/s and decoded live
requests at 2-10. It won 24% of the Tokyo router's LLM rounds; 51% of what it took was refused, abandoned or failed,
against 3.8% on the other two hosts. HARMONY.md listed the hard speed floor as not done.

## What changes

- `decode_tok_s>=N` in a requirement rejects units measured slower. No recent evidence rejects nobody.
- Units publish the median speed of their last 10 minutes; prices, the collapsed-unit rule and the floor read it.
- The router reads single-classification service time without the 5 s cap. The queue's forecast keeps it
  (`measure-single-classifier-routing` tested a larger one and found no gain there).
- A prompt queue refusal is retried once on a loaded target with a free slot.
