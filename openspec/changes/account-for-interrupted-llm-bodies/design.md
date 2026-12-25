## Context

A long response can return successful headers and continue to occupy a worker. While diagnosing chip admission, we found a path which writes status 200 from those headers in a finally clause. It has no evidence the proxy finished consuming the body. Speed history reads these records again after restart.

## Goals and non-goals

Make full body consumption the success boundary. Keep the established accounting vocabulary and share the existing route identifier. Do not infer whether the user saw a completed response, add a retry, store content or change bytes after a header is sent.

## Decisions

Start a body with an interrupted outcome. A reader cancellation or a closed async generator uses the existing abandoned outcome and local accounting status 499. A broken upstream stream uses transport and 502. Preserve the original status on normal exhaustion, including refused responses. Only a consumed body carries parsed measurements. Keep release and recording in the outer cleanup path even when resource closure raises. Propagate the original error through the existing stream handling.

## Risks and verification

A body can be empty on success, so require normal end of iteration instead of a nonzero byte count. A real loopback engine must stay busy while a partial response is open. Verify response completion and demand file readback, client disconnect during both kinds of request, and a truncated Content-Length. Check the open counter, batch slot, history, speed measurements and guard. A rollback preserves readable record format.
