## Context

At handover the first nine seeds did not include an active provider for every client need. An embedding worker registered before a language worker. The first successful inventory read therefore did not cover the services that were working a few seconds earlier. One request failed during that interval.

## Goals / Non-Goals

Allow the operator to declare the classes expected at startup. Only the current view can meet the declaration. No peer address, permission, previous observation or model response is transferred. The declaration cannot authorize a target.

## Decisions

Read a bounded class list once for an observer. A service counts only when one fresh and explicitly ready row has a measured unit declaring that class. All required classes must be present together. Mark a missing class as pending during the first 30 seconds, the default registration interval. The initial inventory and periodic observations retain their current schedules. There is no additional probe or wait loop per reader. A read begun before opening cannot publish a partial view on the strength of a different read.

A successful observation opens the gate once. A missed deadline names the missing classes and leaves the ordinary view available, with the real omissions. A later failure after opening follows existing membership and expiry rules. A dispatching broker and an observer without configured classes keep their existing behavior.

## Risks / Trade-offs

An incorrect declaration can delay discovery by one interval. The opt-in must name service classes actually seen together before restart. Startup cannot guarantee capacity or the presence of any individual model. Keep the health and placement checks before a switch and confirm the real registrations afterwards.
