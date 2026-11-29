# Projected Volume Visibility

Inspect how a synthetic workload sees an atomic projected-volume update. Multiple independently versioned resource streams form one candidate, but an application may read at the live path, at a pinned generation, or through a descriptor opened before the update.

## Run offline

Requires Python 3.11 or newer and its bundled SQLite. No packages, network, cluster, or credentials are needed.

~~~sh
python -B -m volumevis --db volume.sqlite demo
python -B -m volumevis --db volume.sqlite snapshot volume_epochs
python -B -m volumevis --db volume.sqlite snapshot reader_observations
python -B -m volumevis --db volume.sqlite audit
python -B -m unittest discover -s tests -t . -v
~~~

Use a new database to begin a scenario. Re-running the demo on its existing database yields the same original results. The first mutation initializes schema version 1. See [the command reference](docs/operations.md) for individual inputs and [the storage model](docs/model.md) for invariants.

The model deals exclusively in synthetic fixture assets. Secret rotation and redelivery concern credential custody, recipient authorization and freshness. This project measures file visibility and retained open-time bytes. A withdrawal is a source tombstone. The CLI intentionally exposes synthetic fixture text and rejects source kinds outside its explicit list.

## Expiry under independent custody

Retired configurations can be expunged from the online ledger without deleting history. The `expire` command targets one exact `(source, revision)` coordinate, never byte content, and only after every read, assembly and rollback right over that material has ended. Originals are first handed to an independent custodian SQLite store (a separate process, no shared transaction), then purged from the online ledger in a recoverable three-phase flow; generations, watermarks, consumed grants and refusal facts remain. Redelivered reads return an identifiable historical generation with `expired:<sha256>` markers instead of the cleared bytes. An audit with explicit custody authority replays every original byte; without it, the audit degrades to structural attestations and reports `replay_complete: false` rather than signing a replay it could not perform. See [the operations guide](docs/operations.md#expiry-and-custody-contract) and [the storage model](docs/model.md#expiry-inventory-and-independent-custody).

## Demo outcomes

1. A required pod data stream is absent. Publishing waits for that stream and uses a complete three-resource vector.
2. An optional asset is withdrawn after staging. A stale candidate cannot publish. The corrected cut leaves the optional asset absent and advances the entire bundle to epoch 2.
3. The renderer's held descriptor still returns the first epoch. A fresh coherent bundle sees the updated format and missing optional asset. A pinned reader stays on epoch 1.
4. A visibility cohort cannot close from one observation. The second enrolled reader's pinned bundle yields a complete divergence result.
5. A held file and pinned session initially block retirement. Releasing both permits a rollback promotion and retirement of the original epoch ID. The rollback uses epoch 3 with epoch 1's content and provenance.

## Filesystem behavior

The SQLite ledger holds the durable manifests and visibility decisions. On a read observation the CLI reconstructs the relevant epochs on a real local filesystem, opens actual binary handles, and reads after an atomic pointer replacement. A durable handle ID identifies a logical open-time lease across CLI processes. Its actual descriptor is recreated inside the observation process from immutable files. Long-lived application code can use LocalVolume to keep a real process descriptor open across multiple activations.

Use one LocalVolume owner instance per root. Its threads share a short lock around opening and closing the current pointer and replacing that pointer. Bundle file reads and old descriptor reads run outside the lock against immutable epoch directories. On Windows, the pointer read must close before a replacement on the same instance because the read does not share delete access. An epoch install uses a complete staged directory before activation. Temporary roots are process-scoped and discarded after observations.

A bundle captures the pointer once, even when publication overlaps the bundle. Multiple independent live-path lookups can legitimately span epochs. Rollbacks allocate a fresh epoch even when the manifest bytes match an older one. A retired identity is never reused.
