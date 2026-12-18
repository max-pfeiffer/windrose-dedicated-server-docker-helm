"""Tests for writing ServerDescription.json."""

import json
import re
import stat
from datetime import UTC, datetime
from pathlib import Path

import pytest

from windrose_server.config import ConfigError, ServerConfig
from windrose_server.paths import ServerPaths
from windrose_server.server_description import (
    PERSISTENT,
    configure,
    find_worlds,
    resolve_persistent_server_id,
    resolve_world_island_id,
)

NOW = datetime(2026, 12, 18, 13, 0, tzinfo=UTC)
WORLD_A = "AAAA37B925C493C86998DADB3D5CA90A"
WORLD_B = "BBBB37B925C493C86998DADB3D5CA90B"
ASSET = Path(__file__).parent / "assets" / "ServerDescription.json"


@pytest.fixture()
def paths(tmp_path: Path) -> ServerPaths:
    """Provide a server directory with an empty volume."""
    server_paths = ServerPaths(tmp_path)
    server_paths.saved_dir.mkdir(parents=True)
    return server_paths


def add_world(paths: ServerPaths, world: str, backup_only: bool = False) -> None:
    """Create a world the way the server stores it."""
    if not backup_only:
        (paths.save_profile_dir / "RocksDB_v2" / "0.10.0" / "Worlds" / world).mkdir(
            parents=True
        )
    backups = paths.save_profile_dir / "RocksDB_v2_Backups" / "Worlds" / world
    backups.mkdir(parents=True)
    (backups / f"{world}_0.10.0_Latest.zip").touch()


def written(paths: ServerPaths) -> dict:
    """Return the persistent section of the written file."""
    return json.loads(paths.server_description.read_text(encoding="utf-8"))[PERSISTENT]


def test_first_start(paths: ServerPaths) -> None:
    """Without a file: the server's defaults, the configuration, a new server ID."""
    description = configure(
        paths,
        ServerConfig(
            server_name="Atlantis",
            password="hunter2",
            max_player_count=5,
            user_selected_region="EU",
            use_direct_connection=True,
            direct_connection_server_port=28050,
        ),
        NOW,
    )

    persistent = written(paths)
    assert persistent == description.persistent
    assert persistent["ServerName"] == "Atlantis"
    assert persistent["IsPasswordProtected"] is True
    assert persistent["Password"] == "hunter2"
    assert persistent["MaxPlayerCount"] == 5
    assert persistent["UserSelectedRegion"] == "EU"
    assert persistent["InviteCode"] == ""
    assert persistent["WorldIslandId"] == ""
    assert persistent["CanLaunchMultipleServerInstances"] is False
    assert re.fullmatch(r"[0-9A-F]{32}", persistent["PersistentServerId"])
    assert (
        paths.persistent_server_id_file.read_text() == persistent["PersistentServerId"]
    )
    assert description.direct_connection_port == 28050
    # The file holds the password.
    assert stat.S_IMODE(paths.server_description.stat().st_mode) == 0o600


def test_values_written_by_the_server_are_kept(paths: ServerPaths) -> None:
    """InviteCode and DeploymentId from the server survive when not configured."""
    data = json.loads(ASSET.read_text(encoding="utf-8"))
    data[PERSISTENT]["InviteCode"] = "d6221bb7"
    data[PERSISTENT]["MaxPlayerCount"] = 7
    data[PERSISTENT]["SomeNewKey"] = "kept"
    paths.server_description.write_text(json.dumps(data), encoding="utf-8")

    configure(paths, ServerConfig(), NOW)

    document = json.loads(paths.server_description.read_text(encoding="utf-8"))
    assert document["DeploymentId"] == data["DeploymentId"]
    assert document[PERSISTENT]["InviteCode"] == "d6221bb7"
    assert document[PERSISTENT]["MaxPlayerCount"] == 7
    assert document[PERSISTENT]["SomeNewKey"] == "kept"


def test_configured_invite_code_wins(paths: ServerPaths) -> None:
    """A configured invite code replaces the one in the file."""
    configure(paths, ServerConfig(), NOW)
    configure(paths, ServerConfig(invite_code="myserver1"), NOW)
    assert written(paths)["InviteCode"] == "myserver1"


def test_password_removed(paths: ServerPaths) -> None:
    """Without PASSWORD the server is not password protected any more."""
    configure(paths, ServerConfig(password="hunter2"), NOW)
    configure(paths, ServerConfig(), NOW)
    assert written(paths)["IsPasswordProtected"] is False
    assert written(paths)["Password"] == ""


def test_server_id_stays(paths: ServerPaths) -> None:
    """The server ID never changes, also when the description is lost."""
    configure(paths, ServerConfig(), NOW)
    server_id = written(paths)["PersistentServerId"]
    paths.server_description.unlink()

    configure(paths, ServerConfig(), NOW)

    assert written(paths)["PersistentServerId"] == server_id


def test_server_id_from_older_volume(paths: ServerPaths) -> None:
    """Volumes of earlier image versions only have the persistent_server_id file."""
    paths.persistent_server_id_file.write_text("1B80182E460F727CEA080C8EEBB1EA0A\n")
    configure(paths, ServerConfig(), NOW)
    assert written(paths)["PersistentServerId"] == "1B80182E460F727CEA080C8EEBB1EA0A"


def test_server_id_file_override(paths: ServerPaths, tmp_path: Path) -> None:
    """PERSISTENT_SERVER_ID_FILE moves the ID file."""
    id_file = tmp_path / "elsewhere" / "id"
    configure(paths, ServerConfig(persistent_server_id_file=id_file), NOW)
    assert id_file.read_text() == written(paths)["PersistentServerId"]


@pytest.mark.parametrize("content", ["", "\n"])
def test_empty_server_id_file(tmp_path: Path, content: str) -> None:
    """An empty ID file (an interrupted write) does not give an empty ID."""
    id_file = tmp_path / "persistent_server_id"
    id_file.write_text(content)
    server_id = resolve_persistent_server_id(id_file, "")
    assert re.fullmatch(r"[0-9A-F]{32}", server_id)
    assert id_file.read_text() == server_id


def test_damaged_description_is_moved_aside(paths: ServerPaths) -> None:
    """A damaged file does not keep the server down; it is kept for inspection."""
    paths.server_description.write_text('{"Version": 1, "ServerDesc', encoding="utf-8")

    configure(paths, ServerConfig(server_name="Atlantis"), NOW)

    assert written(paths)["ServerName"] == "Atlantis"
    broken = paths.saved_dir / "ServerDescription.json.invalid-20261218T130000Z"
    assert broken.read_text(encoding="utf-8") == '{"Version": 1, "ServerDesc'


def test_direct_connection_needs_a_port(paths: ServerPaths) -> None:
    """Direct connection without a port cannot work."""
    with pytest.raises(ConfigError, match="DIRECT_CONNECTION_SERVER_PORT"):
        configure(paths, ServerConfig(use_direct_connection=True), NOW)


def test_world_created_by_the_server_is_pinned(paths: ServerPaths) -> None:
    """The server writes the ID of the world it created; the next start pins it."""
    configure(paths, ServerConfig(), NOW)
    # What the server does on its first start:
    add_world(paths, WORLD_A)
    data = json.loads(paths.server_description.read_text(encoding="utf-8"))
    data[PERSISTENT]["WorldIslandId"] = WORLD_A
    paths.server_description.write_text(json.dumps(data), encoding="utf-8")
    add_world(paths, WORLD_B)  # an imported world

    configure(paths, ServerConfig(), NOW)

    assert written(paths)["WorldIslandId"] == WORLD_A
    assert paths.world_island_id_file.read_text() == WORLD_A


def test_switch_world(paths: ServerPaths) -> None:
    """WORLD_ISLAND_ID switches to another world and pins it."""
    add_world(paths, WORLD_A)
    add_world(paths, WORLD_B)
    paths.world_island_id_file.write_text(WORLD_A)

    configure(paths, ServerConfig(world_island_id=WORLD_B), NOW)
    assert written(paths)["WorldIslandId"] == WORLD_B

    # The variable removed: the server stays on the pinned world.
    configure(paths, ServerConfig(), NOW)
    assert written(paths)["WorldIslandId"] == WORLD_B


def test_worlds_deleted(paths: ServerPaths) -> None:
    """Without worlds and without a pin, the server creates a new world."""
    configure(paths, ServerConfig(), NOW)
    data = json.loads(paths.server_description.read_text(encoding="utf-8"))
    data[PERSISTENT]["WorldIslandId"] = WORLD_A
    paths.server_description.write_text(json.dumps(data), encoding="utf-8")

    configure(paths, ServerConfig(), NOW)

    assert written(paths)["WorldIslandId"] == ""


def test_find_worlds(paths: ServerPaths) -> None:
    """Only worlds with the backup the server loads count."""
    add_world(paths, WORLD_A)
    add_world(paths, WORLD_B, backup_only=True)
    worlds = paths.save_profile_dir / "RocksDB_v2_Backups" / "Worlds"
    (worlds / "file.zip").touch()
    # Left behind when the server deletes a world: it would create a new one.
    runtime_only = "C" * 32
    (paths.save_profile_dir / "RocksDB_v2" / "0.10.0" / "Worlds" / runtime_only).mkdir()
    # Only an older backup, a broken one, or one of another world.
    for world, name in [
        ("D" * 32, f"{'D' * 32}_0.10.0_2026.12.18-14.00.00.zip"),
        ("E" * 32, f"Broken-{'E' * 32}_0.10.0_Latest.zip"),
        ("F" * 32, f"{'A' * 32}_0.10.0_Latest.zip"),
    ]:
        (worlds / world).mkdir()
        (worlds / world / name).touch()

    assert find_worlds(paths.save_profile_dir) == [WORLD_A, WORLD_B]
    assert find_worlds(paths.saved_dir / "missing") == []


def test_find_worlds_legacy_layout(paths: ServerPaths) -> None:
    """Worlds up to 0.10.0.4 count while the server still migrates them."""
    legacy = paths.save_profile_dir / "RocksDB" / "0.10.0" / "Worlds" / WORLD_A
    legacy.mkdir(parents=True)
    assert find_worlds(paths.save_profile_dir) == [WORLD_A]

    # Once there are current backups, the server ignores the legacy saves.
    add_world(paths, WORLD_B, backup_only=True)
    assert find_worlds(paths.save_profile_dir) == [WORLD_B]


@pytest.mark.parametrize(
    ("requested", "pinned", "current", "worlds", "expected"),
    [
        (None, None, "", [], None),
        (None, None, "", [WORLD_A], WORLD_A),
        (None, None, WORLD_B, [WORLD_A, WORLD_B], WORLD_B),
        (None, WORLD_A, WORLD_B, [WORLD_A, WORLD_B], WORLD_A),
        (WORLD_B, WORLD_A, WORLD_A, [WORLD_A, WORLD_B], WORLD_B),
    ],
    ids=["none", "single", "current", "pinned-wins", "requested-wins"],
)
def test_resolve_world_island_id(
    tmp_path: Path,
    requested: str | None,
    pinned: str | None,
    current: str,
    worlds: list[str],
    expected: str | None,
) -> None:
    """The world is resolved in the documented order and pinned."""
    id_file = tmp_path / "world_island_id"
    if pinned:
        id_file.write_text(pinned)
    assert resolve_world_island_id(requested, id_file, current, worlds) == expected
    if expected:
        assert id_file.read_text() == expected


@pytest.mark.parametrize(
    ("requested", "pinned", "worlds", "message"),
    [
        (WORLD_B, None, [WORLD_A], "WORLD_ISLAND_ID .* does not exist"),
        (None, WORLD_B, [WORLD_A], "pinned world .* does not exist anymore"),
        (None, None, [WORLD_A, WORLD_B], "several worlds"),
    ],
)
def test_resolve_world_island_id_errors(
    tmp_path: Path,
    requested: str | None,
    pinned: str | None,
    worlds: list[str],
    message: str,
) -> None:
    """Ambiguous or missing worlds stop the start with a clear message."""
    id_file = tmp_path / "world_island_id"
    if pinned:
        id_file.write_text(pinned)
    with pytest.raises(ConfigError, match=message):
        resolve_world_island_id(requested, id_file, "", worlds)
