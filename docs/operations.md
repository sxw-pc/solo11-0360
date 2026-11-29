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
| declare-trial | trial, volume, target, sessions, paths, policy, gate? | Enrolls a bounded, fixed cohort and requested bundle. |
| attach-receipt | trial, observation | Evaluates one recorded coherent bundle with the exact path set. |
| close-trial | trial | Certifies confirmed, divergent or stale visibility after every member supplies a receipt. |

A read-open evidence object has opened and fresh, plus fresh_epoch. The fresh entry can be null. A bundle has an active epoch and a read epoch. A null path value proves absence from that read epoch. Each present path reports a byte length, SHA-256 digest and text. Evidence-only reads are journaled commands because they create attestations. Use snapshot for inspection without writes.

A trial's epoch policy checks both identities and bytes. Its bytes policy checks the same specified paths for equal bytes or equal absence. A receipt may be collected after the trial is declared or drawn from observations made at or after the target epoch became active. The roster includes only sessions open when enrolled. Finishing a trial requires a result for each member, even if a member's observation diverges. A collecting trial protects access to its target manifest.

## Publication visibility gate

`declare-trial` accepts an optional boolean `gate` (default false). A gate trial is the same byte-policy trial used to drive a publication gate that release and reader confirmation share. The gate stays off for volumes that never run one, and ordinary trials (`gate: false`) never influence publication.

A gate declaration must use the `bytes` policy, name at least two sessions, enroll only `follow` readers, and target the volume's currently active epoch. The first gate round that closes `confirmed` enables the gate and fixes, for the life of the volume, the enrolled reader sessions and checked paths (`visibility_gates`, `visibility_gate_readers`, `visibility_gate_paths`). Every later gate round must target the active epoch and reuse that exact roster and path set, or it is refused with `gate_readers_changed` / `gate_paths_changed`.

Once enabled, a routine `publish` from base *b* is refused with `visibility_gate_pending` unless a gate trial targeting exactly *b* has closed `confirmed` with the enrolled cohort over the enrolled paths. Observations are generation-attested: they certify only the generation they read, so a confirmed round for an older generation never opens the gate for a later one, even when every checked byte and absence is continuously equivalent. A refusal spends no grant and changes no epoch, so the same grant can drive a corrected request under a new request id. A rollback uses its own incident authority and is never held by the gate.

If a rollback or later activation changes the active epoch while a gate round is still collecting, closing that round records `stale` rather than confirmed or divergent. A stale terminal state releases the round's retention on its target, while the original observations and receipts remain queryable; only ordinary (`gate: false`) collecting trials still block retirement. A gate round confirmed on generation 1 cannot authorize a rollback-created generation, and a later round that drops an enrolled reader or checked path cannot authorize any subsequent release. The first mutation on an empty database initializes schema version 2; a version-1 ledger is upgraded in place.
