"""Server configuration from environment variables.

Every setting is an environment variable, so the image works the same with docker,
podman compose and Kubernetes. The Helm chart passes them in files with shell
syntax (``NAME='value'``), named by ``CONFIG_FILE_PATH`` and ``SECRET_FILE_PATH``.

The server settings keep the names of earlier image versions (``SERVER_NAME``,
``PASSWORD``, ...). Settings of the supervisor itself start with ``WINDROSE_``.

Values that earlier image versions passed on to the server unchecked only cause a
warning: ``latest`` updates automatically, and a stricter check must not take a
running server down. Values that cannot work at all (malformed numbers and ports,
broken environment files) stop the container.
"""

from __future__ import annotations

import logging
import re
import shlex
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

ENV_FILE_VARIABLES = ("CONFIG_FILE_PATH", "SECRET_FILE_PATH")
REGIONS = ("SEA", "CIS", "EU")
TRUE_VALUES = ("1", "true", "yes", "on")
FALSE_VALUES = ("0", "false", "no", "off")

_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_INTEGER = re.compile(r"-?[0-9]+")
_INVITE_CODE = re.compile(r"[0-9A-Za-z]{6,}")

logger = logging.getLogger("windrose_server")


class ConfigError(ValueError):
    """An environment variable or an environment file has an invalid value."""


def parse_env_file(path: Path) -> dict[str, str]:
    r"""Parse a file of ``NAME=value`` lines with shell quoting rules.

    This replaces ``source`` in the former shell entrypoint: quotes and escapes work
    as in the shell (``PASSWORD='it'\\''s'``), but nothing is expanded or executed.
    Empty lines, comment lines and a leading ``export`` are allowed. Errors never
    show the line, as it may hold the password.
    """
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as error:
        raise ConfigError(f"cannot read {path}: {error.strerror}") from error
    values: dict[str, str] = {}
    for number, line in enumerate(text.splitlines(), start=1):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        try:
            tokens = shlex.split(line)
        except ValueError as error:
            raise ConfigError(f"{path}, line {number}: {error}") from error
        if tokens and tokens[0] == "export":
            tokens = tokens[1:]
        name, separator, value = tokens[0].partition("=") if tokens else ("", "", "")
        if len(tokens) != 1 or not separator or not _NAME.fullmatch(name):
            raise ConfigError(
                f"{path}, line {number}: expected NAME=value, "
                "quote values with spaces or special characters"
            )
        values[name] = value
    return values


def load_environment(env: Mapping[str, str]) -> dict[str, str]:
    """Merge the environment with the Helm chart's environment files.

    The files are named by ``CONFIG_FILE_PATH`` and ``SECRET_FILE_PATH``.

    Values from the files win, as they did when the shell entrypoint sourced them.
    """
    merged = dict(env)
    for variable in ENV_FILE_VARIABLES:
        file_name = env.get(variable, "")
        if not file_name:
            continue
        path = Path(file_name)
        if not path.is_file():
            raise ConfigError(f"{variable} is set, but {file_name} does not exist")
        merged.update(parse_env_file(path))
    return merged


def read_secret(env: Mapping[str, str], name: str) -> str:
    """Return ``name``, or the content of the file named by ``<name>_FILE``.

    ``_FILE`` serves podman/docker secrets and Kubernetes Secret volumes. A trailing
    line break in the file is dropped.
    """
    value = env.get(name, "")
    file_name = env.get(f"{name}_FILE", "")
    if not file_name:
        return value
    if value:
        raise ConfigError(f"set either {name} or {name}_FILE, not both")
    try:
        return Path(file_name).read_text(encoding="utf-8").rstrip("\r\n")
    except OSError as error:
        raise ConfigError(
            f"{name}_FILE: cannot read {file_name}: {error.strerror}"
        ) from error


def parse_optional_str(env: Mapping[str, str], name: str) -> str | None:
    """Return the value, ``None`` if the variable is unset."""
    return env.get(name)


def parse_optional_int(
    env: Mapping[str, str], name: str, minimum: int, maximum: int
) -> int | None:
    """Parse an integer and check its range; unset or empty is ``None``."""
    raw = env.get(name, "").strip()
    if raw == "":
        return None
    if not _INTEGER.fullmatch(raw) or not minimum <= int(raw) <= maximum:
        raise ConfigError(
            f"{name} must be an integer from {minimum} to {maximum}, got '{raw}'"
        )
    return int(raw)


def parse_int(
    env: Mapping[str, str], name: str, default: int, minimum: int, maximum: int
) -> int:
    """Parse an integer with a default; unset or empty is the default."""
    value = parse_optional_int(env, name, minimum, maximum)
    return default if value is None else value


def parse_optional_bool(env: Mapping[str, str], name: str) -> bool | None:
    """Parse ``true``/``false`` (also ``1``/``0``, ``yes``/``no``, ``on``/``off``).

    Unset or empty is ``None``. Anything else counts as ``false``, as in earlier
    image versions, with a warning.
    """
    raw = env.get(name, "").strip().lower()
    if raw == "":
        return None
    if raw in TRUE_VALUES:
        return True
    if raw not in FALSE_VALUES:
        logger.warning(
            "WARNING: %s should be true or false, got '%s': using false",
            name,
            env[name],
        )
    return False


def parse_bool(env: Mapping[str, str], name: str, default: bool) -> bool:
    """Parse a boolean with a default; unset or empty is the default."""
    value = parse_optional_bool(env, name)
    return default if value is None else value


@dataclass(frozen=True, kw_only=True)
class ServerConfig:
    """Settings of one Windrose dedicated server.

    ``None`` means "not configured": the value already in ``ServerDescription.json``
    stays as it is.
    """

    server_name: str | None = None
    password: str = field(default="", repr=False)
    invite_code: str | None = None
    max_player_count: int | None = None
    user_selected_region: str | None = None
    p2p_proxy_address: str | None = None
    use_direct_connection: bool | None = None
    direct_connection_server_address: str | None = None
    direct_connection_server_port: int | None = None
    direct_connection_proxy_address: str | None = None
    auto_load_latest_backup_if_has_broken: bool | None = None
    world_island_id: str | None = None
    persistent_server_id_file: Path | None = None
    world_island_id_file: Path | None = None
    shutdown_timeout: int = 60
    log_to_stdout: bool = True
    log_keep: int = 10
    extra_args: tuple[str, ...] = ()

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> ServerConfig:
        """Build and validate the configuration from environment variables."""
        # An empty INVITE_CODE counts as unset: the server then generates a code,
        # and it is kept in the persisted ServerDescription.json.
        invite_code = env.get("INVITE_CODE", "").strip() or None
        if invite_code is not None and not _INVITE_CODE.fullmatch(invite_code):
            logger.warning(
                "WARNING: INVITE_CODE should have at least 6 characters, only 0-9, "
                "a-z and A-Z: the server may reject it"
            )

        region = parse_optional_str(env, "USER_SELECTED_REGION")
        if region is not None:
            region = region.strip()
            if region.upper() in REGIONS:
                region = region.upper()
            elif region:
                logger.warning(
                    "WARNING: USER_SELECTED_REGION should be empty (automatic) or one "
                    "of %s, got '%s'",
                    ", ".join(REGIONS),
                    region,
                )

        # Checked against the worlds on the volume before the server starts.
        world_island_id = env.get("WORLD_ISLAND_ID", "").strip() or None

        try:
            extra_args = tuple(shlex.split(env.get("WINDROSE_EXTRA_ARGS", "")))
        except ValueError as error:
            raise ConfigError(f"WINDROSE_EXTRA_ARGS: {error}") from error

        def optional_path(name: str) -> Path | None:
            value = env.get(name, "")
            return Path(value) if value else None

        return cls(
            server_name=parse_optional_str(env, "SERVER_NAME"),
            password=read_secret(env, "PASSWORD"),
            invite_code=invite_code,
            max_player_count=parse_optional_int(env, "MAX_PLAYER_COUNT", 1, 1000),
            user_selected_region=region,
            p2p_proxy_address=parse_optional_str(env, "P2P_PROXY_ADDRESS"),
            use_direct_connection=parse_optional_bool(env, "USE_DIRECT_CONNECTION"),
            direct_connection_server_address=parse_optional_str(
                env, "DIRECT_CONNECTION_SERVER_ADDRESS"
            ),
            direct_connection_server_port=parse_optional_int(
                env, "DIRECT_CONNECTION_SERVER_PORT", 1, 65535
            ),
            direct_connection_proxy_address=parse_optional_str(
                env, "DIRECT_CONNECTION_PROXY_ADDRESS"
            ),
            auto_load_latest_backup_if_has_broken=parse_optional_bool(
                env, "AUTO_LOAD_LATEST_BACKUP_IF_HAS_BROKEN"
            ),
            world_island_id=world_island_id,
            persistent_server_id_file=optional_path("PERSISTENT_SERVER_ID_FILE"),
            world_island_id_file=optional_path("WORLD_ISLAND_ID_FILE"),
            shutdown_timeout=parse_int(env, "WINDROSE_SHUTDOWN_TIMEOUT", 60, 1, 3600),
            log_to_stdout=parse_bool(env, "WINDROSE_LOG_TO_STDOUT", True),
            log_keep=parse_int(env, "WINDROSE_LOG_KEEP", 10, 0, 10000),
            extra_args=extra_args,
        )
