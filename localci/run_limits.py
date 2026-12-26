"""Storage limits for untrusted worker output."""

import shutil
import tarfile
import tempfile
from dataclasses import dataclass
from pathlib import Path

DISK_FLOOR = 1024**3


class ArchiveTooLarge(RuntimeError):
    """The worker exceeded the transfer limit for this archive."""


def has_space(path: Path, size: int = 0) -> bool:
    return shutil.disk_usage(path).free >= DISK_FLOOR + size


def write_archive(path: Path, chunk: bytes):
    if not has_space(path.parent, len(chunk)):
        raise RuntimeError("Insufficient disk space for artifact archive")
    with path.open("r+b") as output:
        output.seek(0, 2)
        output.write(chunk)


@dataclass
class ArtifactBudget:
    """One budget per runner, shared by all sequential CI jobs."""

    bytes_left: int = 256 * 1024**2
    entries_left: int = 10000
    # Include tar headers, alignment, long paths and end-of-archive padding.
    wire_left: int = 288 * 1024**2

    def unpack(self, archive: Path, dest: Path):
        # Stage until every member passes, preserving earlier jobs on exhaustion.
        with tempfile.TemporaryDirectory(dir=dest.parent, prefix=".localci-") as directory:
            stage = Path(directory)
            with tarfile.open(archive, "r:") as bundle:
                for member in bundle:
                    if not self.entries_left:
                        raise RuntimeError("CI artifact entries limit exceeded")
                    self.entries_left -= 1
                    if not (member.isfile() or member.isdir()):
                        continue
                    safe = tarfile.data_filter(member, directory)
                    if safe is None:
                        continue
                    target = stage / safe.name
                    if not target.is_relative_to(stage) or ".." in target.parts:
                        raise tarfile.ReadError("Invalid artifact path")
                    if not 0 <= safe.size <= self.bytes_left:
                        raise RuntimeError("CI artifact bytes limit exceeded")
                    self.bytes_left -= safe.size
                    if not has_space(stage):
                        raise RuntimeError("Insufficient disk space for CI artifacts")
                    if safe.isdir():
                        target.mkdir(parents=True, exist_ok=True)
                        continue
                    target.parent.mkdir(parents=True, exist_ok=True)
                    stream = bundle.extractfile(member)
                    if stream is None:
                        raise tarfile.ReadError("Invalid artifact file")
                    with stream, target.open("wb") as output:
                        while chunk := stream.read(65536):
                            if not has_space(stage, len(chunk)):
                                raise RuntimeError("Insufficient disk space for CI artifacts")
                            output.write(chunk)
            for path in stage.rglob("*"):
                final = dest / path.relative_to(stage)
                if path.is_dir():
                    final.mkdir(parents=True, exist_ok=True)
                else:
                    final.parent.mkdir(parents=True, exist_ok=True)
                    path.replace(final)
