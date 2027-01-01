# Playbook: one lap of the supervisor's data flywheel

For an agent. One lap: collect, find failures, explain them, make more like them, retrain, validate, deploy, repeat.
`W="python -m supervisor_lab.flywheel"`, run from `node-py` with `LAB_DATA` set to the data directory. Commands: top of `flywheel.py`.

## Rules that keep the loop honest

- **A test window stays closed.** `sides.json` gives each recorded window its side once, for good. Look only at totals
  for the test side. If you must look inside one, change it to `learn` first and say so.
- **Judge the teacher before the student.** If the teacher also does harm in a window, more examples teach the same
  mistake. Fix the teacher or the rules, then discard every example the old teacher marked.
- **Never tune on a handful of windows.** One refused dictation is worth 200 s. Use the ranges, and the generated worlds.
- **Vary the visits.** Training and judging use `varied` timing; a fixed interval teaches a habit.
- **Only an idle card trains.** A YakGrid reservation is not pushed out for live work, so a training job can turn
  callers away. Until jobs give memory back on demand, do not train on a card that serves people.
- **The owner decides what goes live.** A passing gate is a reason to ask, not permission.

## 1. Collect

`$W collect`. Hosts delete old logs, so run it at least weekly. A host that says NOT COLLECTED keeps its old data: find out why.

## 2. Measure

`$W run none`, `$W run teacher`, `$W run MODEL`, then `$W report ARM` for each. Finished windows are skipped.
After any change to `sim.py`, `teacher.py` or `worlds.py`, move `runs/` aside: old results no longer compare.

## 3. Find and explain failures

`$W worst MODEL`, then `$W explain MODEL HOST T` on the worst three to five. Sort each into one of these:

| What you see | Cause | Remedy |
|---|---|---|
| Teacher says something else, and that is better | The model has not learned it | Step 4 |
| Teacher agrees, expected a gain, really a loss, in one window only | Bad luck | Nothing |
| Same, and the loss survives other seeds, timing and settings | The teacher imagines wrongly | Fix `worlds.imagine` or `teacher.score`: compare imagined and real callers, job sizes, loads |
| A wrong guess was unlikely but very costly | No bound on harm | A mechanical limit in `sim.py`, which YakGrid must then have too |
| The text lacks the fact that decides it | The model cannot know | Add the fact to `observe.py`; `retext.py` rewrites old examples |
| The result contradicts the host's real log | The simulator is wrong | Fix it, and add a test |

Write a failing test before each fix. Causes found so far, as examples: voice jobs imagined as five minutes when they
took seconds; work left queued after the last imagined second counted as free; a hold for a tiny gain
blocking single requests for twenty minutes.

## 4. Make more like them

1. `$W failures MODEL near.json.gz`, then `dataset OUT --near near.json.gz --model MODEL`: cousins of the windows where
   it lost most against the teacher. The model drives and the teacher marks, so examples come from its own mistakes.
2. `$W sources mix.json.gz`, then `dataset OUT --traffic mix.json.gz`: wide variety from all learning windows.
3. `dataset OUT`: invented worlds, for what has not happened yet.

Use fresh `--start` numbers each lap. Keep the older good examples in the mix, or the model forgets them. Variety helps
more than count: 14k to 34k examples helped a little, 61k of the same kind did not. Train on a quarter, half and all of a
new set; if the last doubling adds nothing, stop generating and look for a new kind of case.

## 5. Retrain

`train.py` stage `sft`, then stage `rl`; compare steps with `probe.py`. Change one thing per lap.

## 6. Validate

`$W run NEW`, then `$W gate NEW OLD`. It reads test windows only and holds back a model whose saving is not certain,
that makes any host worse, that harms more than 3% of windows, or that is no better than the old one.
Also run `evaluate.py` on generated worlds no one has used. HOLD means back to step 3, not a looser gate.

## 7. Deploy, each step with the owner's approval

1. **Shadow:** the model reads live state and its lines are logged, not applied. Check that they match what the
   simulator predicts for the same hours.
2. **One host,** with the mechanical limits on and a switch that turns it off at once.
3. **The rest,** host by host. Without the model, the mechanical rules carry on alone.

None of these live steps is built yet.

## 8. Record the lap

What failed, why, what changed, and the gate's output, in the commit or work item. Then start again: live use brings new windows.

## Borrowed ideas

- Examples from the student's own mistakes, marked by an expert: DAgger, https://arxiv.org/abs/1011.0686
- Practise where the gap to the best is largest, and edit those cases slightly: ACCEL, https://arxiv.org/abs/2203.01302
- An agent reads failures and builds new environments, kept only if neither trivial nor hopeless:
  https://github.com/MSR-Orchard/AutoEnvScaling
- A person promotes, not the loop: https://github.com/NVIDIA-AI-Blueprints/data-flywheel (deprecated April 2026)
