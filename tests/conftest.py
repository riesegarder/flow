import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

TESTS = Path(__file__).parent
sys.path.insert(0, str(TESTS.parent / "flow"))
NO_WINDOW = 0x08000000 if os.name == "nt" else 0


def git(cwd, *args):
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "core.autocrlf=false", *args], cwd=cwd,
                   check=True, capture_output=True, creationflags=NO_WINDOW)


class World:
    """A throwaway repo with slots s1 and s2, one session worktree per name, and a fake Studio per slot."""

    PLACES = {"s1": 1001, "s2": 1002}

    def __init__(self, root):
        self.root = root
        self.main = root / "game"
        self.fake = root / "fake"
        self.drive = root / "drive"
        for d in (self.main, self.fake, self.drive):
            d.mkdir()
        (self.main / "flow.json").write_text(json.dumps({"slots": {
            n: {"placeId": p, "label": n} for n, p in self.PLACES.items()}}))
        (self.main / "default.project.json").write_text('{"name": "t", "servePort": 40100, "tree": {}}')
        (self.main / ".gitignore").write_text(".claude/\n")
        (self.main / "a.luau").write_text("return 1\n")
        git(self.main, "init", "-q", "-b", "main")
        git(self.main, "add", "-A")
        git(self.main, "commit", "-qm", "one")
        for slot in self.PLACES:
            git(self.main, "worktree", "add", "-q", "--detach", str(self.stage(slot)))
        self.studios({f"id-{n}": {"placeId": p, "mode": "Edit", "stamp": str(self.stage(n) / "src/FlowStamp.txt")}
                      for n, p in self.PLACES.items()})
        self.connect("s1", "s2")
        if os.name == "nt":
            self.exe = root / "fake.bat"
            self.exe.write_text(f'@"{sys.executable}" "{TESTS / "fake_mcp.py"}"\n')
        else:
            self.exe = root / "fake.sh"
            self.exe.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{TESTS / "fake_mcp.py"}"\n')
            self.exe.chmod(0o755)
        self.exes = str(self.exe)
        settings = json.loads((self.main / "flow.json").read_text())
        settings["stamp"] = {"file": "src/FlowStamp.txt", "instance": "ReplicatedStorage.FlowStamp"}
        (self.main / "flow.json").write_text(json.dumps(settings))
        git(self.main, "commit", "-qam", "two")
        self.procs = []

    def stage(self, slot):
        return self.main / ".claude" / "worktrees" / f"flow-{slot}"

    def connect(self, *slots):
        for s in self.PLACES:
            path = self.drive / f"connected-{s}"
            path.touch() if s in slots else path.unlink(missing_ok=True)

    def studios(self, data=None):
        path = self.fake / "studio.json"
        if data is not None:
            path.write_text(json.dumps(data))
        return json.loads(path.read_text())

    def studio(self, slot, **change):
        data = self.studios()
        data[f"id-{slot}"].update(change)
        return self.studios(data)[f"id-{slot}"] if change else data[f"id-{slot}"]

    def close(self, slot):
        """The slot's place is closed in Studio and nothing serves it."""
        data = self.studios()
        (self.drive / f"closed-{slot}.json").write_text(json.dumps(data.pop(f"id-{slot}")))
        self.studios(data)
        (self.drive / f"connected-{slot}").unlink(missing_ok=True)

    def drove(self, what):
        path = self.drive / what
        return path.read_text().splitlines() if path.exists() else []

    def fail(self, **plan):
        (self.fake / "fail.json").write_text(json.dumps(plan))

    def session(self, name):
        tree = self.main / ".claude" / "worktrees" / name
        git(self.main, "worktree", "add", "-q", "-b", name, str(tree), "main")
        return tree

    def env(self, **more):
        env = {k: v for k, v in os.environ.items() if not k.startswith(("FLOW_", "CLAUDE", "AI_AGENT", "GIT_"))}
        home = self.root / "home"
        home.mkdir(exist_ok=True)
        env.update(FAKE_DIR=str(self.fake), DRIVE_DIR=str(self.drive), FLOW_STUDIO_MCP=self.exes, FLOW_NO_SPINNER="1",
                   FLOW_NO_UPDATE_CHECK="1", FLOW_BUSY_WAIT="1", FLOW_GIVE_UP_AFTER="3", FLOW_SLOW_PAUSES="0.2",
                   FLOW_WATCH_EVERY="1", FLOW_LOW_MEMORY_GB="0", CLAUDECODE="1", USERPROFILE=str(home), HOME=str(home),
                   LOCALAPPDATA=str(home), GIT_CONFIG_GLOBAL=os.devnull, PYTHONIOENCODING="utf-8",
                   GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t", GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t")
        env.update(more)
        return env

    def start(self, tree, *args, **env):
        p = subprocess.Popen([sys.executable, str(TESTS / "drive.py"), *args], cwd=tree, env=self.env(**env),
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8",
                             creationflags=NO_WINDOW)
        self.procs.append(p)
        return p

    def flow(self, tree, *args, timeout=240, **env):
        p = self.start(tree, *args, **env)
        out, err = p.communicate(timeout=timeout)
        return p.returncode, out, err

    def state(self, name):
        path = self.main / ".git" / "flow" / name
        return json.loads(path.read_text()) if path.exists() else {}

    def write_state(self, name, data):
        path = self.main / ".git" / "flow" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data))

    def queue(self):
        return sorted((self.main / ".git" / "flow" / "queue").glob("*.json"))

    def log(self):
        path = self.main / ".git" / "flow" / "studio.log"
        return path.read_text() if path.exists() else ""

    def until(self, check, timeout=240):
        end = time.time() + timeout
        while time.time() < end:
            try:
                if check():
                    return True
            except (ValueError, OSError):  # a file flow is replacing right now
                pass
            time.sleep(0.1)
        for p in self.procs:
            p.kill()
        raise AssertionError("timed out; leases " + json.dumps(self.state("leases.json")) + "; the commands printed "
                             + repr([p.communicate() for p in self.procs if not p.stdout.closed]))


@pytest.fixture
def world(tmp_path):
    w = World(tmp_path)
    yield w
    for p in w.procs:
        if p.poll() is None:
            p.kill()
        p.wait(10)
