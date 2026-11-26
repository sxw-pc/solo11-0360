"""A portable and unambiguous namespace for synthetic volume files."""

import hashlib
import re

from .checks import require
from .store import canonical

_COMPONENT = re.compile(r"[a-z0-9][a-z0-9_.-]{0,62}")
_RESERVED = {"con", "prn", "aux", "nul", *(f"com{i}" for i in range(10)),
             *(f"lpt{i}" for i in range(10))}


def asset_path(value, *, empty=False):
    if empty and value == "":
        return value
    require(isinstance(value, str) and 0 < len(value) <= 180, "invalid_asset_path", path=value)
    pieces = value.split("/")
    require(all(_COMPONENT.fullmatch(piece) and not piece.endswith(".")
                and piece.split(".", 1)[0] not in _RESERVED for piece in pieces),
            "invalid_asset_path", path=value)
    return value


def add_path(existing, path, owner):
    parts = path.split("/")
    for prefix_length in range(1, len(parts) + 1):
        prefix = "/".join(parts[:prefix_length])
        require(prefix not in existing, "path_collision", path=path,
                conflicting_path=prefix, source=owner, conflicting_source=existing.get(prefix))
    for other in existing:
        require(not other.startswith(path + "/"), "path_collision", path=path,
                conflicting_path=other, source=owner, conflicting_source=existing[other])
    existing[path] = owner


def fingerprint(value):
    return hashlib.sha256(canonical(value).encode("ascii")).hexdigest()


def byte_digest(value):
    return hashlib.sha256(value).hexdigest()
