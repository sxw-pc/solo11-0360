# Storage and consistency

## Source streams

The source row holds a high-water mark. The version table binds every accepted revision to a disposition and canonical payload digest. The source file table retains per-path bytes with a foreign key to the version. A duplicate of any retained revision returns its original digest and today's watermark without advancing the stream. A different payload at the same revision conflicts. A missing revision below the watermark is late. Gaps are legal because this model consumes versioned snapshots, not deltas.

Examples:

- Receiving revision 5 first admits a complete snapshot with watermark 5.
- Receiving revision 3 next rejects the unseen old snapshot.
- Re-delivering the exact revision 5 after withdrawal 6 remains an idempotent receipt. The head remains withdrawn at 6.
- An optional binding with no previous reachable selection omits its assets, even under carry authority.

## Candidates and epochs

Binding membership is fixed for a volume. Staging reads all heads and the active epoch under one write transaction. Its input table records both observed and selected versions, so a carried asset can be traced to the source revision that actually supplied it. File rows link back to original source paths. The candidate digest covers sorted paths and text. Equal content digests can have different provenance. Change reports classify that situation explicitly.

Publishing rechecks the active base and every observed stream head. It does not merge changes that arrive between assembly and publication. Old committed epochs retain their manifest links. The volume's active column changes in the same transaction that marks the previous epoch superseded and inserts the new epoch. A partial unique index permits one active epoch per volume. A rollback names a prior superseded epoch and copies its manifest association without rewinding numbering or source watermarks.

The transaction that stages or activates also spends the relevant grant. Rejecting a command rolls back its domain writes to a savepoint before recording its refusal. Concurrent writers serialize at the SQLite transaction boundary. Thus two releases at base 2 cannot both commit, and a source update linearized first invalidates the earlier cut.

## Readers and reclamation

A reader session is either pinned or following. Its anchor is set on open. A following session's anchor has no effect on retirement. An open handle always protects its own open epoch regardless of reader mode. A pinned session protects its anchor even with no open file. A cohort trial protects a target while it is collecting. Superseded epochs can retire only when their three blocker sets are empty.

Epoch retirement changes availability, while historical evidence and manifests remain in the audit database. A retained manifest can appear in multiple epochs after rollback. A retired original identity no longer permits new leases and its retirement does not affect another active identity over the same candidate.

SQLite and the temporary runtime serve separate purposes. SQLite captures the ordering and immutable reference needed to reproduce a read. A temporary filesystem proves that actual open and replacement behavior gives the recorded outcome. LocalVolume owners materialize their own roots and install an epoch once. The pointer contains a single integer and acts as the atomic selection. A reader takes a pointer snapshot, then uses only paths under that unchanged directory. The portable design uses ordinary files and atomic replacement to run without platform-specific link privileges.

## Node-local temporary adjustments

A running workload may serve a node-local temporary adjustment at one registered file while still following the central configuration. Two independent durable stores own the two sides and are committed by different processes, never in one database transaction:

- the central publication ledger holds the formal immutable epochs, the review registration, the explicit candidate-to-review link, the formal activation receipt and the reported settlement;
- the node ledger plus a real on-disk staging root holds accepted adjustments, immutable materialized generations, per-path pointer files, retained copies and read observations.

Only an enrolled following reader's registered path can be written in the staging area; writes to any other path are refused. The node materializes each applied adjustment as an immutable numbered generation and swaps an integer pointer atomically. Published volume epochs stay immutable. A node read opens the real staged file when a temporary supply is live and otherwise opens the real formal volume file; each evidence entry names its source (`local` or `volume`). Readers that never enrolled continue reading the same formal volume.

### Review, candidate and receipt

The on-call reader first registers the exact temporary adjustment (path, byte digest, adjustment identity and settlement policy) it wants absorbed. The configuration maintainer then receives the same bytes as an ordinary immutable source revision and assembles a candidate that explicitly links that review; the normal stage, publish, grant, candidate watermark, base and activation checks all still apply. A review is settled only by an activation that really commits. Receiving the source revision, assembling the candidate, or an unrelated ordinary release publishing equal bytes never ends the node's temporary supply.

On a successful publish the central ledger writes a durable formal receipt per linked review. The receipt is independent of node notification, so a node that exits before the completion notice can reopen and re-fetch the real result; redelivery returns the same epoch receipt and cannot change a later generation.

### Ordering without clocks

Settlement never compares the two processes' clocks and never queries the other side's private state during its own commit. The ordering is reconstructed only from durable causal evidence:

- node event sequence numbers order local writes against local reads inside the node ledger;
- every node read records the central epoch it actually observed, so a read at an older epoch causally brackets an activation;
- a delivered receipt proves the activation already happened before any later node event;
- each applied adjustment freezes the central epoch its own process had observed (its fence) into the journal.

When the evidence places the reviewed supply before the activation the review can settle; when it proves the establishing write came after, the node keeps supplying; when durable evidence genuinely cannot decide the order, settlement defers and the temporary supply stays live until enough evidence arrives. Current byte equality or the mere existence of a staged reviewed candidate can never settle a review.

Two settlement contracts are supported. The `identity` policy settles only when the concrete reviewed adjustment is what the path actually supplied before activation. The `expectation` policy settles when the registered path was supplied with the registered expected bytes at activation, regardless of which concrete adjustment supplied them; neither policy turns a later local write into a new central version. The last durable pre-activation observation of the path is the strongest provable statement of its activation-time supply.

### Retention and recovery

A previously effective adjustment can be retained as an explicit copy so the original value can be restored after a later adjustment is withdrawn. An adjustment that a formal release genuinely absorbed cannot be restored from retention, under either contract; a historical read-bundle receipt never authorizes a restore.

A node process may crash between the atomic on-disk replacement and its journal commit. On restart, recovery scans for materialized generations absent from the journal, adopts them as real supplies without inventing a timing fence, and relinks reviews whose completion record was lost. Whether such a supply settles is still decided by when the real supply was established, not by the late completion record. Each store can be independently closed, reopened and re-audited; the node audit replays its own journal with file evidence carried from the original recorded outcomes because no staging directory exists during replay.


## Replay

The journal stores sequential original requests and canonical outputs. Audit opens the original database read-only and holds a stable read transaction. It creates a new schema in memory, calls the same business handlers using the original request fields, checks each output, then compares every table to the recreated state. Source versions, volume epochs, reader sessions, grants, trials and observations all participate. It checks the sequence and schema independently. Deleting a receipt, deleting a business projection, or changing an output is observable. A read-only snapshot returns rows selected from the catalog's real projections and never initializes a missing database.

The audit establishes deterministic agreement with the original commands. The ledger models a local operator's evidence and has no external signature or independent anchoring for an entirely substituted history.
