"""Tests running a container from the built image.

The native Linux server starts within a minute, so these tests run the real
server: they wait for ``windrose-healthcheck``, restart the container and stop it.
The server registers with the Windrose connection service, so they need internet
access.
"""

import json
import re
import time
from collections.abc import Generator
from typing import Any

import pytest
from python_on_whales import Container, DockerClient
from python_on_whales.exceptions import DockerException

from tests.conftest import PublishedImage

pytestmark = pytest.mark.slow

SERVER_DESCRIPTION_PATH: str = "/srv/windrose/R5/Saved/ServerDescription.json"
PERSISTENT_SERVER_ID_PATH: str = "/srv/windrose/R5/Saved/persistent_server_id"
WORLD_ISLAND_ID_PATH: str = "/srv/windrose/R5/Saved/world_island_id"
HEALTHY_TIMEOUT: float = 300.0
PASSWORD: str = "SeCrEtPw42"
PORT: int = 28050


@pytest.fixture()
def container(
    podman_client: DockerClient, published_image: PublishedImage
) -> Generator[Container, Any]:
    """Run a container from the built image with direct connection and a password.

    :param podman_client:
    :param published_image:
    :return:
    """
    container: Container = podman_client.container.run(
        published_image.image_reference_latest,
        detach=True,
        envs={
            "SERVER_NAME": "Test",
            "PASSWORD": PASSWORD,
            "USE_DIRECT_CONNECTION": "true",
            "DIRECT_CONNECTION_SERVER_PORT": str(PORT),
        },
        read_only=True,
    )
    yield container
    podman_client.container.remove(container, force=True, volumes=True)


def wait_until_healthy(podman_client: DockerClient, container: Container) -> None:
    """Wait until windrose-healthcheck succeeds in the container.

    :param podman_client:
    :param container:
    :return:
    """
    deadline: float = time.monotonic() + HEALTHY_TIMEOUT
    while time.monotonic() < deadline:
        try:
            podman_client.container.execute(container, ["windrose-healthcheck"])
            return
        except DockerException:
            time.sleep(2)
    pytest.fail(
        f"Container did not get healthy within {HEALTHY_TIMEOUT} seconds:\n"
        f"{podman_client.container.logs(container)}"
    )


def read_persistent(podman_client: DockerClient, container: Container) -> dict:
    """Read the persistent section of ServerDescription.json from the volume.

    :param podman_client:
    :param container:
    :return:
    """
    text = str(
        podman_client.container.execute(container, ["cat", SERVER_DESCRIPTION_PATH])
    )
    return json.loads(text)["ServerDescription_Persistent"]


def test_server_lifecycle(podman_client: DockerClient, container: Container) -> None:
    """Start, restart and stop the real server.

    - it gets healthy, listening on the direct connection port;
    - the password never shows up in the container log;
    - server ID, invite code and world survive a restart;
    - a stop is graceful: the server saves and the container exits with 0.

    :param podman_client:
    :param container:
    :return:
    """
    wait_until_healthy(podman_client, container)
    first = read_persistent(podman_client, container)

    assert re.fullmatch(r"[0-9A-F]{32}", first["PersistentServerId"])
    assert (
        str(
            podman_client.container.execute(
                container, ["cat", PERSISTENT_SERVER_ID_PATH]
            )
        ).strip()
        == first["PersistentServerId"]
    )
    assert first["InviteCode"]
    assert first["WorldIslandId"]
    assert first["IsPasswordProtected"] is True
    assert first["DirectConnectionServerPort"] == PORT
    logs: str = podman_client.container.logs(container)
    assert "[supervisor] Server is ready" in logs
    assert PASSWORD not in logs

    podman_client.container.restart(container, time=60)
    wait_until_healthy(podman_client, container)
    second = read_persistent(podman_client, container)

    for key in ("PersistentServerId", "InviteCode", "WorldIslandId"):
        assert second[key] == first[key]
    assert (
        str(
            podman_client.container.execute(container, ["cat", WORLD_ISLAND_ID_PATH])
        ).strip()
        == first["WorldIslandId"]
    )

    podman_client.container.stop(container, time=60)
    container.reload()
    logs = podman_client.container.logs(container)
    assert container.state.exit_code == 0, logs
    assert "SaveBackupsSync" in logs
    assert "the world was saved" in logs
