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

## Real mount roots and the supply boundary

A volume may register one operator-managed local mount root (`register-mount`); one volume has at most one root and one root serves at most one volume. The root survives CLI processes under `root/epochs/<epoch>/` immutable trees, a `root/current` integer pointer and a `root/quarantine/` holding area. Once registered, publish, rollback, open-file, read-open and read-bundle all serve through that single root. A read bundle opens every path under one ledger-selected epoch directory, so one bundle can never combine two generations, and no process rebuilds a substitute temporary tree.

The atomic pointer replacement is the supply commitment. Publication first prepares the complete candidate tree and verifies its digest, then replaces the pointer, and only then commits the ledger activation, spends the grant and writes the `mount_supplies` receipt inside the journal transaction. If the replacement raises a retryable I/O fault, nothing is journaled or committed: the old pointer keeps serving the old epoch, the grant stays unspent, and the prepared-but-unswitched tree cannot mix into any read. Retrying the same request after the fault completes the same supply. Because activation is monotone, a late repair from a superseded process that would move the pointer backwards is fenced with `mount_supply_fenced`; the operator can instead move stale prepared bytes into quarantine without deleting in-supply evidence.

If the pointer replacement has landed but the original process dies before delivering its receipt, redelivery recognizes the already-served epoch by its on-disk digest and finishes the ledger receipt. That recovery flag is process-local side evidence and is never written to the journal. A later source revision does not invalidate a supply that already happened, and the next stage starts from the actually served epoch. Conversely, when no replacement ever succeeded, a source advance makes the original candidate stale: redelivery is refused as `candidate_source_changed`, and earlier prepared bytes cannot witness the new revision (`mount_preparation_stale`). A rollback whose base was never really supplied is refused as `publication_base_changed`, leaving both the incident grant and the pending publish grant available.

Readers anchor durable evidence to the ledger-selected immutable epoch directory under the same root; the live pointer value is returned to the caller as side evidence but kept out of the deterministic journal. Descriptors opened before a switch remain open on the old immutable directory and retain their original bytes. Audit replay runs in a replay mode that never moves or fences the real pointer and suppresses transient evidence, while still rebuilding every ledger projection and comparing receipts.

## Replay

The journal stores sequential original requests and canonical outputs. Audit opens the original database read-only and holds a stable read transaction. It creates a new schema in memory, calls the same business handlers using the original request fields, checks each output, then compares every table to the recreated state. Source versions, volume epochs, reader sessions, grants, trials and observations all participate. It checks the sequence and schema independently. Deleting a receipt, deleting a business projection, or changing an output is observable. A read-only snapshot returns rows selected from the catalog's real projections and never initializes a missing database.

The audit establishes deterministic agreement with the original commands. The ledger models a local operator's evidence and has no external signature or independent anchoring for an entirely substituted history.
