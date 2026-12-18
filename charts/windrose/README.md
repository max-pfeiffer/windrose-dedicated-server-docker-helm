# Windrose Helm Chart
A [Helm chart](https://helm.sh/) for running a Windrose dedicated server. It supports running multiple
server instances using one StatefulSet. 

This Helm chart is running the server with `USE_DIRECT_CONNECTION=true` and refrains from using ICE protocol to
establish P2P connection. Doing so would result in dynamic ports being used by the server for exposing connections.
This is not compatible with Kubernetes networking and also a security hazard.

## Installation
If you want to run Windrose on a bare metal Kubernetes cluster, I recommend reading
[my blog post](https://max-pfeiffer.github.io/hosting-game-servers-on-bare-metal-kubernetes-with-cilium-as-cni.html)
about that topic.

### Helm
You can run multiple server instances with each Helm installation. The StatefulSet starts all instances in
parallel (`podManagementPolicy: Parallel`), so additional instances do not have to wait for the first one to
become ready. Windrose server startup is still slow (mainly world generation), so it might take a while until
your Windrose server fleet is up and running completely.

The installation is done as follows:
```shell
$ helm repo add windrose https://max-pfeiffer.github.io/windrose-dedicated-server-docker-helm
$ helm install windrose windrose/windrose --values your_values.yaml --namespace yournamespace 
```

### Argo CD
I recommend deploying and running the Windrose dedicated server with [Argo CD](https://argoproj.github.io/cd/). This way
you have a declarative installation of your server. It's very easy to manage and update it that way.
A big plus is also the [Argo CD Image Updater](https://github.com/argoproj-labs/argocd-image-updater). This tool can
monitor the [Windrose Docker Image](https://hub.docker.com/r/pfeiffermax/windrose-dedicated-server) and will update your
Windrose installation automatically when a new image is released.

## Configuration options
### Security Context
As the `pfeiffermax/windrose-dedicated-server` image runs the Rust server with an unprivileged user since V2.0.0,
secure default values for `podSecurityContext` and `securityContext` were added.
```yaml
podSecurityContext:
  runAsNonRoot: true
  runAsUser: 10001
  runAsGroup: 10001
  fsGroup: 10001
  seccompProfile:
    type: RuntimeDefault

securityContext:
  allowPrivilegeEscalation: false
  capabilities:
    drop: ["ALL"]
  seccompProfile:
    type: RuntimeDefault
```
If that doesn't suit your needs, just override these defaults.

### Resources
Make sure to get the resource specs right. You will need at least two CPU cores and 8GB of RAM.
[Using 2 cores and 12GB of RAM is recommended for 4 players](https://playwindrose.com/dedicated-server-guide/):
```yaml
resources:
  limits:
    cpu: 3
    memory: 14Gi
  requests:
    cpu: 2
    memory: 12Gi
```
Especially RAM is quite critical as Kubernetes is evicting/kills the Pod when it overshoots that resource limit. So
you want to check your monitoring and adjust `resource.limits.memory` when you see that happening. It's generally a
good idea to set the limit a bit higher than what you think the Windrose server will request.

### Startup Probe
The startup and liveness probes run `windrose-healthcheck` in the container. It succeeds once the server has loaded
its world and listens on its port (TCP and UDP). The check exists in images published since chart version 1.5.0.
If you pin an older image tag, set the probe of chart 1.4.0 instead:
```yaml
probeCommand: ["nc", "-nuzv", "127.0.0.1", "28050"]
``` Generating the world on the first start can be slow. So you might need to raise the
`failureThreshold` when you see the startup probe failing. Multiply `periodSeconds` with `failureThreshold` to get
the maximum time for startup. These settings did work for me:
```yaml
startupProbe:
  periodSeconds: 10
  failureThreshold: 100
```

### Graceful shutdown
When a Pod stops, the server saves the world. It gets `windroseDedicatedServer.shutdownTimeout` seconds for that
(default 60) before it is killed, and the chart sets `terminationGracePeriodSeconds` 30 seconds higher.

### Importing a save game
To move a world from the game client to an instance, quit the game through its menu, then copy the world's backup
archive from `%LOCALAPPDATA%\R5\Saved\SaveProfiles\<profile>\RocksDB_v2_Backups\Worlds\<world id>\` into the
instance's pod and import it. Run this in the folder of the file: `kubectl cp` takes the `C:` of a Windows path for a
pod name.
```shell
kubectl cp 1EDB437B925C493C86998DADB3D5CA90_0.10.0_Latest.zip <pod>:/tmp/1EDB437B925C493C86998DADB3D5CA90_0.10.0_Latest.zip -c windrose
kubectl exec <pod> -c windrose -- windrose-import --restart /tmp/1EDB437B925C493C86998DADB3D5CA90_0.10.0_Latest.zip
```
The pod of the first instance is `<release>-windrose-0`, or `<release>-0` if the release name contains `windrose`
(`kubectl get pods` lists them). Keep the archive's name: it carries the game version. `/tmp` is in memory and kept
across container restarts, so delete the copy with `kubectl exec <pod> -c windrose -- rm /tmp/<file>` once the
server runs again.

On Linux and macOS you can also pipe the file into the command, with its name in `--name`, and `--sha256` to refuse
an upload cut short by a dropped connection:
```shell
FILE=1EDB437B925C493C86998DADB3D5CA90_0.10.0_Latest.zip
kubectl exec -i <pod> -c windrose -- windrose-import --restart \
  --name "$FILE" --sha256 "$(shasum -a 256 "$FILE" | cut -d' ' -f1)" < "$FILE"
```

`windrose-import` checks the archive and stages it on the instance's volume. `--restart` then stops the server
gracefully (players are disconnected), and Kubernetes starts the container again. At that start the world is
installed, before the server runs, and loaded from then on. If the world already exists on the server, its files are
zipped to `R5/Saved/Backups/BeforeImport-<time>.zip` first (the newest three are kept). Leave out `--restart` to apply
it at the next restart instead, and discard a staged import with `windrose-import --cancel`.

- Leave `worldIslandId` of the instance empty: when it is set, the server keeps loading that world. Other worlds stay
  on the volume, and `worldIslandId` switches back to one of them.
- A world from a newer game version than the server's is refused: the server would delete it. A world from an older
  game version is upgraded on the first start.
- If the import cannot be applied, the container exits with code 64 once and the archive is moved to
  `R5/Saved/Import/failed-<time>.zip`; the next start runs the current world. Fix the cause (shown in the log), then
  stage it again with `windrose-import --restart /srv/windrose/R5/Saved/Import/failed-<time>.zip`.
- Each `--restart` counts as a container restart. Kubernetes waits longer after each restart within 10 minutes
  (10 s, 20 s, 40 s, … up to 5 minutes), so several imports in a row get slower to apply.

See [Importing a save game](../../README.md#importing-a-save-game) in the main README for how Windrose stores worlds.

### Windrose server config
Tweak the Windrose server config to your liking. You can add a list of server to `instances`. Please be aware that the
configuration of resources and ports are shared by these instances.

**Warning:** instances are matched to pods and their persistent volumes by list position. Only append new
instances at the end of the list. Removing or reordering existing entries shifts the remaining instances onto
other instances' saved worlds.
```yaml
# You can choose to run multiple instances of Windrose dedicated servers here.
# For a new instance add another entry to this list.
instances:
    # Name of your server. Helpful if invite codes look similar
  - name: "WindroseServer"
    # Server password
    password: "supersecret"
    # Invite code to find your server. 0-9, a-z and A-Z symbols are allowed. Should contain at least 6 symbols.
    # Case sensitive.
    inviteCode: ""
    # Maximum number of simultaneous players on your server.
    maxPlayerCount: "5"
    # Specifies the region for the Connection Service. Supported options: SEA, CIS, EU (EU covers both EU & NA).
    # If left empty, the server will automatically detect and select the optimal region based on latency. If desired
    # region is specified (for example, EU), the server will use that region exclusively.
    userSelectedRegion: ""
    # ID of the world the server should load, matching a world directory name in
    # R5/Saved/SaveProfiles/Default/RocksDB_v2_Backups/Worlds on the server volume.
    # Set this to switch to another world. If left empty, the server keeps loading the world it
    # used before (or a world imported with windrose-import), or generates a new one on first start.
    worldIslandId: ""
    # If "true", the server automatically loads the latest backup if the world save is broken.
    # Use the quoted strings "true" or "false"; if left empty, the server keeps its current setting.
    autoLoadLatestBackupIfHasBroken: ""
    # Service configuration for this instance
    service:
      type: LoadBalancer
      externalTrafficPolicy: Cluster
      metadata:
        labels: {}
        annotations: {}
```

### Using an existing Secret
If you are doing GitOps you probably want to use an existing Secret which you source from some secrets provider of
your choice. You can specify an existing Secret for this Helm chart like so:
```yaml
windroseDedicatedServer:
  existingSecret: "your-secret-name"
```
Your Secret's data structure for one instance should look like this eventually:
```yaml
apiVersion: v1
kind: Secret
metadata:
  name: your-secret-name
type: Opaque
stringData:
  your-helm-release-name-0: |
    PASSWORD='your-password'
```
The file is read with shell quoting rules (nothing in it is executed), so single-quote the password if it contains
spaces or other characters that are special to the shell.
If you want to run multiple instances, add additional data entries with a password for your instances i.e.
`your-helm-release-name-1`, `your-helm-release-name-2` and so on. To be sure about the secret data structure you can 
render all Kubernetes resources with Helm **without** specifying an existing secret:
```shell
helm template your-helm-release-name windrose/windrose --values your_values.yaml --namespace yournamespace 
```

If you use the [External Secrets Operator](https://external-secrets.io/) a template comes in handy for doing this:
```yaml
apiVersion: external-secrets.io/v1
kind: ExternalSecret
metadata:
  name: your-secret-name
  namespace: games
spec:
  secretStoreRef:
    kind: ClusterSecretStore
    name: onepassword-connect
  target:
    creationPolicy: Owner
    template:
      engineVersion: v2
      data:
        windrose-dedicated-server-0: |
          PASSWORD='{{ .password }}'
  data:
    - secretKey: password
      remoteRef:
        key: windrose-password
        property: password
```
