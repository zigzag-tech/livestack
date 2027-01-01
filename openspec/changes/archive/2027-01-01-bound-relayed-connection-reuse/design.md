## Context

An HTTP/1.1 router keeps idle upstream connections for three seconds. With a five-second listener default, only two seconds remain for propagation, response handling and delivery of the next headers. Some delayed connections carry a refusal and immediately carry a new request. The previous response may have left the worker several seconds earlier.

## Decision

Give the language listener a twelve-second idle timeout, leaving nine seconds beyond the standard router pool interval. This covers a combined eight seconds for delivery and processing plus one second of margin. Keep the router's pool sized and aged for mixed deployments. A lost reply does not prove a POST was never dispatched, so add no replay or fallback.

The listener owns its sockets. No durable state or identifiers are added. A request keeps the existing request ID across the router and worker. Each process continues writing only its own route or demand row. A connection carries no identity across requests.

## Limits and rollback

The extra seven seconds can retain idle descriptors longer. Verify expiry using a real open TCP stream, as well as the existing quiet-stop and active-stream controls. Transport delays beyond this budget can still break a connection. Reverting the listener setting restores the earlier lifetime. Activating or reverting requires a normal guarded restart.
