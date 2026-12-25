## ADDED Requirements

### Requirement: A raw GPU job is placed by need
The host broker SHALL rank the fleet's cards for a stated need and owner, and SHALL refuse a
need that names a host or a card.

#### Scenario: An idle card exists
- **WHEN** one card is free and another would have to evict a resident model
- **THEN** the free card is chosen

#### Scenario: Every fitting card serves a model
- **WHEN** one card holds a model's only resident copy and another holds a model also resident on a second host
- **THEN** the card whose model stays available elsewhere is chosen, and the only copy is never evicted

#### Scenario: A host does not report a needed fact
- **WHEN** the need states free disk and a host's broker does not report it
- **THEN** that host is refused, and the reason names the missing fact

### Requirement: A granted job runs once, under a lease
The runner SHALL start the command only while holding the chosen card's exclusive lease, and
SHALL NOT start it again once it has started.

#### Scenario: The card is lost before the lease
- **WHEN** another request takes the chosen card first
- **THEN** the runner asks the fleet again and the command has not started

### Requirement: The caller prepares the chosen host without holding a card
The runner SHALL run the caller's `--before` command after a card is chosen and before its lease
is requested, and SHALL pass over a card whose `--before` failed.

#### Scenario: Preparation fails on one host
- **WHEN** `--before` fails for the first card and succeeds for the second
- **THEN** the program runs on the second, and no lease was requested on the first

### Requirement: Any reachable broker answers
The runner SHALL ask this machine's broker and then those in the fleet list, SHALL pass over one
that is down or predates the endpoint, and SHALL treat a refused need as final.

#### Scenario: The caller's machine has no broker
- **WHEN** nothing listens on the local broker port and the fleet list names a current broker
- **THEN** that broker's plan is used
