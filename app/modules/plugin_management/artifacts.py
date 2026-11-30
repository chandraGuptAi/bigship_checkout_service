"""Private artifact storage for connector ZIPs.

Artifacts are never served from a public URL. The API streams them only after a single-use download token has been
redeemed. ``LocalArtifactStore`` is for development; an object-storage adapter (S3-compatible, Q10) implements the
same protocol later and must also keep its bucket private.
"""

from __future__ import annotations

import hashlib
import re
from pathlib import Path
from typing import Protocol

_KEY_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}/[A-Za-z0-9][A-Za-z0-9._-]{0,127}\.zip$")


class ArtifactNotFound(Exception):
    pass


class ArtifactStore(Protocol):
    def put(self, key: str, data: bytes) -> None: ...

    def path_for(self, key: str) -> Path: ...

    def sha256(self, key: str) -> str: ...


class LocalArtifactStore:
    def __init__(self, base_dir: str) -> None:
        self._base = Path(base_dir).resolve()

    def _resolve(self, key: str) -> Path:
        if not _KEY_RE.match(key):
            raise ArtifactNotFound()
        path = (self._base / key).resolve()
        if self._base not in path.parents:  # defence against traversal even though the key regex forbids it
            raise ArtifactNotFound()
        return path

    def put(self, key: str, data: bytes) -> None:
        path = self._resolve(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_bytes(data)
        tmp.replace(path)

    def path_for(self, key: str) -> Path:
        path = self._resolve(key)
        if not path.is_file():
            raise ArtifactNotFound()
        return path

    def sha256(self, key: str) -> str:
        h = hashlib.sha256()
        with self.path_for(key).open("rb") as f:
            for chunk in iter(lambda: f.read(65_536), b""):
                h.update(chunk)
        return h.hexdigest()
