#!/usr/bin/env python3
"""The real poller on the delivery-log source, with GitHub replaced by an App whose log is empty. Used to
check that SIGTERM stops it cleanly (scripts/container_stop_ci.sh, consumer/test_container.py). Everything
it writes goes into a temp directory, removed when it exits. It prints "fake-poller: reading" at its first read of the log, by
which time the poller's signal handler is installed.
"""
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path


def main() -> int:
    work = Path(tempfile.mkdtemp(prefix="fake-poller-"))
    paths = {name: str(work / name) for name in ("state_dir", "cache_dir", "browser_dir", "heartbeat_path")}
    cfg = work / "config.toml"
    cfg.write_text('[app]\nid = "1"\n[events]\nsource = "delivery-log"\n[repos]\nenabled = []\n[paths]\n'
                   + "".join(f"{key} = {json.dumps(value)}\n" for key, value in paths.items()))
    os.environ.update(BIFFO_FLEET_CONFIG=str(cfg), FLEET_STATE_DIR=paths["state_dir"],
                      FLEET_HEARTBEAT_PATH=paths["heartbeat_path"])
    # Imported only now: modules read the config when they are imported.
    from consumer import delivery_probe, gh_app, poll

    announced = []

    def empty_log(path: str):
        if not announced:
            announced.append(path)
            print("fake-poller: reading", flush=True)
        return delivery_probe.Response(200, {}, [])

    delivery_probe.http_get = empty_log
    gh_app.check_installation_permissions = lambda owners=None: None
    try:
        return poll.main([])
    finally:
        shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
