"""Result bundles and agent logs on the API server's disk (design doc 03 §3.4).

- `append_log_lines` keeps <result_path>/logs/agent.log under JOB_LOG_MAX_BYTES
  by dropping the oldest lines.
- `extract_bundle` unpacks an uploaded tar.gz into the job's result_path. Only
  regular files and directories are taken; absolute names, `..`, links and
  device nodes are refused, and both the archive and its unpacked size are
  capped (RESULT_UPLOAD_MAX_MB).
"""
import os
import tarfile
import tempfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import BinaryIO

from app.config import settings
from app.exceptions import ValidationError

LOG_SUBDIR = "logs"
LOG_FILE = "agent.log"
_COPY_CHUNK = 1024 * 1024
_MAX_LINE_CHARS = 8192
MAX_MEMBERS = 20_000       # entries per bundle (checkpoints + eqp_logs stay far below)
MAX_MEMBER_NAME = 1024     # bytes of the full relative path
MAX_PATH_COMPONENT = 255   # filesystem limit per path element


@dataclass(frozen=True)
class ExtractReport:
    files: int
    bytes: int


def upload_limit_bytes() -> int:
    return settings.RESULT_UPLOAD_MAX_MB * 1024 * 1024


# --- logs ------------------------------------------------------------------------


def log_path(result_path: str) -> Path:
    return Path(result_path) / LOG_SUBDIR / LOG_FILE


def _trim_head(path: Path, max_bytes: int) -> None:
    """Drop whole lines from the front until the file fits in max_bytes."""
    size = path.stat().st_size
    if size <= max_bytes:
        return
    with path.open("rb") as f:
        f.seek(size - max_bytes)
        rest = f.read()
    newline = rest.find(b"\n")
    rest = rest[newline + 1:] if newline >= 0 else rest
    path.write_bytes(rest)


def append_log_lines(result_path: str | None, lines: list[str], max_bytes: int | None = None) -> int:
    """Append lines to agent.log (one per line) and return how many were written."""
    if not result_path:
        raise ValidationError("Job has no result directory")
    limit = max_bytes if max_bytes is not None else settings.JOB_LOG_MAX_BYTES
    path = log_path(result_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    clean = [line[:_MAX_LINE_CHARS].replace("\r", "") for line in lines]
    with path.open("a", encoding="utf-8", errors="replace") as f:
        for line in clean:
            f.write(line.rstrip("\n") + "\n")
    _trim_head(path, limit)
    return len(clean)


def read_log_tail(result_path: str | None, tail: int) -> tuple[list[str], bool]:
    """Last `tail` lines of agent.log and whether older lines exist."""
    if not result_path:
        return [], False
    path = log_path(result_path)
    if not path.exists():
        return [], False
    text = path.read_text(encoding="utf-8", errors="replace")
    lines = text.splitlines()
    if len(lines) <= tail:
        return lines, False
    return lines[-tail:], True


# --- bundles ----------------------------------------------------------------------


def is_safe_member_name(name: str) -> bool:
    """Relative, no `..`, no drive/absolute prefix, no NUL, filesystem-sized."""
    if not name or "\x00" in name or len(name.encode("utf-8", "replace")) > MAX_MEMBER_NAME:
        return False
    pure = PurePosixPath(name)
    if pure.is_absolute() or name.startswith(("/", "\\")) or (len(name) > 1 and name[1] == ":"):
        return False
    if any(len(part.encode("utf-8", "replace")) > MAX_PATH_COMPONENT for part in pure.parts):
        return False
    return ".." not in pure.parts


def safe_members(tar: tarfile.TarFile, max_total_bytes: int) -> list[tarfile.TarInfo]:
    """Members allowed to be extracted. Raises ValidationError on anything unsafe."""
    allowed: list[tarfile.TarInfo] = []
    total = 0
    for member in tar:  # headers are read lazily, so the count cap applies before memory does
        if len(allowed) >= MAX_MEMBERS:
            raise ValidationError(f"Bundle has more than {MAX_MEMBERS} entries")
        if not is_safe_member_name(member.name):
            raise ValidationError(f"Unsafe path in bundle: {member.name!r}")
        if member.issym() or member.islnk():
            raise ValidationError(f"Links are not allowed in bundle: {member.name!r}")
        if not (member.isfile() or member.isdir()):
            raise ValidationError(f"Unsupported entry in bundle: {member.name!r}")
        if member.isfile():
            total += member.size
            if total > max_total_bytes:
                raise ValidationError("Bundle exceeds the upload size limit when unpacked")
        allowed.append(member)
    return allowed


def _spool_upload(stream: BinaryIO, max_bytes: int) -> tempfile.SpooledTemporaryFile:
    spooled = tempfile.SpooledTemporaryFile(max_size=64 * 1024 * 1024)
    received = 0
    while True:
        chunk = stream.read(_COPY_CHUNK)
        if not chunk:
            break
        received += len(chunk)
        if received > max_bytes:
            spooled.close()
            raise ValidationError("Bundle exceeds the upload size limit")
        spooled.write(chunk)
    spooled.seek(0)
    return spooled


def _extract_member(tar: tarfile.TarFile, member: tarfile.TarInfo, dest: Path) -> int:
    target = dest / member.name
    if member.isdir():
        target.mkdir(parents=True, exist_ok=True)
        return 0
    target.parent.mkdir(parents=True, exist_ok=True)
    src = tar.extractfile(member)
    if src is None:
        return 0
    written = 0
    with src, target.open("wb") as out:
        while True:
            chunk = src.read(_COPY_CHUNK)
            if not chunk:
                break
            out.write(chunk)
            written += len(chunk)
    os.chmod(target, 0o640)
    return written


def extract_bundle(result_path: str | None, stream: BinaryIO, max_bytes: int | None = None) -> ExtractReport:
    """Unpack a tar.gz stream into result_path (files overwrite, nothing is deleted)."""
    if not result_path:
        raise ValidationError("Job has no result directory")
    limit = max_bytes if max_bytes is not None else upload_limit_bytes()
    dest = Path(result_path)
    dest.mkdir(parents=True, exist_ok=True)
    spooled = _spool_upload(stream, limit)
    try:
        try:
            tar = tarfile.open(fileobj=spooled, mode="r:gz")
        except (tarfile.TarError, OSError, EOFError) as e:
            raise ValidationError("Upload is not a valid tar.gz archive") from e
        with tar:
            members = safe_members(tar, limit)
            files = 0
            total = 0
            try:
                for member in members:
                    total += _extract_member(tar, member, dest)
                    files += int(member.isfile())
            except OSError as e:
                raise ValidationError(f"Bundle could not be unpacked: {e.strerror or e}") from e
    finally:
        spooled.close()
    return ExtractReport(files=files, bytes=total)
