[![uv](https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/astral-sh/uv/main/assets/badge/v0.json)](https://github.com/astral-sh/uv)
[![Ruff](https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/astral-sh/ruff/main/assets/badge/v2.json)](https://github.com/astral-sh/ruff)
[![codecov](https://codecov.io/gh/max-pfeiffer/windrose-dedicated-server-docker-helm/graph/badge.svg?token=4xXsgY0nah)](https://codecov.io/gh/max-pfeiffer/windrose-dedicated-server-docker-helm)
[![Code Quality](https://github.com/max-pfeiffer/windrose-dedicated-server-docker-helm/actions/workflows/code-quality.yaml/badge.svg)](https://github.com/max-pfeiffer/windrose-dedicated-server-docker-helm/actions/workflows/code-quality.yaml)
[![Test Image Build](https://github.com/max-pfeiffer/windrose-dedicated-server-docker-helm/actions/workflows/test-image-build.yaml/badge.svg)](https://github.com/max-pfeiffer/windrose-dedicated-server-docker-helm/actions/workflows/test-image-build.yaml)
[![Publish Docker Image](https://github.com/max-pfeiffer/windrose-dedicated-server-docker-helm/actions/workflows/publish.yaml/badge.svg)](https://github.com/max-pfeiffer/windrose-dedicated-server-docker-helm/actions/workflows/publish.yaml)
[![Lint Helm Chart](https://github.com/max-pfeiffer/windrose-dedicated-server-docker-helm/actions/workflows/helm-lint.yaml/badge.svg)](https://github.com/max-pfeiffer/windrose-dedicated-server-docker-helm/actions/workflows/helm-lint.yaml)
[![Release Helm Charts](https://github.com/max-pfeiffer/windrose-dedicated-server-docker-helm/actions/workflows/helm-release.yaml/badge.svg)](https://github.com/max-pfeiffer/windrose-dedicated-server-docker-helm/actions/workflows/helm-release.yaml)
![Docker Image Size (latest semver)](https://img.shields.io/docker/image-size/pfeiffermax/windrose-dedicated-server?sort=semver)
![Docker Pulls](https://img.shields.io/docker/pulls/pfeiffermax/windrose-dedicated-server)

# Windrose Dedicated Server - Docker Image and Helm Chart
This Docker image provides a [Windrose](https://playwindrose.com/) dedicated game server.
You will find here also a [Helm Chart](https://helm.sh/) for running a Windrose dedicated server on
[Kubernetes container orchestration system](https://kubernetes.io/).
This Windrose dedicated server is run with **Linux native binaries** on Debian Trixie.

My automation checks the [Windrose official Image build](https://hub.docker.com/r/windroseserver/windroseserver) every
night. If a new Image was published by Kraken Express, a new Docker image will be built
with this new version. Just use the `latest` tag and you will always have an up-to-date Docker image. No need to
manually run any server updates and mess around with your Docker image. It's that simple. :smiley:

Have a look at the [docker compose example](examples/docker-compose/compose.yaml) and
[its documentation](examples/docker-compose#automated-server-updates).
There you can see how a server update can be automated with a simple script.
Also check out [my guide for setting up a Windrose dedicated server with Docker and Docker Compose](https://max-pfeiffer.github.io/a-guide-for-setting-up-a-windrose-dedicated-server-using-docker-and-docker-compose.html). 
I also did an [in-depth analysis of the official Windrose Docker image](https://max-pfeiffer.github.io/kraken-express-published-an-official-windrose-dedicated-server-docker-image.html).

Please keep in mind that the Windrose server is currently still in development as the game is in early access state.
During the last weeks I already encountered some breaking changes for instance the directory of the world saves changed.
So expect further breaking changes. I also have to say that the Windrose server is a weird thing to operate in a
container. It was just not made for doing this. I had to implement quite some tricks to get it going.
And I hope Kraken Express will improve the server so it can be run in a container in a good way.  

**Docker Hub:** https://hub.docker.com/r/pfeiffermax/windrose-dedicated-server

**GitHub Repository:** https://github.com/max-pfeiffer/windrose-dedicated-server-docker-helm

## IMPORTANT CHANGE SINCE V2.0.0 (5.7.2026, Image Tag 0.10.0.7.33-372c3516)
Kraken Express published an [official Docker Image with Linux binaries](https://hub.docker.com/r/windroseserver/windroseserver)
just recently. So my image is using these Linux binaries from now on. Let's hope Kraken Express updates this image when
they publish a new Game client via Steam. I declared that as a breaking change as this might break something depending
on your setup.

## Usage
### Configuration
You can configure the Windrose server with the following environment variables:
* `INVITE_CODE` - invite code to find your server. 0-9, a-z and A-Z symbols are allowed. Should contain at least 6 symbols. Case sensitive.
   If not set (or empty), the server generates one, and it is kept on the volume.
* `PASSWORD` - this is the password. `PASSWORD_FILE` can name a file holding it instead (Docker/Podman secrets).
* `SERVER_NAME` - name of your server. Helpful if invite codes look similar
* `MAX_PLAYER_COUNT` - maximum number of simultaneous players on your server.
* `USER_SELECTED_REGION` - specifies the region for the Connection Service. Supported options: SEA, CIS, EU
   (EU covers both EU & NA). If left empty, the server will automatically detect and select the optimal region based on
   latency. If desired region is specified (for example, EU), the server will use that region exclusively.
* `P2P_PROXY_ADDRESS` - IP Address for listening sockets.
* `USE_DIRECT_CONNECTION` - if true, the server will create sockets for direct connection with clients. If false, the server will use ICE protocol to establish P2P connection.
* `DIRECT_CONNECTION_SERVER_ADDRESS` - address for direct connection. For future purposes. Not used now.
* `DIRECT_CONNECTION_SERVER_PORT` - port for direct connection. Should be available for TCP and UDP connection if UseDirectConnection is true.
* `DIRECT_CONNECTION_PROXY_ADDRESS` - can be used to choose specified network on computer where server with direct connection is running. 0.0.0.0 should be used by default.
* `AUTO_LOAD_LATEST_BACKUP_IF_HAS_BROKEN` - if true, the server automatically loads the latest backup if the world save is broken.
* `WORLD_ISLAND_ID` - ID of the world the server should load. Only needed if you want to switch to another world:
   the server keeps loading the world it used before, and an [imported world](#importing-a-save-game) from then on.

Variables that are not set leave the current value in `ServerDescription.json` as it is. Booleans accept
`true`/`false` (also `1`/`0`, `yes`/`no`, `on`/`off`); anything else counts as `false`, with a warning. An invite
code or region the server documentation does not allow is passed on with a warning. Values that cannot work at all
(e.g. a port that is not a number) stop the container with exit code 64 and a message naming the variable.

The container itself can be tuned with these optional variables:
* `WINDROSE_SHUTDOWN_TIMEOUT` - seconds the server gets to save the world and exit on stop (default `60`). Give the
   container more time than that before it is killed: `--stop-timeout 90` with `docker run`, `stop_grace_period: 90s`
   in docker compose. Docker's default is only 10 seconds.
* `WINDROSE_LOG_TO_STDOUT` - stream the server's log file to the container log (default `true`). The password the
   server writes into its log is replaced by `***`. With `false` the container log only shows the container's own
   messages; the server's log is in `R5/Saved/Logs` on the volume (with the password in plain text).
* `WINDROSE_LOG_KEEP` - number of log files to keep in `R5/Saved/Logs`, `0` keeps all (default `10`).
* `WINDROSE_EXTRA_ARGS` - additional command line arguments for the server.

Use `--env` to set these variables in the Docker image.

As the Windrose server is running in the Docker container as a stateless application, you want to have all stateful server
data (config, saves, etc.) stored in a [Docker volume](https://docs.docker.com/storage/volumes/)
which is persisted **outside** the container. By default, the Windrose server stores that data in `/srv/windrose/R5/Saved`.
You need to make sure that this directory is mounted on a [Docker Volume](https://docs.docker.com/storage/volumes/).

`ServerDescription.json` lives on that volume as well (`R5/Saved/ServerDescription.json`), so the server keeps its
identity, invite code and world when the container is recreated. The server needs a unique and stable
`PersistentServerId` so that invite codes keep resolving to your server. On the first start a new id is generated
automatically and also persisted to `/srv/windrose/R5/Saved/persistent_server_id`. If you want to store this id
somewhere else, you can override its location with the optional `PERSISTENT_SERVER_ID_FILE` environment variable.

### How the container runs the server
A small Python supervisor is the container's entrypoint (behind [tini](https://github.com/krallin/tini)). It
writes `ServerDescription.json` from the environment variables, starts the native Linux server as the unprivileged
user `windrose` (UID 10001), and streams the server's log to stdout. On `docker stop` it passes `SIGTERM` on to the
server, which saves the world and exits; the container then exits with code 0, or 65 if the server reported that
the save failed. The server files are read-only and
owned by root: the container also runs with a read-only root file system (`--read-only`), as long as `/tmp` is writable.

`windrose-healthcheck` reports the server healthy once it has loaded the world and, with direct connection, listens
on its port (TCP and UDP). Use it as a health check, e.g. `--health-cmd windrose-healthcheck` or the
`healthcheck` in the [docker compose example](examples/docker-compose/compose.yaml).

### Docker Run
For testing purposes, you can fire up a Docker container like this:
```shell
docker run -it --stop-timeout 90 --publish 28050:28050/tcp --publish 28050:28050/udp --env SERVER_NAME=MyServer --env MAX_PLAYER_COUNT=5 --env USE_DIRECT_CONNECTION=true --env DIRECT_CONNECTION_SERVER_PORT=28050 pfeiffermax/windrose-dedicated-server:latest
```

### Docker Compose
Please have a look at the [docker compose example](examples/docker-compose/README.md). The docker compose example 
contains [a Web based file manager](https://github.com/max-pfeiffer/file-manager) for managing your save games in a very 
convenient way. To move a world from the game client to the server, see [Importing a save game](#importing-a-save-game).

## Importing a save game
You can move a world from the game client (single player or a world you hosted for friends) to the server with the
`windrose-import` command in the container.

### How Windrose stores a world
The game client and the server store worlds the same way (see `SaveWorkflow.md` in the server files). Each world is
a backup archive, `<world id>_<game version>_Latest.zip`, in `RocksDB_v2_Backups/Worlds/<world id>`. On every start
the game rebuilds its runtime database (`RocksDB_v2`) from that archive, so the archive is the save and the
`RocksDB_v2` folder does not matter. On Windows the worlds are here (`<profile>` is your Steam ID with Steam,
`StoveDefault` with Stove):
```
%LOCALAPPDATA%\R5\Saved\SaveProfiles\<profile>\RocksDB_v2_Backups\Worlds\<world id>\<world id>_<game version>_Latest.zip
```
To find out which world ID is which world, look at `WorldName` in
`%LOCALAPPDATA%\R5\Saved\SaveProfiles\<profile>\RocksDB_v2\<game version>\Worlds\<world id>\WorldDescription.json`.

Characters are not part of a world: every player keeps their character in their own profile and brings it along
when they join the server.

### Importing a world
1. Quit the game through its menu, so it writes a last backup of the world.
2. Copy the world's `_Latest.zip` into the container and import it (in the folder of the file; this works in
   PowerShell too):
   ```shell
   docker compose cp 1EDB437B925C493C86998DADB3D5CA90_0.10.0_Latest.zip windrose-server:/tmp/
   docker compose exec windrose-server windrose-import --restart /tmp/1EDB437B925C493C86998DADB3D5CA90_0.10.0_Latest.zip
   ```
   With `docker run`, use `docker cp` and `docker exec` (with a read-only root file system, `/tmp` is a tmpfs that
   `docker cp` cannot write to: copy the file to `/srv/windrose/R5/Saved/` instead). On Kubernetes, see the
   [Helm chart's instructions](charts/windrose/README.md#importing-a-save-game). Instead of the `_Latest.zip`
   you can also import a zip of the world's folder.

   On Linux and macOS you can also pipe the file into the command. Standard input has no file name, and the name
   carries the game version, so pass it with `--name`:
   ```shell
   FILE=1EDB437B925C493C86998DADB3D5CA90_0.10.0_Latest.zip
   docker compose exec -T windrose-server windrose-import --restart --name "$FILE" < "$FILE"
   ```
   (PowerShell cannot pipe a file into a command this way.)

`windrose-import` checks the archive and stages it on the volume (`R5/Saved/Import`). `--restart` then stops the
server gracefully, and the world is installed at the next start, before the server runs:
* If the world already exists on the server (you import it again), its files are zipped to
  `R5/Saved/Backups/BeforeImport-<time>.zip` first (the newest three are kept) and then replaced.
* The server loads the imported world from then on. Other worlds stay on the volume: switch back to one with
  `WORLD_ISLAND_ID`. If `WORLD_ISLAND_ID` is set to another world, the server keeps loading that one.
* The container exits with code 0 after `--restart`. Kubernetes starts it again on its own; with docker compose you
  need a restart policy like `restart: unless-stopped` (the example has one), otherwise start it yourself.
  Without `--restart` the import is applied at the next restart; `windrose-import --cancel` discards it.
* `--sha256 <hash>` refuses an upload that does not match, e.g. because the connection dropped while piping it.
* The archive may be at most 512 MiB (a world is a few MB), and the volume must keep 512 MiB free for the server's
  saves.

The game version matters:
* A world from a **newer** game version than the server's is refused: the server would delete it (tested with
  0.10.0.9). Wait until the image is updated to that version (it is rebuilt every night).
* A world from an older game version is upgraded on the first start. The upgraded world does not run on the older
  game version anymore.
* Saves from game version 0.10.0.4 or older (in `SaveProfiles\<profile>\RocksDB`) are not in this format yet: start
  the game once with the current version, which migrates them to `RocksDB_v2_Backups`.

If the world cannot be installed (the log says why), the container exits with code 64 once, the current world is
unchanged, and the archive is moved to `R5/Saved/Import/failed-<time>.zip`. If the container is killed while the
world is being installed, the next start completes or undoes the installation. After fixing the cause, stage it again
with `windrose-import --restart /srv/windrose/R5/Saved/Import/failed-<time>.zip`.

### Moving a world from the server to the game client
Copy the world's folder `R5/Saved/SaveProfiles/Default/RocksDB_v2_Backups/Worlds/<world id>` from the volume to
`%LOCALAPPDATA%\R5\Saved\SaveProfiles\<profile>\RocksDB_v2_Backups\Worlds\` while the game is closed. If Steam asks
about a save conflict when you start the game, keep the local files.

## Helm chart
If you would like to run the Windrose server in your [Kubernetes](https://kubernetes.io/) cluster, I provide a
[Helm chart](https://helm.sh/) you could use: [https://max-pfeiffer.github.io/windrose-dedicated-server-docker-helm](https://max-pfeiffer.github.io/windrose-dedicated-server-docker-helm)

There is also [documentation available](charts/windrose/README.md) for that Helm chart.

If you want to run your Windrose server on bare metal Kubernetes, check out
[my blog article](https://max-pfeiffer.github.io/hosting-game-servers-on-bare-metal-kubernetes-with-cilium-as-cni.html)
on how to do that using [Cilium](https://cilium.io/).

## Additional Information Sources
* [SteamDB](https://steamdb.info/app/4129620/info/)
* [Official Windrose Dedicated Server Guide](https://playwindrose.com/dedicated-server-guide)
* https://developer.valvesoftware.com/wiki/SteamCMD

## Other Game Server Projects
* [Rust dedicated server](https://github.com/max-pfeiffer/rust-game-server-docker)
* [Valheim dedicated server](https://github.com/max-pfeiffer/valheim-dedicated-server-docker-helm)