"""Rewrite the text of saved examples after observe.py changes; the teacher's scores still hold.

    python -m supervisor_lab.retext IN.jsonl.gz OUT.jsonl.gz --procs 12"""
import argparse
import gzip
import json
from multiprocessing import Pool

from .dataset import unpack
from .observe import text


def one(line):
    x = json.loads(line)
    x["text"] = x["text"].split("\n")[0] + "\n" + text(unpack(x["state"])).split("\n", 1)[1]
    return json.dumps(x) + "\n"                     # only the first line, the last visit, is not in the state


if __name__ == "__main__":
    p = argparse.ArgumentParser(); p.add_argument("inp"); p.add_argument("out"); p.add_argument("--procs", type=int, default=12)
    a = p.parse_args()
    with Pool(a.procs) as pool, gzip.open(a.inp, "rt") as f, gzip.open(a.out, "wt") as o:
        o.writelines(pool.imap(one, f, 64))
