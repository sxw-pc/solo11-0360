CREATE TABLE sources (
    source TEXT PRIMARY KEY,
    kind TEXT NOT NULL CHECK(kind IN ('config-map','downward-data','synthetic-asset')),
    highwater INTEGER NOT NULL DEFAULT 0
) STRICT;

CREATE TABLE source_versions (
    source TEXT NOT NULL REFERENCES sources(source),
    revision INTEGER NOT NULL,
    disposition TEXT NOT NULL CHECK(disposition IN ('present','withdrawn')),
    digest TEXT NOT NULL,
    PRIMARY KEY(source,revision)
) STRICT;

CREATE TABLE source_files (
    source TEXT NOT NULL,
    revision INTEGER NOT NULL,
    path TEXT NOT NULL,
    content TEXT NOT NULL,
    PRIMARY KEY(source,revision,path),
    FOREIGN KEY(source,revision) REFERENCES source_versions(source,revision)
) STRICT;

CREATE TABLE volumes (
    volume TEXT PRIMARY KEY,
    active INTEGER NOT NULL DEFAULT 0
) STRICT;

CREATE TABLE bindings (
    volume TEXT NOT NULL REFERENCES volumes(volume),
    source TEXT NOT NULL REFERENCES sources(source),
    prefix TEXT NOT NULL,
    optional INTEGER NOT NULL CHECK(optional IN (0,1)),
    PRIMARY KEY(volume,source)
) STRICT;

CREATE TABLE grants (
    grant_id TEXT PRIMARY KEY,
    volume TEXT NOT NULL REFERENCES volumes(volume),
    kind TEXT NOT NULL,
    issuer TEXT NOT NULL,
    used_by TEXT
) STRICT;

CREATE TABLE candidates (
    candidate TEXT PRIMARY KEY,
    volume TEXT NOT NULL REFERENCES volumes(volume),
    base INTEGER NOT NULL,
    policy TEXT NOT NULL,
    digest TEXT NOT NULL,
    file_count INTEGER NOT NULL,
    disposition TEXT NOT NULL DEFAULT 'staged' CHECK(disposition IN ('staged','activated')),
    grant_id TEXT UNIQUE REFERENCES grants(grant_id)
) STRICT;

CREATE TABLE candidate_inputs (
    candidate TEXT NOT NULL REFERENCES candidates(candidate),
    source TEXT NOT NULL,
    observed_revision INTEGER NOT NULL,
    selected_revision INTEGER,
    selection TEXT NOT NULL CHECK(selection IN ('current','omitted','carried')),
    PRIMARY KEY(candidate,source),
    FOREIGN KEY(source,selected_revision) REFERENCES source_versions(source,revision)
) STRICT;

CREATE TABLE candidate_files (
    candidate TEXT NOT NULL REFERENCES candidates(candidate),
    path TEXT NOT NULL,
    content TEXT NOT NULL,
    source TEXT NOT NULL,
    revision INTEGER NOT NULL,
    source_path TEXT NOT NULL,
    PRIMARY KEY(candidate,path),
    FOREIGN KEY(source,revision,source_path) REFERENCES source_files(source,revision,path)
) STRICT;

CREATE TABLE volume_epochs (
    volume TEXT NOT NULL REFERENCES volumes(volume),
    epoch INTEGER NOT NULL,
    previous INTEGER NOT NULL,
    candidate TEXT NOT NULL REFERENCES candidates(candidate),
    action TEXT NOT NULL CHECK(action IN ('publish','rollback')),
    rollback_origin INTEGER,
    state TEXT NOT NULL CHECK(state IN ('active','superseded','retired')),
    grant_id TEXT UNIQUE REFERENCES grants(grant_id),
    PRIMARY KEY(volume,epoch),
    FOREIGN KEY(volume,rollback_origin) REFERENCES volume_epochs(volume,epoch)
) STRICT;
CREATE UNIQUE INDEX one_active_epoch ON volume_epochs(volume) WHERE state='active';

CREATE TABLE reader_sessions (
    session TEXT PRIMARY KEY,
    volume TEXT NOT NULL,
    anchor INTEGER NOT NULL,
    mode TEXT NOT NULL CHECK(mode IN ('pinned','follow')),
    state TEXT NOT NULL CHECK(state IN ('open','closed')),
    grant_id TEXT UNIQUE NOT NULL REFERENCES grants(grant_id),
    FOREIGN KEY(volume,anchor) REFERENCES volume_epochs(volume,epoch)
) STRICT;

CREATE TABLE open_handles (
    handle TEXT PRIMARY KEY,
    session TEXT NOT NULL REFERENCES reader_sessions(session),
    path TEXT NOT NULL,
    opened_epoch INTEGER NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('open','released'))
) STRICT;

CREATE TABLE reader_observations (
    observation TEXT PRIMARY KEY,
    session TEXT NOT NULL REFERENCES reader_sessions(session),
    handle TEXT REFERENCES open_handles(handle),
    active_epoch INTEGER NOT NULL,
    read_epoch INTEGER NOT NULL,
    kind TEXT NOT NULL CHECK(kind IN ('handle','bundle')),
    evidence TEXT NOT NULL
) STRICT;

CREATE TABLE visibility_trials (
    trial TEXT PRIMARY KEY,
    volume TEXT NOT NULL,
    target INTEGER NOT NULL,
    policy TEXT NOT NULL CHECK(policy IN ('epoch','bytes')),
    status TEXT NOT NULL CHECK(status IN ('collecting','confirmed','divergent')),
    FOREIGN KEY(volume,target) REFERENCES volume_epochs(volume,epoch)
) STRICT;

CREATE TABLE visibility_paths (
    trial TEXT NOT NULL REFERENCES visibility_trials(trial),
    path TEXT NOT NULL,
    PRIMARY KEY(trial,path)
) STRICT;

CREATE TABLE visibility_receipts (
    trial TEXT NOT NULL REFERENCES visibility_trials(trial),
    session TEXT NOT NULL REFERENCES reader_sessions(session),
    observation TEXT UNIQUE REFERENCES reader_observations(observation),
    qualified INTEGER CHECK(qualified IN (0,1)),
    findings TEXT,
    PRIMARY KEY(trial,session)
) STRICT;

CREATE TABLE change_reports (
    report TEXT PRIMARY KEY,
    volume TEXT NOT NULL,
    epoch INTEGER NOT NULL,
    candidate TEXT NOT NULL REFERENCES candidates(candidate),
    file_count INTEGER NOT NULL,
    FOREIGN KEY(volume,epoch) REFERENCES volume_epochs(volume,epoch)
) STRICT;

CREATE TABLE change_entries (
    report TEXT NOT NULL REFERENCES change_reports(report),
    path TEXT NOT NULL,
    decision TEXT NOT NULL CHECK(decision IN ('added','removed','modified','provenance-only')),
    previous_source TEXT,
    previous_revision INTEGER,
    previous_digest TEXT,
    next_source TEXT,
    next_revision INTEGER,
    next_digest TEXT,
    PRIMARY KEY(report,path)
) STRICT;

-- A review registers one node-local temporary adjustment that a workload's
-- on-call reader wants the configuration maintainer to absorb into a release.
-- The digest is the exact bytes the node served locally, and policy selects
-- the settlement contract, the concrete adjustment identity or expected value.
CREATE TABLE local_reviews (
    review TEXT PRIMARY KEY,
    volume TEXT NOT NULL REFERENCES volumes(volume),
    session TEXT NOT NULL REFERENCES reader_sessions(session),
    path TEXT NOT NULL,
    digest TEXT NOT NULL,
    adjustment TEXT NOT NULL,
    policy TEXT NOT NULL CHECK(policy IN ('identity','expectation')),
    state TEXT NOT NULL CHECK(state IN ('registered','settled','retained'))
) STRICT;

-- A candidate explicitly points at the review whose local bytes it carries.
CREATE TABLE candidate_reviews (
    candidate TEXT PRIMARY KEY REFERENCES candidates(candidate),
    review TEXT NOT NULL REFERENCES local_reviews(review)
) STRICT;

-- The durable formal receipt of an activation that a review was riding on.
-- It is central evidence that survives the publishing process independently
-- of any node notification, so a restarted node can re-fetch the real result.
CREATE TABLE review_receipts (
    review TEXT NOT NULL,
    volume TEXT NOT NULL,
    epoch INTEGER NOT NULL,
    candidate TEXT NOT NULL REFERENCES candidates(candidate),
    digest TEXT NOT NULL,
    PRIMARY KEY(review,epoch),
    FOREIGN KEY(review) REFERENCES local_reviews(review),
    FOREIGN KEY(volume,epoch) REFERENCES volume_epochs(volume,epoch)
) STRICT;

-- The node reports the actual settlement outcome once durable ordering
-- evidence decides whether the reviewed adjustment was supplied before the
-- formal activation. A retained row keeps the node temporary supply open.
CREATE TABLE local_settlements (
    review TEXT PRIMARY KEY REFERENCES local_reviews(review),
    volume TEXT NOT NULL,
    epoch INTEGER NOT NULL,
    decision TEXT NOT NULL CHECK(decision IN ('settled','retained')),
    adjustment TEXT NOT NULL,
    basis TEXT NOT NULL
) STRICT;
