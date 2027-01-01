# The supervisor's part of the playbook

The loop itself, its rules and its commands: `~/regrind/PLAYBOOK.md` (github.com/zigzag-tech/regrind, private).
Here is only what belongs to this subject. Setup: top of `area.py`.

- **Visits:** train and judge on `varied` timing. A fixed interval teaches a habit.
- **Collect** at least weekly: hosts delete old logs.
- **Explain:** if the teacher expected a gain and really lost, again and again, compare what `worlds.imagine` imagined with
  what came: callers, job sizes, loads. If the text lacks a fact, add it to `observe.py`; `retext.py` rewrites old
  examples. A mechanical limit added to `sim.py` must then be added to YakGrid too.
- **Causes found so far:** voice jobs imagined as five minutes when they took seconds; work still queued after the last
  imagined second counted as free; a hold for a tiny gain blocking single requests for twenty minutes.
- **Make more,** with fresh `--start` numbers each lap:
  1. `similar MODEL near.json.gz`, then `dataset OUT --near near.json.gz --model MODEL`: the model drives through
     cousins of its failures, the teacher marks.
  2. `sources mix.json.gz`, then `dataset OUT --traffic mix.json.gz`: wide variety from all learning windows.
  3. `dataset OUT`: invented worlds, for what has not happened yet.

  14k to 34k examples helped a little; 61k of the same kind did not.
- **Retrain:** `train.py` stage `sft`, then stage `rl`; compare steps with `probe.py`. Through `on_card.sh` only: a YakGrid
  reservation is not pushed out for live work, so the script stops training itself when someone needs the host.
- **Validate:** after the gate, also `evaluate.py` on generated worlds no one has used.
- **Go live:** not built. Shadow first, then one host with the mechanical limits on. Without the model, the mechanical rules carry on.
