## ADDED Requirements

### Requirement: A restart can wait for the present work

The host broker SHALL keep a request to restart itself, or a service registered with it, until the work running when it was made has ended. Until then it SHALL hold nothing back and interrupt nothing.

#### Scenario: The next job of a series is waiting
- **WHEN** the awaited job ends while another claim for its card is in line
- **THEN** the broker holds new work before that claim can begin, restarts behind the guard, and then lets the claim in

#### Scenario: A series of short jobs on two cards
- **WHEN** the cards are never free at the same time
- **THEN** no new job begins once the jobs of the start have ended, and the restart follows

#### Scenario: A long job began meanwhile
- **WHEN** it does not end within the hold
- **THEN** the hold is lifted, work goes on, and a later round waits for the jobs that run then

#### Scenario: Callers keep coming to a service that stops with the broker
- **WHEN** the hold is on and new requests arrive for a model that service has loaded
- **THEN** it answers them 429 with a retry time, finishes the ones it has, and is open again after the restart or when the hold is lifted

#### Scenario: The job never ends
- **WHEN** the request passes its expiry
- **THEN** it ends as `expired`, names what still ran, and nothing was restarted

#### Scenario: The guard cannot read a linked service
- **WHEN** the hold is on and a service's state is unknown
- **THEN** the broker does not restart

### Requirement: Callers in line outlive the restart

A caller waiting for a card SHALL be told why it waits and for how long about, and SHALL keep its turn when it asks again within 45 s of the restart.

#### Scenario: Somebody else is quicker after the restart
- **WHEN** a new claim arrives before a caller that was in line has come back
- **THEN** the new claim waits for that caller's turn first

### Requirement: A leased card is a known state

The restart guard SHALL accept a facade's `device_busy` only when the broker's own list confirms a lease or a fault on that card, and SHALL treat it as unreadable otherwise.

#### Scenario: No lease explains it
- **WHEN** a facade answers 503 `device_busy` and the broker lists neither a lease nor a fault for its card
- **THEN** the restart is refused as unreadable
