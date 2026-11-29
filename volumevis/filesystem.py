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
        # exist_ok supports reopening a persistent root in a fresh process.
        self.root.mkdir(parents=True, exist_ok=True)
        self.epochs.mkdir(exist_ok=True)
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
