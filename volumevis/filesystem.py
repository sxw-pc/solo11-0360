"""Local projection roots with an atomic pointer file.

Two owner kinds live here:

- LocalVolume: a process-scoped, temporary demonstration root used by the
  offline observation routines.
- MountedVolume: a real, operator-managed mount root registered in the ledger.
  Its immutable epoch directories and its pointer survive CLI processes, so
  publish, rollback and every reader serve the same mounted tree. One read
  bundle resolves the pointer once and never opens paths outside that one
  directory; another process's temporary tree can never impersonate it.

The atomic pointer replacement is the supply boundary. A replacement that
raises leaves the previously served pointer intact and creates no ledger
supply: the served content can never become an arbitrary mix of two epochs.
"""

from contextlib import ExitStack, contextmanager
import os
from pathlib import Path
import shutil
from tempfile import NamedTemporaryFile, TemporaryDirectory
from threading import Lock

from .paths import asset_path, byte_digest, fingerprint

class MountFault(OSError):
    """A real mount-level I/O failure with structured operational evidence."""

    def __init__(self, code, **details):
        super().__init__(code)
        self.code = code
        self.details = details

    def result(self):
        return {"error": self.code, "status": "error", **self.details}

    def __str__(self):
        return self.code


class PointerReplaceFault(MountFault):
    """The pointer replacement itself failed; no new supply was formed."""

    def __init__(self, root, attempted, current):
        super().__init__("mount_pointer_fault", root=str(root), attempted_epoch=attempted,
                         pointer_epoch=current)


class PostSwitchCrash(MountFault):
    """The pointer is durably replaced but the caller never received a receipt."""

    def __init__(self, root, epoch):
        super().__init__("mount_receipt_lost", root=str(root), switched_epoch=epoch)


class StaleSupplyFault(MountFault):
    """A late, fenced repair from an old process cannot move the live pointer."""

    def __init__(self, root, attempted, current):
        super().__init__("mount_supply_fenced", root=str(root), stale_epoch=attempted,
                         pointer_epoch=current)


class StalePreparationFault(MountFault):
    """Files prepared earlier for another candidate cannot witness a new cut."""

    def __init__(self, root, epoch, digest):
        super().__init__("mount_preparation_stale", root=str(root), epoch=epoch, digest=digest)


def _tree_digest(files):
    return fingerprint(sorted((path, contents.decode("utf-8")) for path, contents in files.items()))


class LocalVolume:
    """One owner instance per root. Readers may share the instance across threads."""

    def __init__(self, directory):
        self.root = Path(directory)
        self.epochs = self.root / "epochs"
        self.epochs.mkdir()
        self.pointer = self.root / "current"
        self.installed = set()
        self.pointer_lock = Lock()

    def install(self, epoch, files):
        if type(epoch) is not int or epoch < 1 or epoch in self.installed:
            raise ValueError("invalid or already installed filesystem epoch")
        target = self.epochs / str(epoch)
        stage = self.root / "building"
        stage.mkdir()
        try:
            for path, contents in sorted(files.items()):
                dest = stage / asset_path(path)
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(contents)
            os.replace(stage, target)
        finally:
            if stage.exists():
                shutil.rmtree(stage)
        self.installed.add(epoch)

    def activate(self, epoch):
        if epoch not in self.installed:
            raise ValueError("epoch not installed")
        # Close the staged pointer before replace, including on Windows.
        with NamedTemporaryFile(dir=self.root, mode="wb", delete=False) as staged:
            temporary = Path(staged.name)
            staged.write(f"{epoch}\n".encode("ascii"))
        try:
            with self.pointer_lock:
                os.replace(temporary, self.pointer)
        finally:
            temporary.unlink(missing_ok=True)

    def current(self):
        # Windows opens through pathlib do not share delete permission. Close the
        # pointer before the same owner attempts a replacement.
        with self.pointer_lock:
            return int(self.pointer.read_bytes())

    def open_at(self, epoch, path):
        if epoch not in self.installed:
            raise ValueError("epoch not installed")
        return (self.epochs / str(epoch) / asset_path(path)).open("rb")

    def open_current(self, path):
        epoch = self.current()
        return epoch, self.open_at(epoch, path)

    def bundle(self, paths, epoch=None):
        # Resolve the pointer just once, then open all paths against that epoch.
        selected = self.current() if epoch is None else epoch
        evidence = {}
        with ExitStack() as stack:
            for path in paths:
                try:
                    descriptor = stack.enter_context(self.open_at(selected, path))
                except FileNotFoundError:
                    evidence[path] = None
                else:
                    evidence[path] = descriptor_evidence(descriptor)
        return selected, evidence


class MountedVolume:
    """The single real mount root for one volume, shared across CLI processes.

    Epoch directories are immutable once installed. The pointer is a small
    integer file replaced atomically. Activation is fenced: an epoch may only
    replace a smaller pointer, so a late repair from a superseded process can
    never drag the mount backwards.
    """

    def __init__(self, root):
        self.root = Path(root).resolve()
        self.epochs = self.root / "epochs"
        self.pointer = self.root / "current"
        self.quarantine = self.root / "quarantine"
        self.epochs.mkdir(parents=True, exist_ok=True)
        self.quarantine.mkdir(parents=True, exist_ok=True)
        self.pointer_lock = Lock()
        self.lease_lock = Lock()
        self.leases = {}
        self.installed = self._recover_installed()

    def _recover_installed(self):
        installed = set()
        for entry in self.epochs.iterdir():
            if entry.is_dir() and entry.name.isdigit():
                installed.add(int(entry.name))
        return installed

    def pointer_epoch(self):
        if not self.pointer.exists():
            return 0
        with self.pointer_lock:
            return int(self.pointer.read_bytes())

    def digest_of(self, epoch):
        tree = self.epochs / str(epoch)
        files = {}
        for path in sorted(tree.rglob("*")):
            if path.is_file():
                files[path.relative_to(tree).as_posix()] = path.read_bytes()
        return _tree_digest(files)

    def prepare(self, epoch, files, digest):
        """Materialize the full candidate before activation, never overwriting supply."""
        if type(epoch) is not int or epoch < 1:
            raise ValueError("invalid mount epoch")
        target = self.epochs / str(epoch)
        if target.exists():
            # Earlier prepared bytes for another cut must not become this cut's evidence.
            if self.digest_of(epoch) != digest:
                raise StalePreparationFault(self.root, epoch, digest)
            self.installed.add(epoch)
            return
        stage = self.root / f"building-{epoch}"
        if stage.exists():
            shutil.rmtree(stage)
        stage.mkdir()
        try:
            for path, contents in sorted(files.items()):
                dest = stage / asset_path(path)
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(contents)
            if _tree_digest(files) != digest:
                raise MountFault("mount_digest_mismatch", root=str(self.root), epoch=epoch)
            os.replace(stage, target)
        finally:
            if stage.exists():
                shutil.rmtree(stage)
        self.installed.add(epoch)

    def quarantine_epoch(self, epoch, digest):
        """Operator action: move stale prepared bytes aside without deleting evidence."""
        target = self.epochs / str(epoch)
        if not target.exists():
            raise FileNotFoundError(str(target))
        hold = self.quarantine / f"epoch-{epoch}-{digest[:12]}"
        os.replace(target, hold)
        self.installed.discard(epoch)
        return str(hold)

    def activate(self, epoch, manager):
        """Atomically point the mount at epoch. This call is the supply promise."""
        if epoch not in self.installed:
            raise MountFault("mount_epoch_unprepared", root=str(self.root), epoch=epoch)
        # Audit replay reconstructs ledger history against a root already holding the
        # final tree. It must never move the real pointer or trip monotonic fencing; it
        # only verifies the immutable epoch directory that supplied this command exists.
        if manager.replay and epoch in self.installed:
            return self.pointer_epoch()
        with NamedTemporaryFile(dir=self.root, mode="wb", delete=False) as staged:
            temporary = Path(staged.name)
            staged.write(f"{epoch}\n".encode("ascii"))
        try:
            with self.pointer_lock:
                current = int(self.pointer.read_bytes()) if self.pointer.exists() else 0
                # Monotonic fencing: only a newer epoch may become the supply.
                if current > epoch:
                    raise StaleSupplyFault(self.root, epoch, current)
                # Replaying the same activation is idempotent and never re-triggers faults.
                if current == epoch:
                    return current
                if manager.before_replace(self.root, epoch):
                    raise PointerReplaceFault(self.root, epoch, current)
                os.replace(temporary, self.pointer)
                crashed = manager.after_switch(self.root, epoch)
        finally:
            temporary.unlink(missing_ok=True)
        if crashed:
            raise PostSwitchCrash(self.root, epoch)
        return current

    def open_at(self, epoch, path):
        if epoch not in self.installed:
            raise MountFault("mount_epoch_unprepared", root=str(self.root), epoch=epoch)
        return (self.epochs / str(epoch) / asset_path(path)).open("rb")

    def open_current(self, path):
        epoch = self.pointer_epoch()
        return epoch, self.open_at(epoch, path)

    def bundle(self, paths):
        # One pointer snapshot; every descriptor opens under that single directory.
        selected = self.pointer_epoch()
        evidence = {}
        with ExitStack() as stack:
            for path in paths:
                try:
                    descriptor = stack.enter_context(self.open_at(selected, path))
                except FileNotFoundError:
                    evidence[path] = None
                else:
                    evidence[path] = descriptor_evidence(descriptor)
        return selected, evidence

    def open_lease(self, handle, epoch, path):
        """Return a descriptor already held by this process, or rehydrate it from the root."""
        with self.lease_lock:
            descriptor = self.leases.get(handle)
            if descriptor is None or descriptor.closed:
                descriptor = self.open_at(epoch, path)
                self.leases[handle] = descriptor
            return descriptor

    def close_lease(self, handle):
        with self.lease_lock:
            descriptor = self.leases.pop(handle, None)
        if descriptor is not None and not descriptor.closed:
            descriptor.close()


class MountManager:
    """Process-wide owner of real mount roots, including one-shot I/O fault arms."""

    def __init__(self):
        self.owners = {}
        self.lock = Lock()
        self.replace_fault = None
        self.switch_crash = None
        self.replay = False
        self._arm_from_environment()

    @contextmanager
    def replay_mode(self):
        previous = self.replay
        self.replay = True
        try:
            yield
        finally:
            self.replay = previous

    def _arm_from_environment(self):
        kind = os.environ.get("VOLUMEVIS_FAULT_KIND")
        root = os.environ.get("VOLUMEVIS_FAULT_ROOT")
        if kind == "pointer":
            self.arm_pointer_fault(root)
        elif kind == "crash":
            self.arm_switch_crash(root)

    def reset(self):
        self.replace_fault = None
        self.switch_crash = None

    def arm_pointer_fault(self, root=None):
        self.replace_fault = None if root is None else str(Path(root))

    def arm_switch_crash(self, root=None):
        self.switch_crash = None if root is None else str(Path(root))

    def before_replace(self, root, epoch):
        target = self.replace_fault
        if target is None:
            return False
        # A single, retryable failure for the named root (or every root when None).
        self.replace_fault = None
        return target == str(root)

    def after_switch(self, root, epoch):
        target = self.switch_crash
        if target is None:
            return False
        self.switch_crash = None
        return target == str(root)

    def owner(self, root):
        key = str(Path(root))
        with self.lock:
            mount = self.owners.get(key)
            if mount is None:
                mount = MountedVolume(key)
                self.owners[key] = mount
            return mount


MOUNTS = MountManager()


def descriptor_evidence(descriptor):
    value = descriptor.read()
    return {"bytes": len(value), "digest": byte_digest(value), "text": value.decode("utf-8")}


@contextmanager
def local_volume():
    with TemporaryDirectory(prefix="projection-") as directory:
        yield LocalVolume(directory)


def observe_handle(path, old_epoch, old_files, active_epoch, active_files):
    with local_volume() as disk:
        disk.install(old_epoch, old_files)
        disk.activate(old_epoch)
        _, old_handle = disk.open_current(path)
        with old_handle:
            if old_epoch != active_epoch:
                disk.install(active_epoch, active_files)
                disk.activate(active_epoch)
            # Byte reads happen after switching. A fresh open can independently be absent.
            before = descriptor_evidence(old_handle)
            try:
                actual, fresh = disk.open_current(path)
            except FileNotFoundError:
                after = None
                actual = disk.current()
            else:
                with fresh:
                    after = descriptor_evidence(fresh)
        return {"opened": before, "fresh": after, "fresh_epoch": actual}


def observe_bundle(paths, selected, selected_files, active, active_files):
    with local_volume() as disk:
        disk.install(selected, selected_files)
        if selected != active:
            disk.install(active, active_files)
        disk.activate(active)
        return disk.bundle(paths, selected if selected != active else None)
