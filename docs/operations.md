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
| expire | expiration, source, revision, --custody-db | Purges one retained source revision's synthetic originals under the independent-custody contract. |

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

## Expiry and custody contract

This ledger operates under an **independent custody** retention contract. An `expire` command names one exact source revision by its `(source, revision)` coordinates, never by byte content. Identical bytes legally retained by another source, revision or volume are never touched by a text-global erase.

Eligibility is all-or-nothing. A revision can expire only when every right that could still serve, assemble or roll back its material has ended:

- the revision is not the source's present high-water revision (a withdrawn head may still expire);
- no staged candidate still carries its files;
- every epoch whose candidate includes its files is `retired`, so no active or superseded manifest can read or roll back to it.

The flow is three separately committed phases, each recoverable across process exits:

1. **register** — eligibility is checked, an inventory of every online leaf holding the originals is captured (`source_files`, `candidate_files`, read observations, command receipts), and a custody package is built inside one transaction.
2. **handoff** — the package persists in the independent custodian SQLite store, addressed by a deterministic node-scoped token. The ledger and custodian never share a transaction.
3. **purge** — online content cells become `NULL` and observation/receipt text is replaced with `expired:<sha256>` markers, all in one transaction followed by `VACUUM`. Only then is the completion receipt journaled and the state marked `expired`.

A process exit after registration leaves a resumable, not-yet-expired ledger; an exit after handoff still leaves the online originals in place until purge commits; an exit after purge is terminal and no backup or first response can restore online bytes. Resuming with the same request id never re-executes business and never creates a second custody copy.

Expiry preserves history: generations, source watermarks, consumed grants and refusal facts remain. It never deletes historical epochs, resets a watermark or releases a spent grant. A redelivered read or receive request returns its identifiable historical generation, request id and an expired marker rather than the cleared bytes; a reused request id with different input is still `request_conflict`.

Ordinary reads and request redelivery never borrow custody authority. `audit` has two modes:

- with `--custody-db` and `--custody-authorized`, the auditor replays every original byte from the node-scoped custody package and reports `replay_complete: true`;
- without custody, it performs structural attestations against the retained inventory and business invariants, returns `replay_complete: false`, and never signs a precise byte replay it could not perform. Missing, mis-scoped or unreadable custody evidence downgrades the result rather than being papered over.

The custodian database is an independent persisted store, typically owned by a separate process. Pass `--custody-offline` on a command to simulate that process being unreachable.
