"""The same situation in other words: new labels, another order, another way to put a note.

Nothing that matters changes, so the right answer is the same one under its new labels. Without this a model can learn
that M1 is usually speech, which is true of our examples and of nothing else."""
import re

LABEL = re.compile(r"\b([MCJR])(\d+)\b")
SPAN = dict(M=20, C=9, J=999, R=99)
RESERVED = ("is reserved for other work", "is booked for another job", "will be taken for training", "goes to someone else",
            "must be empty", "is promised to a render", "needed for an experiment", "unavailable, maintenance",
            "will be used by another team", "has been set aside", "留给别的任务", "要做训练，请腾出来")
SPEECH = {"demo": ("demo", "client demo", "we show this to a customer", "presentation", "演示"),
          "a live meeting": ("a live meeting", "call with the client", "team meeting", "all-hands", "开会"),
          "interviews": ("interviews", "three phone interviews", "recording a podcast", "user interviews", "采访")}
FAST = ("keep speech fast", "dictation must not wait", "speech first", "no delay for voice", "people will be dictating",
        "voice matters most", "语音要快")


def note(l, r):
    """`Note: what, in 5m`: the same message as another person would write it."""
    m = re.fullmatch(r"Note: (?:(C\d+) is reserved for other work|(demo|a live meeting|interviews), keep speech fast)(, .*)", l)
    if not m:
        return l
    if m[1]:
        return f"Note: {m[1]} {r.choice(RESERVED)}{m[3]}"
    a, b = r.choice(SPEECH[m[2]]), r.choice(FAST)
    return "Note: " + r.choice((f"{a}, {b}", f"{b}: {a}", f"{a}. {b}")) + m[3]


def vary(text, r):
    """(text, to, back): to(line) puts an answer into the new labels, back(line) into the old."""
    old = {k: sorted({int(n) for a, n in LABEL.findall(text) if a == k}) for k in SPAN}
    new = {}
    for k, ns in old.items():
        new.update({f"{k}{a}": f"{k}{b}" for a, b in zip(ns, r.sample(range(1, max(SPAN[k], len(ns)) + 1), len(ns)))})
    rev = {b: a for a, b in new.items()}
    # A label that was not in the text stays wrong in both directions: it must not turn into a real one.
    to = lambda s: LABEL.sub(lambda m: new.get(m[0], m[1] + "0"), s)
    back = lambda s: LABEL.sub(lambda m: rev.get(m[0], m[1] + "0"), s)
    blocks = []
    for l in text.split("\n"):
        kind = l[0] if LABEL.match(l) else "W" if l.startswith("Waiting") else l
        if blocks and blocks[-1][0] == kind:
            blocks[-1][1].append(l)
        else:
            blocks.append((kind, [l]))
    for _, ls in blocks:
        r.shuffle(ls)
    return to("\n".join(note(l, r) for _, ls in blocks for l in ls)), to, back
