# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this repo is

Docker image and Helm chart for running the Windrose dedicated game server (Steam app 4129620) with the native Linux binaries from the official `windroseserver/windroseserver` image. Deliverables:

- `build/` — Containerfile plus a Python CLI that builds the image with Podman (via python_on_whales) and publishes it to Docker Hub (`pfeiffermax/windrose-dedicated-server`)
- `src/windrose_server/` — the container's Python supervisor (entrypoint `windrose-server`), health check (`windrose-healthcheck`) and save import (`windrose-import`), installed into the image as a virtualenv
- `charts/windrose/` — Helm chart for Kubernetes deployments
- `examples/docker-compose/` — docker compose example with an update script

## Commands

Python tooling uses uv (Python >= 3.13):

```shell
uv sync

# Run the fast unit tests (tests marked "slow" are deselected by default)
uv run pytest

# Run the slow tests: image build/push to a throwaway local registry plus
# container persistence checks (requires only Podman; slow — the build
# downloads the game server via steamcmd). The build targets linux/amd64;
# on a non-amd64 machine the tests automatically pick the first Podman
# system connection with an amd64 host for build, registry, and test
# containers. Set PODMAN_CONNECTION to pick a connection explicitly.
uv run pytest -m slow

# Run a single test (add -m slow for tests in slow-marked modules, otherwise
# the default addopts deselect them)
uv run pytest tests/test_utils.py::test_create_tag

# Coverage as in CI (fast and slow tests run in separate parallel workflows,
# each uploading its own report to Codecov; the slow workflow adds -m slow)
uv run pytest --cov build --cov windrose_server --cov-report=xml

# Lint/format (ruff via pre-commit, same as the code-quality CI job)
uv run pre-commit run -a

# Helm chart
helm lint charts/windrose
helm template charts/windrose
```

Ruff is configured in `pyproject.toml` (`src = ["build", "src", "tests"]`, pydocstyle pep257 convention; `charts/` and `examples/` excluded). `pre-commit run -a` only sees files tracked by git: run `uvx ruff format`/`uvx ruff check` on new files too.

`pyproject.toml` defines the package `windrose_server` (uv_build, `src/` layout) with **no runtime dependencies**: the image only has Debian's `python3`, so the supervisor must stay stdlib-only. The publish CLI's dependencies are in the `publish` dependency group (included in `dev`); the publish workflow syncs with `--no-dev --group publish`.

## Release automation

Repo releases are automated with release-please (`.github/workflows/release.yaml`, config in `release-please-config.json` / `.release-please-manifest.json`): it runs on push to `main`, collects conventional commits (chart commits under `charts/` are excluded), and maintains a release PR that bumps `pyproject.toml`, updates `CHANGELOG.md`, and tags releases as plain `X.Y.Z` (no `v` prefix). **Commits to `main` must follow conventional commits** (`feat:`, `fix:`, …) to show up in releases.

Docker image and Helm chart releases are separate processes driven independently:

- `.github/workflows/publish.yaml` runs nightly and calls `docker-image.yaml`, which runs `uv run python -m build.publish`. That CLI resolves the build tag (e.g. `0.10.0.9.32-22d39a16`) and digest that `windroseserver/windroseserver:latest` points to (`build/utils.py:get_official_image`), and if no image with that tag exists on Docker Hub yet, builds the image with Podman from exactly that digest and pushes it tagged with the build tag and `latest`. `publish-manual.yaml` (workflow_dispatch) forces a build via the `--publish-manually` flag.
- The Helm chart is published by chart-releaser on push to `main` when `charts/**` changes (`helm-release.yaml`). **Bump `version` in `charts/windrose/Chart.yaml` for any chart change**, or the release job will fail on the existing version.

## Docker image architecture

`build/Containerfile` (the file used by the publish CLI; build context is the **repo root**, filtered by the root `.containerignore` to `pyproject.toml`, `uv.lock`, `README.md` and `src/windrose_server/*.py`) has three stages:

1. `python-build` (`ghcr.io/astral-sh/uv`, trixie): `uv sync --locked --no-dev --no-editable` into `/opt/venv`. Must be the same Debian release as the runtime image (the venv links to `/usr/bin/python3`).
2. `server-files` (`WINDROSE_SERVER_IMAGE`, default `docker.io/windroseserver/windroseserver:latest`; the publish CLI pins `<tag>@<digest>` of the build it tags): deletes the 1.7 GB `.debug` file, start scripts and manifests, and replaces `R5/ServerDescription.json` and `R5/.sentry-native` with symlinks to `Saved/ServerDescription.json` (on the volume) and `/tmp/windrose-sentry-native`.
3. Runtime (`debian:trixie-slim`, digest-pinned): `python3`, `tini`, `ca-certificates`, `libcurl4`, `netcat-traditional` (only for the nc probes of chart <= 1.4.0). Server files are **root-owned and read-only**; the server writes only to `/srv/windrose/R5/Saved` (VOLUME, owned by `windrose`, UID/GID 10001) and `/tmp`. Entrypoint: `tini -- windrose-server`. Works with a read-only root file system (verified); the engine then logs a few harmless "create dir failed" warnings for `Engine/Saved`, `R5/Intermediate` and `~/.config/Epic`.

`build/Containerfile.wine` and `build/scripts/` (`start.sh`, `update_server_description.py`, `ServerDescription.json`) are the legacy Wine-based build, kept for reference only and not used by the build tooling; `tests/test_update_server_description.py` still covers that script.

Facts about the official image and server (reverse engineered 2026-12-18, build `0.10.0.9.32-22d39a16`):
- Ubuntu 22.04, user `ue_user` (UID 1000, in group `sudo`), `CMD ./WindroseServer.sh`, which runs `R5/Binaries/Linux/WindroseServer-Linux-Shipping R5`. UE 5.6.1, no admin/RCON channel.
- The server reads and writes `R5/ServerDescription.json` (in place, so a symlink works). Missing fields and `DeploymentId` are filled in by the server. It creates a world on first start and writes its ID to `WorldIslandId`.
- Saves (`SaveWorkflow.md` and `DedicatedServer.md` ship in the server files; client and server use the same format): runtime database `R5/Saved/SaveProfiles/Default/RocksDB_v2/<x.y.z>/Worlds/<id>`, backups `RocksDB_v2_Backups/Worlds/<id>/<id>_<x.y.z>_Latest.zip` (no version folder at that level; autosave every 60 s for changed data). The zip is a RocksDB BackupEngine checkpoint (`Checkpoint/meta/<n>` lists the files) plus `AdditionalRecordFiles/WorldDescription.json` (`islandId`, `WorldName`). Tested 2026-12-18:
  - on every start the server restores `RocksDB_v2` from `_Latest.zip`, so the backup folder alone is a complete world. A `RocksDB_v2` folder without the zip is ignored (new world)
  - an older-version zip is upgraded (`Update required`); a zip whose name carries a **newer** version than the server's is deleted with the world (`Invalid version for Island Record`)
  - legacy `RocksDB/<x.y.z>/Worlds/<id>` (≤ 0.10.0.4) is migrated once to a `_Latest.zip` (`Make backup of legacy doc V1`)
  - the server stores no player characters: they stay in the players' client profiles
- **SIGTERM is a graceful stop**: `SaveBackupsSync`, then `Log file closed`, exit code 143 — sometimes a segfault (139) during teardown *after* the log is closed. Shutdown takes about 1 s.
- Stdout carries the log but block-buffered (the end gets lost); `-LOG=<name>` writes `R5/Saved/Logs/<name>` reliably.
- The server logs `ServerDescription.json` **including the plaintext password** whenever it saves it.
- Readiness: log line `Server. Change state LoadedIslandData => WaitingForFirstAccount` (on every start). With direct connection it listens on the port with TCP (gRPC, `::`) and UDP (`0.0.0.0`).
- It starts a Sentry `crashpad_handler` (crash reports to `sentry.windrose.support`) that is orphaned to PID 1, hence tini.

Supervisor (`src/windrose_server/supervisor.py`):
1. Reads the environment, merged with the Helm chart's `CONFIG_FILE_PATH`/`SECRET_FILE_PATH` files (parsed with `shlex`, never executed; file values win). Test/debug overrides `WINDROSE_SERVER_DIR`, `WINDROSE_LAUNCHER`, `WINDROSE_RUNTIME_DIR` come only from the process environment. Values earlier images passed on unchecked (invite code, region, unknown booleans → false) only warn, because `latest` updates running servers automatically; values that cannot work (bad numbers/ports, broken env files) and an unwritable volume exit 64.
2. Writes `R5/Saved/ServerDescription.json` (mode 0600; `server_description.py`): loads the persisted file, applies set variables (unset ones keep the file's value; empty `INVITE_CODE` counts as unset), keeps `PersistentServerId` stable via `Saved/persistent_server_id`, and pins the world: `WORLD_ISLAND_ID` → `Saved/world_island_id` → `WorldIslandId` in the file → the single world → none (server creates one). Only worlds the server can load count (`find_worlds`): a `RocksDB_v2_Backups/Worlds/<id>` with a `<id>_<x.y.z>_Latest.zip`, or, while there are none, legacy `RocksDB/*/Worlds/<id>` (the server migrates those only then). A runtime `RocksDB_v2/*/Worlds/<id>` alone does not count: the server ignores it, and it is left behind when the server deletes a world. Before that it applies a world staged by `windrose-import` (below).
3. Starts the server in its own session with `-LOG=R5-<UTC timestamp>.log` and `WINDROSE_EXTRA_ARGS`, without `PASSWORD`/`PASSWORD_FILE` in its environment; always discards the server's own stdout (block-buffered, plaintext password) and follows the log file to stdout with the password redacted (`WINDROSE_LOG_TO_STDOUT`), and deletes old logs (`WINDROSE_LOG_KEEP`).
4. Writes `/tmp/windrose-server.json` (PID, ready, direct port) for `windrose-healthcheck`, which also checks `/proc/net/{tcp,udp}{,6}` for the port, and succeeds while `/tmp/windrose-stopping` exists.
5. Writes `/tmp/windrose-supervisor.pid` for `windrose-import --restart`.
6. On SIGTERM/SIGINT: SIGTERM to the server, SIGKILL to its process group after `WINDROSE_SHUTDOWN_TIMEOUT` (default 60). Exit 65 if the server logged a failed `SaveBackupsSync` after a requested stop, 0 if the stop was requested and the log was closed (or the server exited 0), 137 if killed, otherwise the server's status.

Save import (`src/windrose_server/save_import.py`, console script `windrose-import`, modelled on the Bellwright image's `bellwright-import`): stages a `<id>_<x.y.z>_Latest.zip` (the version is only in the name: `--name` for stdin) or a zip of world folders (`--world` picks one) in `R5/Saved/Import/pending.zip` + `pending.json` under an `flock`, after checking the checkpoint files, `WorldDescription.json` and that the version is not newer than the server's (`WINDROSE_SERVER_VERSION`, baked into the image from the build arg, else the newest `RocksDB_v2/<x.y.z>` on the volume; from a folder zip the newest loadable version is taken). The upload is limited to 512 MiB and stops if less than 512 MiB would stay free on the volume the running server saves to. The supervisor applies it before configuring: zips the world's existing `RocksDB_v2_Backups/Worlds/<id>` and `RocksDB_v2/*/Worlds/<id>` to `R5/Saved/Backups/BeforeImport-<UTC>.zip` (keeps 3), renames the backup folder to `Import/replaced-<id>`, moves the archive into a new one and pins the world (`WORLD_ISLAND_ID_FILE` if set), undoing the swap if that fails, then deletes the replaced and runtime folders. An install interrupted by a kill is completed or undone at the next start (`_recover`: `replaced-<id>` is put back unless the world has its `_Latest.zip`; `pending.json` without `pending.zip` means the archive is in place and only the pin is missing). On failure it moves the archive to `Import/failed-<UTC>.zip` and exits 64 once. `--restart` sends SIGTERM to the supervisor (exit 0, so compose needs `restart: unless-stopped`), `--cancel` discards, `--sha256` guards against truncated uploads.

## Helm chart architecture

The chart runs **multiple server instances from one StatefulSet**: `replicas` equals `len .Values.instances`. Per-instance wiring is keyed on the pod name (`<fullname>-<index>`):

- The ConfigMap and Secret each contain one entry per instance named after the pod; the StatefulSet mounts them and sets `CONFIG_FILE_PATH`/`SECRET_FILE_PATH` to `/srv/windrose/config/$(POD_NAME)` and `/srv/windrose/secret/$(POD_NAME)`, which the supervisor parses.
- Each instance gets its own LoadBalancer Service selecting on `statefulset.kubernetes.io/pod-name`, plus a shared headless Service for the StatefulSet.
- `windroseDedicatedServer.existingSecret` suppresses Secret creation and uses the named secret instead.
- The chart hardcodes `USE_DIRECT_CONNECTION=true` in the ConfigMap: the ICE/P2P mode uses dynamic ports, which is incompatible with Kubernetes networking.
- Startup/liveness probes exec `probeCommand` (default `windrose-healthcheck`, which needs an image with the supervisor; older tags can set the 1.4.0 `nc` probe), with `timeoutSeconds: 5` because it starts Python; world generation can be slow, hence the high startup `failureThreshold`.
- `readOnlyRootFilesystem: true` with an in-memory `emptyDir` on `/tmp`; `terminationGracePeriodSeconds` is `windroseDedicatedServer.shutdownTimeout` + 30, and the timeout is passed as `WINDROSE_SHUTDOWN_TIMEOUT`.

## Tests

Tests live in `tests/` and exercise the build tooling, not the game server. Slow tests are marked `slow` and deselected by default (`addopts = "-m 'not slow'"` in `pyproject.toml`); the image is built **once per session** by the session-scoped `published_image` fixture in `conftest.py` and shared by all slow tests:

- `test_image_build.py` (slow) asserts the image was pushed to a throwaway local registry with the `build-<buildid>` and `latest` tags. Everything runs with Podman (the registry is a `registry:2` container started by the session-scoped `registry` fixture, no Docker needed) and takes significant time/disk. Podman on the build host must trust the registry address as an insecure registry (see `test-image-build.yaml` for CI; on macOS that means inside the Podman machine or on the remote build host, plus the local client config in `~/.config/containers/registries.conf.d/` for `podman login`). The `podman_connection` fixture selects the Podman system connection used for build, registry, and test containers: `PODMAN_CONNECTION` if set, otherwise the default host when it is amd64, otherwise the first connection with an amd64 host (steamcmd in the install stage is a 32-bit x86 binary that cannot be emulated on arm64). With a remote connection the registry is addressed via the connection's host instead of `localhost:5000`.
- `test_container.py` (slow) runs the real server from the built image (read-only root file system, direct connection, a password; needs internet for the connection service): waits for `windrose-healthcheck`, checks that the password is not in the log, that server ID, invite code and world survive a restart, and that `podman stop` exits 0 after the save. `test_import_world` exports a world's `_Latest.zip` from a second server and imports it through standard input with `--restart`; after the next start the server runs that world.
- `test_publish.py` unit-tests the publish CLI with mocks. `test_update_server_description.py` covers the legacy Wine build's script.
- Supervisor tests (`test_supervisor.py`, `test_config.py`, `test_server_description.py`, `test_logfollow.py`, `test_health.py`, `test_save_import.py`, which builds archives in the server's backup layout) need neither the game nor a container: `tests/fake_server.py` stands in for the server binary (log file, ready line, password in the log, world creation, SIGTERM → save, `Log file closed`, exit 143; `FAKE_*` knobs for crashes, exit codes, failed saves and ignoring SIGTERM).
