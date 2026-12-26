"""Retained diagnostics for the dashboard and execution services."""

import errno
import json
import logging
import os
import re
import stat
import time
import traceback
from contextlib import contextmanager
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Literal

from localci.runner import sanitize
from localci.workflow_review import SECRET_SHAPES

Service = Literal["dashboard", "worker"]
SERVICES: tuple[Service, ...] = ("dashboard", "worker")
FILE_BYTES = 1 << 20
BACKUPS = 2
PREVIEW_BYTES = 200_000
RECORD_CHARS = 16_000

# Git may include a credential-bearing remote URL in update helper output.
URL_CREDENTIALS = re.compile(r"(https?://)[^\s/@]+@", re.IGNORECASE)
AGENT_TOKEN = re.compile(r"mci_[0-9a-f]{32}\.[A-Za-z0-9_-]+")


def clean_output(text: str, secrets: list[str] | None = None) -> str:
    text = SECRET_SHAPES.sub("[redacted]", sanitize(text, secrets or []))
    return URL_CREDENTIALS.sub(r"\1[redacted]@", AGENT_TOKEN.sub("[redacted]", text))


class ServiceFormatter(logging.Formatter):
    converter = time.gmtime

    def formatException(self, exc_info):
        # Validation and transport exceptions can carry raw request values. Keep
        # the exception type and locations, omitting the message and source text.
        exception_type, _, tb = exc_info
        if exception_type is None:
            return ""
        locations = " → ".join(
            f"{Path(frame.filename).name}:{frame.lineno} ({frame.name})"
            for frame in traceback.extract_tb(tb, limit=-12)
        )
        return f"{exception_type.__name__}: {locations}"

    def format(self, record):
        # A console handler may have already cached an unfiltered traceback.
        record = logging.makeLogRecord({**record.__dict__, "exc_text": None})
        clean = clean_output(super().format(record))[:RECORD_CHARS]
        # Write metadata in the first line and preserve multiline diagnostics.
        first, newline, rest = clean.partition("\n")
        stamp, _, remainder = first.partition(" ")
        level, _, message = remainder.partition(" ")
        if not level.startswith("["):
            return clean
        metadata = {"tag": getattr(record, "event_tag", record.name.removeprefix("localci."))}
        for key in ("repo", "pr", "run", "attempt", "merge"):
            if value := getattr(record, f"event_{key}", None):
                metadata[key] = value
        return f"{stamp} {level}\t{json.dumps(metadata, separators=(',', ':'))}\t{message}{newline}{rest}"


class PrivateLogHandler(RotatingFileHandler):
    def _open(self):
        def opener(path, flags):
            fd = os.open(path, flags | os.O_NOFOLLOW, 0o600)
            try:
                # The root executor also rotates these logs. Share only with the
                # dashboard account and preserve private mode across rotations.
                if uid := os.getenv("LOCALCI_DASHBOARD_UID"):
                    if not stat.S_ISREG(os.fstat(fd).st_mode) or os.fstat(fd).st_nlink != 1:
                        raise OSError("Expected private service log")
                    os.fchown(fd, int(uid), -1)
                return fd
            except BaseException:
                os.close(fd)
                raise

        return open(self.baseFilename, self.mode, encoding=self.encoding, errors=self.errors, opener=opener)


def retain_logs(root: Path, source: Service) -> None:
    """Attach the private log only to service diagnostics, excluding HTTP access logs."""
    directory = root / "service-logs"
    try:
        directory.mkdir(parents=True, mode=0o700, exist_ok=True)
        handler = PrivateLogHandler(
            directory / f"{source}.log", maxBytes=FILE_BYTES, backupCount=BACKUPS, encoding="utf-8"
        )
    except OSError:
        logging.getLogger("localci").exception("Unable to open retained %s logs", source)
        return

    handler.setFormatter(
        ServiceFormatter("%(asctime)s.%(msecs)03dZ [%(levelname)s] %(message)s", "%Y-%m-%dT%H:%M:%S")
    )
    for name in ("localci", "uvicorn.error"):
        logger = logging.getLogger(name)
        logger.setLevel(logging.INFO)
        logger.addHandler(handler)


@contextmanager
def open_log(path: Path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        metadata = os.fstat(stream.fileno())
        if not stat.S_ISREG(metadata.st_mode):
            raise OSError(errno.EINVAL, "Retained log is not a regular file")
        yield stream, metadata


def log_chunks(stream, remaining: int):
    """Read a fixed snapshot of the file size observed when it was opened."""
    while remaining and (chunk := stream.read(min(remaining, 64 * 1024))):
        yield chunk
        remaining -= len(chunk)


def export_run_logs(root: Path, runs):
    for run in runs:
        run_id = run["id"]
        if not re.fullmatch("[0-9a-f]{32}", run_id):
            continue
        try:
            with open_log(root / "logs" / f"{run_id}.log") as (stream, metadata):
                yield f"\n\n=== Run {run_id} · {run['repo']} #{run['pr']} · attempt {run['attempt']} ===\n".encode()
                yield from log_chunks(stream, metadata.st_size)
        except FileNotFoundError:
            continue  # A run with no output, or one pruned during the export.
        except OSError:
            yield f"\n\n[Unable to read retained log for run {run_id}]\n".encode()


def retained_logs(root: Path, source: Service, *, full: bool) -> tuple[str, bool]:
    """Read at most the rotation budget, or a bounded tail for the dashboard."""
    # The standard handler measures the next record in characters. Allow for
    # UTF-8 expansion in the final record of each file.
    remaining = (BACKUPS + 1) * (FILE_BYTES + 4 * RECORD_CHARS) if full else PREVIEW_BYTES
    pieces = []
    seen = set()
    truncated = False
    for generation in range(BACKUPS + 1):
        suffix = f".{generation}" if generation else ""
        path = root / "service-logs" / f"{source}.log{suffix}"
        try:
            with open_log(path) as (log, metadata):
                inode = (metadata.st_dev, metadata.st_ino)
                if inode in seen or not metadata.st_size:
                    continue
                seen.add(inode)
                size = metadata.st_size
                if not remaining:
                    truncated = True
                    break
                offset = max(0, size - remaining)
                log.seek(max(0, offset - 1))
                at_line_start = not offset or log.read(1) == b"\n"
                part = log.read(min(remaining, size - offset))
                if offset:
                    truncated = True
                    if not at_line_start:
                        part = part.partition(b"\n")[2]
                pieces.append(part)
                remaining -= len(part)
                if truncated:
                    break
        except FileNotFoundError:
            continue
    return b"".join(reversed(pieces)).decode("utf-8", errors="replace"), truncated
