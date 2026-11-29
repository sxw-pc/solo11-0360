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

## Visibility gate

The gate is a volume-level publication control proven entirely by reader evidence. `visibility_trials.gate` marks the byte-policy rounds that participate; its status check additionally allows `stale`. The first confirmed gate round inserts one `visibility_gates` row and copies its roster into `visibility_gate_readers` and `visibility_gate_paths`. That enrollment is immutable: subsequent gate declarations are rejected unless they name the active epoch and reproduce the identical session and path sets. A gate trial may only enroll open following readers and needs at least two members, so an ordinary one-reader trial can never satisfy it.

Publication is gated only after enrollment exists. The publish handler then requires a confirmed gate row whose target equals the compare-and-swap base; the check runs inside the same transaction and savepoint as the other revalidation, so a refusal rolls back domain writes and leaves the grant unspent. Because each receipt is bound to the observation's read epoch and gate receipts are checked against the target manifest, evidence is generation-attested: continuously equivalent bytes across generations never substitute for reading the current generation. Rollbacks allocate a new epoch under separate authority and bypass the gate entirely.

When the active epoch moves while a gate round is still collecting, closing it records `stale` and performs no enrollment. Retirement treats only non-gate collecting trials as blockers, so a stale or still-collecting gate round does not retain its target; the trial, receipts and the underlying reader observations remain durable evidence. Ordinary trials and volumes that never enrolled a gate keep their original behavior.

SQLite and the temporary runtime serve separate purposes. SQLite captures the ordering and immutable reference needed to reproduce a read. A temporary filesystem proves that actual open and replacement behavior gives the recorded outcome. LocalVolume owners materialize their own roots and install an epoch once. The pointer contains a single integer and acts as the atomic selection. A reader takes a pointer snapshot, then uses only paths under that unchanged directory. The portable design uses ordinary files and atomic replacement to run without platform-specific link privileges.

## Replay

The journal stores sequential original requests and canonical outputs. Audit opens the original database read-only and holds a stable read transaction. It creates a new schema in memory, calls the same business handlers using the original request fields, checks each output, then compares every table to the recreated state. Source versions, volume epochs, reader sessions, grants, trials, gate enrollment and observations all participate. It checks the sequence and schema independently. Deleting a receipt, deleting a business projection, or changing an output is observable. A read-only snapshot returns rows selected from the catalog's real projections and never initializes a missing database.

The audit establishes deterministic agreement with the original commands. The ledger models a local operator's evidence and has no external signature or independent anchoring for an entirely substituted history.
