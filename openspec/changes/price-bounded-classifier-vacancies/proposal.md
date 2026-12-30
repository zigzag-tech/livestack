# Predict a free classifier slot from recent completions

## Why

An adaptive reply was ready to rank. The serving worker refused its single-label classification after 19 ms despite a 30-second queue allowance. In another case the empty queue was full of active work priced at over a minute, with its first actual vacancy roughly one second away. Background work already checks how long comparable calls really take before refusing. Normal and interactive classifiers still rely on the maximum decode cost of the work ahead.

## What Changes

- Check the estimated first vacancy before refusing a bounded, single-label normal or interactive classifier on an occupied worker.
- Require an empty waiting list, existing service evidence and a conservative time margin. Keep priority, reservations, deadlines, caller attempts and model selection unchanged.
- Record the calculation without text, user data or additional retained samples.

## Impact

Only the local estimate used at admission changes. No extra classification, alternate route, increased queue allowance, output repair or change to caller budgets is proposed. Follow the existing restart guards for any rollout.
