"""A Settings restart with the config file deleted reports the port the
restarted server will use (cwd-defaults.json or the defaults, as main's
load_config reads them), not the port in the server's memory (issue #106).

Run: python3 -B tests/restart_missing_config_test.py
Stdlib only, no network: the handler runs against a fake server.  The module's
default port is set to a free one from the OS, so nothing touches the real
default port.
"""
import argparse
import importlib.util
import json
import os
import socket
import sys
import tempfile
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class FakeServer:
    # Started with no --port and no ERGOSPHERE_PORT: the port came from the file.
    def __init__(self, port):
        self.args = argparse.Namespace(cli_bind=None, cli_port=None, env_port=None, bind="127.0.0.1", port=port)
        self.config = {"bind": "127.0.0.1", "port": port, "agents": {}}
        self.stopped = threading.Event()

    def shutdown(self):
        self.stopped.set()


def restart_reply(folder, legacy):
    spec = importlib.util.spec_from_file_location("ergosphere", ROOT / "ergosphere.py")
    erg = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(erg)
    erg.print = lambda *a, **k: None
    running = free_port()
    default = free_port()
    while default == running:
        default = free_port()
    erg.DEFAULT_PORT = default
    config = Path(folder) / "ergosphere.json"
    os.environ["ERGOSPHERE_CONFIG"] = str(config)
    # The file is gone (deleted while the server ran); maybe a legacy file remains.
    legacy_path = Path(folder) / "cwd-defaults.json"
    if legacy:
        legacy_path.write_text(json.dumps({}), encoding="utf-8")
    elif legacy_path.exists():
        legacy_path.unlink()
    handler = erg.Handler.__new__(erg.Handler)
    handler.server = FakeServer(running)
    handler._bound_endpoint = lambda: ("127.0.0.1", running)
    replies = []
    handler._json = lambda code, obj: replies.append((code, obj))
    handler._settings_restart()
    erg.RESTART.clear()
    code, obj = replies[0] if replies else (None, {})
    if config.exists():
        return ["%s: the restart check wrote %s; it must only read" % (label(legacy), config.name)]
    if code != 200 or obj.get("port") != default:
        return ["%s: restart reply %s %s, want port %d (what the restarted server reads), not %d (memory)"
                % (label(legacy), code, obj, default, running)]
    return []


def label(legacy):
    return "file deleted, cwd-defaults.json present" if legacy else "file deleted, no cwd-defaults.json"


def main():
    with tempfile.TemporaryDirectory() as tmp:
        failures = restart_reply(tmp, False) + restart_reply(tmp, True)
    for failure in failures:
        print("FAIL: " + failure)
    if failures:
        return 1
    print("PASS: a restart with the config file deleted reports the port the restarted server reads")
    return 0


if __name__ == "__main__":
    sys.exit(main())
