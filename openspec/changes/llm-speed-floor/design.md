# Design

- **Who owns what.** The serving process owns the speed samples (SpeedStats, in memory, re-seeded from its demand log).
  The fleet broker carries them verbatim. The router decides. Nothing new is persisted; the placement log records the
  clause in `problem.request.require` and the reason on each filtered candidate.
- **A measured clause is not an attribute.** `requirements.MEASURED` names it; the shared evaluator passes it, admission
  is sent `declared_only`, and `fleet_rank.below_floor` decides from evidence, per unit.
- **Silence.** Evidence older than 10 minutes does not reject, so a rejected unit is probed at most about once per 10 minutes.
- **One sample rejects, three set a price.** A probe must be able to answer at once whether the unit is still slow; a
  price moves traffic between healthy units and should not follow one stalled request.
