# The content store as a weight source

## Why

harmony-fleet-units-measured-footprints-drain built the weight cache: host-to-host fetch of Hugging Face
snapshots and weights_path files, verified per file, bounded, LRU over what fetches created, the advert listing
what each host holds, and placement fetching to a host that lacks them. Its last task, 3.4, also asked for the
content store (CAS) as a source, so a unit's weights come from the fleet's store by content address rather than
from whichever peer happens to hold them. That waits on unchain: its http-pull content bus is not yet a service
with a stable endpoint. This change carries that remainder so the finished change can be archived.

## What changes

- A host broker can fetch a placed unit's weights from the content store into the weight cache, by sha256, with
  the same verification, bounds and refusals as the host-to-host fetch.
- Spec: the "Weights are fetched on demand" requirement moves here from the archived change, since it names the
  content store and is not met until this lands.

## Impact

`node-py/livestack_node/weights.py`, `hostd.py` (fetch sources), `test_weight_cache.py`. Depends on unchain's
content bus endpoint.
