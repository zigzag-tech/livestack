## ADDED Requirements

### Requirement: One recorded state decides whether a part takes new work

Harmony SHALL keep one record per device, service and host with its state, since when, who or what set it, the evidence, and what would clear it. Placement, exclusive leases, capacity adverts and the fleet view SHALL read that record, and detectors SHALL only add evidence to it.

#### Scenario: One probe fails
- **WHEN** a single probe of a card fails and the next succeeds
- **THEN** the card was suspect, took work throughout, and is healthy

#### Scenario: A fatal Xid
- **WHEN** the kernel logs an Xid whose published action is a GPU reset or worse
- **THEN** that card is fenced, other cards and CPU work on the host continue, and the reason names the Xid

#### Scenario: An application Xid
- **WHEN** the kernel logs an Xid whose published action is to restart the application
- **THEN** no state changes

#### Scenario: The card is dead at boot
- **WHEN** the broker starts and the driver reports no devices
- **THEN** the broker serves, and the card is shown as out of service with the reason

### Requirement: A hard fault waits for a person

A card fenced for a fatal Xid, a requested reset, a disappearance or a wrong result SHALL NOT be tested or returned automatically. The sustained proof SHALL run only when asked for by name, on a card that is out of service and unleased.

#### Scenario: A hard-faulted card enumerates again
- **WHEN** a card fenced for Xid 120 answers every probe
- **THEN** it stays fenced and the record says a person must prove and return it

### Requirement: Waiting work moves, running work is reported

A request waiting for a fenced card SHALL be refused with the reason at once so that it is planned again, and SHALL NOT need a host name from its caller. A program that ran on the card SHALL end as device-lost, and SHALL be repeated only when its caller declared it repeatable.

#### Scenario: A queued job
- **WHEN** a job waits for a card that is fenced
- **THEN** it runs on another card that fits, with its whole standard input

### Requirement: Automatic fencing is limited and never destructive

Automatic fencing SHALL stop at max(2, one third) of the fleet's parts of a kind and alert. It SHALL NOT kill, reboot, reset, delete or rerun anything.

#### Scenario: Too many at once
- **WHEN** a third card fails in a fleet of six while two are fenced automatically
- **THEN** it stays suspect, says it was held back, and an alert is sent

### Requirement: A host is called down only with witnesses

A broker SHALL call a host down only when it reaches more than half of the other hosts, at least one of them also cannot reach the host, and none can.

#### Scenario: The observer lost its network
- **WHEN** a broker reaches no other host
- **THEN** it fences none of them

### Requirement: Repairs and reboots are claims

`repair` and `reboot` SHALL record who, why and since when, be visible from every broker, and refuse a second claimant by name.

#### Scenario: A planned reboot
- **WHEN** a host is unreachable before its recorded return time
- **THEN** it is shown as planned; after that time it becomes a fault

### Requirement: A bad job does not fence nodes

Failures of a job that failed on two parts and succeeded on none SHALL count against no part. A program's failure SHALL count against a card only when the same program worked on another card.

#### Scenario: One bad job tours the fleet
- **WHEN** the same job fails on every card
- **THEN** no card is fenced
