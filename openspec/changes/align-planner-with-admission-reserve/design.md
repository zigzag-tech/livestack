## Context

The advisory compares a requested size in GiB with a device's measured free bytes. Admission sets aside a decimal GB reserve. The advisory used a smaller, unrelated binary GiB margin.

## Goals / Non-Goals

Apply the default consistently to fit, pin protection and victim selection. Keep the scale for user inputs intact. Device-specific operator overrides and live placements stay under host control.

## Decisions

Share the host default in bytes. Cap the assumed reserve at declared demand on an otherwise empty card, as admission does. With residents, allow for the default until they leave. Compare integer bytes before rounding any display value. Report the assumption on each measured row. Keep unknown telemetry distinct. The host owns the device ledger. The advisory joins peer readings by existing device ID and groups victims by unit kind. It writes no durable state, attempts or new ledger rows.

## Risks / Trade-offs

The fleet view cannot infer custom reserves, unavailable headroom or all measured tenant footprints. Report the default as an estimate. A host admission is still required.
