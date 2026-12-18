"""Stand-in for WindroseServer-Linux-Shipping in supervisor tests.

Started as ``python fake_server.py R5 -LOG=<name> [args]`` in the server directory.
Like the real server (0.10.0.9), it:

- writes its log to ``R5/Saved/Logs/<name>``, including ServerDescription.json
  with the password in plain text;
- creates a world if none is set and writes its ID to ServerDescription.json;
- logs ``... => WaitingForFirstAccount`` once the world is loaded;
- on SIGTERM saves, logs ``Log file closed`` and exits with 143.

Knobs: ``FAKE_EXIT_CODE`` (exit code after SIGTERM, e.g. 139 like the real server
sometimes), ``FAKE_IGNORE_TERM=1`` (never exits on SIGTERM), ``FAKE_CRASH=1``
(exits with 1 after startup, without closing the log), ``FAKE_SAVE_FAILS=1`` (the
save on SIGTERM fails), ``FAKE_ARGS_FILE`` (writes
its arguments and environment there).
"""

import json
import os
import signal
import sys
import time
import uuid
from pathlib import Path


def main() -> int:
    """Run the fake server."""
    args = sys.argv[1:]
    log_name = next(
        arg.removeprefix("-LOG=") for arg in args if arg.startswith("-LOG=")
    )
    saved = Path("R5/Saved")
    log_path = saved / "Logs" / log_name
    description_path = saved / "ServerDescription.json"

    if args_file := os.environ.get("FAKE_ARGS_FILE"):
        Path(args_file).write_text(
            json.dumps({"args": args, "env": dict(os.environ)}), encoding="utf-8"
        )

    log = log_path.open("a", encoding="utf-8")

    def write(message: str) -> None:
        log.write(f"[2026.12.18-13.39.44:139][  0]{message}\n")
        log.flush()

    stop = False

    def on_term(signum: int, frame: object) -> None:
        nonlocal stop
        stop = True

    signal.signal(
        signal.SIGTERM,
        signal.SIG_IGN if os.environ.get("FAKE_IGNORE_TERM") else on_term,
    )

    log.write("LogInit: Command Line: " + " ".join(args) + "\n")
    description = json.loads(description_path.read_text(encoding="utf-8"))
    persistent = description["ServerDescription_Persistent"]
    if not persistent["WorldIslandId"]:
        world = uuid.uuid4().hex.upper()
        profile = saved / "SaveProfiles/Default"
        (profile / "RocksDB_v2/0.10.0/Worlds" / world).mkdir(parents=True)
        backups = profile / "RocksDB_v2_Backups/Worlds" / world
        backups.mkdir(parents=True)
        (backups / f"{world}_0.10.0_Latest.zip").touch()
        persistent["WorldIslandId"] = world
    if not persistent["InviteCode"]:
        persistent["InviteCode"] = "fake1234"
    description["DeploymentId"] = "0.10.0.9.32-22d39a16"
    description_path.write_text(json.dumps(description, indent="\t"), encoding="utf-8")
    write("R5LogCoopProxy: Verbose: SaveServerDescription Saved server description.")
    log.write(f'\t\t"Password": "{persistent["Password"]}",\n')
    # Like the real server: the log goes to stdout too, password included.
    print(f'"Password": "{persistent["Password"]}"', flush=True)
    write(
        "R5LogDataKeeper: Server. Change state JustStarted => "
        "LoadedIslandData in 0.000 ms"
    )
    write(
        "R5LogDataKeeper: Server. Change state LoadedIslandData => "
        "WaitingForFirstAccount in 238.000 ms"
    )

    if os.environ.get("FAKE_CRASH"):
        time.sleep(0.3)
        write("LogCore: Error: fake crash")
        return 1
    while not stop:
        time.sleep(0.05)
    result = "false" if os.environ.get("FAKE_SAVE_FAILS") else "true"
    write(
        "R5LogCoopProxy:               [003182] SaveBackupsSync                   "
        f"Finished sync backups. Id 94EF15D36D704F85AABDCEC3C7598C1B. Result {result}"
    )
    write("LogCore: FUnixPlatformMisc::RequestExit(bForce=false, ReturnCode=143)")
    write("Log file closed, 12/18/26 13:41:31")
    log.close()
    return int(os.environ.get("FAKE_EXIT_CODE", "143"))


if __name__ == "__main__":
    sys.exit(main())
