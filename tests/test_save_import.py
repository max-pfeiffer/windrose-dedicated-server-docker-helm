"""Tests for windrose-import: staging and applying a world from the game client."""

import io
import json
import signal
import zipfile
from datetime import UTC, datetime
from pathlib import Path

import pytest

from windrose_server import save_import
from windrose_server.paths import RuntimePaths, ServerPaths
from windrose_server.save_import import (
    PENDING_ARCHIVE,
    PENDING_INFO,
    ImportBusyError,
    IncompleteImportError,
    InvalidArchiveError,
    SaveImportError,
    apply_pending,
    check_archive,
    discard,
    import_lock,
    main,
    parse_version,
    read_pending,
    save_version,
    server_save_version,
    set_aside,
    stage,
)
from windrose_server.server_description import find_worlds

WORLD = "318DC8AA26614B7C8CCE8BB8DCB9B0E2"
OTHER = "7445DD24E46B40C496F4B2FD86C3C8D3"
NOW = datetime(2026, 12, 18, 14, 0, 0, tzinfo=UTC)


def backup_bytes(
    world: str = WORLD,
    *,
    name: str = "Archipelago",
    key: str = "islandId",
    drop: str | None = None,
) -> bytes:
    """Return a world backup in the layout of the server's ``_Latest.zip`` (0.10.0.9).

    :param world: the world ID in WorldDescription.json
    :param name: the world's name
    :param key: the JSON key of the ID (the server writes ``islandId``)
    :param drop: a checkpoint file to leave out
    """
    files = {
        "shared_checksum/000014_sITS6LYCOASGO5R7D6JLF_1214.sst": b"sst" * 10,
        "private/1/MANIFEST-000021": b"manifest",
        "private/1/CURRENT": b"MANIFEST-000021\n",
        "private/1/OPTIONS-000059": b"# This is a RocksDB option file.\n",
    }
    meta = "1797604673\n11\n" + f"{len(files)}\n"
    meta += "".join(f"{path} crc32 12345\n" for path in files)
    description = {
        "Version": 1,
        "WorldDescription": {
            key: world,
            "WorldName": name,
            "WorldPresetType": "Medium",
        },
    }
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for path, data in files.items():
            if path != drop:
                archive.writestr(f"Checkpoint/{path}", data)
        archive.writestr("Checkpoint/meta/1", meta)
        archive.writestr(
            "AdditionalRecordFiles/WorldDescription.json", json.dumps(description)
        )
    return buffer.getvalue()


def zip_of(entries: dict[str, bytes]) -> bytes:
    """Return a zip archive with the given entries.

    :param entries:
    :return:
    """
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, data in entries.items():
            archive.writestr(name, data)
    return buffer.getvalue()


def latest(world: str = WORLD, version: str = "0.10.0") -> str:
    """Return the name of a world's newest backup.

    :param world:
    :param version:
    :return:
    """
    return f"{world}_{version}_Latest.zip"


@pytest.fixture()
def paths(tmp_path: Path) -> ServerPaths:
    """Return server paths with an empty volume.

    :param tmp_path:
    :return:
    """
    paths = ServerPaths(tmp_path / "srv")
    paths.saved_dir.mkdir(parents=True)
    return paths


def stage_bytes(paths: ServerPaths, data: bytes, **kwargs: object):
    """Stage ``data`` as an upload.

    :param paths:
    :param data:
    :param kwargs: passed on to stage()
    :return:
    """
    return stage(io.BytesIO(data), paths.import_dir, **kwargs)  # type: ignore[arg-type]


# --- versions ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("build", "expected"),
    [("0.10.0.9.32-22d39a16", "0.10.0"), ("0.10.1", "0.10.1"), ("", None), ("x", None)],
)
def test_save_version(build: str, expected: str | None) -> None:
    """The save version is the first three numbers of the build."""
    assert save_version(build) == expected


def test_parse_version() -> None:
    """Versions compare by number, and missing parts count as 0."""
    assert parse_version("0.10.0") > parse_version("0.9.9")
    assert parse_version("0.10") == parse_version("0.10.0")
    assert parse_version("0.10.0.9") > parse_version("0.10.0")


def test_server_save_version_from_image(paths: ServerPaths) -> None:
    """The image's WINDROSE_SERVER_VERSION wins."""
    env = {"WINDROSE_SERVER_VERSION": "0.10.0.9.32-22d39a16"}
    assert server_save_version(env, paths) == "0.10.0"


def test_server_save_version_from_volume(paths: ServerPaths) -> None:
    """Without it, the newest RocksDB_v2/<version> the server created counts."""
    for version in ("0.9.2", "0.10.0", "0.10.0.tmp"):
        (paths.save_profile_dir / "RocksDB_v2" / version).mkdir(parents=True)
    assert server_save_version({}, paths) == "0.10.0"


def test_server_save_version_unknown(paths: ServerPaths) -> None:
    """A fresh volume of a locally built image: unknown."""
    assert server_save_version({}, paths) is None


# --- checking archives ---------------------------------------------------------


def test_check_archive(tmp_path: Path) -> None:
    """A backup of the server's format is accepted."""
    path = tmp_path / "a.zip"
    path.write_bytes(backup_bytes())
    archive = check_archive(path, latest(WORLD.lower()))
    assert archive.world_id == WORLD
    assert archive.version == "0.10.0"
    assert archive.world_name == "Archipelago"
    assert archive.file_name == latest()


def test_check_archive_documented_key(tmp_path: Path) -> None:
    """The documentation spells the ID "IslandId"."""
    path = tmp_path / "a.zip"
    path.write_bytes(backup_bytes(key="IslandId"))
    assert check_archive(path, latest()).world_id == WORLD


@pytest.mark.parametrize(
    ("data", "name", "message"),
    [
        (backup_bytes(), "MyWorld.zip", "not the name of a world backup"),
        (backup_bytes(OTHER), latest(), "holds the world"),
        (
            backup_bytes(drop="private/1/MANIFEST-000021"),
            latest(),
            "incomplete: private/1/MANIFEST-000021 missing",
        ),
        (zip_of({"WorldDescription.json": b"{}"}), latest(), "not a world backup"),
        (b"PK\x03\x04 broken", latest(), "not a valid zip file"),
    ],
)
def test_check_archive_rejects(
    tmp_path: Path, data: bytes, name: str, message: str
) -> None:
    """Anything the server could not load is refused before it can replace a world."""
    path = tmp_path / "a.zip"
    path.write_bytes(data)
    with pytest.raises(InvalidArchiveError, match=message):
        check_archive(path, name)


def test_check_archive_invalid_description(tmp_path: Path) -> None:
    """A broken WorldDescription.json is refused."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("Checkpoint/meta/1", "1\n2\n0\n")
        archive.writestr("AdditionalRecordFiles/WorldDescription.json", "{")
    path = tmp_path / "a.zip"
    path.write_bytes(buffer.getvalue())
    with pytest.raises(InvalidArchiveError, match="not valid JSON"):
        check_archive(path, latest())


# --- staging -------------------------------------------------------------------


def test_stage_backup_archive(paths: ServerPaths) -> None:
    """The _Latest.zip itself, with its name: staged with what it holds."""
    data = backup_bytes()
    staged = stage_bytes(paths, data, name=latest())

    assert staged.world_id == WORLD
    assert staged.version == "0.10.0"
    assert (paths.import_dir / PENDING_ARCHIVE).read_bytes() == data
    assert read_pending(paths.import_dir) == staged
    assert sorted(p.name for p in paths.import_dir.iterdir()) == [
        ".lock",
        PENDING_INFO,
        PENDING_ARCHIVE,
    ]


def test_stage_backup_archive_needs_its_name(paths: ServerPaths) -> None:
    """Only the name carries the game version."""
    with pytest.raises(InvalidArchiveError, match="--name"):
        stage_bytes(paths, backup_bytes(), name=None)


def test_stage_zipped_world_folder(paths: ServerPaths) -> None:
    """A zip of the world's folder: the _Latest backup in it is staged."""
    data = backup_bytes()
    upload = zip_of(
        {
            f"{WORLD}/{latest()}": data,
            f"{WORLD}/{WORLD}_0.10.0_2026.12.01-10.00.00.zip": backup_bytes(name="old"),
        }
    )
    staged = stage_bytes(paths, upload, name="world.zip")

    assert staged.world_id == WORLD
    assert (paths.import_dir / PENDING_ARCHIVE).read_bytes() == data


def test_stage_takes_newest_version_from_folder(paths: ServerPaths) -> None:
    """Backups of several game versions: the newest one, as the game loads it."""
    upload = zip_of(
        {
            f"{WORLD}/{latest(version='0.9.2')}": backup_bytes(name="old"),
            f"{WORLD}/{latest(version='0.10.0')}": backup_bytes(name="new"),
        }
    )
    assert stage_bytes(paths, upload, name=None).world_name == "new"


def test_stage_takes_newest_loadable_version_from_folder(paths: ServerPaths) -> None:
    """A backup of a newer game version than the server's is passed over."""
    upload = zip_of(
        {
            f"{WORLD}/{latest(version='0.10.0')}": backup_bytes(name="loadable"),
            f"{WORLD}/{latest(version='0.10.1')}": backup_bytes(name="too new"),
        }
    )
    staged = stage_bytes(paths, upload, name=None, server_version="0.10.0")
    assert (staged.world_name, staged.version) == ("loadable", "0.10.0")


def test_stage_several_worlds_needs_choice(paths: ServerPaths) -> None:
    """A zip of the whole Worlds folder: --world chooses."""
    upload = zip_of(
        {
            f"Worlds/{WORLD}/{latest()}": backup_bytes(),
            f"Worlds/{OTHER}/{latest(OTHER)}": backup_bytes(OTHER),
        }
    )
    with pytest.raises(InvalidArchiveError, match="several worlds"):
        stage_bytes(paths, upload, name=None)
    assert stage_bytes(paths, upload, name=None, world=OTHER).world_id == OTHER


def test_stage_runtime_folder_is_refused(paths: ServerPaths) -> None:
    """A folder from RocksDB_v2: the server ignores it and creates a new world."""
    upload = zip_of({f"{WORLD}/CURRENT": b"x", f"{WORLD}/WorldDescription.json": b"{}"})
    with pytest.raises(InvalidArchiveError, match="runtime state"):
        stage_bytes(paths, upload, name=None)


def test_stage_not_a_zip(paths: ServerPaths) -> None:
    """Anything else is refused."""
    with pytest.raises(InvalidArchiveError, match="not a zip archive"):
        stage_bytes(paths, b"MyWorld_0.sav", name="MyWorld_0.sav")


def test_stage_newer_game_version_is_refused(paths: ServerPaths) -> None:
    """Regression guard: the server deletes a world of a newer game version."""
    with pytest.raises(InvalidArchiveError, match="would delete it"):
        stage_bytes(
            paths,
            backup_bytes(),
            name=latest(version="0.10.1"),
            server_version="0.10.0",
        )


def test_stage_older_game_version(paths: ServerPaths) -> None:
    """The server upgrades a world of an older game version."""
    staged = stage_bytes(
        paths, backup_bytes(), name=latest(version="0.9.2"), server_version="0.10.0"
    )
    assert staged.version == "0.9.2"


def test_failed_upload_keeps_earlier_import(paths: ServerPaths) -> None:
    """An incomplete or wrong upload leaves the pending import as it was."""
    first = stage_bytes(paths, backup_bytes(), name=latest())
    digest = "0" * 64
    with pytest.raises(InvalidArchiveError, match="SHA-256 mismatch"):
        stage_bytes(
            paths, backup_bytes(OTHER), name=latest(OTHER), expected_sha256=digest
        )
    with pytest.raises(InvalidArchiveError):
        stage_bytes(paths, b"garbage", name=latest(OTHER))

    assert read_pending(paths.import_dir) == first
    assert [p.name for p in paths.import_dir.glob("*.partial")] == []


def test_stage_size_limit(paths: ServerPaths, monkeypatch: pytest.MonkeyPatch) -> None:
    """A huge file is no world backup: the upload stops at the limit."""
    monkeypatch.setattr(save_import, "MAX_ARCHIVE_SIZE", 100)
    with pytest.raises(InvalidArchiveError, match="not a world backup"):
        stage_bytes(paths, backup_bytes(), name=latest())
    assert list(paths.import_dir.glob("*.partial")) == []


def test_stage_keeps_free_space_for_the_server(
    paths: ServerPaths, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The upload must not fill the volume the running server saves to."""
    first = stage_bytes(paths, backup_bytes(), name=latest())
    monkeypatch.setattr(save_import, "MIN_FREE_SPACE", 2**62)
    with pytest.raises(SaveImportError, match="free some space"):
        stage_bytes(paths, backup_bytes(OTHER), name=latest(OTHER))
    assert read_pending(paths.import_dir) == first
    assert list(paths.import_dir.glob("*.partial")) == []


def test_stage_while_busy(paths: ServerPaths) -> None:
    """Two uploads at once must not mix."""
    with import_lock(paths.import_dir), pytest.raises(ImportBusyError):
        stage_bytes(paths, backup_bytes(), name=latest())


def test_discard(paths: ServerPaths) -> None:
    """--cancel removes the pending import."""
    assert discard(paths.import_dir) is False
    stage_bytes(paths, backup_bytes(), name=latest())
    assert discard(paths.import_dir) is True
    assert read_pending(paths.import_dir) is None


# --- applying ------------------------------------------------------------------


def make_world(paths: ServerPaths, world: str, content: bytes) -> None:
    """Create a world as the server leaves it: runtime database and backup.

    :param paths:
    :param world:
    :param content:
    :return:
    """
    runtime = paths.save_profile_dir / "RocksDB_v2" / "0.10.0" / "Worlds" / world
    runtime.mkdir(parents=True)
    (runtime / "CURRENT").write_bytes(content)
    (runtime / "LOCK").write_bytes(b"")
    backup = paths.world_backups_dir / world
    backup.mkdir(parents=True)
    (backup / latest(world)).write_bytes(content)


def test_apply_new_world(paths: ServerPaths) -> None:
    """A new world is installed next to the others and pinned."""
    make_world(paths, OTHER, b"other")
    data = backup_bytes()
    stage_bytes(paths, data, name=latest())

    applied = apply_pending(paths, "0.10.0", NOW)

    assert applied is not None
    assert applied.backup is None
    assert applied.target == paths.world_backups_dir / WORLD / latest()
    assert applied.target.read_bytes() == data
    assert paths.world_island_id_file.read_text(encoding="utf-8") == WORLD
    assert (paths.world_backups_dir / OTHER / latest(OTHER)).read_bytes() == b"other"
    assert read_pending(paths.import_dir) is None
    assert sorted(find_worlds(paths.save_profile_dir)) == sorted([WORLD, OTHER])


def test_apply_replaces_existing_world(paths: ServerPaths) -> None:
    """The same world again: its files are backed up, then replaced completely."""
    make_world(paths, WORLD, b"server state")
    (paths.world_backups_dir / WORLD / latest(WORLD, "0.9.2")).write_bytes(b"older")
    data = backup_bytes()
    stage_bytes(paths, data, name=latest())

    applied = apply_pending(paths, "0.10.0", NOW)

    assert applied is not None and applied.backup is not None
    assert applied.backup.name == "BeforeImport-2026.12.18-14.00.00.zip"
    with zipfile.ZipFile(applied.backup) as backup:
        assert sorted(backup.namelist()) == [
            f"RocksDB_v2/0.10.0/Worlds/{WORLD}/CURRENT",
            f"RocksDB_v2_Backups/Worlds/{WORLD}/{latest()}",
            f"RocksDB_v2_Backups/Worlds/{WORLD}/{latest(WORLD, '0.9.2')}",
        ]
    # Only the import is left: the server must not pick an older archive.
    assert [p.name for p in (paths.world_backups_dir / WORLD).iterdir()] == [latest()]
    assert not (
        paths.save_profile_dir / "RocksDB_v2" / "0.10.0" / "Worlds" / WORLD
    ).exists()


def test_apply_keeps_three_backups(paths: ServerPaths) -> None:
    """Only the newest three BeforeImport zips are kept."""
    make_world(paths, WORLD, b"state")
    for minute in range(4):
        stage_bytes(paths, backup_bytes(), name=latest())
        apply_pending(paths, None, NOW.replace(minute=minute))
    backups = sorted(p.name for p in paths.backups_dir.iterdir())
    assert backups == [
        "BeforeImport-2026.12.18-14.01.00.zip",
        "BeforeImport-2026.12.18-14.02.00.zip",
        "BeforeImport-2026.12.18-14.03.00.zip",
    ]


def test_apply_nothing_pending(paths: ServerPaths) -> None:
    """No import: nothing happens."""
    assert apply_pending(paths, "0.10.0", NOW) is None
    assert not paths.import_dir.exists()


def test_apply_refuses_newer_version_world_unchanged(paths: ServerPaths) -> None:
    """The server was downgraded after staging: the current world stays."""
    make_world(paths, WORLD, b"server state")
    stage_bytes(paths, backup_bytes(), name=latest(version="0.10.1"))

    with pytest.raises(SaveImportError, match="would delete it"):
        apply_pending(paths, "0.10.0", NOW)
    assert (paths.world_backups_dir / WORLD / latest()).read_bytes() == b"server state"

    failed = set_aside(paths.import_dir, NOW)
    assert failed is not None and failed.name == "failed-2026.12.18-14.00.00.zip"
    assert read_pending(paths.import_dir) is None


def test_apply_pins_configured_file(paths: ServerPaths, tmp_path: Path) -> None:
    """WORLD_ISLAND_ID_FILE: the import pins the file the supervisor reads."""
    stage_bytes(paths, backup_bytes(), name=latest())
    pin_file = tmp_path / "elsewhere" / "world_island_id"

    apply_pending(paths, "0.10.0", NOW, pin_file)

    assert pin_file.read_text(encoding="utf-8") == WORLD
    assert not paths.world_island_id_file.exists()


def fail_to_pin(path: Path, text: str) -> None:
    """Stand in for write_atomically on a full volume."""
    raise OSError(28, "No space left on device")


def test_apply_failure_is_undone(
    paths: ServerPaths, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Installing fails halfway: the world and the pending import are as before."""
    make_world(paths, WORLD, b"server state")
    paths.world_island_id_file.write_text(OTHER, encoding="utf-8")
    data = backup_bytes()
    stage_bytes(paths, data, name=latest())

    monkeypatch.setattr(save_import, "write_atomically", fail_to_pin)
    with pytest.raises(OSError, match="No space left"):
        apply_pending(paths, "0.10.0", NOW)

    world_dir = paths.world_backups_dir / WORLD
    assert [p.name for p in world_dir.iterdir()] == [latest()]
    assert (world_dir / latest()).read_bytes() == b"server state"
    assert paths.world_island_id_file.read_text(encoding="utf-8") == OTHER
    assert (paths.import_dir / PENDING_ARCHIVE).read_bytes() == data
    assert not list(paths.import_dir.glob("replaced-*"))


def test_apply_failure_that_cannot_be_undone(
    paths: ServerPaths, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Undoing fails too: a distinct error, and the next start puts the world back."""
    make_world(paths, WORLD, b"server state")
    stage_bytes(paths, backup_bytes(), name=latest())
    monkeypatch.setattr(save_import, "write_atomically", fail_to_pin)
    real_replace = Path.replace

    def replace(self: Path, target: Path) -> Path:
        if self.name == latest() and target.name == PENDING_ARCHIVE:
            raise OSError("undo")
        return real_replace(self, target)

    monkeypatch.setattr(Path, "replace", replace)
    with pytest.raises(IncompleteImportError, match="next start"):
        apply_pending(paths, "0.10.0", NOW)
    monkeypatch.undo()

    # The imported archive is in place: the next start completes the import.
    applied = apply_pending(paths, "0.10.0", NOW)
    assert applied is not None and applied.archive.world_id == WORLD
    assert paths.world_island_id_file.read_text(encoding="utf-8") == WORLD
    assert not list(paths.import_dir.glob("replaced-*"))
    assert not (paths.import_dir / PENDING_INFO).exists()


def test_apply_recovers_after_kill_before_install(paths: ServerPaths) -> None:
    """Killed after the old folder was moved aside: it is put back, then replaced."""
    make_world(paths, WORLD, b"server state")
    stage_bytes(paths, backup_bytes(), name=latest())
    world_dir = paths.world_backups_dir / WORLD
    world_dir.rename(paths.import_dir / f"replaced-{WORLD}")

    applied = apply_pending(paths, "0.10.0", NOW)

    assert applied is not None and applied.backup is not None
    with zipfile.ZipFile(applied.backup) as backup:
        assert backup.read(f"RocksDB_v2_Backups/Worlds/{WORLD}/{latest()}") == (
            b"server state"
        )
    assert [p.name for p in world_dir.iterdir()] == [latest()]
    assert not list(paths.import_dir.glob("replaced-*"))


def test_apply_recovers_after_kill_before_pin(paths: ServerPaths) -> None:
    """Killed after the archive was moved into place: the world is still pinned."""
    make_world(paths, WORLD, b"server state")
    paths.world_island_id_file.write_text(OTHER, encoding="utf-8")
    data = backup_bytes()
    stage_bytes(paths, data, name=latest())
    world_dir = paths.world_backups_dir / WORLD
    world_dir.rename(paths.import_dir / f"replaced-{WORLD}")
    world_dir.mkdir()
    (paths.import_dir / PENDING_ARCHIVE).replace(world_dir / latest())

    applied = apply_pending(paths, "0.10.0", NOW)

    assert applied is not None and applied.backup is None
    assert (world_dir / latest()).read_bytes() == data
    assert paths.world_island_id_file.read_text(encoding="utf-8") == WORLD
    assert not list(paths.import_dir.glob("replaced-*"))
    assert not (paths.import_dir / PENDING_INFO).exists()
    assert apply_pending(paths, "0.10.0", NOW) is None


# --- command line --------------------------------------------------------------


class Stdin(io.BytesIO):
    """Standard input that is not a terminal."""

    def isatty(self) -> bool:
        """Return False: a pipe."""
        return False


def env_for(paths: ServerPaths, tmp_path: Path, **extra: str) -> dict[str, str]:
    """Return the environment of the command in the test container.

    :param paths:
    :param tmp_path:
    :param extra:
    :return:
    """
    return {
        "WINDROSE_SERVER_DIR": str(paths.server_dir),
        "WINDROSE_RUNTIME_DIR": str(tmp_path / "run"),
        "WINDROSE_SERVER_VERSION": "0.10.0.9.32-22d39a16",
        **extra,
    }


def test_main_stdin(
    paths: ServerPaths, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Kubectl exec -i ... windrose-import --name <file> < <file>."""
    code = main(
        ["--name", latest()],
        env_for(paths, tmp_path),
        Stdin(backup_bytes()),
    )
    output = capsys.readouterr().out
    assert code == 0
    assert f"Staged world {WORLD} 'Archipelago', game version 0.10.0" in output
    assert "Restart the server to apply it" in output


def test_main_file(
    paths: ServerPaths, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A file in the container: its name carries the version."""
    path = tmp_path / latest(version="0.9.2")
    path.write_bytes(backup_bytes())
    assert main([str(path)], env_for(paths, tmp_path), Stdin()) == 0
    assert "upgrades the world on its first start" in capsys.readouterr().out


def test_main_warns_about_world_island_id(
    paths: ServerPaths, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A WORLD_ISLAND_ID for another world would keep the import from loading."""
    env = env_for(paths, tmp_path, WORLD_ISLAND_ID=OTHER)
    assert main(["--name", latest()], env, Stdin(backup_bytes())) == 0
    assert f"WORLD_ISLAND_ID is set to {OTHER}" in capsys.readouterr().out


def test_main_invalid(
    paths: ServerPaths, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """An invalid upload: exit 1 with the reason."""
    assert main([], env_for(paths, tmp_path), Stdin(b"nope")) == 1
    assert "not a zip archive" in capsys.readouterr().err


def test_main_usage_errors(paths: ServerPaths, tmp_path: Path) -> None:
    """Bad options: exit 2."""
    env = env_for(paths, tmp_path)
    for argv in (["--sha256", "abc"], ["--world", "x"], ["--restart", "--cancel"]):
        with pytest.raises(SystemExit) as raised:
            main(argv, env, Stdin())
        assert raised.value.code == 2


def test_main_cancel(
    paths: ServerPaths, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """--cancel discards the pending import."""
    env = env_for(paths, tmp_path)
    main(["--name", latest()], env, Stdin(backup_bytes()))
    assert main(["--cancel"], env, Stdin()) == 0
    assert "Pending import discarded" in capsys.readouterr().out
    assert read_pending(paths.import_dir) is None


def test_main_restart(
    paths: ServerPaths,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """--restart sends SIGTERM to the supervisor."""
    runtime = RuntimePaths(tmp_path / "run")
    runtime.runtime_dir.mkdir()
    runtime.supervisor_pid_file.write_text("4242", encoding="ascii")
    killed: list[tuple[int, int]] = []
    monkeypatch.setattr("os.kill", lambda pid, sig: killed.append((pid, sig)))

    code = main(
        ["--restart", "--name", latest()],
        env_for(paths, tmp_path),
        Stdin(backup_bytes()),
    )
    assert code == 0
    assert killed == [(4242, signal.SIGTERM)]
    assert "Stopping the server (PID 4242)" in capsys.readouterr().out


def test_main_restart_without_server(
    paths: ServerPaths, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """--restart without a running server: staged, but exit 1."""
    code = main(
        ["--restart", "--name", latest()],
        env_for(paths, tmp_path),
        Stdin(backup_bytes()),
    )
    assert code == 1
    assert "no running server" in capsys.readouterr().err
    assert read_pending(paths.import_dir) is not None
