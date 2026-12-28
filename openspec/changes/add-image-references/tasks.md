# Tasks

- [x] 1. Contract: field, bounds, derived need, refusals for inpaint and upscale. Tests:
  `test_imagegen_references.py`. Ledger: the admission's requirements carry the need.
- [x] 2. Gateway and worker: evidence check, refusal by name, config attribute. Tests: same file. Ledger: the
  result names the digests used.
- [x] 3. Runtime: references to the pipeline; streaming on one card. Tests: `test_imagegen_flux2_pipeline.py`
  against the real VideoX-Fun pipeline with a tiny model on the CPU (`VIDEOX_FUN_ROOT`), and
  `test_imagegen_granted.py`. Ledger: `offload`, `offload_map` and `placement` in the result.
- [ ] 4. One qualified run on the 32 GB card through Harmony, 0 then 1 then 2 references: peak GPU memory,
  host RAM, load and generation time. Replace the estimated footprint. Ledger: measured footprint in the node
  store and `footprint_discrepancy`, if any.
- [ ] 5. Two-card unit: raise `margin_gib` for the second card, measure, then set `max_reference_images`.
  Ledger: as 4.
