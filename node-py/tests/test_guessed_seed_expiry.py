"""A seed the broker guessed (hostd's localhost defaults) that never answers is forgotten once
mia, instead of being kept for the prune window and restored by every restart (zz-tower0
2026-12-04: the retired chipgen's 127.0.0.1:8844 on every start). Configured seeds and guesses
that once answered keep the old rule."""
from livestack_node.membership import MembershipPolicy, PeerRoster


def test_a_guess_that_never_answered_goes_at_mia_others_keep_the_window():
    now = [0.0]
    r = PeerRoster(MembershipPolicy(mia_after_s=600, prune_after_s=86400, prune_seeds=True),
                   clock=lambda: now[0])
    r.seed("http://127.0.0.1:8844/livestack", guessed=True)       # retired, never answers
    r.seed("http://127.0.0.1:8100/livestack", guessed=True)       # answered once, then went
    r.seed("http://127.0.0.1:9000/livestack")                     # configured by an operator
    r.mark_seen("http://127.0.0.1:8100/livestack")
    now[0] = 601.0
    assert r.prunable() == ["http://127.0.0.1:8844/livestack"]
    now[0] = 86401.0
    assert sorted(r.prunable()) == sorted(["http://127.0.0.1:8844/livestack",
                                           "http://127.0.0.1:8100/livestack",
                                           "http://127.0.0.1:9000/livestack"])


def test_with_pruning_off_a_never_answering_guess_still_goes():
    now = [0.0]
    r = PeerRoster(MembershipPolicy(mia_after_s=600), clock=lambda: now[0])
    r.seed("http://127.0.0.1:8844/livestack", guessed=True)
    r.seed("http://127.0.0.1:9000/livestack")
    now[0] = 700.0
    assert r.prunable() == ["http://127.0.0.1:8844/livestack"]
