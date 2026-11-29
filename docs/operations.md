# Operations

The command form is:

~~~sh
python -B -m volumevis --db volume.sqlite command ACTION REQUEST_ID JSON
~~~

Use a single quoted JSON argument or use a literal dash and pipe one JSON object to standard input. Identifiers are lower-case letters, numbers and hyphens, start with a letter and have at most 64 characters. Request IDs are database-wide. Reusing a request ID with identical action and payload yields its original result, even after the world changes. Reusing it with different input returns request_conflict. A new request ID can retry a corrected failure. Business refusals return exit 2. Audit discrepancies and operational errors return exit 1.

## Source and publication commands

| Action | JSON fields | Effect |
| --- | --- | --- |
| define-source | source, kind | Creates a resource stream at watermark zero. |
| receive | source, revision, files | Appends immutable file content under a positive resource-local version. |
| withdraw | source, revision | Appends an explicit disappearance without erasing historical data. |
| define-volume | volume, bindings | Pins source membership, optional flags and path prefixes. |
| register-mount | volume, root | Binds one operator-managed local mount root that survives CLI processes. |
| authorize | grant, volume, kind, issuer | Creates a volume-scoped one-use authority. |
| stage | candidate, volume, base, vector, grant | Compiles candidates at the current epoch with a complete observed source vector. |
| preview-changes | report, volume, epoch, candidate | Records absent, added, changed and provenance-only distinctions without activating. |
| publish | volume, base, candidate, grant | Activates a fresh candidate at the expected epoch. |
| rollback | volume, base, target, grant | Activates a new epoch using a retained superseded root. |
| reconcile | volume, base, candidate, target, grant | Routes a request containing both a pending candidate and retained target based on the grant. |
| retire | volume, epoch | Closes an eligible superseded epoch to future operations. |

Source kinds are config-map, downward-data and synthetic-asset. A binding object contains source, prefix and optional. An empty prefix projects into the root. Files are a map from portable paths to nonempty UTF-8 text. The workload uses lowercase paths with slash separators. File and directory path collisions fail during both source intake and projection assembly. The first volume base is 0. The stage vector is a map from every bound source name to its observed head, including unavailable sources.

| Grant kind | Issuer label | Use |
| --- | --- | --- |
| omit-optional | config-steward | Stage using the observed cut. |
| carry-optional | continuity-steward | Stage with retained optional bytes from the active base where available. |
| publish | release-controller | Commit a fresh staged candidate. |
| rollback | incident-controller | Restore a retained manifest under a new identity. |
| pinned | consistency-owner | Bind a reader to its opening epoch. |
| follow | reader-owner | Follow the active epoch for each new bundle or open. |

These issuer labels are deterministic offline attestations. They model distinct approvals in example workflows. A rejection leaves the grant available for a corrected request.

## Mounted publication and recovery

After `register-mount`, the root directory holds immutable `epochs/<n>/` trees, an atomic integer pointer at `current` and a `quarantine/` area. Publish and rollback prepare the full candidate tree, make the pointer replacement the supply commitment, and only then commit the ledger receipt. A failure to replace the pointer is an operational error (exit 1), not a business rejection (exit 2): no receipt is journaled, the active epoch and grant are unchanged, and the previously served pointer keeps serving coherent old content. Retrying the identical request after the fault completes the supply. Mount faults return structured codes: `mount_pointer_fault` (retryable replacement failure), `mount_receipt_lost` (pointer switched before the process could return its receipt), `mount_supply_fenced` (a stale process tried to move the pointer backwards), `mount_preparation_stale` (an earlier prepared tree belongs to a different candidate digest), and `mount_epoch_unprepared`.

For deterministic offline drills, a one-shot fault can be armed through the environment variables `VOLUMEVIS_FAULT_KIND=pointer|crash` together with `VOLUMEVIS_FAULT_ROOT=<root>`. The fault fires once for the named root and is not inherited by audit or snapshot invocations, which never take faults. A read result's `mount.root` is the durable, journaled root identity; the live `pointer_epoch` accompanies it as process-local side evidence and is deliberately absent from the journal so replay stays deterministic.

## Reader commands

| Action | JSON fields | Effect |
| --- | --- | --- |
| begin-reader | volume, session, grant | Opens a reader cohort member at the active epoch. |
| open-file | session, handle, path | Checks that the physical file opens and leases that epoch. |
| read-open | handle, observation | Reports bytes through the held open and through a fresh live-path open. |
| read-bundle | session, observation, paths | Captures paths from a single selected epoch and records missing paths explicitly. |
| release-file | handle | Releases the lease associated with a file descriptor. |
| end-reader | session | Closes the reader after all its handles are released. |
| declare-trial | trial, volume, target, sessions, paths, policy | Enrolls a bounded, fixed cohort and requested bundle. |
| attach-receipt | trial, observation | Evaluates one recorded coherent bundle with the exact path set. |
| close-trial | trial | Certifies confirmed or divergent visibility after every member supplies a receipt. |

A read-open evidence object has opened and fresh, plus fresh_epoch. The fresh entry can be null. A bundle has an active epoch and a read epoch. A null path value proves absence from that read epoch. Each present path reports a byte length, SHA-256 digest and text. Evidence-only reads are journaled commands because they create attestations. Use snapshot for inspection without writes.

A trial's epoch policy checks both identities and bytes. Its bytes policy checks the same specified paths for equal bytes or equal absence. A receipt may be collected after the trial is declared or drawn from observations made at or after the target epoch became active. The roster includes only sessions open when enrolled. Finishing a trial requires a result for each member, even if a member's observation diverges. A collecting trial protects access to its target manifest.
