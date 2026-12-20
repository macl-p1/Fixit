"""Temporary per-investigation workspace holding the repo at the failing commit (SPEC §4.3).

Files are extracted from GitHub's tarball with strict checks. Nothing in the workspace is
ever executed here; execution happens only in the sandbox (Phase 3).
"""

import io
import shutil
import tarfile
import tempfile
from pathlib import Path, PurePosixPath
from types import TracebackType
from typing import Self

DEFAULT_MAX_BYTES = 100 * 1024 * 1024
DEFAULT_MAX_FILES = 20_000


class WorkspaceError(Exception):
    pass


class Workspace:
    def __init__(self, root: Path) -> None:
        self.root = root.resolve()

    @classmethod
    def create(cls, *, base_dir: Path | None = None, prefix: str = "buildfix-") -> Self:
        return cls(Path(tempfile.mkdtemp(prefix=prefix, dir=base_dir)))

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.cleanup()

    def cleanup(self) -> None:
        shutil.rmtree(self.root, ignore_errors=True)

    def resolve(self, relative: str) -> Path:
        """Absolute path for a repo-relative path; refuses anything outside the workspace."""
        if not relative or relative.startswith(("/", "~", "\\")):
            raise WorkspaceError(f"path must be relative to the repository: {relative!r}")
        candidate = (self.root / relative).resolve()
        if candidate != self.root and self.root not in candidate.parents:
            raise WorkspaceError(f"path escapes the repository: {relative!r}")
        return candidate

    def extract_tarball(
        self,
        data: bytes,
        *,
        max_bytes: int = DEFAULT_MAX_BYTES,
        max_files: int = DEFAULT_MAX_FILES,
    ) -> int:
        """Extract a GitHub tarball, dropping its top-level directory. Returns files written.

        Symlinks, hard links and device files are skipped. Absolute paths, ``..`` and archives
        over the size or file-count limits raise ``WorkspaceError``.
        """
        written = 0
        total = 0
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:*") as tar:
            for member in tar:
                parts = PurePosixPath(member.name).parts
                if member.name.startswith("/") or ".." in parts:
                    raise WorkspaceError(f"unsafe path in archive: {member.name!r}")
                relative = parts[1:]  # drop GitHub's "<owner>-<repo>-<sha>/" directory
                if not relative or not (member.isfile() or member.isdir()):
                    continue  # top dir, pax headers, links, devices
                target = self.resolve(str(PurePosixPath(*relative)))
                if member.isdir():
                    target.mkdir(parents=True, exist_ok=True)
                    continue
                written += 1
                total += member.size
                if written > max_files:
                    raise WorkspaceError(f"archive has too many files (limit {max_files})")
                if total > max_bytes:
                    raise WorkspaceError(f"archive too large (limit {max_bytes} bytes)")
                source = tar.extractfile(member)
                if source is None:
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                with source, target.open("wb") as out:
                    shutil.copyfileobj(source, out)
                target.chmod(0o644)
        return written
