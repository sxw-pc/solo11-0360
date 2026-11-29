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

## Replay

The journal stores sequential original requests and canonical outputs. Audit opens the original database read-only and holds a stable read transaction. It creates a new schema in memory, calls the same business handlers using the original request fields, checks each output, then compares every table to the recreated state. Source versions, volume epochs, reader sessions, grants, trials and observations all participate. It checks the sequence and schema independently. Deleting a receipt, deleting a business projection, or changing an output is observable. A read-only snapshot returns rows selected from the catalog's real projections and never initializes a missing database.

The audit establishes deterministic agreement with the original commands. The ledger models a local operator's evidence and has no external signature or independent anchoring for an entirely substituted history.

## Expiry inventory and independent custody

Schema version 2 adds a `ledger_identity` row (a stable node identifier), the `expirations` state machine (`registered` → `delivered` → `expired`) and the `expiry_inventory` list. `source_files.content` and `candidate_files.content` are nullable; a `NULL` cell means the original was purged by an expiry, while the row's coordinates, digest and provenance survive. The command journal gains a nullable `redacted_by` column naming the expiration that replaced a receipt's original text with `expired:<sha256>` markers.

Expiry is scoped by `(source, revision)`, so the same bytes retained under a different source coordinate remain fully readable and auditable. The inventory records every purged leaf with its digest, which lets a structural audit prove that markers correspond to real removed bytes and that the set of NULL content cells exactly matches the registered inventory. The custody package is keyed by a token derived from the ledger node and source revision; a package from another node cannot validate this ledger even when the enclosed originals are byte-identical.

Because the purge replaces bytes rather than deleting rows, every historical generation, source watermark, grant consumption and command refusal stays replayable as a business decision. The structural audit additionally cross-checks that a grant recorded as spent has a journaled consuming command and that each volume still has exactly one active epoch, so a projection that mis-records a spent publish grant as available fails verification even without custody.
