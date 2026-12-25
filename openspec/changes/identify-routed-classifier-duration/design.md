## Wire compatibility

Use the existing cohort discriminator with the value `routed_single_classifier`. An older reader ignores it. A new reader ignores `single_classifier`, a missing value and unknown cohorts. Neither side assumes a deployment order. The separate request flag `single_classifier` still identifies a caller requesting exactly one label and is not evidence about a measured population.

## Verification and reversal

Present an otherwise valid mixed observation to the common price reader, to the pending-send adjustment and to placement. Verify qualified measurements separately through a full worker request. Keep all count, age, revision and duration bounds. Test both directions of the mixed-version boundary. Rolling back one participant removes the measurement from the other side. Avoid returning the entire fleet to the mixed contract.
