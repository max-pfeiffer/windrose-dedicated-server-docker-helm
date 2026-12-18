"""Import a world from the game client: ``windrose-import``.

What a world is (``SaveWorkflow.md`` in the server files, verified with 0.10.0.9):
the game keeps each world as a backup archive,
``RocksDB_v2_Backups/Worlds/<id>/<id>_<game version>_Latest.zip``, a RocksDB
``BackupEngine`` checkpoint (``Checkpoint/...``) plus
``AdditionalRecordFiles/WorldDescription.json``. At every start the server restores
its runtime database ``RocksDB_v2/<game version>/Worlds/<id>`` from that archive. The
archive *is* the save, and the same format on the client and on the server.

Facts this module relies on, all tried with the real server:

- the backup folder alone is enough: the server rebuilds ``RocksDB_v2`` from it
- a runtime folder ``RocksDB_v2/<version>/Worlds/<id>`` without the archive is
  ignored: the server creates a new world
- an archive of an older game version is upgraded on the first start
- an archive whose name carries a *newer* game version than the server's is deleted
  by the server ("Invalid version for Island Record"), and it creates a new world

``windrose-import`` only *stages* the archive in ``R5/Saved/Import``: a running server
writes its own backups and would mix with a world replaced under it. The supervisor
applies it at the next start, before the server runs:

1. zips the world's current files, if it already exists on the server, to
   ``R5/Saved/Backups/BeforeImport-<UTC>.zip`` (the newest three are kept)
2. swaps its backup folder for one with the archive,
   ``RocksDB_v2_Backups/Worlds/<id>/<id>_<version>_Latest.zip``, and pins the world,
   so the server loads it (unless ``WORLD_ISLAND_ID`` names another); if that fails,
   the swap is undone
3. deletes the replaced files

Other worlds on the server stay as they are. If applying fails, the world is left as
it was, the staged archive is moved to ``R5/Saved/Import/failed-<UTC>.zip`` and the
supervisor exits with 64 once. An install that was interrupted (the container was
killed) is completed or undone at the next start.

Accepted input: the backup archive ``<id>_<version>_Latest.zip`` itself (from standard
input the name is unknown: pass it with ``--name``), or a zip archive of the world's
folder from ``RocksDB_v2_Backups/Worlds`` (or of several, with ``--world``).

Exit codes: 0 staged (and restart requested), 1 invalid archive or I/O error, 2 usage
error.
"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import re
import shutil
import signal
import sys
import tempfile
import zipfile
from collections.abc import Generator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import BinaryIO

from windrose_server.config import ConfigError, load_environment
from windrose_server.paths import DEFAULT_SERVER_DIR, RuntimePaths, ServerPaths
from windrose_server.server_description import (
    BACKUP_NAME,
    LATEST,
    has_latest_backup,
    write_atomically,
)

WORLD_ID = re.compile(r"[0-9A-Fa-f]{32}")
SHA256_PATTERN = re.compile(r"[0-9a-fA-F]{64}")
META_ENTRY = re.compile(r"Checkpoint/meta/\d+")
WORLD_DESCRIPTION = "AdditionalRecordFiles/WorldDescription.json"

PENDING_ARCHIVE = "pending.zip"
PENDING_INFO = "pending.json"
LOCK_NAME = ".lock"
# The world's backup folder while it is being replaced, in the import folder.
REPLACED_PREFIX = "replaced-"
BEFORE_IMPORT_PATTERN = "BeforeImport-*.zip"
BEFORE_IMPORT_KEEP = 3
CHUNK_SIZE = 1024 * 1024
# A world archive is a few MB. The upload goes to the volume the running server
# saves to: a wrong file must not fill it.
MAX_ARCHIVE_SIZE = 512 * 1024**2
MIN_FREE_SPACE = 512 * 1024**2


class SaveImportError(Exception):
    """A world cannot be imported."""


class InvalidArchiveError(SaveImportError):
    """The data is not a Windrose world backup."""


class ImportBusyError(SaveImportError):
    """Another import is being staged, discarded or applied right now."""


class IncompleteImportError(SaveImportError):
    """Installing failed and could not be undone: the next start finishes it."""


def parse_version(text: str) -> tuple[int, ...]:
    """``"0.10.0"`` -> ``(0, 10, 0, 0)``: padded, so that ``0.10`` equals ``0.10.0``."""
    parts = tuple(int(part) for part in text.split("."))
    return parts + (0,) * (4 - len(parts))


def save_version(build: str) -> str | None:
    """Return the save format version of a server build: its first three numbers.

    ``0.10.0.9.32-22d39a16`` -> ``0.10.0``, the version in the save paths and names.
    """
    match = re.match(r"(\d+\.\d+\.\d+)", build.strip())
    return match[1] if match else None


def server_save_version(env: Mapping[str, str], paths: ServerPaths) -> str | None:
    """Return the save version of the server in this image, if it can be known.

    ``WINDROSE_SERVER_VERSION`` (set when the image is built by the publish tooling),
    otherwise the newest ``RocksDB_v2/<version>`` on the volume, which the server
    creates at every start.
    """
    if version := save_version(env.get("WINDROSE_SERVER_VERSION", "")):
        return version
    versions = [
        path.name
        for path in (paths.save_profile_dir / "RocksDB_v2").glob("*")
        if path.is_dir() and re.fullmatch(r"\d+(?:\.\d+)+", path.name)
    ]
    return max(versions, key=parse_version) if versions else None


@dataclass(frozen=True)
class WorldArchive:
    """A checked world backup archive."""

    world_id: str
    version: str
    world_name: str

    @property
    def file_name(self) -> str:
        """Return the name the server expects for the world's newest backup."""
        return f"{self.world_id}_{self.version}_{LATEST}.zip"

    def describe(self) -> str:
        """Describe the world for messages."""
        name = f"'{self.world_name}'" if self.world_name else "without a name"
        return f"world {self.world_id} {name}, game version {self.version}"


def check_archive(path: Path, name: str) -> WorldArchive:
    """Check a backup archive and return what it holds.

    ``name`` is the archive's file name, ``<id>_<version>_<label>.zip``: only the name
    carries the game version.
    """
    match = BACKUP_NAME.fullmatch(name)
    if not match:
        raise InvalidArchiveError(
            f"'{name}' is not the name of a world backup, "
            "<world id>_<game version>_Latest.zip"
        )
    try:
        with zipfile.ZipFile(path) as archive:
            names = set(archive.namelist())
            metas = sorted(entry for entry in names if META_ENTRY.fullmatch(entry))
            if not metas or WORLD_DESCRIPTION not in names:
                raise InvalidArchiveError(
                    f"'{name}' is not a world backup: it has no Checkpoint/meta or "
                    f"{WORLD_DESCRIPTION}"
                )
            missing = _missing_checkpoint_files(archive, metas, names)
            if missing:
                raise InvalidArchiveError(
                    f"'{name}' is incomplete: {', '.join(missing[:3])} missing"
                )
            if (broken := archive.testzip()) is not None:
                raise InvalidArchiveError(f"'{name}' is damaged: {broken}")
            description = json.loads(archive.read(WORLD_DESCRIPTION))
    except (zipfile.BadZipFile, zipfile.LargeZipFile, EOFError) as error:
        raise InvalidArchiveError(
            f"'{name}' is not a valid zip file: {error}"
        ) from error
    except ValueError as error:
        raise InvalidArchiveError(
            f"'{name}': {WORLD_DESCRIPTION} is not valid JSON: {error}"
        ) from error

    world = (
        description.get("WorldDescription") if isinstance(description, dict) else None
    )
    world = world if isinstance(world, dict) else {}
    # The server writes "islandId"; the documentation says "IslandId".
    world_id = world.get("IslandId") or world.get("islandId") or ""
    if not isinstance(world_id, str) or not WORLD_ID.fullmatch(world_id):
        raise InvalidArchiveError(f"'{name}': {WORLD_DESCRIPTION} has no world ID")
    if world_id.upper() != match["id"].upper():
        raise InvalidArchiveError(
            f"'{name}' holds the world {world_id}, not {match['id']}: "
            "the name of the archive must not be changed"
        )
    world_name = world.get("WorldName")
    return WorldArchive(
        world_id=world_id.upper(),
        version=match["version"],
        world_name=world_name if isinstance(world_name, str) else "",
    )


def _missing_checkpoint_files(
    archive: zipfile.ZipFile, metas: list[str], names: set[str]
) -> list[str]:
    """Return the files the checkpoint's meta files list but the archive lacks."""
    missing = []
    for meta in metas:
        text = archive.read(meta).decode("utf-8", errors="replace")
        for line in text.splitlines():
            parts = line.split()
            if len(parts) >= 3 and parts[1] == "crc32":
                if f"Checkpoint/{parts[0]}" not in names:
                    missing.append(parts[0])
    return missing


def is_world_backup(path: Path) -> bool:
    """Return whether the zip is a backup archive itself (not a folder of them)."""
    with zipfile.ZipFile(path) as archive:
        names = archive.namelist()
    return WORLD_DESCRIPTION in names or any(META_ENTRY.fullmatch(n) for n in names)


def pick_from_folder(
    path: Path, world: str | None, server_version: str | None = None
) -> str:
    """Return the entry of the world's ``_Latest`` backup in a zip of world folders.

    Of backups of several game versions, the newest the server can load.
    """
    with zipfile.ZipFile(path) as archive:
        entries = archive.namelist()
    by_world: dict[str, list[tuple[tuple[int, ...], str]]] = {}
    for entry in entries:
        match = BACKUP_NAME.fullmatch(entry.rsplit("/", 1)[-1])
        if match and match["label"] == LATEST:
            by_world.setdefault(match["id"].upper(), []).append(
                (parse_version(match["version"]), entry)
            )
    if not by_world:
        raise InvalidArchiveError(
            "no world backup in the archive: expected <world id>_<game version>_"
            "Latest.zip, from %LOCALAPPDATA%\\R5\\Saved\\SaveProfiles\\<profile>\\"
            "RocksDB_v2_Backups\\Worlds\\<world id>. A folder from RocksDB_v2 is "
            "the game's runtime state and cannot be imported"
        )
    if world is None:
        if len(by_world) > 1:
            raise InvalidArchiveError(
                f"the archive holds several worlds ({', '.join(sorted(by_world))}): "
                "choose one with --world"
            )
        world = next(iter(by_world))
    candidates = by_world.get(world.upper())
    if not candidates:
        raise InvalidArchiveError(
            f"the archive has no world {world}: {', '.join(sorted(by_world))}"
        )
    if server_version is not None:
        # None loadable: take the newest anyway, check_version explains the refusal.
        candidates = [
            candidate
            for candidate in candidates
            if candidate[0] <= parse_version(server_version)
        ] or candidates
    return max(candidates)[1]


@contextmanager
def import_lock(import_dir: Path) -> Generator[None]:
    """Hold the import lock; raise ``ImportBusyError`` if someone else has it."""
    import_dir.mkdir(parents=True, exist_ok=True)
    with (import_dir / LOCK_NAME).open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise ImportBusyError(
                "another import is running in this container"
            ) from error
        yield


@dataclass(frozen=True)
class StagedImport:
    """A staged import, as written to ``pending.json``."""

    world_id: str
    version: str
    world_name: str
    size: int
    sha256: str

    @property
    def archive(self) -> WorldArchive:
        """Return the world the import holds."""
        return WorldArchive(self.world_id, self.version, self.world_name)


def _copy(source: BinaryIO, target: BinaryIO) -> tuple[int, str]:
    """Copy with a size limit, leaving the server room to save; return size, hash."""
    digest = hashlib.sha256()
    size = 0
    while chunk := source.read(CHUNK_SIZE):
        size += len(chunk)
        if size > MAX_ARCHIVE_SIZE:
            raise InvalidArchiveError(
                f"more than {MAX_ARCHIVE_SIZE // 1024**2} MiB: not a world backup"
            )
        stat = os.fstatvfs(target.fileno())
        if stat.f_bavail * stat.f_frsize - len(chunk) < MIN_FREE_SPACE:
            raise SaveImportError(
                f"the volume has less than {MIN_FREE_SPACE // 1024**2} MiB free, "
                "which the server needs to save: free some space first"
            )
        digest.update(chunk)
        target.write(chunk)
    target.flush()
    os.fsync(target.fileno())
    return size, digest.hexdigest()


def stage(
    source: BinaryIO,
    import_dir: Path,
    *,
    name: str | None,
    world: str | None = None,
    expected_sha256: str | None = None,
    server_version: str | None = None,
) -> StagedImport:
    """Check an upload and stage the world backup it holds as the pending import.

    ``name`` is the upload's file name, needed when it is a backup archive itself.
    An earlier pending import stays unless this one is complete and valid.
    """
    with import_lock(import_dir):
        upload = _temporary(import_dir, ".upload-")
        extracted = _temporary(import_dir, ".extracted-")
        try:
            with upload.open("wb") as target:
                size, sha256 = _copy(source, target)
            if expected_sha256 is not None and sha256 != expected_sha256.lower():
                raise InvalidArchiveError(
                    f"SHA-256 mismatch after {size} bytes: got {sha256}, expected "
                    f"{expected_sha256.lower()}. The upload is probably incomplete"
                )
            if not zipfile.is_zipfile(upload):
                raise InvalidArchiveError(
                    "not a zip archive: upload <world id>_<game version>_Latest.zip "
                    "or a zip of the world's folder"
                )
            if is_world_backup(upload):
                if not name:
                    raise InvalidArchiveError(
                        "the game version is part of the archive's name: pass it with "
                        "--name <world id>_<game version>_Latest.zip"
                    )
                archive_path, archive_name = upload, Path(name).name
            else:
                entry = pick_from_folder(upload, world, server_version)
                with zipfile.ZipFile(upload) as folder, folder.open(entry) as inner:
                    with extracted.open("wb") as target:
                        _copy(inner, target)
                archive_path, archive_name = extracted, entry.rsplit("/", 1)[-1]
            archive = check_archive(archive_path, archive_name)
            if world is not None and archive.world_id != world.upper():
                raise InvalidArchiveError(
                    f"the archive holds the world {archive.world_id}, not {world}"
                )
            check_version(archive, server_version)
            staged = StagedImport(
                world_id=archive.world_id,
                version=archive.version,
                world_name=archive.world_name,
                size=archive_path.stat().st_size,
                sha256=_sha256(archive_path),
            )
            # The info file last: it marks the import as complete.
            (import_dir / PENDING_INFO).unlink(missing_ok=True)
            archive_path.replace(import_dir / PENDING_ARCHIVE)
            _write_json(import_dir / PENDING_INFO, asdict(staged))
        finally:
            upload.unlink(missing_ok=True)
            extracted.unlink(missing_ok=True)
    return staged


def check_version(archive: WorldArchive, server_version: str | None) -> None:
    """Refuse a world of a newer game version: the server would delete it."""
    if server_version is not None and parse_version(archive.version) > parse_version(
        server_version
    ):
        raise InvalidArchiveError(
            f"the world is from game version {archive.version}, the server runs "
            f"{server_version}. The server would delete it: wait for a server update"
        )


def _temporary(directory: Path, prefix: str) -> Path:
    fd, name = tempfile.mkstemp(prefix=prefix, suffix=".partial", dir=directory)
    os.close(fd)
    return Path(name)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as file:
        while chunk := file.read(CHUNK_SIZE):
            digest.update(chunk)
    return digest.hexdigest()


def _write_json(path: Path, data: object) -> None:
    write_atomically(path, json.dumps(data, indent=2) + "\n")


def _read_info(path: Path) -> StagedImport | None:
    try:
        return StagedImport(**json.loads(path.read_text(encoding="utf-8")))
    except FileNotFoundError:
        return None
    except (OSError, ValueError, TypeError) as error:
        raise SaveImportError(f"{path}: {error}") from error


def read_pending(import_dir: Path) -> StagedImport | None:
    """Return the pending import; ``None`` if there is none (or only half of one)."""
    staged = _read_info(import_dir / PENDING_INFO)
    if staged is None or not (import_dir / PENDING_ARCHIVE).is_file():
        return None
    return staged


def discard(import_dir: Path) -> bool:
    """Delete the pending import; ``False`` if there was none."""
    with import_lock(import_dir):
        existed = (import_dir / PENDING_INFO).exists()
        (import_dir / PENDING_INFO).unlink(missing_ok=True)
        (import_dir / PENDING_ARCHIVE).unlink(missing_ok=True)
        return existed


@dataclass(frozen=True)
class AppliedImport:
    """The result of applying an import."""

    archive: WorldArchive
    target: Path
    backup: Path | None


def apply_pending(
    paths: ServerPaths,
    server_version: str | None,
    now: datetime,
    pin_file: Path | None = None,
) -> AppliedImport | None:
    """Install the pending import, if there is one, and pin the world in ``pin_file``.

    Raises ``ImportBusyError`` while an upload runs, ``OSError`` or
    ``SaveImportError`` with the world as it was, and ``IncompleteImportError`` if
    undoing a failed install failed too: the next call completes or undoes it.
    """
    pin_file = pin_file or paths.world_island_id_file
    import_dir = paths.import_dir
    if not (import_dir / PENDING_INFO).is_file() and not any(
        import_dir.glob(f"{REPLACED_PREFIX}*")
    ):
        return None
    with import_lock(import_dir):
        finished = _recover(paths, pin_file)
        staged = read_pending(import_dir)
        if staged is None:
            return finished  # or discarded while we waited for the lock
        pending = import_dir / PENDING_ARCHIVE
        archive = check_archive(pending, staged.archive.file_name)
        check_version(archive, server_version)

        world_dir = paths.world_backups_dir / archive.world_id
        runtime_dirs = sorted(
            path
            for path in (paths.save_profile_dir / "RocksDB_v2").glob(
                f"*/Worlds/{archive.world_id}"
            )
            if path.is_dir()
        )
        existing = [world_dir, *runtime_dirs] if world_dir.is_dir() else runtime_dirs
        backup = (
            _back_up(existing, paths.save_profile_dir, paths.backups_dir, now)
            if existing
            else None
        )
        replaced = import_dir / f"{REPLACED_PREFIX}{archive.world_id}"
        target = world_dir / archive.file_name
        _install(pending, target, replaced, pin_file, archive.world_id)
        (import_dir / PENDING_INFO).unlink()
        # The server rebuilds its runtime database from the archive at every start.
        for directory in (replaced, *runtime_dirs):
            shutil.rmtree(directory, ignore_errors=True)
    return AppliedImport(archive, target, backup)


def _install(
    pending: Path, target: Path, replaced: Path, pin_file: Path, world_id: str
) -> None:
    """Swap the world's backup folder for the archive and pin it, or change nothing.

    The old folder is renamed to ``replaced`` first (on the same volume, so atomic):
    if the container is killed halfway, ``_recover`` puts it back.
    """
    world_dir = target.parent
    if replaced.exists():
        shutil.rmtree(replaced)
    had_world = world_dir.exists()
    if had_world:
        world_dir.rename(replaced)
    try:
        world_dir.mkdir(parents=True)
        pending.replace(target)
        write_atomically(pin_file, world_id)
    except OSError as error:
        try:
            if target.is_file():
                target.replace(pending)
            if world_dir.exists():
                shutil.rmtree(world_dir)
            if had_world:
                replaced.rename(world_dir)
        except OSError as undo_error:
            raise IncompleteImportError(
                f"{error}; undoing it failed too ({undo_error}). The next start "
                "completes or undoes the import"
            ) from error
        raise


def _recover(paths: ServerPaths, pin_file: Path) -> AppliedImport | None:
    """Complete or undo an install that was interrupted.

    Returns the import if it was in place but not pinned yet.
    """
    for replaced in sorted(paths.import_dir.glob(f"{REPLACED_PREFIX}*")):
        world_dir = paths.world_backups_dir / replaced.name.removeprefix(
            REPLACED_PREFIX
        )
        if has_latest_backup(world_dir):  # the import is in place
            shutil.rmtree(replaced)
        else:  # it is not: put the world back
            if world_dir.exists():
                shutil.rmtree(world_dir)
            replaced.rename(world_dir)
    # pending.json without the archive: it was moved into place, but the install was
    # interrupted before pending.json was deleted.
    info = paths.import_dir / PENDING_INFO
    if (paths.import_dir / PENDING_ARCHIVE).exists():
        return None
    staged = _read_info(info)
    if staged is None:
        return None
    target = paths.world_backups_dir / staged.world_id / staged.archive.file_name
    if target.is_file():
        write_atomically(pin_file, staged.world_id)
    info.unlink()
    return AppliedImport(staged.archive, target, None) if target.is_file() else None


def _back_up(
    directories: list[Path], base: Path, backup_dir: Path, now: datetime
) -> Path:
    """Zip the world's folders; keep the newest ``BEFORE_IMPORT_KEEP`` such zips."""
    backup_dir.mkdir(parents=True, exist_ok=True)
    backup = backup_dir / f"BeforeImport-{now.astimezone(UTC):%Y.%m.%d-%H.%M.%S}.zip"
    partial = backup_dir / ".BeforeImport.partial"
    try:
        with zipfile.ZipFile(
            partial, "w", zipfile.ZIP_DEFLATED, strict_timestamps=False
        ) as archive:
            for directory in directories:
                for path in sorted(directory.rglob("*")):
                    if path.is_file() and path.name != "LOCK":
                        archive.write(path, path.relative_to(base).as_posix())
        partial.replace(backup)
    finally:
        partial.unlink(missing_ok=True)
    for old in sorted(backup_dir.glob(BEFORE_IMPORT_PATTERN), reverse=True)[
        BEFORE_IMPORT_KEEP:
    ]:
        old.unlink()
    return backup


def set_aside(import_dir: Path, now: datetime) -> Path | None:
    """Move a pending import that could not be applied out of the way.

    Returns its new path, or ``None`` if there was nothing pending.
    """
    pending = import_dir / PENDING_ARCHIVE
    (import_dir / PENDING_INFO).unlink(missing_ok=True)
    if not pending.is_file():
        return None
    failed = import_dir / f"failed-{now.astimezone(UTC):%Y.%m.%d-%H.%M.%S}.zip"
    pending.replace(failed)
    return failed


def request_restart(paths: RuntimePaths) -> int:
    """Send SIGTERM to the supervisor: it saves and stops the server, then exits.

    Returns the supervisor's PID. Raises ``ProcessLookupError`` if none is running.
    """
    try:
        pid = int(paths.supervisor_pid_file.read_text(encoding="ascii").strip())
    except (OSError, ValueError) as error:
        raise ProcessLookupError("no running server found in this container") from error
    os.kill(pid, signal.SIGTERM)
    return pid


def main(
    argv: Sequence[str] | None = None,
    env: Mapping[str, str] | None = None,
    stdin: BinaryIO | None = None,
) -> int:
    """``windrose-import [--restart] [--name NAME] [FILE]``."""
    parser = argparse.ArgumentParser(
        prog="windrose-import",
        description=(
            "Import a world from the game client: its backup archive "
            "<world id>_<game version>_Latest.zip, or a zip of its folder from "
            "RocksDB_v2_Backups/Worlds. The world is installed at the next start of "
            "the server and loaded from then on; if it already exists on the server, "
            "it is backed up to R5/Saved/Backups first."
        ),
        epilog=(
            "Example: kubectl cp 1A2B..._0.10.0_Latest.zip "
            "<pod>:/tmp/1A2B..._0.10.0_Latest.zip, then "
            "kubectl exec <pod> -- windrose-import --restart "
            "/tmp/1A2B..._0.10.0_Latest.zip. "
            "Exit codes: 0 ok, 1 invalid archive or I/O error, 2 usage error."
        ),
    )
    parser.add_argument(
        "file",
        nargs="?",
        default="-",
        help="the archive; '-' or nothing reads standard input",
    )
    parser.add_argument(
        "--name",
        help="the archive's file name, when it comes from standard input "
        "(it carries the game version)",
    )
    parser.add_argument(
        "--world", metavar="ID", help="the world to take from a zip of several"
    )
    action = parser.add_mutually_exclusive_group()
    action.add_argument(
        "--restart",
        action="store_true",
        help="then stop the server gracefully, so that the container restarts with "
        "the import",
    )
    action.add_argument(
        "--cancel", action="store_true", help="discard a pending import"
    )
    parser.add_argument(
        "--sha256",
        metavar="HEX",
        help="refuse the upload unless its SHA-256 matches, e.g. after an interrupted "
        "upload",
    )
    options = parser.parse_args(argv)
    if options.sha256 is not None and not SHA256_PATTERN.fullmatch(options.sha256):
        parser.error("--sha256 needs 64 hexadecimal digits")
    if options.world is not None and not WORLD_ID.fullmatch(options.world):
        parser.error("--world needs a world ID, 32 hexadecimal digits")
    env = os.environ if env is None else env

    paths = ServerPaths(Path(env.get("WINDROSE_SERVER_DIR", "") or DEFAULT_SERVER_DIR))
    try:
        if options.cancel:
            discarded = discard(paths.import_dir)
            print("Pending import discarded" if discarded else "No pending import")
            return 0
        server_version = server_save_version(env, paths)
        if options.file == "-":
            source = stdin if stdin is not None else sys.stdin.buffer
            if source.isatty():
                parser.error(
                    "pipe the archive into standard input, e.g. with 'kubectl exec -i'"
                )
            staged = stage(
                source,
                paths.import_dir,
                name=options.name,
                world=options.world,
                expected_sha256=options.sha256,
                server_version=server_version,
            )
        else:
            with Path(options.file).open("rb") as source:
                staged = stage(
                    source,
                    paths.import_dir,
                    name=options.name or Path(options.file).name,
                    world=options.world,
                    expected_sha256=options.sha256,
                    server_version=server_version,
                )
    except (SaveImportError, OSError) as error:
        print(f"windrose-import: {error}", file=sys.stderr)
        return 1

    archive = staged.archive
    print(f"Staged {archive.describe()}")
    print(f"{staged.size} bytes, SHA-256 {staged.sha256}")
    if server_version is None:
        print(
            "Warning: the server's game version is unknown. The game versions of "
            "the client and the server must match."
        )
    elif parse_version(archive.version) < parse_version(server_version):
        print(
            f"Note: the server runs game version {server_version}: it upgrades the "
            "world on its first start."
        )
    print(
        "It is installed and loaded at the next start of the server; if the world "
        "already exists on the server, it is backed up first."
    )
    try:
        requested = load_environment(env).get("WORLD_ISLAND_ID", "").strip()
    except ConfigError:
        requested = ""
    if requested and requested.upper() != archive.world_id:
        print(
            f"Warning: WORLD_ISLAND_ID is set to {requested}: the server keeps loading "
            f"that world. Set it to {archive.world_id}, or remove it."
        )
    if not options.restart:
        print(
            "Restart the server to apply it, or discard it with "
            "'windrose-import --cancel'."
        )
        return 0
    try:
        pid = request_restart(RuntimePaths.from_env(env))
    except (ProcessLookupError, PermissionError) as error:
        print(f"windrose-import: could not stop the server: {error}", file=sys.stderr)
        print("Restart the server yourself to apply the import.", file=sys.stderr)
        return 1
    print(
        f"Stopping the server (PID {pid}): it saves the world and exits. The import "
        "is applied when the container starts again: Kubernetes restarts it on its "
        "own, docker compose with a restart policy, otherwise start it yourself."
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
