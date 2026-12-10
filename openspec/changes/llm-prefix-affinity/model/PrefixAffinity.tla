-------------------------- MODULE PrefixAffinity --------------------------
(* Harmony's router choosing a server for a request, when a server may still hold the caller's prompt prefix.
   One router, a view of the queues that goes stale, servers that crash and lose their cache.
   `Mode`: "cost" is the design; the others are the mistakes it must not make. *)
EXTENDS Naturals, FiniteSets
CONSTANTS Servers, Handles, MaxQ, MaxReq, Miss, Mode, None
VARIABLES q, up, vq, vup, sent, hint, pend, tried, n, last
vars == <<q, up, vq, vup, sent, hint, pend, tried, n, last>>
Kinds == {"llm", "speech"}
Min(S) == CHOOSE x \in S : \A y \in S : x <= y

Init == /\ q = [s \in Servers |-> 0] /\ up = [s \in Servers |-> TRUE]
        /\ vq = q /\ vup = up /\ sent = [s \in Servers |-> 0]
        /\ hint = [h \in Handles |-> None] /\ pend = None /\ tried = {} /\ n = 0
        /\ last = [kind |-> "none"]

Arrive == /\ pend = None /\ n < MaxReq
          /\ \E k \in Kinds, h \in Handles : pend' = [kind |-> k, h |-> h]
          /\ n' = n + 1 /\ tried' = {} /\ UNCHANGED <<q, up, vq, vup, sent, hint, last>>

\* What the router believes is queued: the last view, plus what it sent since.
Queue(s) == vq[s] + (IF Mode = "no_local_count" THEN 0 ELSE sent[s])
Warm(s) == hint[pend.h] = s /\ (pend.kind = "llm" \/ Mode = "all_kinds")
Cost(s) == Queue(s) + (IF Warm(s) THEN 0 ELSE Miss)
Open == {s \in Servers : vup[s]} \ tried
Best == {s \in Open : \A t \in Open : Cost(s) <= Cost(t)}
Choices == IF Mode = "sticky" /\ pend.kind = "llm" /\ hint[pend.h] # None THEN {hint[pend.h]} ELSE Best

Route ==
  /\ pend # None
  /\ \E s \in Choices :
     IF up[s] /\ q[s] < MaxQ
     THEN /\ q' = [q EXCEPT ![s] = @ + 1] /\ sent' = [sent EXCEPT ![s] = @ + 1]
          /\ hint' = IF pend.kind = "llm" \/ Mode = "all_kinds" THEN [hint EXCEPT ![pend.h] = s] ELSE hint
          /\ last' = [kind |-> pend.kind, out |-> "served", at |-> vq[s] + sent[s],
                      best |-> Min({vq[t] + sent[t] : t \in Open \cup {s}})]
          /\ pend' = None /\ tried' = {} /\ UNCHANGED <<up, vq, vup, n>>
     ELSE /\ tried' = tried \cup {s}
          /\ UNCHANGED <<q, up, vq, vup, sent, hint, pend, n, last>>
Refuse ==
  /\ pend # None
  /\ IF Mode = "sticky" /\ pend.kind = "llm" /\ hint[pend.h] # None THEN hint[pend.h] \in tried ELSE Open = {}
  /\ last' = [kind |-> pend.kind, out |-> "refused", left |-> Open]
  /\ pend' = None /\ tried' = {} /\ UNCHANGED <<q, up, vq, vup, sent, hint, n>>

Finish(s) == q[s] > 0 /\ q' = [q EXCEPT ![s] = @ - 1] /\ UNCHANGED <<up, vq, vup, sent, hint, pend, tried, n, last>>
Crash(s) == up[s] /\ up' = [up EXCEPT ![s] = FALSE] /\ q' = [q EXCEPT ![s] = 0] /\ UNCHANGED <<vq, vup, sent, hint, pend, tried, n, last>>
Recover(s) == ~up[s] /\ up' = [up EXCEPT ![s] = TRUE] /\ UNCHANGED <<q, vq, vup, sent, hint, pend, tried, n, last>>
Refresh == vq' = q /\ vup' = up /\ sent' = [s \in Servers |-> 0] /\ UNCHANGED <<q, up, hint, pend, tried, n, last>>
Next == Arrive \/ Route \/ Refuse \/ Refresh \/ \E s \in Servers : Finish(s) \/ Crash(s) \/ Recover(s)
Spec == Init /\ [][Next]_vars /\ WF_vars(Route \/ Refuse)

Served == last.kind # "none" /\ last.out = "served"
\* The cache is worth at most Miss: no request waits behind more than that for it.
BoundedWait == Served => last.at <= last.best + Miss
\* Only LLM requests are moved by a cache: speech always takes the shortest queue the router knows of.
SpeechIgnoresCache == (Served /\ last.kind = "speech") => last.at = last.best
\* A wrong or dead hint costs a retry, never the request: refused only when no server is left to try.
HintNeverRefuses == (last.kind # "none" /\ last.out = "refused") => last.left = {}
\* Every request is answered or refused.
Settles == (pend # None) ~> (pend = None)
=============================================================================
