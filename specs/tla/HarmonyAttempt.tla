----------------------- MODULE HarmonyAttempt -----------------------
EXTENDS Naturals
CONSTANT Fault

\* Start just after claim on host 1. Replacement uses host 2.
\* Probe host 1 from a sibling worker while its original worker is silent.
VARIABLES phase, generation, defaultRelease, assigned, winner, cancelled,
          debt, silent, acknowledged, charged, restarted, replayed, corrupted
vars == <<phase, generation, defaultRelease, assigned, winner, cancelled,
          debt, silent, acknowledged, charged, restarted, replayed, corrupted>>

Init ==
    /\ phase = "running" /\ generation = 1
    /\ defaultRelease = "A" /\ assigned = "A"
    /\ winner = 0 /\ cancelled = FALSE
    /\ debt = FALSE /\ silent = FALSE /\ acknowledged = FALSE /\ charged = TRUE
    /\ restarted = FALSE /\ replayed = FALSE /\ corrupted = FALSE

Rotate ==
    /\ defaultRelease = "A" /\ defaultRelease' = "B"
    /\ UNCHANGED <<phase, generation, assigned, winner, cancelled, debt, silent,
                   acknowledged, charged, restarted, replayed, corrupted>>

Revoke(reason) ==
    /\ phase = "running" /\ generation = 1
    /\ phase' = reason /\ cancelled' = (reason = "cancelled")
    /\ debt' = TRUE /\ charged' = (Fault # "release")
    /\ UNCHANGED <<generation, defaultRelease, assigned, winner, silent,
                   acknowledged, restarted, replayed, corrupted>>

Silence ==
    /\ debt /\ ~silent /\ silent' = TRUE
    /\ charged' = FALSE /\ debt' = (Fault # "forget")
    /\ UNCHANGED <<phase, generation, defaultRelease, assigned, winner,
                   cancelled, acknowledged, restarted, replayed, corrupted>>

Clean ==
    /\ debt /\ acknowledged' = TRUE /\ debt' = FALSE /\ charged' = FALSE
    /\ UNCHANGED <<phase, generation, defaultRelease, assigned, winner,
                   cancelled, silent, restarted, replayed, corrupted>>

Retry ==
    /\ phase = "queued" /\ generation' = 2 /\ phase' = "running"
    /\ assigned' = IF Fault = "repin" THEN defaultRelease ELSE assigned
    /\ UNCHANGED <<defaultRelease, winner, cancelled, debt, silent,
                   acknowledged, charged, restarted, replayed, corrupted>>

Complete(attempt) ==
    /\ \/ (phase = "running" /\ (attempt = generation \/ (Fault = "stale" /\ attempt < generation)))
       \/ (cancelled /\ winner = 0 /\ Fault = "cancel" /\ attempt = 1)
    /\ phase' = "succeeded" /\ winner' = attempt
    /\ charged' = IF generation = 1 THEN FALSE ELSE charged
    /\ UNCHANGED <<generation, defaultRelease, assigned, cancelled,
                   debt, silent, acknowledged, restarted, replayed, corrupted>>

\* Reopen the durable store after a lost response. A replay with a changed
\* digest must be refused even when the original attempt already ended.
Recover ==
    /\ phase = "succeeded" /\ ~restarted /\ restarted' = TRUE
    /\ UNCHANGED <<phase, generation, defaultRelease, assigned, winner, cancelled,
                   debt, silent, acknowledged, charged, replayed, corrupted>>

Replay(sameDigest) ==
    /\ restarted /\ ~replayed
    /\ replayed' = sameDigest
    /\ corrupted' = (~sameDigest /\ Fault = "receipt")
    /\ UNCHANGED <<phase, generation, defaultRelease, assigned, winner, cancelled,
                   debt, silent, acknowledged, charged, restarted>>

Next ==
    \/ Rotate \/ Revoke("queued") \/ Revoke("cancelled") \/ Silence \/ Clean
    \/ Retry \/ Complete(1) \/ Complete(2) \/ Recover \/ Replay(TRUE) \/ Replay(FALSE)

Spec == Init /\ [][Next]_vars
FairSpec == Spec /\ WF_vars(Retry) /\ WF_vars(Complete(2))
                 /\ WF_vars(Recover) /\ WF_vars(Replay(TRUE)) /\ WF_vars(Clean)

CurrentAttemptOnly == winner = 0 \/ winner = generation
CancellationFinal == cancelled => phase = "cancelled"
PinnedRelease == assigned = "A"
HostCapacity == debt /\ ~silent => charged
CleanupDebt == silent /\ ~acknowledged => debt
ReceiptIdentity == ~corrupted
Recovery == (phase = "queued") ~> (winner = 2 /\ replayed /\ acknowledged)
ReplacementWitness == ~(defaultRelease = "B" /\ winner = 2 /\ replayed /\ silent /\ acknowledged)
=====================================================================
