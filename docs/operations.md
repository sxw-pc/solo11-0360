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

## Budgeted local roots

The ordinary read path materializes a complete epoch into a process-scoped temporary directory. When local space and write capacity are constrained, a reader can instead keep one persistent root on the real filesystem and reuse payload bytes that earlier generations installed there.

| Action | JSON fields | Effect |
| --- | --- | --- |
| install-local | root, volume, contract, epoch, files | Materializes a published epoch into a persistent root through a real `LocalVolume` and journals its payload entities. |
| read-bundle (budgeted) | session, observation, paths, root, write_limit, space_limit | Serves the bundle from retained files and fresh blocks under both budgets. |
| read-open (budgeted) | observation, handle, root, write_limit, space_limit | Serves the held open and the fresh live path from the persistent root. |
| retire (budgeted) | volume, epoch, root, contract, write_limit | Rules the physical fate of one generation's originals. |

`contract` is either `retain` or `independent`. A root stores at most six ordinary UTF-8 files of 64 bytes each per installed generation. `write_limit` bounds the fresh payload bytes the command may produce; `space_limit` bounds the managed bytes resident after it returns. Both are non-negative integers; omitting a limit leaves that dimension unconstrained. Commands without a `root` keep their original temporary-volume usage unchanged.

Only payload files are counted. The SQLite ledger, the atomic pointer and staging temporaries are metadata and never enter the byte totals. A file retained from an earlier generation counts at its full size even when only a range is read; a fresh block counts at the bytes actually written, including bytes later removed. The ledger source text may be the origin of a fresh write but is never itself counted as on-disk evidence.

A budgeted package is planned for the whole read set before any byte is touched, so an infeasible request is refused without recording a half-served observation. Each serving original is kept whole, shrunk in place to the longest prefix still served (no payload write), or terminated with its needed bytes reproduced as a content-addressed block. Originals a still-open lease or registered handle claim protects are never reclaimed by a read. The space guard is re-checked after every block write, so the per-command resident peak never exceeds the cap; there is no side-channel root for pre-writing payload.

### Retirement contracts

`retain` keeps the retiring generation's physical reservation. Retiring while its originals still back a held open or delivered result is refused (`retirement_retained`); no bytes are written and no original is detached, renamed or deleted.

`independent` first delivers standalone blocks for exactly the byte ranges delivered results or the held open require, then terminates that generation's original physical entities. Renaming a file or keeping a hard link is not a handoff: the original entity must end. It may write at most `write_limit` bytes (16 in the standard drill) and never pre-stores bytes for a result that has not been delivered. A durable local claim outlives OS lease release, so a budgeted `read-open` still returns the held value from genuinely retained files after retirement.

A process exit injected with `VOLUMEVIS_CRASH_HOOK=retire-first-migration` happens after the handoff block is fsynced but before any claim adopts it. The transaction rolls back; on reopen the unclaimed block is swept as an uncommitted half-product and reads reopen from the retained originals. Resuming the same retirement then completes within the cumulative write budget without rewriting already-proven content.
