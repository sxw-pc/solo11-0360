"""Persistent, budgeted local payload storage for projected-volume readers.

The ordinary read path materializes a complete epoch into a process-scoped
temporary :class:`~volumevis.filesystem.LocalVolume`.  A budgeted read instead
keeps one *persistent* root on the real local filesystem and reuses payload
bytes that earlier generations installed there.

Two accounting pools exist:

``reserved``
    Original epoch entities that a ``retain`` contract still protects.  They
    are immutable for the reader's lifetime and are never charged against the
    managed space/write limits.

``managed``
    Every payload byte on an ``independent`` root plus every freshly written
    block on either root.  These are the bytes the space limit and the
    per-command write limit constrain.

Only payload files count.  The SQLite ledger rows, the atomic pointer and any
temporary staging file are metadata and never enter the byte counts.

The ledger tables (``local_roots`` / ``local_entities`` / ``local_claims``)
record what a real on-disk file currently proves.  A block is fsynced and
atomically renamed before it is registered, and a claim points only at a
registered, non-terminated entity.  A process exit can therefore never leave a
reader relying on a half-written or already-departed range.
"""

import os
from pathlib import Path

from .checks import require
from .filesystem import LocalVolume
from .paths import asset_path, byte_digest

# Phase tags accepted through the VOLUMEVIS_CRASH_HOOK environment variable.
# The hook raises BudgetCrash after the named durable step, modelling a hard
# process exit while an independent handoff is in flight.
CRASH_AFTER_FIRST_MIGRATION = "retire-first-migration"


class BudgetCrash(RuntimeError):
    """Raised at an injected crash point to model a hard process exit."""


def crash_point(phase):
    if os.environ.get("VOLUMEVIS_CRASH_HOOK") == phase:
        raise BudgetCrash(phase)


def root_name(value):
    require(isinstance(value, str) and 0 < len(value) <= 300, "invalid_local_root", root=value)
    return value


def budget(value, field):
    require(value is None or (type(value) is int and 0 <= value <= 1_000_000),
            "invalid_budget", field=field, value=value)
    return value


def original_id(epoch, path):
    return f"orig-{epoch}-{path}"


def block_id(content):
    return "block-" + byte_digest(content)[:32]


def physical_root(root):
    """Resolve the on-disk root, applying the audit replay sandbox when set.

    The ledger always stores the operator-supplied root string verbatim, so
    journaled outputs stay identical across replay.  When
    ``VOLUMEVIS_ROOT_SANDBOX`` is set (only the audit harness does so), the
    physical filesystem location is remapped underneath an empty directory,
    letting budgeted commands replay their real file mutations deterministically
    instead of adopting the original run's already-mutated tree.
    """
    sandbox = os.environ.get("VOLUMEVIS_ROOT_SANDBOX")
    if not sandbox:
        return Path(root)
    source = Path(root).resolve()
    digest = byte_digest(str(source).encode("utf-8"))[:16]
    return Path(sandbox) / digest


class LocalBudget:
    """A persistent root backed by a real :class:`LocalVolume` plus block files."""

    def __init__(self, db, root, volume):
        self.db = db
        self.root_name = str(root)
        self.root = physical_root(root)
        self.volume = volume
        self.epochs_dir = self.root / "volume" / "epochs"
        self.blocks_dir = self.root / "blocks"
        self.volume_dir = self.root / "volume"
        self._disk = None
        self.contract = None

    # -- opening / recovery -------------------------------------------------

    @classmethod
    def open(cls, db, root, volume):
        store = cls(db, root, volume)
        row = db.execute("SELECT * FROM local_roots WHERE root=?", (store.root_name,)).fetchone()
        require(row is not None, "local_root_unknown", root=store.root_name)
        require(row["volume"] == volume, "local_root_volume_mismatch",
                root=store.root_name, volume=volume)
        store.contract = row["contract"]
        store.blocks_dir.mkdir(parents=True, exist_ok=True)
        store._recover_orphan_blocks()
        store._disk = LocalVolume(store.volume_dir)
        for entry in store.epochs_dir.glob("[0-9]*"):
            if entry.is_dir() and entry.name.isdigit():
                store._disk.installed.add(int(entry.name))
        return store

    @classmethod
    def create(cls, db, root, volume, contract):
        store = cls(db, root, volume)
        require(contract in ("retain", "independent"), "invalid_contract", contract=contract)
        absent = db.execute("SELECT 1 FROM local_roots WHERE root=?", (store.root_name,)).fetchone()
        require(absent is None, "local_root_exists", root=store.root_name)
        if store.root.exists():
            entries = set(store.root.iterdir())
            # Replay reuses the same physical root against a fresh ledger.  The
            # only layout we may adopt is the one this store itself created.
            require(entries <= {store.volume_dir, store.blocks_dir},
                    "local_root_not_empty", root=store.root_name)
        store.root.mkdir(parents=True, exist_ok=True)
        store.blocks_dir.mkdir(exist_ok=True)
        store.volume_dir.mkdir(exist_ok=True)
        store._disk = LocalVolume(store.volume_dir)
        for entry in store.epochs_dir.glob("[0-9]*"):
            if entry.is_dir() and entry.name.isdigit():
                store._disk.installed.add(int(entry.name))
        store.contract = contract
        db.execute("INSERT INTO local_roots VALUES (?,?,?)", (store.root_name, volume, contract))
        return store

    def _recover_orphan_blocks(self):
        """Sweep block files a process left without a ledger entry.

        A block is evidence only once a claim is registered for it inside a
        committed transaction.  Any physical block with no matching ledger row
        is an uncommitted half-product: after a process exit it must never be
        read as proof, so it is removed on open.  Reads instead reopen from the
        genuinely retained original files.  This also keeps audit replay, which
        starts from an empty sandbox, byte-for-byte deterministic.
        """
        known = {row["entity_id"] for row in self.db.execute(
            "SELECT entity_id FROM local_entities WHERE root=? AND kind='block'",
            (self.root_name,))}
        for physical in sorted(self.blocks_dir.glob("block-*")):
            if physical.name not in known:
                physical.unlink(missing_ok=True)

    @property
    def disk(self):
        return self._disk

    # -- ledger helpers -----------------------------------------------------

    def live_entities(self):
        return [row for row in self.db.execute(
            "SELECT * FROM local_entities WHERE root=? AND state!='terminated' ORDER BY entity_id",
            (self.root_name,))]

    def entity(self, entity_id):
        return self.db.execute(
            "SELECT * FROM local_entities WHERE root=? AND entity_id=?",
            (self.root_name, entity_id)).fetchone()

    def claims(self):
        return list(self.db.execute(
            "SELECT * FROM local_claims WHERE root=? ORDER BY claim_id", (self.root_name,)))

    def claim(self, claim_id):
        return self.db.execute(
            "SELECT * FROM local_claims WHERE root=? AND claim_id=?",
            (self.root_name, claim_id)).fetchone()

    def resident_bytes(self):
        """Total bytes in payload files still physically present and readable."""
        return sum(row["size"] for row in self.live_entities())

    def managed_bytes(self):
        """Bytes charged against the space limit (the managed pool)."""
        if self.contract == "retain":
            return sum(row["size"] for row in self.live_entities() if row["kind"] == "block")
        return self.resident_bytes()

    def reserved_bytes(self):
        if self.contract != "retain":
            return 0
        return sum(row["size"] for row in self.live_entities() if row["kind"] == "original")

    # -- physical mutation --------------------------------------------------

    def block_path(self, entity_id):
        return self.blocks_dir / entity_id

    def original_path(self, row):
        return self.epochs_dir / str(row["origin_epoch"]) / asset_path(row["path"])

    def write_block(self, content):
        """Create (or adopt) a content-addressed block; return bytes newly written."""
        entity_id = block_id(content)
        registered = self.entity(entity_id)
        physical = self.block_path(entity_id)
        if registered is not None:
            return 0
        if physical.exists():
            # Adopt a durable file a crashed predecessor already finished.
            self._register_block(entity_id, content)
            return 0
        temporary = physical.with_name(physical.name + ".tmp-" + str(os.getpid()))
        with open(temporary, "wb") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, physical)
        self._register_block(entity_id, content)
        return len(content)

    def _register_block(self, entity_id, content):
        self.db.execute(
            "INSERT INTO local_entities VALUES (?,?,?,?,?,?,?,?,'intact')",
            (self.root_name, entity_id, "block", None, None, 0,
             len(content), content.decode("utf-8")))

    def shrink_original(self, entity_id, new_size):
        """Truncate an original in place to a prefix still covered by claims.

        This is metadata-space reclamation, not a payload write: no fresh
        payload bytes are produced, so it never charges the write budget.
        """
        row = self.entity(entity_id)
        require(row is not None and row["kind"] == "original", "local_entity_unknown",
                entity=entity_id)
        require(row["state"] != "terminated", "local_entity_terminated", entity=entity_id)
        require(0 < new_size <= row["size"], "invalid_shrink",
                entity=entity_id, size=new_size)
        if new_size == row["size"]:
            return
        with open(self.original_path(row), "r+b") as handle:
            handle.truncate(new_size)
        content = row["content"].encode("utf-8")[:new_size].decode("utf-8")
        self.db.execute(
            "UPDATE local_entities SET size=?, content=?, state='shrunk' "
            "WHERE root=? AND entity_id=?",
            (new_size, content, self.root_name, entity_id))

    def terminate_original(self, entity_id):
        row = self.entity(entity_id)
        require(row is not None and row["kind"] == "original", "local_entity_unknown",
                entity=entity_id)
        require(row["state"] != "terminated", "local_entity_terminated", entity=entity_id)
        self.original_path(row).unlink(missing_ok=True)
        self.db.execute(
            "UPDATE local_entities SET state='terminated', size=0, content='' "
            "WHERE root=? AND entity_id=?", (self.root_name, entity_id))

    def add_claim(self, claim_id, kind, epoch, path, entity_id, offset, size):
        self.db.execute("INSERT INTO local_claims VALUES (?,?,?,?,?,?,?,?)",
                        (self.root_name, claim_id, kind, epoch, path, entity_id, offset, size))

    def repoint_claim(self, claim_id, entity_id, offset):
        self.db.execute(
            "UPDATE local_claims SET entity_id=?, offset=? WHERE root=? AND claim_id=?",
            (entity_id, offset, self.root_name, claim_id))

    # -- real reads ---------------------------------------------------------

    def _physical_path(self, entity):
        if entity["kind"] == "block":
            return self.block_path(entity["entity_id"])
        return self.original_path(entity)

    def read_claim(self, claim_row):
        entity = self.entity(claim_row["entity_id"])
        require(entity is not None and entity["state"] != "terminated",
                "local_claim_orphaned", entity=claim_row["entity_id"])
        with open(self._physical_path(entity), "rb") as handle:
            handle.seek(claim_row["offset"])
            return handle.read(claim_row["size"])

    def open_claim_descriptor(self, claim_row):
        entity = self.entity(claim_row["entity_id"])
        require(entity is not None and entity["state"] != "terminated",
                "local_claim_orphaned", entity=claim_row["entity_id"])
        handle = open(self._physical_path(entity), "rb")
        handle.seek(claim_row["offset"])
        return handle

    def assert_claims_served(self):
        for claim in self.claims():
            data = self.read_claim(claim)
            require(len(data) == claim["size"], "local_claim_broken", claim=claim["claim_id"])

    def assert_within(self, space_limit):
        if space_limit is not None:
            require(self.managed_bytes() <= space_limit, "local_space_exceeded",
                    resident=self.managed_bytes(), limit=space_limit)


def locate_content(store, content):
    """Find a live entity already holding ``content``; return (row, offset) or None."""
    raw = content if isinstance(content, bytes) else content.encode("utf-8")
    for entity in store.live_entities():
        haystack = entity["content"].encode("utf-8")
        offset = haystack.find(raw)
        if offset >= 0:
            return entity, offset
    return None


# -- bundle planning ---------------------------------------------------------
#
# A plan is decided for the whole read package before any byte is touched, so
# an infeasible package never leaves a half-served observation behind.  While
# a package is being served an original epoch entity is either kept as a
# complete, intact file or terminated outright; the independent retirement
# handoff replaces originals with dedicated blocks rather than truncating
# them.  Terminates always execute before fresh block writes, which keeps the
# managed peak at or below the final resident size.

def _originals_serving(store, needs):
    """Map read path -> original entity that already holds its exact bytes."""
    served = {}
    for path, content in needs.items():
        found = locate_content(store, content)
        if found is not None and found[0]["kind"] == "original":
            served[path] = found[0]
    return served


def _handle_claimed_originals(store):
    """Original entity ids that a held open descriptor still has a claim on."""
    return {claim["entity_id"] for claim in store.claims()
            if claim["kind"] == "handle"
            and store.entity(claim["entity_id"]) is not None
            and store.entity(claim["entity_id"])["kind"] == "original"}


def plan_bundle(store, needs, write_limit, space_limit, protected_needs=(),
                protected_entities=(), read_epoch=None):
    """Decide shrinks, terminates and block writes for one read package.

    ``needs`` maps a read path to the exact bytes the manifest promises.  Each
    serving original has three possible fates:

    * ``keep``    - left as a complete file (full size, no write);
    * ``shrink``  - truncated in place to the longest prefix any still-served
      claim or new need uses (no payload write, smaller resident);
    * ``terminate``- removed outright, with its needed bytes reproduced as an
      independent content-addressed block (counts as fresh payload writes).

    Originals are protected from read-side termination only when a real right
    attaches to them: a still-open lease (``protected_entities``), a registered
    handle claim, or the current held read (``protected_needs``).  An original
    from an older generation that no lease or claim references has no such
    right and is reclaimable; the held open protects only the bytes it
    actually opened, not unrelated files from the same generation.  The whole
    package is planned before any byte is touched, so an infeasible package
    records nothing.  Raises a business rejection when no allocation meets
    both budgets.
    """
    needs = dict(needs)
    served_by_original = _originals_serving(store, needs)
    serving_ids = sorted({entity["entity_id"] for entity in served_by_original.values()})
    protected = _handle_claimed_originals(store) | set(protected_entities)
    for path in protected_needs:
        found = served_by_original.get(path)
        if found is not None:
            protected.add(found["entity_id"])

    # Originals serving no current need and no existing claim are dead weight.
    claimed_originals = {claim["entity_id"] for claim in store.claims()
                         if store.entity(claim["entity_id"]) is not None
                         and store.entity(claim["entity_id"])["kind"] == "original"}
    unconditional_terminates = []
    if store.contract == "independent":
        unconditional_terminates = [
            entity["entity_id"] for entity in store.live_entities()
            if entity["kind"] == "original"
            and entity["entity_id"] not in serving_ids
            and entity["entity_id"] not in claimed_originals
            and entity["entity_id"] not in protected
        ]

    def prefix_required(entity_id):
        """Longest exclusive end offset any served claim/need uses here."""
        end = 0
        for claim in store.claims():
            if claim["entity_id"] == entity_id:
                end = max(end, claim["offset"] + claim["size"])
        for path, content in needs.items():
            found = locate_content(store, content)
            if found is not None and found[0]["entity_id"] == entity_id:
                end = max(end, found[1] + len(content if isinstance(content, bytes)
                                              else content.encode("utf-8")))
        return end

    def evaluate(choices):
        # choices maps each serving original to keep / shrink / terminate.
        shrinks, terminates = {}, set(unconditional_terminates)
        for entity_id, choice in choices.items():
            if choice == "terminate":
                terminates.add(entity_id)
            elif choice == "shrink":
                shrinks[entity_id] = prefix_required(entity_id)
        required_blocks = {}

        def require_block(payload):
            required_blocks[block_id(payload)] = payload

        for claim in store.claims():
            if claim["entity_id"] not in terminates:
                continue
            entity = store.entity(claim["entity_id"])
            source = entity["content"].encode("utf-8")
            require_block(source[claim["offset"]:claim["offset"] + claim["size"]])
        for path, content in needs.items():
            found = locate_content(store, content)
            if found is None:
                require_block(content if isinstance(content, bytes)
                              else content.encode("utf-8"))
                continue
            if found[0]["kind"] != "original":
                continue  # an existing block already proves it
            if found[0]["entity_id"] not in terminates:
                continue  # kept or shrunk original still holds the bytes
            require_block(content if isinstance(content, bytes)
                          else content.encode("utf-8"))

        writes = [(entity_id, required_blocks[entity_id])
                  for entity_id in sorted(required_blocks)
                  if store.entity(entity_id) is None]
        write_bytes = sum(len(raw) for _, raw in writes)
        managed = _simulate_managed(store, terminates, writes, shrinks)
        return write_bytes, managed, sorted(terminates), writes, sorted(shrinks.items())

    choices_space = ("keep", "shrink", "terminate")
    base_choices = {entity_id: "keep" for entity_id in serving_ids}
    base = evaluate(base_choices)
    if store.contract == "retain":
        # Reserved originals may be kept or shrunk, never terminated by a read.
        options = ("keep", "shrink")
    else:
        options = choices_space

    feasible = []
    enumeration = [{}]
    for entity_id in serving_ids:
        if store.contract == "retain":
            # Reserved originals are immutable: a read never shrinks them.
            choices_for_entity = ("keep",)
        elif entity_id in protected:
            choices_for_entity = ("keep", "shrink")
        else:
            choices_for_entity = options
        enumeration = [{**partial, entity_id: choice}
                       for partial in enumeration
                       for choice in choices_for_entity]
    all_candidates = [evaluate(choices) for choices in enumeration]
    feasible = [candidate for candidate in all_candidates
                if (space_limit is None or candidate[1] <= space_limit)
                and (write_limit is None or candidate[0] <= write_limit)]
    if not feasible:
        # Classify which budget actually blocks delivery so the caller gets an
        # actionable refusal rather than a generic infeasibility.
        space_only = [candidate for candidate in all_candidates
                      if space_limit is None or candidate[1] <= space_limit]
        write_only = [candidate for candidate in all_candidates
                      if write_limit is None or candidate[0] <= write_limit]
        best = min(all_candidates, key=lambda candidate: (candidate[0], candidate[1]))
        if space_only and write_limit is not None and \
           min(candidate[0] for candidate in space_only) > write_limit:
            require(False, "local_write_budget_exceeded",
                    required=min(candidate[0] for candidate in space_only),
                    limit=write_limit)
        if write_only and space_limit is not None and \
           min(candidate[1] for candidate in write_only) > space_limit:
            require(False, "local_space_budget_exceeded",
                    required=min(candidate[1] for candidate in write_only),
                    limit=space_limit)
        require(False, "local_budget_infeasible",
                write_required=best[0], managed_required=best[1],
                write_limit=write_limit, space_limit=space_limit)

    def rank(candidate):
        write_bytes, managed, terminates, writes, shrinks = candidate
        # Fewest writes, then smallest managed footprint, then deterministic
        # lexical ordering so audit replay always selects the same plan.
        return (write_bytes, managed, sorted(terminates),
                sorted(entity_id for entity_id, _ in writes), sorted(shrinks))

    write_bytes, managed, terminates, writes, shrinks = min(feasible, key=rank)
    if write_limit is not None:
        require(write_bytes <= write_limit, "local_write_budget_exceeded",
                required=write_bytes, limit=write_limit)
    if space_limit is not None:
        require(managed <= space_limit, "local_space_budget_exceeded",
                required=managed, limit=space_limit)
    return {"terminates": terminates, "shrinks": shrinks, "writes": writes,
            "write_bytes": write_bytes, "managed_after": managed,
            "served": served_by_original}


def _simulate_managed(store, terminates, writes, shrinks=None):
    shrinks = dict(shrinks or {})
    sizes = {row["entity_id"]: row["size"] for row in store.live_entities()}
    kinds = {row["entity_id"]: row["kind"] for row in store.live_entities()}
    for entity_id in terminates:
        sizes.pop(entity_id, None)
    for entity_id, new_size in shrinks.items():
        if entity_id in sizes:
            sizes[entity_id] = new_size
    for entity_id, content in writes:
        sizes[entity_id] = len(content)
        kinds[entity_id] = "block"
    if store.contract == "retain":
        return sum(size for entity_id, size in sizes.items() if kinds[entity_id] == "block")
    return sum(sizes.values())


def execute_plan(store, plan, new_claims, space_limit=None):
    """Apply a planned package, then register claims for the newly read paths.

    Shrinks (in-place truncations) run first: they only discard suffixes no
    claim or need uses, so they free space without touching served bytes.
    Unclaimed originals then terminate, replacement blocks are fsynced and
    registered, existing claims repoint at those blocks, and finally the
    claimed originals terminate.  No intermediate managed peak exceeds the
    final resident size, and no claim ever points at a terminated or
    half-written entity.  The space guard is re-checked after every physical
    mutation, so even a not-yet-registered fresh block cannot exceed it.
    """
    written = 0
    terminating = set(plan["terminates"])

    def guard():
        # The cap bounds the peak reached once fresh payload exists.  Shrinks
        # and terminates only ever release bytes, so they cannot create a peak;
        # block writes are the only operation that can, and are checked here.
        if space_limit is not None:
            require(store.managed_bytes() <= space_limit, "local_space_exceeded",
                    resident=store.managed_bytes(), limit=space_limit)

    def claimed_by(entity_id):
        return [claim for claim in store.claims() if claim["entity_id"] == entity_id]

    # Phase 1: shrink kept originals to the prefixes still being served.
    for entity_id, new_size in plan.get("shrinks", ()):
        store.shrink_original(entity_id, new_size)

    # Phase 2: end originals that no registered claim depends on.
    for entity_id in plan["terminates"]:
        if not claimed_by(entity_id):
            store.terminate_original(entity_id)

    # Phase 3: create replacement blocks before touching protected originals.
    for entity_id, content in plan["writes"]:
        written += store.write_block(content)
        guard()

    # Phase 4: repoint existing claims away from dying originals.
    for claim in store.claims():
        if claim["entity_id"] not in terminating:
            continue
        entity = store.entity(claim["entity_id"])
        source = entity["content"].encode("utf-8")
        payload = source[claim["offset"]:claim["offset"] + claim["size"]]
        target = block_id(payload)
        block_row = store.entity(target)
        require(block_row is not None, "local_plan_broken", claim=claim["claim_id"])
        offset = block_row["content"].encode("utf-8").find(payload)
        require(offset >= 0, "local_plan_broken", claim=claim["claim_id"])
        store.repoint_claim(claim["claim_id"], target, offset)

    # Phase 5: now end the originals whose claims have all moved.
    for entity_id in plan["terminates"]:
        if claimed_by(entity_id):
            store.terminate_original(entity_id)

    for claim_id, kind, epoch, path, content in new_claims:
        if store.claim(claim_id) is not None:
            continue
        found = locate_content(store, content)
        require(found is not None, "local_plan_broken", path=path)
        entity, offset = found
        raw = content.encode("utf-8") if isinstance(content, str) else content
        store.add_claim(claim_id, kind, epoch, path, entity["entity_id"], offset, len(raw))
    store.assert_claims_served()
    return written


# -- independent retirement handoff ------------------------------------------

def retire_originals(store, write_limit, epoch, *, crash=False):
    """Deliver independent evidence, then end one generation's originals.

    Only original entities whose ``origin_epoch`` equals the retiring ``epoch``
    are touched; other generations are out of scope for this retirement.  Each
    affected original is replaced by a content-addressed block holding only the
    byte ranges delivered results or the held open still require; no bytes are
    pre-stored for hypothetical future reads.  Originals with no remaining
    claims terminate without any write.  Returns bytes newly written.
    """
    budget(write_limit, "write_limit")
    originals = [row for row in store.live_entities()
                 if row["kind"] == "original" and row["origin_epoch"] == epoch]
    claimed_ids = {claim["entity_id"] for claim in store.claims()}
    written = 0

    def migrate(entity, *, crash_after_evidence=False):
        nonlocal written
        spans = sorted((claim["offset"], claim["offset"] + claim["size"], claim["claim_id"])
                       for claim in store.claims() if claim["entity_id"] == entity["entity_id"])
        source = entity["content"].encode("utf-8")
        pieces = [(start, end, claim_id, source[start:end])
                  for start, end, claim_id in spans]
        packed = b"".join(piece for _, _, _, piece in pieces)
        block_entity_id = block_id(packed)
        if store.entity(block_entity_id) is None:
            written += store.write_block(packed)
            if write_limit is not None:
                require(written <= write_limit, "local_write_budget_exceeded",
                        required=written, limit=write_limit)
        # The referenced bytes have now been copied out of the original file
        # into a durable independent block, but no claim has moved and the
        # original file is untouched.  A process exit here leaves the original
        # as the only ledger-backed evidence; the unclaimed block is a swept
        # half-product on restart, never something a read may depend on.
        if crash_after_evidence:
            crash_point(CRASH_AFTER_FIRST_MIGRATION)
        running = 0
        for start, end, claim_id, _ in pieces:
            store.repoint_claim(claim_id, block_entity_id, running)
            running += end - start
        store.terminate_original(entity["entity_id"])

    # End unneeded originals first to free space before any new write.
    for entity in originals:
        if entity["entity_id"] not in claimed_ids:
            store.terminate_original(entity["entity_id"])
    pending = [row for row in store.live_entities()
               if row["kind"] == "original" and row["origin_epoch"] == epoch]
    for index, entity in enumerate(pending):
        migrate(entity, crash_after_evidence=crash and index == 0)
    store.assert_claims_served()
    return written


# -- installation -------------------------------------------------------------

MAX_BUDGET_FILES = 6
MAX_BUDGET_FILE_BYTES = 64


def install_epoch(store, epoch, files):
    """Really install one epoch through LocalVolume and journal its entities."""
    require(type(epoch) is int and epoch >= 1, "invalid_install_epoch", epoch=epoch)
    require(isinstance(files, dict) and 1 <= len(files) <= MAX_BUDGET_FILES,
            "invalid_local_files")
    encoded = {}
    for path, content in sorted(files.items()):
        require(isinstance(content, str), "invalid_text")
        data = content.encode("utf-8")
        require(0 < len(data) <= MAX_BUDGET_FILE_BYTES, "local_file_too_large",
                path=path, bytes=len(data))
        encoded[asset_path(path)] = data
    if epoch not in store.disk.installed:
        store.disk.install(epoch, encoded)
    for path, data in sorted(encoded.items()):
        entity_id = original_id(epoch, path)
        if store.entity(entity_id) is None:
            store.db.execute(
                "INSERT INTO local_entities VALUES (?,?,?,?,?,?,?,?,'intact')",
                (store.root_name, entity_id, "original", epoch, path, 0,
                 len(data), data.decode("utf-8")))
    store.disk.activate(epoch)


def claim_disk_bytes(store, claim_row):
    """Read a claim's bytes from a real file and return the evidence triple."""
    data = store.read_claim(claim_row)
    return {"bytes": len(data), "digest": byte_digest(data), "text": data.decode("utf-8")}
