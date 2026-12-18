"""Tests for the configuration from environment variables."""

import logging
from pathlib import Path

import pytest

from windrose_server.config import (
    ConfigError,
    ServerConfig,
    load_environment,
    parse_env_file,
    parse_optional_bool,
    read_secret,
)


def test_defaults() -> None:
    """Without variables nothing is configured: the description keeps its values."""
    config = ServerConfig.from_env({})
    assert config == ServerConfig()
    assert config.server_name is None
    assert config.password == ""
    assert config.shutdown_timeout == 60
    assert config.log_to_stdout is True


def test_all_server_settings() -> None:
    """All variables of earlier image versions keep working."""
    config = ServerConfig.from_env(
        {
            "SERVER_NAME": "Atlantis",
            "PASSWORD": "hunter2",
            "INVITE_CODE": "abc123XYZ",
            "MAX_PLAYER_COUNT": "5",
            "USER_SELECTED_REGION": "eu",
            "P2P_PROXY_ADDRESS": "127.0.0.1",
            "USE_DIRECT_CONNECTION": "true",
            "DIRECT_CONNECTION_SERVER_ADDRESS": "",
            "DIRECT_CONNECTION_SERVER_PORT": "28050",
            "DIRECT_CONNECTION_PROXY_ADDRESS": "0.0.0.0",
            "AUTO_LOAD_LATEST_BACKUP_IF_HAS_BROKEN": "false",
            "WORLD_ISLAND_ID": "1EDB437B925C493C86998DADB3D5CA90",
            "PERSISTENT_SERVER_ID_FILE": "/data/id",
            "WINDROSE_SHUTDOWN_TIMEOUT": "120",
            "WINDROSE_LOG_TO_STDOUT": "false",
            "WINDROSE_LOG_KEEP": "0",
            "WINDROSE_EXTRA_ARGS": "-FORCELOGFLUSH '-ini:Engine:[Core.Log]:Global=Log'",
        }
    )
    assert config.server_name == "Atlantis"
    assert config.password == "hunter2"
    assert config.invite_code == "abc123XYZ"
    assert config.max_player_count == 5
    assert config.user_selected_region == "EU"
    assert config.use_direct_connection is True
    assert config.direct_connection_server_address == ""
    assert config.direct_connection_server_port == 28050
    assert config.auto_load_latest_backup_if_has_broken is False
    assert config.world_island_id == "1EDB437B925C493C86998DADB3D5CA90"
    assert config.persistent_server_id_file == Path("/data/id")
    assert config.shutdown_timeout == 120
    assert config.log_to_stdout is False
    assert config.log_keep == 0
    assert config.extra_args == ("-FORCELOGFLUSH", "-ini:Engine:[Core.Log]:Global=Log")


def test_password_not_in_repr() -> None:
    """The password must not show up in logs of the configuration."""
    assert "hunter2" not in repr(ServerConfig.from_env({"PASSWORD": "hunter2"}))


def test_empty_values_count_as_unset() -> None:
    """The Helm chart sets empty values for unset options."""
    config = ServerConfig.from_env(
        {
            "INVITE_CODE": "",
            "MAX_PLAYER_COUNT": "",
            "AUTO_LOAD_LATEST_BACKUP_IF_HAS_BROKEN": "",
            "WORLD_ISLAND_ID": "",
        }
    )
    assert config.invite_code is None
    assert config.max_player_count is None
    assert config.auto_load_latest_backup_if_has_broken is None
    assert config.world_island_id is None


def test_empty_region_means_automatic() -> None:
    """An empty region is a value of its own: automatic selection."""
    assert (
        ServerConfig.from_env({"USER_SELECTED_REGION": ""}).user_selected_region == ""
    )


@pytest.mark.parametrize(
    ("env", "message"),
    [
        ({"MAX_PLAYER_COUNT": "many"}, "MAX_PLAYER_COUNT must be an integer"),
        ({"MAX_PLAYER_COUNT": "0"}, "MAX_PLAYER_COUNT must be an integer from 1"),
        ({"DIRECT_CONNECTION_SERVER_PORT": "70000"}, "DIRECT_CONNECTION_SERVER_PORT"),
        ({"WINDROSE_SHUTDOWN_TIMEOUT": "0"}, "WINDROSE_SHUTDOWN_TIMEOUT"),
        ({"WINDROSE_EXTRA_ARGS": "'unclosed"}, "WINDROSE_EXTRA_ARGS"),
    ],
)
def test_invalid_values(env: dict[str, str], message: str) -> None:
    """Invalid values fail with a message naming the variable."""
    with pytest.raises(ConfigError, match=message):
        ServerConfig.from_env(env)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (None, None),
        ("", None),
        ("true", True),
        ("True", True),
        ("1", True),
        ("yes", True),
        ("on", True),
        ("false", False),
        ("FALSE", False),
        ("0", False),
        ("no", False),
        ("off", False),
    ],
)
def test_parse_optional_bool(value: str | None, expected: bool | None) -> None:
    """Booleans are parsed from strings; bool("false") would be True."""
    env = {} if value is None else {"FLAG": value}
    assert parse_optional_bool(env, "FLAG") is expected


def test_password_file(tmp_path: Path) -> None:
    """PASSWORD_FILE reads the password from a secret file, without the line break."""
    secret = tmp_path / "password"
    secret.write_text("hunter2\n", encoding="utf-8")
    assert read_secret({"PASSWORD_FILE": str(secret)}, "PASSWORD") == "hunter2"


def test_password_and_password_file(tmp_path: Path) -> None:
    """Only one of PASSWORD and PASSWORD_FILE may be set."""
    with pytest.raises(ConfigError, match="not both"):
        read_secret({"PASSWORD": "a", "PASSWORD_FILE": str(tmp_path)}, "PASSWORD")


def test_password_file_missing(tmp_path: Path) -> None:
    """A missing password file is a configuration error."""
    with pytest.raises(ConfigError, match="cannot read"):
        read_secret({"PASSWORD_FILE": str(tmp_path / "missing")}, "PASSWORD")


def test_parse_env_file(tmp_path: Path) -> None:
    """The Helm chart's files use shell syntax: quoting works, nothing is expanded."""
    env_file = tmp_path / "windrose-0"
    env_file.write_text(
        "# comment\n"
        "\n"
        "SERVER_NAME='Pirate'\\''s Cove'\n"
        "PASSWORD='$HOME `id` ; rm -rf /'\n"
        "export MAX_PLAYER_COUNT=5\n"
        'USER_SELECTED_REGION="EU"\n'
        "INVITE_CODE=''\n",
        encoding="utf-8",
    )
    assert parse_env_file(env_file) == {
        "SERVER_NAME": "Pirate's Cove",
        "PASSWORD": "$HOME `id` ; rm -rf /",
        "MAX_PLAYER_COUNT": "5",
        "USER_SELECTED_REGION": "EU",
        "INVITE_CODE": "",
    }


@pytest.mark.parametrize(
    "line", ["PASSWORD=two words", "not an assignment", "1NAME=x", "PASSWORD='unclosed"]
)
def test_parse_env_file_invalid(tmp_path: Path, line: str) -> None:
    """Invalid lines fail without repeating the line: it may hold the password."""
    env_file = tmp_path / "windrose-0"
    env_file.write_text(f"{line}\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="line 1") as error:
        parse_env_file(env_file)
    assert "words" not in str(error.value)


def test_load_environment_files_override(tmp_path: Path) -> None:
    """Values from CONFIG_FILE_PATH and SECRET_FILE_PATH win over the environment."""
    config_file = tmp_path / "config"
    config_file.write_text("SERVER_NAME='From file'\n", encoding="utf-8")
    secret_file = tmp_path / "secret"
    secret_file.write_text("PASSWORD='hunter2'\n", encoding="utf-8")

    env = load_environment(
        {
            "SERVER_NAME": "From env",
            "MAX_PLAYER_COUNT": "3",
            "CONFIG_FILE_PATH": str(config_file),
            "SECRET_FILE_PATH": str(secret_file),
        }
    )

    assert env["SERVER_NAME"] == "From file"
    assert env["PASSWORD"] == "hunter2"
    assert env["MAX_PLAYER_COUNT"] == "3"


def test_load_environment_missing_file(tmp_path: Path) -> None:
    """A configured but missing file is an error, as with the shell entrypoint."""
    with pytest.raises(ConfigError, match="CONFIG_FILE_PATH is set"):
        load_environment({"CONFIG_FILE_PATH": str(tmp_path / "missing")})


@pytest.mark.parametrize(
    ("env", "field", "expected", "warning"),
    [
        ({"INVITE_CODE": "abc"}, "invite_code", "abc", "INVITE_CODE should have"),
        (
            {"INVITE_CODE": "abc-123"},
            "invite_code",
            "abc-123",
            "INVITE_CODE should have",
        ),
        (
            {"USER_SELECTED_REGION": "NA"},
            "user_selected_region",
            "NA",
            "USER_SELECTED_REGION should be empty",
        ),
        (
            {"USE_DIRECT_CONNECTION": "ja"},
            "use_direct_connection",
            False,
            "USE_DIRECT_CONNECTION should be true or false",
        ),
    ],
)
def test_values_of_earlier_versions_only_warn(
    env: dict[str, str],
    field: str,
    expected: object,
    warning: str,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Regression: values earlier images passed on must not stop a running server.

    ``latest`` updates automatically; such values are passed on as before (unknown
    booleans count as false, as before) with a warning.
    """
    # The supervisor's main() turns propagation off; caplog listens on the root.
    monkeypatch.setattr(logging.getLogger("windrose_server"), "propagate", True)
    config = ServerConfig.from_env(env)
    assert getattr(config, field) == expected
    assert warning in caplog.text


def test_world_island_id_is_passed_on() -> None:
    """WORLD_ISLAND_ID is checked against the worlds on the volume, not its format."""
    assert ServerConfig.from_env({"WORLD_ISLAND_ID": "my-world"}).world_island_id == (
        "my-world"
    )
