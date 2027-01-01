# Supervisor lab

Offline training ground for a YakGrid supervisor: a very small language model that visits at any
interval, reads a short text and answers with one short line of commands, or `none`. Without it, the
mechanical rules carry on alone. Nothing here contacts or changes a live host.

| File | Purpose |
|---|---|
| `sim.py` | Fake clock and hidden truths around the real `livestack_node.planner.plan` |
| `commands.py` | The language: parse, check, apply, and the options a search tries |
| `worlds.py` | Random worlds with surprises; `imagine()` draws a future from observed facts only |
| `observe.py` | The text the supervisor reads |
| `teacher.py` | Searches the options over imagined futures |
| `headroom.py` | What the teacher saves at each interval (resumes if interrupted) |
| `extract.py`, `traffic.py` | Recorded requests from a host, and worlds replayed from them |
| `dataset.py`, `train.py`, `model.py` | Examples (with `--model`, from worlds that model drives while the teacher marks it); stage `sft` copies the teacher, stage `rl` reinforces better lines |
| `evaluate.py` | A trained model in unseen worlds |
| `probe.py` | Single decisions scored in many futures: the steadier test between training steps |
| `flywheel.py`, `PLAYBOOK.md` | The loop: collect, find failures, make more like them, validate. **Start with the playbook** |
| `on_card.sh` | Runs a GPU step on part of a card, through the host's YakGrid broker |

Worlds 0-9,999 are only for testing; training starts at 100,000, and the scripts enforce it.
The exam uses worlds 2000-2119. 0-39 and 1000-1059 were looked at while building the lab, so they prove
less. Results are heavy-tailed (one unlucky dictation session costs thousands): judge many worlds, not one.
Tests: `python -m pytest tests/test_supervisor_lab.py`.

Known limits: traffic shapes and surprise rates in `worlds.py` are guesses, not measurements. Host RAM,
splitting a model over cards, several hosts, hostd's own retry and queue handling, and people's reactions
to a refusal are not simulated. Results say what is possible in these worlds, not on the fleet.
