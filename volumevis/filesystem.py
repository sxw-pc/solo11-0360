"""An owned local directory with immutable epochs and an atomic pointer file.

A pointer read resolves one complete epoch. Direct paths under an epoch never
change during its lifetime. File descriptors have OS lifetime and are deliberately
kept open across a pointer swap in the observation routines.
"""

from contextlib import ExitStack, contextmanager
import os
from pathlib import Path
import shutil
from tempfile import NamedTemporaryFile, TemporaryDirectory
from threading import Lock

from .paths import asset_path, byte_digest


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


def descriptor_evidence(descriptor):
    value = descriptor.read()
    return {"bytes": len(value), "digest": byte_digest(value), "text": value.decode("utf-8")}


@contextmanager
def local_volume():
    with TemporaryDirectory(prefix="projection-") as directory:
        yield LocalVolume(directory)


class NodeVolume:
    """The workload's own durable local staging area.

    One persistent root per node process family. Accepted adjustments stage
    immutable bytes under ``staging``; an applied adjustment materializes a
    numbered generation and atomically swaps a per-path pointer file. Pointer
    files contain a single integer generation, or zero when no temporary file
    is live. Generations and retained copies are never rewritten, so a restart
    can reconcile journal state against what is actually on disk.
    """

    def __init__(self, directory):
        self.root = Path(directory)
        self.generations = self.root / "generations"
        self.staging = self.root / "staging"
        self.retained = self.root / "retained"
        self.pointers = self.root / "pointers"
        for directory_path in (self.generations, self.staging, self.retained, self.pointers):
            directory_path.mkdir(parents=True, exist_ok=True)
        self._lock = Lock()

    def _pointer(self, path):
        return self.pointers / (byte_digest(path.encode("utf-8")) + ".ptr")

    def stage_adjustment(self, token, path, content):
        target = self.staging / token / asset_path(path)
        require_stage(target)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
        return target

    def staged_bytes(self, token, path):
        target = self.staging / token / asset_path(path)
        if not target.is_file():
            return None
        return target.read_bytes()

    def discard_staging(self, token):
        shutil.rmtree(self.staging / token, ignore_errors=True)

    def install_generation(self, seq, path, content):
        """Materialize an immutable generation directory, then publish it."""
        target = self.generations / str(seq)
        if target.exists():
            return
        building = self.root / f"building-{seq}"
        if building.exists():
            shutil.rmtree(building)
        building.mkdir()
        try:
            dest = building / asset_path(path)
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(content)
            os.replace(building, target)
        finally:
            shutil.rmtree(building, ignore_errors=True)

    def retain_copy(self, token, path, content):
        target = self.retained / token / asset_path(path)
        require_stage(target)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)

    def retained_bytes(self, token, path):
        target = self.retained / token / asset_path(path)
        return target.read_bytes() if target.is_file() else None

    def activate(self, path, seq):
        pointer = self._pointer(path)
        with NamedTemporaryFile(dir=self.pointers, mode="wb", delete=False) as staged:
            temporary = Path(staged.name)
            staged.write(f"{seq}\n".encode("ascii"))
        try:
            with self._lock:
                os.replace(temporary, pointer)
        finally:
            temporary.unlink(missing_ok=True)

    def remove(self, path):
        self.activate(path, 0)

    def live_seq(self, path):
        pointer = self._pointer(path)
        with self._lock:
            if not pointer.is_file():
                return 0
            return int(pointer.read_bytes())

    def open_live(self, path):
        seq = self.live_seq(path)
        if not seq:
            return 0, None
        target = self.generations / str(seq) / asset_path(path)
        if not target.is_file():
            return 0, None
        return seq, target.open("rb")

    def generation_bytes(self, seq, path):
        target = self.generations / str(seq) / asset_path(path)
        return target.read_bytes() if target.is_file() else None

    def disk_generations(self):
        found = []
        if self.generations.exists():
            for child in self.generations.iterdir():
                if child.is_dir() and child.name.isdigit():
                    found.append(int(child.name))
        return sorted(found)

    def scan_orphans(self, journalized):
        """Generations on disk whose journal entry never committed."""
        return [seq for seq in self.disk_generations() if seq not in journalized]


def require_stage(target):
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists():
        raise FileExistsError(target)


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
