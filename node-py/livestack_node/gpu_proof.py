"""Prove that a card computes correctly: `python -m livestack_node.gpu_proof --seconds 600`.

Small-integer matrices multiply exactly in float32, so there is one right answer. It is checked on
the CPU (Freivalds: C·v must equal A·(B·v), in integers), and then the card repeats the product at
full load over most of its free memory while every result is compared. zz-dragon's card passed
enumeration, a small product and three passes over its memory, then gave a wrong product after a
minute of this (2026-12-30), which is why the length matters and a quick look proves little.

Exit 0: right throughout. 1: a wrong result. 2: could not run. One JSON line says which.
This can crash a bad card or its driver. Run it on a card that is out of service, and only on purpose.
"""
import argparse
import json
import time


def check_on_cpu(torch, a, b, c):
    v = torch.randint(-3, 4, (b.shape[1], 1), dtype=torch.int64)
    return torch.equal(c.cpu().to(torch.int64) @ v, a.cpu().to(torch.int64) @ (b.cpu().to(torch.int64) @ v))


def prove(torch, device, seconds, n=6144, fill=0.7, clock=time.monotonic, multiply=None):
    multiply = multiply or (lambda a, b: a @ b)
    seed = torch.Generator().manual_seed(20261230)
    a0, b0 = (torch.randint(-7, 8, (n, n), generator=seed).to(torch.float32) for _ in range(2))
    copies = 1
    if str(device).startswith("cuda") and seconds > 60:
        free = torch.cuda.mem_get_info()[0]
        copies = max(1, int(free * fill / (n * n * 4)) - 3)
    stack = [a0.to(device) for _ in range(copies)]     # the same matrix in many places in memory
    b = b0.to(device)
    right = multiply(stack[0], b)
    if not check_on_cpu(torch, a0, b0, right):
        return {"ok": False, "detail": "wrong result on the first product"}
    began, last, rounds = clock(), clock(), 0
    while clock() - began < seconds:
        for a in stack:
            c = multiply(a, b)
            rounds += 1
            if not torch.equal(c, right):
                return {"ok": False, "detail": f"wrong result after {clock() - began:.0f} s, product {rounds}"}
            if clock() - began >= seconds:
                break
        if clock() - last > 10:                         # the card must not be the only judge of itself
            last = clock()
            if not check_on_cpu(torch, a0, b0, c):
                return {"ok": False, "detail": f"wrong result after {clock() - began:.0f} s, by the CPU's check"}
    return {"ok": True, "detail": f"{rounds} products of {n}x{n} over {clock() - began:.0f} s, all right"}


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--seconds", type=float, default=600)
    p.add_argument("--device", default="cuda:0")
    p.add_argument("--size", type=int, default=6144)
    a = p.parse_args()
    try:
        import torch
        got = prove(torch, a.device, a.seconds, a.size)
    except Exception as e:                              # no torch, no card, or the driver gave up
        got = {"ok": None, "detail": f"{type(e).__name__}: {e}"[:300]}
    print(json.dumps(got), flush=True)
    raise SystemExit({True: 0, False: 1, None: 2}[got["ok"]])


if __name__ == "__main__":
    main()
