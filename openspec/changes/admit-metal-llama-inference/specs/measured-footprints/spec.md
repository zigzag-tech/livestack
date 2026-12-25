## ADDED Requirements

### Requirement: A Metal engine supplies unified-memory evidence

A native Darwin llama.cpp launch SHALL preserve the broker's device decision, loopback engine binding, guarded tokenization and process ownership. The node SHALL supply measured available host memory without launching a subprocess from the inference server. An engine measurement SHALL identify Metal placement and the owned process, use bounded startup evidence, and represent unified memory without adding CPU and GPU observations of the same bytes.

#### Scenario: Native load is observed

- **WHEN** the admitted child reports Metal placement and the operating system reports its memory
- **THEN** the engine publishes the measured unified cost with its source and discards unrelated startup and request output

#### Scenario: Measurement is unavailable

- **WHEN** the child no longer exists, the startup evidence is missing or host counters are invalid
- **THEN** the corresponding reading remains unknown and is never replaced with zero or a nominal capacity

#### Scenario: A caller does not select a trial

- **WHEN** a Metal unit is staged as a trial and a caller asks for general inference
- **THEN** neither cold nor warm placement may serve it through the trial
