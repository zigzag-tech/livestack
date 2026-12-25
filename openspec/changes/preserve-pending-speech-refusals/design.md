## Context

A successful upstream write can race with an error frame and a close. A later write raises ConnectionClosed even if the upstream receive queue still contains a started frame, the specific refusal, or a final result. Classifier and dictation checks both use the Harmony router. The decision ledger is the operator's source for the cause of an unavailable session.

## Goals and non-goals

Read the real outcome even when a write discovers closure. Keep reasons private, keep client frame order and protect the existing partial and final commit boundary. Do not change selection, add a route or make a new attempt.

## Decisions

Treat WebSocket ConnectionClosed on an upstream write as the end of writing. Leave any uncommitted buffered audio intact, pause consumption of new client input for that upstream and read through the existing protocol handler. A closed WebSocket yields its buffered frames and then raises ConnectionClosed. No new receive call is made in parallel with the one already pending. Preserve the normal rules for an upstream with no explanation. Other write failures retain their existing handling.

Exercise a real provider and router with the provider's close deliberately observed between the start and the next write. Make the client collect an already buffered response if its own write loses the race. The legacy HTTP listener test will continue to require an immediate refusal while connected. On disconnect let the original guard wait for the server to finish the close within a fixed bound.

## Risks and verification

Check the error reason in the internal record, the generic reply on the client, a partial or final result at closure, and unchanged refusal after a committed partial. Verify that a server with a connected client still cannot restart. A rollback returns to the previous router build and changes no stored data.
