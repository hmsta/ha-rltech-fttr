"""Validate, publish, and rotate local FTTR configuration backup sets."""

from __future__ import annotations

from contextlib import closing
from datetime import UTC, date, datetime
import logging
import os
from pathlib import Path
import shutil
import sqlite3
from tempfile import TemporaryDirectory
from xml.etree import ElementTree

from .api import ROMFILE_EXPORTS, UnexpectedResponse

_LOGGER = logging.getLogger(__name__)
_SET_NAME = "%Y%m%dT%H%M%S.%fZ"
_NIGHTLY_DATE_FILE = "nightly-date.txt"


def _sets(directory: Path) -> list[tuple[datetime, Path]]:
    """List completed backup sets newest first, ignoring unrelated paths."""
    if not directory.exists():
        return []
    sets = []
    for path in directory.iterdir():
        if path.is_symlink() or not path.is_dir():
            continue
        try:
            stamp = datetime.strptime(path.name, _SET_NAME).replace(tzinfo=UTC)
        except ValueError:
            continue
        if path.name == stamp.strftime(_SET_NAME) and any(
            (path / filename).is_file() for filename in ROMFILE_EXPORTS
        ):
            sets.append((stamp, path))
    return sorted(sets, reverse=True)


def backup_history(directory: Path) -> tuple[datetime | None, date | None]:
    """Return the latest backup time and the last completed nightly date."""
    sets = _sets(directory)
    latest = sets[0][0] if sets else None
    for _, path in sets:
        try:
            nightly = date.fromisoformat(
                (path / _NIGHTLY_DATE_FILE).read_text(encoding="ascii").strip()
            )
        except (FileNotFoundError, ValueError):
            continue
        return latest, nightly
    return latest, None


def _validate_romfile(filename: str, data: bytes) -> None:
    """Reject error pages and incomplete plaintext exports."""
    if filename == "romfile.cfg":
        if b"<!DOCTYPE" in data:
            raise UnexpectedResponse("ROMFILE export contains an unexpected document type")
        try:
            root = ElementTree.fromstring(data)
        except ElementTree.ParseError as err:
            raise UnexpectedResponse("ROMFILE export is incomplete or invalid") from err
        if root.tag != "ROMFILE" or not len(root):
            raise UnexpectedResponse("ROMFILE export does not contain OLT settings")
    else:
        prefix = data[:1024].lstrip().lower()
        if len(data) < 32 or b"check_auth.json" in prefix or prefix.startswith(
            (b"<!doctype html", b"<html", b"<head", b"<body", b"<script", b'{"', b"[{")
        ):
            raise UnexpectedResponse("Encoded or encrypted ROMFILE export is invalid")


def _validate_acap(path: Path) -> None:
    """Confirm the downloaded database can be opened and passes integrity checks."""
    try:
        uri = f"{path.resolve().as_uri()}?mode=ro&immutable=1"
        with closing(sqlite3.connect(uri, uri=True)) as db:
            if db.execute("PRAGMA quick_check(1)").fetchone() != ("ok",):
                raise UnexpectedResponse("ACAP database failed its integrity check")
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table'").fetchone() is None:
                raise UnexpectedResponse("ACAP database contains no tables")
    except sqlite3.Error as err:
        raise UnexpectedResponse("ACAP export is not a readable SQLite database") from err


def save_backup(
    directory: Path,
    exports: dict[str, bytes],
    retention: int,
    last_nightly: date | None = None,
) -> datetime:
    """Publish the exports and nightly completion date before deleting old sets."""
    romfiles = exports.keys() & ROMFILE_EXPORTS
    if len(romfiles) != 1 or exports.keys() - ROMFILE_EXPORTS - {"acap.db"}:
        raise UnexpectedResponse("Backup does not contain the expected files")
    romfile = romfiles.pop()
    _validate_romfile(romfile, exports[romfile])
    files = dict(exports)
    if last_nightly is not None:
        files[_NIGHTLY_DATE_FILE] = last_nightly.isoformat().encode("ascii")
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    with TemporaryDirectory(prefix=".pending-", dir=directory) as temporary:
        staging = Path(temporary)
        for filename, content in files.items():
            with (staging / filename).open("xb") as file:
                file.write(content)
                file.flush()
                os.fsync(file.fileno())
        if "acap.db" in exports:
            _validate_acap(staging / "acap.db")
        stamp = datetime.now(UTC)
        destination = directory / stamp.strftime(_SET_NAME)
        staging.rename(destination)

    try:
        for _, old in _sets(directory)[max(1, retention):]:
            shutil.rmtree(old)
    except OSError:
        _LOGGER.exception("RLTech backup was saved but older backup sets could not be removed")
    return stamp
