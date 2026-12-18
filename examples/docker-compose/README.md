# Simple Docker Compose example
This example contains a simple docker compose file for running the Windrose server on your machine (MacOS, Windows, Linux).

It demonstrates the usage of a [Docker Volume](https://docs.docker.com/storage/volumes/) to persist the Windrose server data.

Also check out [my guide for setting up a Windrose dedicated server with Docker and Docker Compose](https://max-pfeiffer.github.io/a-guide-for-setting-up-a-windrose-dedicated-server-using-docker-and-docker-compose.html).

## Usage
Clone the repo and start the Windrose server:
```shell
git clone https://github.com/max-pfeiffer/windrose-dedicated-server-docker-helm.git
cd windrose-dedicated-server-docker-helm/examples/docker-compose
docker compose up -d
```
Stop the server:
```shell
docker compose down
```
And show the logs, option `-f` follows the logs:
```shell
docker compose logs -f
```

## Automated Server Updates
When Kraken Express releases a Windrose update, you need to update your Windrose server as
well. So you need a new, updated Windrose dedicated server image.

As the docker compose file uses the `latest` tag for the Windrose server image, the only thing you need to do is
stopping/removing and creating/starting the container with docker compose. Docker then pulls the up-to-date Windrose
server image and starts the server. And you are done with your server update. :smiley: 

For instance, you can automate this with a cron job. Check out [windrose-server-update.sh](windrose-server-update.sh),
which is a simple script you can add as a daily job to your `/etc/crontab`. That way you ensure your server is always
up to date. 

## Transferring a local save game to the server
Quit the game through its menu. Then, in the folder
`%LOCALAPPDATA%\R5\Saved\SaveProfiles\<profile>\RocksDB_v2_Backups\Worlds\<world id>\`, copy the world's backup
archive into the container and import it with `windrose-import` (works in PowerShell too):
```shell
docker compose cp 1EDB437B925C493C86998DADB3D5CA90_0.10.0_Latest.zip windrose-server:/tmp/
docker compose exec windrose-server windrose-import --restart /tmp/1EDB437B925C493C86998DADB3D5CA90_0.10.0_Latest.zip
```
The server restarts (`restart: unless-stopped`) and loads the imported world from then on. See
[Importing a save game](../../README.md#importing-a-save-game) for the details: finding the world, game versions,
backups, switching back.

### By hand, with the file manager
The compose stack shares the save-game volume (`windrose-save-dir`, mounted at `/srv/windrose/R5/Saved`) between the
Windrose server and a [file-manager](https://hub.docker.com/r/pfeiffermax/file-manager) web application, which serves
that directory on port 8080 without authentication (`FILES_ROOT: /srv/windrose/R5/Saved`, `AUTH_METHOD: none`). All
paths shown in the file manager are relative to `R5/Saved`. `windrose-import` does the same, but checks the archive
first and backs up a world it replaces.

1. Quit the game, and stop the server: `docker compose stop windrose-server` (the file manager keeps running).
2. Open `http://<your-docker-host>:8080` and go to `SaveProfiles/Default/RocksDB_v2_Backups/Worlds/` (there is no game
   version folder at this level). Create a folder named exactly like the world ID and upload the
   `<world id>_<game version>_Latest.zip` into it. **Do not extract it**: the server loads the world from the archive
   and ignores an extracted folder.
3. Fix the file ownership (the file manager runs as root, the server as UID 10001): `docker compose up init-container`
4. Set `WORLD_ISLAND_ID` in [compose.yaml](compose.yaml) to the world ID, unless it is the only world on the volume.
   The server keeps loading that world even if you remove the variable later.
5. Start the server: `docker compose up -d`

Do not upload a world from a newer game version than the server's: the server deletes it.

