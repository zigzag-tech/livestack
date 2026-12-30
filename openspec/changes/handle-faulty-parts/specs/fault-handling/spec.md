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

### Requirement: A fault ends when its cause is measurably gone

Each kind of fault SHALL name the evidence that clears it and the lifetime of that evidence. Expired evidence SHALL make the part `unknown` and be read again, never count as healthy or stay as broken without saying so. A direct measurement past its return mark SHALL need one confirming reading, whatever happened earlier. Kinds that need a person SHALL say so.

#### Scenario: A disk is cleaned
- **WHEN** a host is out for a full disk and its free space passes the return mark
- **THEN** a waiting job is placed there within 30 seconds, or within 10 when the cleaner calls `recheck`

#### Scenario: A disk is cleaned a little
- **WHEN** free space passes the fencing mark but not the return mark
- **THEN** the host stays out and the answer says how much more is needed

#### Scenario: The broker restarts
- **WHEN** a broker starts with a recorded fault
- **THEN** the part is `unknown` until the first reading, which decides

### Requirement: Asking for a measurement cannot declare health

`recheck` SHALL only cause readings, SHALL be limited in rate, and SHALL answer with the resulting state and what is missing.

#### Scenario: A recheck of a retired card
- **WHEN** any program calls `recheck` on it
- **THEN** it stays retired

### Requirement: A change is told, and a lost message is survived

A broker SHALL tell the others when its record changes, and they SHALL read it from its own address. A broker that missed the message SHALL learn of the change in its next link round.

#### Scenario: The message is lost
- **WHEN** a part returns and the other brokers get no message
- **THEN** a job waiting at another broker is placed within 30 seconds
