"""The known-answer proof, on the CPU: it must notice one wrong number among millions."""
import pytest

torch = pytest.importorskip("torch")
from livestack_node.gpu_proof import prove


def test_right_answers_pass_and_one_wrong_number_fails():
    assert prove(torch, "cpu", 0.2, n=128)["ok"] is True
    calls = []

    def multiply(a, b):
        calls.append(1)
        c = a @ b
        if len(calls) == 20:
            c[3, 7] += 1
        return c
    got = prove(torch, "cpu", 30, n=128, multiply=multiply)
    assert got["ok"] is False and "product 19" in got["detail"]


def test_a_card_that_is_wrong_every_time_is_not_its_own_judge():
    assert prove(torch, "cpu", 0.2, n=128, multiply=lambda a, b: a @ b + 1)["ok"] is False
