"""Runs flow's real command line with only the Rojo server parts replaced, so tests start no server, touch no
Studio and show nothing on screen. DRIVE_DIR holds one empty file per connected slot (connected-<slot>)."""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent / "flow"))
import flow  # noqa: E402

DRIVE = Path(os.environ["DRIVE_DIR"])


def connected(port):
    return any((DRIVE / f"connected-{n}").exists() for n, s in flow.config()["slots"].items() if s["port"] == port)


def slot_report(cfg, slot):
    sinfo = cfg["slots"][slot]
    up = (DRIVE / f"connected-{slot}").exists()
    return sinfo, {"worktree": str(flow.stage_path(slot)), "port": sinfo["port"], "pid": 1}, up, int(up)


class Ports(dict):
    def get(self, port, default=None):
        return 1 if connected(port) else default


flow.heal = lambda: None
flow.slot_report = slot_report
flow.studio_connected = connected
flow.rojo_listeners = lambda: Ports()
flow.packages_current = lambda tree: True
flow.note_ports = lambda slots: None
flow.other_ports = lambda: set()
flow.update_notice = lambda: None
flow.notify = lambda title, msg: None
flow.plugin_problems = lambda: []
flow.MCP_START = float(os.environ.get("DRIVE_MCP_START") or flow.MCP_START)
flow.CHECK_WAIT = 2
flow.PLAY_WAIT = 4
flow.READY_WAIT = 4

if __name__ == "__main__":
    flow.main()
