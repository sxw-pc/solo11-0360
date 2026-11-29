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
| register-local-review | review, volume, session, path, digest, adjustment, policy, grant | Registers the exact node-local temporary adjustment a follower wants a release to absorb. |
| report-settlement | review, epoch, decision, adjustment, basis, grant | Records the node's actual settlement outcome against a real formal receipt. |

Source kinds are config-map, downward-data and synthetic-asset. A binding object contains source, prefix and optional. An empty prefix projects into the root. Files are a map from portable paths to nonempty UTF-8 text. The workload uses lowercase paths with slash separators. File and directory path collisions fail during both source intake and projection assembly. The first volume base is 0. The stage vector is a map from every bound source name to its observed head, including unavailable sources.

| Grant kind | Issuer label | Use |
| --- | --- | --- |
| omit-optional | config-steward | Stage using the observed cut. |
| carry-optional | continuity-steward | Stage with retained optional bytes from the active base where available. |
| publish | release-controller | Commit a fresh staged candidate. |
| rollback | incident-controller | Restore a retained manifest under a new identity. |
| pinned | consistency-owner | Bind a reader to its opening epoch. |
| follow | reader-owner | Follow the active epoch for each new bundle or open. |
| local-review | node-oncall | Register a node-local review and report its settlement in the central ledger. |

Node grants live only in the independent node ledger, never the central grant table, and all carry the `node-oncall` issuer: `node-enroll` binds one following reader to a registered path, `node-write` accepts, applies or removes a temporary adjustment, `node-retain` holds or restores a retained copy, and `node-read` authorizes a real node read-bundle.

## Node-local commands

These run against the separate node SQLite ledger and its durable staging root.

| Action | JSON fields | Effect |
| --- | --- | --- |
| node-authorize | grant, volume, kind, issuer | Creates a node-scoped one-use authority. |
| node-enroll | volume, session, path, grant | Enrolls one central following reader's registered path. |
| node-accept | volume, path, adjustment, content, grant | Stages the exact bytes of a temporary adjustment. |
| node-apply | volume, path, adjustment, grant | Materializes an immutable generation and atomically points the path at it. |
| node-remove | volume, path, adjustment, grant | Clears the temporary pointer so the formal volume shows again. |
| node-retain | volume, path, adjustment, token, grant | Keeps an explicit copy of a previously effective adjustment. |
| node-restore | volume, path, token, grant | Restores a retained value unless that adjustment was formally absorbed. |
| node-register-review | review, volume, path, adjustment, policy, grant | Mirrors a central review registration into the node ledger. |
| node-read-bundle | volume, session, paths, observation, grant | Opens the real staged or formal file and records the source per path. |
| node-deliver-receipt | review | Fetches the real formal receipt and evaluates settlement; redelivery is idempotent. |
| node-settle-pending | review | Re-evaluates a deferred review once more durable evidence exists. |
| node-recover | (none) | Adopts disk generations whose completion record was lost and relinks their reviews. |

A stage candidate may carry an optional `review` field naming a registered review whose exact bytes the candidate includes at that path; the link is refused unless the candidate's path digest matches the review digest. A publish of such a candidate writes the formal review receipt only when the activation actually commits, and still fails the normal base and source-watermark rechecks. The node read evidence distinguishes `local` from `volume` per path; the central ledger records it verbatim through record-node-read after checking that each local claim names a path enrolled for that reader.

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
