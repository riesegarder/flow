#!/usr/bin/env python3
"""flow: parallel agent sessions for Rojo projects, one Studio scratch place each. Zero AI, zero tokens.

  One scratch place (slot) per session. Each slot has its own stage worktree served by its own rojo;
  a session claims a free slot and pushes its own worktree onto that slot's stage.

  flow slot <name> <placeId>   (user) add a scratch place as a slot (saved in flow.json) and serve it
  flow up [slot ...|--all]     (user) serve the slots' stages; connect each Studio once
  flow open [slot ...|--all]   (user) open the slots' places in Studio
  flow ports                   (user) renumber the slot ports from the main place port
  flow pin [version]           (user) pin this project's rokit.toml to the latest (or given) flow
  flow doctor [slot]           (session) claim a free slot + preflight
  flow push                    (session) mirror this worktree onto its slot's stage, stamp, check Studio has it
  flow verify                  (session) check Studio has the last stamp
  flow luau                    (session) run Luau in a free slot's Studio, with this worktree's code
  flow test                    (session) run DevTest specs in a free slot's Studio, with this worktree's code
  flow shot / clip / console   (session) a screenshot, a video, the errors of play
  render quality               every job sets Studio's to flow.json studio.quality (1), shot and clip to
                               studio.captureQuality (21) and back after; --quality 1-21 for one job
  flow studio check            which Studios flow can reach
  flow land                    (session) land this branch on main: rebase, checks, specs, push, one at a time
  flow run / lane / gate / board / why / report / health   parallel runs, kept in files
  flow resume                  after a restart: where everything is and what comes next
  flow allow up                (session, with the user's words) sessions may bring slots up
  flow release                 (session) free the slot when done
  flow status / where / wait / log / port / prune / check
"""
import argparse
import contextlib
import csv
import hashlib
import json
import os
import platform
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from pathlib import Path, PureWindowsPath

import flowui
from flowui import busy

print = flowui.say  # colored output, plain when piped

VERSION = "1.9.0"
WINDOWS = os.name == "nt"
NO_WINDOW = 0x08000000 if WINDOWS else 0  # CREATE_NO_WINDOW: no subprocess ever pops up a console window

if getattr(sys, "frozen", False) and WINDOWS:
    # the PyInstaller exe points the DLL search at its temp folder; rojo would inherit that, load its runtime
    # DLLs from there and keep the folder from being deleted when flow exits
    import ctypes

    ctypes.windll.kernel32.SetDllDirectoryW(None)

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)  # a piped log shows progress


def git_out(args, cwd=None):
    p = subprocess.run(["git"] + args, cwd=cwd, capture_output=True, text=True, encoding="utf-8", errors="replace",
                       creationflags=NO_WINDOW)
    return p.stdout.strip() if p.returncode == 0 else ""


def project_key():
    """Folder name of the main checkout: the name of the state folder flow <= 1.1 used."""
    out = git_out(["worktree", "list", "--porcelain"])
    first = next((l[9:] for l in out.splitlines() if l.startswith("worktree ")), "")
    return re.sub(r"[^\w.-]", "_", Path(first).name) if first else "default"


# This machine's state for a project lives in the repo's git folder (.git/flow): per project, shared by every
# worktree, never committed. Not in %LOCALAPPDATA% like flow <= 1.1: the Claude desktop app is a packaged app,
# and Windows gives everything it starts a private copy of %LOCALAPPDATA%, so flow run by sessions and flow run
# in a normal terminal read and wrote two different state files (a server "not running" with a dead pid).
_COMMON = git_out(["rev-parse", "--path-format=absolute", "--git-common-dir"])
if os.environ.get("FLOW_STATE_DIR"):
    HERE = Path(os.environ["FLOW_STATE_DIR"])
elif _COMMON:
    HERE = Path(_COMMON) / "flow"
else:
    HERE = Path.home() / ".flow" / "no-repo"
LEGACY_ROOT = Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "flow"  # flow <= 1.1 kept its state here
REGISTRY = Path.home() / ".flow" / "ports.json"  # machine-wide: the ports every project uses
STATE = HERE / "state.json"  # running servers: {slot: {pid, port, worktree, started}}
LEASES = HERE / "leases.json"  # which session holds which slot
LOCAL = HERE / "machine.json"  # this machine's slot ports, default slot, machine-only slots
QUEUE = HERE / "queue"  # jobs waiting for a slot, one file each, named so they sort by arrival
PLAY = HERE / "play.json"  # play sessions flow started: {slot: {job, pid, started}}
SICK = HERE / "sick.json"  # slots no way led into: {slot: {since, tries, next, error}}
GRANT = HERE / "grant.json"  # the user's word that sessions may bring slots up (`flow allow up`)
NOTICE = HERE / "notice.json"  # the user was told that nothing reaches Studio: {at, msg}
RUNS = HERE / "runs"  # one folder per run: run.json, state.json and a journal per lane
LAND = HERE / "land"  # landings waiting their turn, like the queue
LAND_HOLD = HERE / "land-hold.json"  # the coordinator held the landings: {at, except: [lanes that still go]}
HEALTH = HERE / "main-health.json"  # the last `flow health`: DevTest all on main
OWED = HERE / "specs-owed.json"  # landings that skipped their specs (`flow land --no-studio`), until they pass
HOLD_MINUTES = 30  # a session's hold on a slot ends after this long without a push or a job


def run(cmd, cwd=None, check=False, label=None):
    label = label or flowui.label_for(cmd)
    with busy(label) if label else contextlib.nullcontext():
        p = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, encoding="utf-8", errors="replace",
                           creationflags=NO_WINDOW)
    if check and p.returncode != 0:
        die(f"{' '.join(cmd)} failed:\n{p.stdout}{p.stderr}")
    return p


def die(msg, code=1):
    try:
        sys.stdout.flush()  # what was printed before comes first, also when piped
    except (OSError, ValueError):
        flowui.gone(sys.stdout)
    try:
        body = flowui.hl(msg) if flowui.use_color(sys.stderr) else msg
        sys.stderr.write(f"{flowui.prefix(sys.stderr)} {body}\n")
    except (OSError, ValueError):
        flowui.gone(sys.stderr)
    sys.exit(code)


def is_agent():
    # isatty() can't tell (Windows reports NUL as a tty); agent shells carry these variables
    return any(os.environ.get(k) for k in ("CLAUDECODE", "AI_AGENT")) and not os.environ.get("FLOW_ALLOW_AGENT")


def user_only(cmd):
    # Starting or stopping a server forces the user to reconnect Studio, so agents may not. (`flow up` and `flow
    # open` ask may_start() instead: the user can allow those.)
    if is_agent():
        die(f"`flow {cmd}` is a manual command for the user. Agents: don't start or stop servers or change slots; "
            "use `flow where` / `flow status`, and if nothing is served ask the user to run `flow up <slot>`.", 4)


# ---------------------------------------------------------------- files

def load_json(path, default, strict=False):
    """A JSON file, or default when it doesn't exist. A BOM is fine (PowerShell 5.1 writes one). A broken state
    file is reported and treated as missing; a broken settings file (strict) stops flow."""
    try:
        text = patient(lambda: Path(path).read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return default
    try:
        return json.loads(text)
    except ValueError as e:
        if strict:
            die(f"can't read {path}: {e}")
        print(f"WARNING: {path} is not valid JSON ({e}); ignoring it")
        return default


def write_json(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(json.dumps(data, indent=2))
        f.flush()
        os.fsync(f.fileno())  # a power cut right after the replace would leave a file full of zeros
    patient(lambda: os.replace(tmp, path))


def patient(fn):
    """Windows refuses to open or replace a file for the moment another flow has it open: try for a few seconds."""
    for i in range(40):
        try:
            return fn()
        except PermissionError:
            time.sleep(0.05 if i < 20 else 0.2)
    return fn()


def read_raw(path):
    def read():
        with open(path, encoding="utf-8-sig", newline="") as f:  # keeps the file's own line endings
            return f.read()
    return patient(read)  # another flow replacing the file holds it for a moment on Windows


def write_raw(path, text):
    with open(path, "w", encoding="utf-8", newline="") as f:
        f.write(text)


_WS = re.compile(r"\s*")


def json_members(text):
    """[(key, start, end)] of the top-level members of the JSON object in text (spans of their values), so a
    file can be edited without reformatting the rest of it."""
    dec = json.JSONDecoder()
    i = _WS.match(text, text.index("{") + 1).end()
    out = []
    while text[i] != "}":
        key, i = json.decoder.scanstring(text, i + 1)
        i = _WS.match(text, _WS.match(text, i).end() + 1).end()  # past the colon
        _, end = dec.raw_decode(text, i)
        out.append((key, i, end))
        i = _WS.match(text, end).end()
        if text[i] == ",":
            i = _WS.match(text, i + 1).end()
    return out


def newline_of(text):
    return "\r\n" if "\r\n" in text else "\n"


def indent_of(text):
    m = re.search(r"\n([ \t]+)\"", text)
    return m.group(1) if m else "\t"


def set_member(text, key, value):
    """text with its top-level member `key` set to the JSON text `value`: replaced in place, else appended."""
    members = json_members(text)
    for k, s, e in members:
        if k == key:
            return text[:s] + value + text[e:]
    nl, ind = newline_of(text), indent_of(text)
    if members:
        end = members[-1][2]
        return text[:end] + f",{nl}{ind}{json.dumps(key)}: {value}" + text[end:]
    close = text.rindex("}")
    return text[:close].rstrip() + f"{nl}{ind}{json.dumps(key)}: {value}{nl}" + text[close:]


def add_place_ids_text(text, ids):
    """(text with the ids appended to servePlaceIds, keeping the file's formatting, [the ids that were added])."""
    have = json.loads(text).get("servePlaceIds")
    missing = [i for i in dict.fromkeys(ids) if i not in (have if isinstance(have, list) else [])]
    if not missing:
        return text, []
    if not isinstance(have, list):
        return set_member(text, "servePlaceIds", "[" + ", ".join(map(str, missing)) + "]"), missing
    s, e = next((s, e) for k, s, e in json_members(text) if k == "servePlaceIds")
    arr = text[s:e]
    k = len(arr[:-1].rstrip())  # just after the last item
    if k <= 1:
        new = "[" + ", ".join(map(str, missing)) + "]"
    elif "\n" in arr:
        ind = re.match(r"[ \t]*", arr[arr.rfind("\n", 0, k) + 1:]).group()
        new = arr[:k] + "".join(f",{newline_of(text)}{ind}{i}" for i in missing) + arr[k:]
    else:
        new = arr[:k] + "".join(f", {i}" for i in missing) + arr[k:]
    return text[:s] + new + text[e:], missing


def add_place_ids(path, ids):
    if not Path(path).exists():
        return []
    text = read_raw(path)
    new, added = add_place_ids_text(text, ids)
    if added:
        write_raw(path, new)
    return added


# ---------------------------------------------------------------- repo

_MAIN = None


def main_checkout(cwd=None):
    global _MAIN
    if cwd is None and _MAIN:
        return _MAIN
    p = run(["git", "worktree", "list", "--porcelain"], cwd=cwd)
    if p.returncode != 0:
        die("not inside a git repo")
    for line in p.stdout.splitlines():
        if line.startswith("worktree "):
            path = Path(line[9:])
            if cwd is None:
                _MAIN = path
            return path
    die("no worktree found")


def toplevel(cwd=None):
    p = run(["git", "rev-parse", "--show-toplevel"], cwd=cwd)
    if p.returncode != 0:
        die("not inside a git repo")
    return Path(p.stdout.strip())


def same_path(a, b):
    return os.path.normcase(os.path.abspath(str(a))) == os.path.normcase(os.path.abspath(str(b)))


def stage_name(slot):
    return f"flow-{slot}"


def stage_path(slot):
    return main_checkout() / ".claude" / "worktrees" / stage_name(slot)


def is_stage(path):
    name = Path(path).name
    return name == "flow-stage" or (name.startswith("flow-") and name[5:] in config()["slots"])


def count(tree, rng):
    p = run(["git", "rev-list", "--count", rng], cwd=tree)
    return int(p.stdout.strip() or 0) if p.returncode == 0 else 0


def sync_with_main(tree):
    """Rebase a session worktree onto local main when it lacks main's commits.

    The app creates session worktrees from origin/main, so when local main has unpushed commits
    (cherry-picks) a new session starts on old code, and `flow push` would stage that old code.
    Returns (ok, message)."""
    n = count(tree, "HEAD..main")
    if n == 0:
        return True, "branch has everything in local main"
    before = run(["git", "rev-parse", "--short", "HEAD"], cwd=tree).stdout.strip()
    old = own_commits(tree)
    conflicts, error, out = rebase_on_main(tree, autostash=True)
    if conflicts:
        return False, (f"branch is {n} commit(s) behind local main and `git rebase main` conflicts in "
                       f"{', '.join(conflicts)} (undone: the branch is unchanged at {before})")
    if error:
        return False, f"branch is {n} commit(s) behind local main and couldn't be rebased: {error}"
    after = run(["git", "rev-parse", "--short", "HEAD"], cwd=tree).stdout.strip()
    note = " (autostash had conflicts: check `git stash list`)" if "conflict" in out.lower() else ""
    new = {subj: h for h, subj in own_commits(tree)}
    hashes = "".join(f"\n       {h} -> {new.get(subj, 'already in main')}  {subj}" for h, subj in old)
    bound = bound_lane(tree)
    if bound:
        journal(*bound, event="rebased", old=before, new=after, behind=n)
    return True, (f"REBASED: this branch was {n} commit(s) behind local main, so flow rebased it onto main ({before} -> "
                  f"{after}): its commit hashes changed{note}{hashes}")


def own_commits(tree):
    """[(short hash, subject)] of this branch's commits that main lacks, oldest first."""
    p = run(["git", "log", "--reverse", "--format=%h %s", "main..HEAD"], cwd=tree)
    return [tuple(l.split(" ", 1)) if " " in l else (l, "") for l in p.stdout.splitlines() if l.strip()]


def notify(title, msg):
    if not WINDOWS:
        return
    q = lambda s: "'" + str(s).replace("'", "''") + "'"  # noqa: E731  (a label with an apostrophe broke the toast)
    ps = (
        "[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType=WindowsRuntime] | Out-Null;"
        "$t=[Windows.UI.Notifications.ToastNotificationManager]::GetTemplateContent('ToastText02');"
        "$n=$t.GetElementsByTagName('text');"
        f"$n.Item(0).AppendChild($t.CreateTextNode({q(title)})) | Out-Null;"
        f"$n.Item(1).AppendChild($t.CreateTextNode({q(msg)})) | Out-Null;"
        "$app='{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\\WindowsPowerShell\\v1.0\\powershell.exe';"
        "[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($app).Show([Windows.UI.Notifications.ToastNotification]::new($t))"
    )
    try:
        subprocess.run(["powershell", "-NoProfile", "-WindowStyle", "Hidden", "-Command", ps],
                       capture_output=True, timeout=15, creationflags=NO_WINDOW)
    except Exception:
        pass


# ---------------------------------------------------------------- project settings (flow.json)

PROJECT_DEFAULTS = {
    "stamp": {
        "file": "src/Modules/Shared/FlowStamp.txt",
        "instance": "ReplicatedStorage.Source.Modules.SharedModules.FlowStamp",
    },
    "generated": ["Packages/", "ServerPackages/", "DevPackages/", "sourcemap.json", "BlinkClient.luau", "BlinkServer.luau"],
    "builtin": {"output": "error", "unused": "error", "const": "warn", "server-only": "warn", "tests-weakened": "warn"},
    "ignore": [".lune/**"],
    "reservedPorts": [],
    "devtest": {"timeout": 300},
    # where test cases live: for new cases (`flow test --new-vs-base`), accept items and the tests-weakened check
    "tests": {"devtest": ["**/DevTest/Specs/*.luau"], "lune": ["tests/**/*.spec.luau"], "luneRun": "lune run test"},
    "clip": {"maxMinutes": 10},  # one `flow clip` holds its slot this long at most
    # Studio's render quality (1-21, null: leave it as it is): every job sets quality, clip and shot captureQuality
    # for the capture and quality again after. A slot's own "quality"/"captureQuality" in flow.json win.
    "studio": {"quality": 1, "captureQuality": 21},
    "land": {"checks": []},
    # files that never reach Studio: when main moved only in these, `flow health` keeps its last result
    "health": {"ignore": ["docs/**", "**/*.md"]},
    "rules": [],
    "checks": [],
    "commands": {},
}
_PROJECT = None


def project_file():
    root = main_checkout()
    for name in ("flow.json", "flow.rules.json"):
        if (root / name).exists():
            return root / name
    return root / "flow.json"


def project():
    """The project's settings: flow.json in the main checkout over PROJECT_DEFAULTS (one level deep).
    flow.rules.json is read instead when there is no flow.json."""
    global _PROJECT
    if _PROJECT is not None:
        return _PROJECT
    cfg = json.loads(json.dumps(PROJECT_DEFAULTS))
    path = project_file()
    if path.exists():
        raw = load_json(path, {}, strict=True)
        for k, v in raw.items():
            cfg[k] = {**cfg[k], **v} if isinstance(cfg.get(k), dict) and isinstance(v, dict) else v
        cfg["_file"] = path.name
    _PROJECT = cfg
    return cfg


def save_slots(slots):
    """Write the slots into the project's flow.json (main checkout), leaving the rest of the file as it is."""
    global _PROJECT, _CFG
    path = project_file()
    text = read_raw(path) if path.exists() else "{\n}\n"
    nl, ind = newline_of(text), indent_of(text)
    if slots:
        body = f",{nl}".join(f"{ind}{ind}{json.dumps(n)}: {json.dumps(s)}" for n, s in slots.items())
        value = "{" + nl + body + nl + ind + "}"
    else:
        value = "{}"
    write_raw(path, set_member(text, "slots", value))
    _PROJECT = _CFG = None


# ---------------------------------------------------------------- slots and ports

def host():
    return (os.environ.get("COMPUTERNAME") or platform.node() or "?").upper()


def local():
    m = load_json(LOCAL, {})
    m.setdefault("ports", {})
    return m


def save_local(m):
    global _CFG
    write_json(LOCAL, m)
    _CFG = None


def migrate():
    """First run of 1.2 in a project: take over this machine's slots, ports and leases from flow <= 1.1."""
    if LOCAL.exists() or not _COMMON:
        return
    old = LEGACY_ROOT / project_key()
    cfg = load_json(old / "config.json", {})
    slots = cfg.get("slots") or {}
    m = {"ports": {n: s["port"] for n, s in slots.items() if s.get("port")}, "default": cfg.get("default")}
    if slots:
        m["legacySlots"] = {n: {"placeId": s["placeId"], "label": s.get("label") or n} for n, s in slots.items()}
        for name in ("state.json", "leases.json"):
            data = load_json(old / name, None)
            if data and not (HERE / name).exists():
                write_json(HERE / name, data)
        print(f"note: flow 1.2 keeps this machine's state in {HERE}; took over the slots, ports and leases from {old}")
    save_local(m)


def adopt_slots():
    """Save slots that only this machine knew (flow <= 1.1) in flow.json, so every device gets them."""
    m = local()
    legacy = m.get("legacySlots")
    if not legacy or is_agent():
        return
    shared = dict(project().get("slots") or {})
    added, clash = [], {}
    for n, s in legacy.items():
        cur = shared.get(n)
        if cur is None:
            shared[n] = s
            added.append(n)
        elif int(cur.get("placeId", 0)) != int(s["placeId"]):
            clash[n] = s
    if added:
        save_slots(shared)
        print(f"note: saved this machine's slots {', '.join(added)} in {project_file().name}: commit it so other "
              "devices get them")
    m = local()
    if clash:
        m.setdefault("slots", {}).update(clash)
        print(f"WARNING: {', '.join(clash)} use other places in {project_file().name}; this machine keeps its own "
              f"(in {LOCAL}). Give them other names with `flow slot <name> <placeId>` to share them.")
    m.pop("legacySlots", None)
    save_local(m)


def slot_defs():
    """{name: {placeId, label}} of the slots on this machine, in order: flow.json's (shared by every device; a
    slot with "hosts" only on those machines), then this machine's own."""
    out = {}
    for name, s in (project().get("slots") or {}).items():
        hosts = [h.upper() for h in s.get("hosts", [])]
        if not hosts or host() in hosts:
            out[name] = {"placeId": int(s["placeId"]), "label": s.get("label") or name}
    m = local()
    for name, s in (m.get("slots") or m.get("legacySlots") or {}).items():
        out[name] = {"placeId": int(s["placeId"]), "label": s.get("label") or name}
    return out


def main_port():
    """The port of the main place: servePort in the main checkout's default.project.json."""
    return load_json(main_checkout() / "default.project.json", {}).get("servePort", 34872)


_OTHER = None


def other_ports():
    """Ports slots must not get: other projects' on this machine (their main place and their slots), and the
    project's own reservedPorts (flow.json: ports its other tools listen on)."""
    global _OTHER
    if _OTHER is not None:
        return _OTHER
    mine = os.path.normcase(str(main_checkout()))
    used, names = {int(p) for p in project().get("reservedPorts") or []}, set()
    for path, e in load_json(REGISTRY, {}).items():
        if os.path.normcase(path) == mine or not Path(path).exists():
            continue
        names.add(re.sub(r"[^\w.-]", "_", Path(path).name))
        used.add(e.get("main", 0))
        used.update(e.get("slots", {}).values())
    for path in LEGACY_ROOT.glob("*/config.json"):  # projects still on flow <= 1.1
        if path.parent.name in names or path.parent.name == project_key():
            continue
        c = load_json(path, {})
        used.update(s.get("port", 0) for s in c.get("slots", {}).values())
        used.add(c.get("mainPort", 0))
    used.add(DISCOVERY_PORT)
    used.discard(0)
    used.discard(None)
    _OTHER = used
    return used


def note_ports(slots):
    """Record this project's ports machine-wide, so no other project hands them out."""
    reg = load_json(REGISTRY, {})
    gone = [p for p in reg if not Path(p).exists()]
    for p in gone:
        reg.pop(p)
    key = str(main_checkout())
    entry = {"main": main_port(), "slots": slots}
    if gone or reg.get(key) != entry:
        reg[key] = entry
        write_json(REGISTRY, reg)


_CFG = None


def config():
    """{"slots": {name: {placeId, label, port}}, "default": name} for this machine. A slot without a port gets
    the main place port + its position, or the next free port after that."""
    global _CFG
    if _CFG is None:
        defs = slot_defs()
        m = local()
        ports = m["ports"]
        used = other_ports() | {main_port()}
        changed = False
        for i, n in enumerate(defs, 1):
            if n not in ports:
                p = main_port() + i
                while p in used or p in ports.values():
                    p += 1
                ports[n] = p
                changed = True
        if changed:
            write_json(LOCAL, m)
        note_ports({n: ports[n] for n in defs})
        default = m.get("default") if m.get("default") in defs else next(iter(defs), None)
        _CFG = {"slots": {n: {**d, "port": ports[n]} for n, d in defs.items()}, "default": default}
        flowui.SLOT_NAMES = set(defs)
    return _CFG


def reconfig():
    global _CFG
    _CFG = None
    return config()


def pick_slot(cfg, name):
    if not cfg["slots"]:
        die(f"no slots on this machine yet. add one: flow slot <name> <placeId>  (saved in {project_file().name})")
    slot = name or cfg["default"] or next(iter(cfg["slots"]))
    if slot not in cfg["slots"]:
        die(f"unknown slot '{slot}'. slots: {', '.join(cfg['slots'])}")
    return slot, cfg["slots"][slot]


def check_slots(cfg, names):
    for n in names:
        if n not in cfg["slots"]:
            tree = main_checkout() / ".claude" / "worktrees" / n
            hint = f" To serve the worktree {n} instead of a stage: flow up <slot> --tree {n}" if tree.exists() else ""
            known = ", ".join(cfg["slots"]) or "none yet (flow slot <name> <placeId>)"
            die(f"unknown slot '{n}'. slots: {known}.{hint}")


def slot_args(a):
    names = list(getattr(a, "slots", None) or [])
    for k in ("slot", "slot_pos"):
        if getattr(a, k, None):
            names.append(getattr(a, k))
    return list(dict.fromkeys(names))


def one_slot(a):
    names = slot_args(a)
    if len(names) > 1:
        die(f"give one slot, not {', '.join(names)}")
    return names[0] if names else None


def port_list(slots):
    cfg = config()
    return ", ".join(f"{s} [{cfg['slots'][s]['port']}]" for s in slots)


# ---------------------------------------------------------------- servers

def in_job():
    """True when this process runs inside a Windows job object. rokit runs every tool in a job that is killed
    when the tool exits, which would take any server started from here down with it."""
    if not WINDOWS:
        return False
    import ctypes

    result = ctypes.c_int(0)
    k32 = ctypes.windll.kernel32
    k32.GetCurrentProcess.restype = ctypes.c_void_p
    ok = k32.IsProcessInJob(ctypes.c_void_p(k32.GetCurrentProcess()), None, ctypes.byref(result))
    return bool(ok and result.value)


def spawn_detached(cmd, cwd, log):
    """Start a long-lived server writing to log and return its (launcher) pid. Outside a job a plain Popen is
    enough; inside one (rokit) the process is created by WMI instead, so it is not part of the job and outlives
    flow. The WMI process gets the user's normal environment, not this one."""
    Path(log).parent.mkdir(parents=True, exist_ok=True)
    if not in_job():
        with open(log, "w") as lf:
            return subprocess.Popen(cmd, cwd=cwd, stdout=lf, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                    creationflags=NO_WINDOW | 0x00000200).pid  # NO_WINDOW | NEW_PROCESS_GROUP
    inner = f'{subprocess.list2cmdline(cmd)} > "{log}" 2>&1'
    return create_outside_job(f'cmd.exe /d /s /c "{inner}"', cwd, cmd[0])


def create_outside_job(line, cwd, what, show=False):
    """Start a command line through WMI and return its pid. WMI's process is not part of rokit's job, which kills
    everything in it when flow exits. It gets the user's normal environment, not this one."""
    q = lambda s: "'" + str(s).replace("'", "''") + "'"  # noqa: E731
    ps = (
        # ShowWindow: 1 shows the window (SW_SHOWNORMAL), 0 hides it (SW_HIDE)
        f"$s = New-CimInstance -ClassName Win32_ProcessStartup -ClientOnly -Property @{{ShowWindow=[uint16]{int(show)}}};"
        f"$r = Invoke-CimMethod -ClassName Win32_Process -MethodName Create -Arguments @{{CommandLine={q(line)};"
        f"CurrentDirectory={q(cwd)}; ProcessStartupInformation=$s}};"
        "if ($r.ReturnValue -ne 0) { exit [int]$r.ReturnValue }; $r.ProcessId"
    )
    p = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps], capture_output=True,
                       text=True, creationflags=NO_WINDOW)
    pid = p.stdout.strip().splitlines()[-1] if p.stdout.strip() else ""
    if p.returncode != 0 or not pid.isdigit():
        die(f"could not start {what} outside rokit's job (WMI): {(p.stdout + p.stderr).strip()[-300:]}")
    return int(pid)


_SNAP = None


def process_names():
    """{pid: exe name in lower case}. Asks Windows directly: tasklist took up to 46 s on a busy PC, and waiting
    jobs ask every second."""
    if not WINDOWS:
        return {}
    import ctypes
    from ctypes import wintypes

    class Entry(ctypes.Structure):
        _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD), ("pid", wintypes.DWORD),
                    ("heap", ctypes.c_size_t), ("module", wintypes.DWORD), ("threads", wintypes.DWORD),
                    ("parent", wintypes.DWORD), ("priority", wintypes.LONG), ("flags", wintypes.DWORD),
                    ("name", ctypes.c_wchar * 260)]

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    k32.Process32FirstW.argtypes = k32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(Entry)]
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    h = k32.CreateToolhelp32Snapshot(2, 0)  # TH32CS_SNAPPROCESS
    if h in (None, ctypes.c_void_p(-1).value):
        die(f"Windows refused flow the process list (error {ctypes.get_last_error()})")
    names, e = {}, Entry(dwSize=ctypes.sizeof(Entry))
    try:
        more = k32.Process32FirstW(h, ctypes.byref(e))
        while more:
            names[e.pid] = e.name.lower()
            more = k32.Process32NextW(h, ctypes.byref(e))
    finally:
        k32.CloseHandle(h)
    return names


def snapshot(fresh=False):
    """(listening {port: pid}, established connections {port: count}, process names {pid: exe}): one netstat
    and one process list, reused for 2 seconds."""
    global _SNAP
    if fresh or _SNAP is None or time.time() - _SNAP[0] > 2:
        listen, est = {}, {}
        for line in run(["netstat", "-ano", "-p", "TCP"]).stdout.splitlines():
            parts = line.split()
            if len(parts) < 5 or parts[0] != "TCP" or not parts[4].isdigit():
                continue
            port = parts[1].rsplit(":", 1)[-1]
            if not port.isdigit():
                continue
            if parts[3] == "LISTENING":
                listen[int(port)] = int(parts[4])
            elif parts[3] == "ESTABLISHED":
                est[int(port)] = est.get(int(port), 0) + 1
        _SNAP = (time.time(), listen, est, process_names())
    return _SNAP[1:]


def forget_snapshot():
    global _SNAP
    _SNAP = None


def rojo_listeners():
    """{port: pid} of every rojo process listening on this machine."""
    listen, _, names = snapshot()
    return {port: pid for port, pid in listen.items() if names.get(pid, "").startswith("rojo")}


def listening(port):
    return port in snapshot()[0]


def connections(port):
    return snapshot()[1].get(port, 0)


def pid_alive(pid):
    return pid in snapshot()[2]


def kill_tree(pid):
    run(["taskkill", "/PID", str(pid), "/T", "/F"])
    forget_snapshot()


def log_path(slot):
    return HERE / f"rojo-{slot}.log"


def log_tail(slot, n=6):
    try:
        text = re.sub(r"\x1b\[[0-9;]*m", "", log_path(slot).read_text(encoding="utf-8", errors="replace"))
    except OSError:
        return ""
    lines = [l for l in text.strip().splitlines() if l.strip() and l.strip() != "[ERROR rojo]"]
    crash = next((i for i, l in enumerate(lines) if "Rojo crashed" in l), None)
    lines = [lines[crash]] + [l for l in lines[crash + 1:] if "Details" in l or "in file" in l] if crash is not None else lines
    return "\n".join("   " + l for l in lines[-n:])


def crashed(slot):
    try:
        return "Rojo crashed" in log_path(slot).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False


ROBLOX_DIR = Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "Roblox"
FLOW_PLUGIN = ROBLOX_DIR / "Plugins" / "RojoFlowPlugin.rbxm"  # where `rojo-flow plugin install` puts it
FLOW_PLUGIN_STAMP = Path.home() / ".flow" / "rojo-flow-plugin.json"  # which rojo-flow installed that file
PLACES = Path.home() / ".flow" / "places.json"  # {placeId: {port, slot, project}}: rojo-flow serves it to Studio
DISCOVERY_PORT = 34870  # rojo-flow servers serve PLACES here; slots never get it


def rojo_flow():
    """The rojo-flow executable: FLOW_ROJO_FLOW (a path, for testing a build), else rojo-flow on PATH."""
    exe = os.environ.get("FLOW_ROJO_FLOW") or shutil.which("rojo-flow")
    if not exe:
        die("rojo-flow is not installed. flow serves slots with it (https://github.com/riesegarder/rojo-flow): "
            "`rokit add --global riesegarder/rojo-flow`, then `rokit trust riesegarder/rojo-flow`")
    return exe


def ensure_flow_plugin(exe):
    """Install rojo-flow's Studio plugin when it's missing, or was installed by another rojo-flow version or
    changed since. Studio loads the new file by itself, no restart."""
    version = run([exe, "--version"]).stdout.strip()
    try:
        st = FLOW_PLUGIN.stat()
        key = [st.st_mtime, st.st_size]
    except OSError:
        key = None
    if key and load_json(FLOW_PLUGIN_STAMP, {}) == {"version": version, "key": key}:
        return
    r = run([exe, "plugin", "install"], label="Installing the rojo-flow Studio plugin")
    if r.returncode != 0:
        print(f"WARNING: `rojo-flow plugin install` failed, Studio won't sync by itself:\n{(r.stdout + r.stderr).strip()}")
        return
    st = FLOW_PLUGIN.stat()
    write_json(FLOW_PLUGIN_STAMP, {"version": version, "key": [st.st_mtime, st.st_size]})
    print(f"installed the rojo-flow Studio plugin ({version}); open Studios load it by themselves")


def places_set(slot, sinfo, port):
    """Tell rojo-flow's plugin which port serves this slot's place."""
    places = load_json(PLACES, {})
    places[str(sinfo["placeId"])] = {"port": port, "slot": slot, "project": str(main_checkout())}
    write_json(PLACES, places)


def places_drop(slot=None, port=None):
    """Forget this project's entry for slot, or any entry on port: the plugin stops looking for it."""
    places = load_json(PLACES, {})
    mine = os.path.normcase(str(main_checkout())) if slot else None
    keep = {pid: e for pid, e in places.items()
            if not ((slot and e.get("slot") == slot and os.path.normcase(e.get("project", "")) == mine)
                    or (port and e.get("port") == port))}
    if keep != places:
        write_json(PLACES, keep)


def semver(text):
    m = re.search(r"(\d+)\.(\d+)\.(\d+)", text or "")
    return tuple(int(x) for x in m.groups()) if m else None


def plugin_problems():
    """Warnings about Studio's side of the sync."""
    if FLOW_PLUGIN.exists():
        return []
    return [f"note: the rojo-flow Studio plugin isn't in {FLOW_PLUGIN.parent} yet; `flow up` installs it"]


def plugin_reconnects():
    """True when Studio syncs a slot by itself after its server (re)starts: the rojo-flow plugin is installed.
    FLOW_ROJO_RECONNECT=1/0 overrides the detection."""
    env = os.environ.get("FLOW_ROJO_RECONNECT")
    if env in ("0", "1"):
        return env == "1"
    return FLOW_PLUGIN.exists()


def studio_connected(port):
    forget_snapshot()
    return bool(rojo_listeners().get(port)) and connections(port) > 0


def await_reconnect(slots, quiet=False, timeout=30):
    """Studio's plugin reconnects to these slots by itself: say so, wait until it has, say that too.
    Returns the slots that didn't come back (they need a manual Connect)."""
    cfg = config()
    if not quiet:
        notify("flow: reconnecting", port_list(slots))
    left = list(slots)
    end = time.time() + timeout
    with busy(f"Waiting for Studio to reconnect to {', '.join(slots)}"):
        while left and time.time() < end:
            time.sleep(1)
            left = [s for s in left if not studio_connected(cfg["slots"][s]["port"])]
    back = [s for s in slots if s not in left]
    if back:
        print(f"Studio reconnected by itself: {port_list(back)}")
        if not quiet:
            notify("flow: reconnected", port_list(back))
    if left:
        print(f"WARNING: Studio didn't reconnect within {timeout}s: {port_list(left)}. "
              + ("Is the place still open in Studio?" if plugin_reconnects() else "Press Connect there."))
        if not quiet:
            notify("flow: connect Studio", port_list(left))
    return left


def await_open(slots, quiet=False, timeout=8, hint=True):
    """Slots Studio wasn't connected to: rojo-flow's plugin syncs each one by itself once its place is open, so
    wait briefly for places that already are, and say which ones still need opening."""
    cfg = config()
    left = list(slots)
    end = time.time() + timeout
    with busy(f"Waiting for Studio to sync {', '.join(slots)}"):
        while left and time.time() < end:
            time.sleep(1)
            left = [s for s in left if not studio_connected(cfg["slots"][s]["port"])]
    back = [s for s in slots if s not in left]
    if back:
        print(f"Studio synced by itself: {port_list(back)}")
    if left and hint:
        print("open these places in Studio (`flow open <slot>`); they sync by themselves: "
              + ", ".join(f"{s} ({cfg['slots'][s]['label']})" for s in left))
        if not quiet:
            notify("flow: open in Studio", port_list(left))
    return left


def rojo_up(port, timeout=25):
    end = time.time() + timeout
    with busy(f"Waiting for Rojo to answer on port {port}"):
        while time.time() < end:
            try:
                req = urllib.request.Request(f"http://127.0.0.1:{port}/api/rojo", headers={"Rojo-Flow": "1"})
                with urllib.request.urlopen(req, timeout=2) as r:
                    return r.status == 200
            except Exception:
                time.sleep(0.5)
    return None


# ---------------------------------------------------------------- Studio MCP: flow reads Studio itself

class StudioError(Exception):
    """kind says what can be done about it:
    unreachable  no exe answers (missing, crashed, hung before initialize)
    lost         the reply was lost (dropped, timed out, exe exited): the call may still have run
    busy         Studio is there but can't take the call now (wrong mode, place loading)
    stale        Studio has other code than was pushed (Rojo isn't syncing)
    refused      Studio answered with an error: retrying changes nothing"""

    def __init__(self, msg, kind="refused"):
        super().__init__(msg)
        self.kind = kind


LOST = ("target is not reachable",)
BUSY = ("datamodel is not available", "place is not open")
PROTOCOL = "2025-11-25"  # the newest one flow speaks; the exe answers with the one to use


def studio_log(msg):
    """What flow worked around (an exe that crashed, a lost reply), for whoever looks later: never a warning."""
    try:
        HERE.mkdir(parents=True, exist_ok=True)
        with open(HERE / "studio.log", "a", encoding="utf-8") as f:
            f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} [{os.getpid()}] {msg}\n")
    except OSError:
        pass


def process_path(pid):
    """Full path of a running process's exe, or None."""
    if not WINDOWS:
        return None
    import ctypes
    from ctypes import wintypes

    k32 = ctypes.WinDLL("kernel32")
    k32.OpenProcess.restype = wintypes.HANDLE
    h = k32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not h:
        return None
    try:
        buf, n = ctypes.create_unicode_buffer(1024), wintypes.DWORD(1024)
        ok = k32.QueryFullProcessImageNameW(wintypes.HANDLE(h), 0, buf, ctypes.byref(n))
        return buf.value if ok else None
    finally:
        k32.CloseHandle(wintypes.HANDLE(h))


class StudioMCP:
    """Roblox's StudioMCP.exe over stdio, the server behind Claude's roblox-studio MCP: every way flow has into an
    open Studio. Tries each exe until one answers, starts a fresh one when a call hangs or the exe dies, and
    repeats a lost call only when it is read-only."""

    def __init__(self):
        self.p = None
        self.path = None
        self.lines = queue.Queue()
        self.n = 0

    @staticmethod
    def exes():
        """The exes to try: the last one that worked, the running Studio's own, then every other, newest first."""
        env = os.environ.get("FLOW_STUDIO_MCP")
        if env:  # several, separated like PATH: tests and odd setups
            return [p for p in env.split(os.pathsep) if Path(p).exists()]
        found = []
        for p in (ROBLOX_DIR / "Versions").glob("*/StudioMCP.exe"):
            try:
                found.append((p.stat().st_mtime, str(p)))
            except OSError:
                pass
        first = []
        for pid, name in snapshot()[2].items():
            if name == "robloxstudiobeta.exe":
                path = process_path(pid)
                if path:
                    first.append(str(Path(path).with_name("StudioMCP.exe")))
        last = local().get("studioMcp")
        if last in first or not first:
            first.insert(0, last)
        out, seen = [], set()
        for p in first + [p for _, p in sorted(found, reverse=True)]:
            if p and os.path.normcase(p) not in seen and Path(p).exists():
                seen.add(os.path.normcase(p))
                out.append(p)
        return out

    def __enter__(self):
        self._connect()
        return self

    def __exit__(self, *exc):
        self._stop()

    def _connect(self, remember=True):
        exes = self.exes()
        if not exes:
            raise StudioError(f"StudioMCP.exe not found under {ROBLOX_DIR / 'Versions'}", "unreachable")
        tried = []
        for exe in exes:
            try:
                self._start(exe)
            except (StudioError, OSError) as e:
                self._stop()
                tried.append(f"{Path(exe).parent.name}: {e}")
                studio_log(f"{exe} didn't start: {e}")
                continue
            self.path = exe
            if remember and not os.environ.get("FLOW_STUDIO_MCP") and local().get("studioMcp") != exe:
                with lease_lock():
                    m = local()
                    m["studioMcp"] = exe
                    save_local(m)
            return
        raise StudioError("no StudioMCP.exe answers (" + "; ".join(tried) + ")", "unreachable")

    def _start(self, exe):
        self.lines = queue.Queue()
        self.p = subprocess.Popen([exe], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                  creationflags=NO_WINDOW)
        threading.Thread(target=self._read, args=(self.p, self.lines), daemon=True).start()
        self.request("initialize", {"protocolVersion": PROTOCOL, "capabilities": {},
                                    "clientInfo": {"name": "flow", "version": VERSION}}, timeout=MCP_START)
        self._send({"jsonrpc": "2.0", "method": "notifications/initialized"})

    def _stop(self):
        try:
            self.p.stdin.close()  # the exe exits by itself; kill is for one that hangs
        except Exception:
            pass
        try:
            self.p.kill()
            self.p.wait(5)
        except Exception:
            pass

    def restart(self):
        self._stop()
        self._connect(remember=False)

    @staticmethod
    def _read(p, lines):
        for line in p.stdout:
            lines.put(line)
        lines.put(None)

    def _send(self, msg):
        self.p.stdin.write((json.dumps(msg) + "\n").encode("utf-8"))
        self.p.stdin.flush()

    def request(self, method, params, timeout=15):
        self.n += 1
        mid = self.n
        try:
            self._send({"jsonrpc": "2.0", "id": mid, "method": method, "params": params})
        except (OSError, ValueError) as e:
            raise StudioError(f"Studio MCP exited ({e})", "lost")
        end = time.time() + timeout
        while True:
            try:
                line = self.lines.get(timeout=max(0.05, end - time.time()))
            except queue.Empty:
                if time.time() >= end:
                    raise StudioError(f"Studio MCP didn't answer {method} within {timeout}s", "lost")
                continue
            if line is None:
                raise StudioError("Studio MCP exited", "lost")
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            if msg.get("id") == mid:
                if "error" in msg:
                    raise StudioError(str(msg["error"].get("message", msg["error"])))
                return msg.get("result") or {}

    def call(self, name, args, timeout=15):
        """One tool call: its content list. Errors are sorted into StudioError kinds."""
        r = self.request("tools/call", {"name": name, "arguments": args}, timeout)
        content = [c for c in r.get("content", []) if isinstance(c, dict)]
        if r.get("isError"):
            text = "\n".join(c.get("text", "") for c in content).strip()
            low = text.lower()
            kind = ("lost" if any(x in low for x in LOST) else "busy" if any(x in low for x in BUSY) else "refused")
            raise StudioError(text[-600:] or f"{name} failed", kind)
        return content

    def tool(self, name, args, timeout=15, read_only=False):
        """A tool call's text. A lost reply restarts the exe; only a read-only call is then repeated, once."""
        try:
            content = self.call(name, args, timeout)
        except StudioError as e:
            if e.kind != "lost":
                raise
            studio_log(f"{name}: {e}; starting a fresh exe")
            self.restart()
            if not read_only:
                raise
            content = self.call(name, args, timeout)
            studio_log(f"{name}: worked on the second try")
        return "\n".join(c.get("text", "") for c in content)

    def studios(self):
        return json.loads(self.tool("list_roblox_studios", {}, read_only=True) or "{}").get("studios", [])

    def studios_for(self, place_id):
        return [s["id"] for s in self.studios() if int(s.get("placeId") or 0) == int(place_id)]

    def luau(self, studio_id, code, datamodel="Edit", timeout=15, read_only=False):
        return self.tool("execute_luau", {"studio_id": studio_id, "datamodel_type": datamodel, "code": code}, timeout,
                         read_only)

    def mode(self, studio_id):
        """(mode, available datamodels) of a Studio: ("Edit", {"Edit"}), ("Play", {"Client", "Server"}), ..."""
        text = self.tool("get_studio_state", {"studio_id": studio_id}, read_only=True)
        mode = re.search(r"Current Studio Mode:\s*(\w+)", text)
        dms = re.search(r"Available DataModels:\s*(.+)", text)
        if not mode:
            raise StudioError(f"can't read the Studio state: {text.strip()[:200]}")
        return mode.group(1), {d.strip() for d in (dms.group(1) if dms else "").split(",") if d.strip()}


MCP_START = 10  # seconds an exe gets to answer initialize


def find_studio(place_id):
    """(studio_id, None) of the Studio that has this place open, or (None, why not)."""
    try:
        with StudioMCP() as mcp:
            ids = mcp.studios_for(place_id)
    except (StudioError, OSError, ValueError) as e:
        return None, f"the Studio MCP didn't answer: {e}"
    if not ids:
        return None, f"no open Studio has place {place_id} (or Studio's MCP server is off)"
    return ids[0], None


STAMP_TAG = "flowstamp="


def stamp_check(place_id, want, timeout=20):
    """Read the FlowStamp back from the Studio that has place_id open (Edit datamodel, read-only) until it equals
    want. Returns (status, studio_id, detail): "synced" (detail: how long it took), "stale" (detail: Studio's
    value) or "unavailable" (detail: why flow couldn't read it)."""
    code = f'{stamp_lookup()} return "{STAMP_TAG}" .. tostring(v and v.Value)'
    start = time.time()
    try:
        with StudioMCP() as mcp, busy("Reading the stamp back from Studio"):
            ids = mcp.studios_for(place_id)
            if not ids:
                return "unavailable", None, f"no open Studio has place {place_id} (or Studio's MCP server is off)"
            have = None
            while True:
                for sid in ids:
                    out = mcp.luau(sid, code, read_only=True).strip()
                    have = out.split(STAMP_TAG, 1)[1] if STAMP_TAG in out else out
                    if have == want:
                        return "synced", sid, f"{time.time() - start:.1f}s"
                if time.time() - start > timeout:
                    return "stale", ids[0], have
                time.sleep(0.5)
    except (StudioError, OSError, ValueError) as e:
        return "unavailable", None, str(e)


def state():
    return load_json(STATE, {})


def save_state(s):
    write_json(STATE, s)


def slot_report(cfg, slot):
    """(slot settings, state entry, running, Studio connections). Running means a rojo listens on the slot's
    port, whatever pid state.json recorded; the entry is refreshed when it's off."""
    sinfo = cfg["slots"][slot]
    pid = rojo_listeners().get(sinfo["port"])
    st = state()
    info = st.get(slot)
    if pid and (not info or info.get("pid") != pid or info.get("port") != sinfo["port"]):
        info = {"pid": pid, "port": sinfo["port"], "worktree": (info or {}).get("worktree") or str(stage_path(slot)),
                "started": (info or {}).get("started", time.time())}
        st[slot] = info
        save_state(st)
    running = bool(pid)
    n = connections(sinfo["port"]) if running else 0
    if running and bool(n) == ("alone" in info):  # remember since when the server has had no Studio
        if n:
            info.pop("alone")
        else:
            info["alone"] = time.time()
        st[slot] = info
        save_state(st)
    return sinfo, info, running, n


ALONE_AFTER = 5 * 60  # a server this long without a Studio: its place isn't open, and nothing will connect


def alone_note(slot, info, n, running=True):
    """When a slot's server has had no Studio for a while: say so, with the fix. Else ''."""
    since = (info or {}).get("alone")
    if not running or n or not since or time.time() - since < ALONE_AFTER:
        return ""
    return (f"{slot}'s server has had no Studio for {ago(since).replace(' ago', '')}: no open Studio has its place. "
            f"`flow open {slot}` opens it and keeps the server")


def stop_slot(slot):
    """Stop the slot's server: any rojo on the slot's port (or the port state.json recorded), and the launcher
    state.json recorded if it's still there."""
    places_drop(slot=slot)
    st = state()
    info = st.pop(slot, None) or {}
    ports = {config()["slots"].get(slot, {}).get("port"), info.get("port")} - {None}
    forget_snapshot()
    stopped = False
    for port in ports:
        pid = rojo_listeners().get(port)
        if pid:
            kill_tree(pid)
            stopped = True
    pid = info.get("pid")
    if pid and snapshot()[2].get(pid) in ("cmd.exe", "rojo.exe", "rojo-flow.exe"):
        kill_tree(pid)
        stopped = True
    if stopped:
        time.sleep(0.5)
        forget_snapshot()
    save_state(st)
    return stopped


def check_origin(main):
    """Warn when local main is missing commits from origin/main (pushed from elsewhere)."""
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0")
    try:
        p = subprocess.run(["git", "fetch", "--quiet", "origin", "main"], cwd=main, capture_output=True,
                           text=True, timeout=30, env=env, creationflags=NO_WINDOW)
        fetched = p.returncode == 0
    except subprocess.TimeoutExpired:
        fetched = False
    if not fetched:
        print("WARNING: could not fetch origin (offline or no access); comparing against the last fetched origin/main")
    behind = count(main, "main..origin/main")
    ahead = count(main, "origin/main..main")
    if behind:
        print(f"WARNING: local main is {behind} commit(s) behind origin/main: changes from another device or "
              f"person aren't here. Pull before starting sessions: git -C \"{main}\" pull --ff-only")
    else:
        print("local main has everything on origin/main")
    if ahead:
        print(f"note: local main has {ahead} unpushed commit(s). New sessions start from origin/main; "
              "`flow doctor` rebases them onto local main.")
    print()


def cmd_up(a):
    if a.tree or a.all:
        user_only("up")
    cfg = config()
    names = slot_args(a)
    if a.all:
        if names or a.tree:
            die("--all serves every slot's stage; give no slot names and no --tree")
        targets = list(cfg["slots"])
    else:
        check_slots(cfg, names)
        targets = names or [pick_slot(cfg, None)[0]]
    if a.tree and len(targets) > 1:
        die("--tree serves one worktree: give one slot")
    targets = may_start("up", targets) or targets
    low_memory(cfg, targets, a.low_memory)
    check_origin(main_checkout())
    up_slots(targets, tree=a.tree, base=a.base, quiet=a.quiet, open_studio=not a.no_open)


def up_slots(targets, tree=None, base="main", quiet=False, open_studio=True):
    cfg = config()
    main = main_checkout()
    done, auto = [], []
    for slot in targets:
        sinfo = cfg["slots"][slot]
        print(f"--- {slot} ({sinfo['label']})")
        if tree:
            wt = main / ".claude" / "worktrees" / tree
            if wt.exists():
                print(f"worktree exists, reusing: {wt}")
            else:
                branch = f"claude/{tree}"
                have = run(["git", "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"], cwd=main).returncode == 0
                cmd = ["git", "worktree", "add", str(wt)] + ([branch] if have else ["-b", branch, base])
                run(cmd, cwd=main, check=True)
                print(f"worktree created: {wt} ({branch})")
        else:
            wt = stage_path(slot)
            if not wt.exists():
                run(["git", "worktree", "add", "--detach", str(wt), base], cwd=main, check=True)
                print(f"stage created: {wt}")
            else:
                print(f"stage: {wt}")
        if serve(slot, sinfo, wt, main):
            auto.append(slot)
        else:
            done.append(slot)
    print()
    if done and plugin_reconnects():
        left = await_open(done, quiet, hint=not open_studio)
        if left and open_studio:
            open_places(cfg, left)
    elif not quiet and done:
        notify("flow: connect Studio", port_list(done))
    if auto:
        await_reconnect(auto, quiet)
    print("sessions claim a free slot with `flow doctor` and `flow push` their own worktree onto its stage")


PKG_DIRS = ("Packages", "ServerPackages", "DevPackages")


def wally_mark(tree):
    """Per-worktree file (in its git dir, never in Packages/) holding the wally hash it was installed from."""
    d = Path(run(["git", "rev-parse", "--git-dir"], cwd=tree).stdout.strip())
    return (d if d.is_absolute() else tree / d) / "flow-wally"


def wally_hash(tree):
    h = hashlib.sha1()
    for name in ("wally.toml", "wally.lock"):
        p = tree / name
        if p.exists():
            h.update(p.read_bytes().replace(b"\r\n", b"\n"))
    return h.hexdigest()


def packages_current(tree):
    if not (tree / "wally.toml").exists():
        return True  # no Wally packages in this project
    pk = tree / "Packages"
    mark = wally_mark(tree)
    return (pk.is_dir() and not pk.is_junction() and mark.exists()
            and mark.read_text(encoding="utf-8").strip() == wally_hash(tree))


def setup(tree):
    """Real installs, no links: rokit tools, wally packages (only when wally.toml/lock changed),
    sourcemap (every time), then package types. Returns (ok, message).
    Never call it on a tree a running rojo serves: reinstalling breaks rojo's sync of the package folders."""
    remove_junctions(tree)
    notes = []
    r = run(["rokit", "install"], cwd=tree) if (tree / "rokit.toml").exists() else None
    if r and r.returncode != 0:
        return False, f"rokit install failed: {(r.stdout + r.stderr).strip()[-300:]}"
    want = wally_hash(tree)
    mark = wally_mark(tree)
    installed = False
    if (tree / "wally.toml").exists() and not packages_current(tree):
        r = run(["wally", "install"], cwd=tree)
        if r.returncode != 0:
            return False, f"wally install failed: {(r.stdout + r.stderr).strip()[-300:]}"
        installed = True
        notes.append("wally install")
    r = run(["rojo", "sourcemap", "default.project.json", "-o", "sourcemap.json"], cwd=tree)
    if r.returncode != 0:
        return False, f"rojo sourcemap failed: {(r.stdout + r.stderr).strip()[-300:]}"
    notes.append("sourcemap")
    if installed:
        dirs = [f"{d}/" for d in PKG_DIRS if (tree / d).is_dir()]
        r = run(["wally-package-types", "--sourcemap", "sourcemap.json"] + dirs, cwd=tree)
        if r.returncode != 0:
            return False, f"wally-package-types failed: {(r.stdout + r.stderr).strip()[-300:]}"
        mark.write_text(want, encoding="utf-8")  # only after every step, so a failed run retries next time
        notes.append("package types")
    return True, "setup: " + ", ".join(notes)


def project_setup(tree):
    """The project's own setup commands for a new worktree: flow.json "setup", else `lune run setup` where the project
    has one (it also fetches what its checks need, like Roblox type definitions), else None (flow's own setup)."""
    cmds = project().get("setup")
    if cmds is None and (Path(tree) / ".lune" / "setup.luau").exists() and shutil.which("lune"):
        cmds = ["lune run setup"]
    return cmds or None


def needs_setup(tree):
    """A worktree that was never set up: no sourcemap, or (with the project's own setup) no .luau definitions folder."""
    tree = Path(tree)
    if not (tree / "default.project.json").exists():
        return False
    return not (tree / "sourcemap.json").exists() or bool(project_setup(tree) and not (tree / ".luau").is_dir()
                                                          and (main_checkout() / ".luau").is_dir())


def worktree_setup(tree):
    """Set up a new worktree the way the project does it (project_setup), else flow's own setup."""
    cmds = project_setup(tree)
    if not cmds:
        return setup(tree) if shutil.which("rojo") else (False, "rojo isn't installed")
    for cmd in cmds:
        with busy(cmd):
            p = subprocess.run(cmd, cwd=tree, shell=True, capture_output=True, text=True, encoding="utf-8",
                               errors="replace", creationflags=NO_WINDOW,
                               env={**os.environ, "FLOW_NO_SPINNER": "1", "NO_COLOR": "1"})
        if p.returncode != 0:
            return False, f"`{cmd}` failed: {(p.stdout + p.stderr).strip()[-400:]}"
    return True, "setup: " + ", ".join(f"`{c}`" for c in cmds)


def slot_place_ids():
    return [s["placeId"] for s in config()["slots"].values()]


def serve(slot, sinfo, wt, main):
    """Serve wt on the slot's port with rojo-flow. Returns True when Studio was connected to the old server on
    this port and its plugin reconnects by itself (rojo-flow's plugin), so nobody has to press Connect."""
    was = studio_connected(sinfo["port"])
    if stop_slot(slot):  # before setup: rojo stops syncing package folders that are reinstalled under it
        print(f"stopped the previous server on {slot}")
    regen_blink(wt)
    ok, msg = setup(wt)
    print(msg if ok else f"setup failed (continuing): {msg}")

    if is_stage(wt):  # a stage is main's code: it lacks places added since the last commit
        added = add_place_ids(wt / "default.project.json", slot_place_ids())
        if added:
            print(f"stage: added place(s) {', '.join(map(str, added))} to servePlaceIds")
    proj = load_json(wt / "default.project.json", {})
    if sinfo["placeId"] not in proj.get("servePlaceIds", []):
        print(f"WARNING: place {sinfo['placeId']} is not in servePlaceIds, Studio will refuse to sync")

    port = sinfo["port"]
    if port == proj.get("servePort"):
        die(f"slot {slot} uses port {port}, the main place's servePort: they would sync the same server. "
            f"Renumber the slots with `flow ports`.")
    forget_snapshot()
    if listening(port):
        pid = snapshot()[0][port]
        die(f"port {port} is used by {snapshot()[2].get(pid, 'another program')} (pid {pid}), not a flow server. "
            "Free it, or move the slots with `flow ports`.")

    exe = rojo_flow()
    ensure_flow_plugin(exe)
    log = log_path(slot)
    launcher = spawn_detached([exe, "serve", "--port", str(port), "default.project.json"], wt, log)
    if not rojo_up(port):
        kill_tree(launcher)
        die(f"rojo did not answer on {port}. log: {log}\n{log_tail(slot)}")
    forget_snapshot()
    pid = rojo_listeners().get(port, launcher)  # the real rojo-flow.exe, behind cmd and rokit's shim
    st = state()
    st[slot] = {"pid": pid, "port": port, "worktree": str(wt), "started": time.time()}
    save_state(st)
    places_set(slot, sinfo, port)

    print(f"setup ok, port {port}. Studio syncs {sinfo['label']} (place {sinfo['placeId']}) by itself once it's open.")
    print(f"FLOW_UP worktree={wt} port={port} slot={slot}")
    return was and plugin_reconnects()


def cmd_down(a):
    user_only("down")
    if a.port:
        pid = rojo_listeners().get(a.port)
        if not pid:
            die(f"no rojo is listening on port {a.port}")
        places_drop(port=a.port)
        kill_tree(pid)
        print(f"stopped rojo on port {a.port} (pid {pid})")
        return
    cfg = config()
    names = slot_args(a)
    if a.all or "all" in names:
        if set(names) - {"all"}:
            die("`down all` stops every slot; it takes no slot names")
        names = list(dict.fromkeys(list(cfg["slots"]) + list(state())))  # also servers whose slot left the config
        studios = {} if a.no_close else slot_studios(cfg, names)
        stopped = [n for n in names if stop_slot(n)]
        print(f"stopped {', '.join(stopped)}" if stopped else "nothing was running")
        close_studios(studios)
        return
    check_slots(cfg, names)
    names = names or [pick_slot(cfg, None)[0]]
    studios = {} if a.no_close else slot_studios(cfg, names)
    for slot in names:
        print(f"stopped {slot}" if stop_slot(slot) else f"{slot} was not running")
    close_studios(studios)


STUDIO_EXE = "robloxstudiobeta.exe"
PLACE_ARG = re.compile(r"placeId[:=\s]+(\d+)", re.I)


def studios_with(table, place_id, clients=()):
    """Pids in a process_table() of the Studios that have place_id open: its launch link names the place. A Studio
    whose link names no place (opened from its start page) counts when it's in clients, the pids connected to the
    slot's server."""
    found = []
    for pid, (_, line) in table.items():
        m = re.match(r'\s*"([^"]+)"|\s*(\S+)', line or "")
        if not m or PureWindowsPath(m.group(1) or m.group(2)).name.lower() != STUDIO_EXE:
            continue
        places = {int(p) for p in PLACE_ARG.findall(line)}
        if int(place_id) in places or (not places and pid in clients):
            found.append(pid)
    return sorted(found)


def port_clients(port):
    """Pids with an open connection to this local port."""
    pids = set()
    for line in run(["netstat", "-ano", "-p", "TCP"]).stdout.splitlines():
        parts = line.split()
        if (len(parts) == 5 and parts[0] == "TCP" and parts[3] == "ESTABLISHED" and parts[4].isdigit()
                and parts[2].rsplit(":", 1)[-1] == str(port)):
            pids.add(int(parts[4]))
    return pids


def slot_studios(cfg, slots):
    """{slot: Studio pids} for the slots' places. Read before the servers stop: their connections tell which
    Studio opened from its start page has the place."""
    slots = [s for s in slots if s in cfg["slots"]]
    if not WINDOWS or not slots:
        return {}
    table = process_table(STUDIO_EXE)
    if not table:
        return {}
    found = {s: studios_with(table, cfg["slots"][s]["placeId"], port_clients(cfg["slots"][s]["port"])) for s in slots}
    return {s: pids for s, pids in found.items() if pids}


CLOSE_WAIT = 15  # seconds Studio gets to close before flow says it's still open (a save question holds it)


def close_studios(studios):
    """Close the Studios like the window's X does: one with unsaved work asks first, and stays open until answered."""
    if not studios:
        return
    pending = {pid for pids in studios.values() for pid in pids}
    for pid in pending:
        run(["taskkill", "/PID", str(pid)])
    end = time.time() + CLOSE_WAIT
    with busy("Closing Studio"):
        while pending and time.time() < end:
            time.sleep(0.5)
            pending &= set(snapshot(fresh=True)[2])
    for slot, pids in studios.items():
        if any(p in pending for p in pids):
            print(f"{slot}'s Studio is still open: it may be asking to save. Answer it, or close it yourself")
        else:
            print(f"closed {slot}'s Studio")


def pull_main(main):
    """Fast-forward local main to origin/main. Returns False (and changes nothing) when it can't."""
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0")
    try:
        p = subprocess.run(["git", "fetch", "--quiet", "origin", "main"], cwd=main, capture_output=True,
                           text=True, timeout=60, env=env, creationflags=NO_WINDOW)
    except subprocess.TimeoutExpired:
        p = None
    if not p or p.returncode != 0:
        print("could not fetch origin (offline or no access)")
        return False
    behind, ahead = count(main, "main..origin/main"), count(main, "origin/main..main")
    if not behind:
        print("local main already has everything on origin/main")
        return True
    if ahead:
        print(f"local main has {ahead} unpushed commit(s) and is {behind} behind origin/main: diverged, "
              f"so no fast-forward. Merge or rebase by hand in {main}, then run this again.")
        return False
    branch = run(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=main).stdout.strip()
    if branch != "main":
        print(f"the main checkout is on '{branch}', not main: can't fast-forward. Switch to main first.")
        return False
    m = run(["git", "merge", "--ff-only", "origin/main"], cwd=main)
    if m.returncode != 0:
        print(f"fast-forward failed (uncommitted changes in the way?): {m.stdout}{m.stderr}")
        return False
    print(f"local main fast-forwarded by {behind} commit(s)")
    return True


def served_worktree(slot, main):
    prev = state().get(slot, {}).get("worktree")
    return Path(prev) if prev and Path(prev).exists() else stage_path(slot)


def cmd_restart(a):
    user_only("update" if a.pull else "restart")
    cfg = config()
    main = main_checkout()
    names = slot_args(a)
    check_slots(cfg, names)
    if a.pull and not pull_main(main):
        die("nothing was stopped. Fix main first, or use `flow restart` to restart without pulling.", 2)
    if a.all:
        targets = list(cfg["slots"])
    elif names:
        targets = names
    else:
        targets = [n for n in cfg["slots"] if slot_report(cfg, n)[2]]
    if not targets:
        print("no servers running; nothing to restart. (`flow up --all` starts every slot)")
        return
    manual, auto = [], []
    for slot in targets:
        sinfo = cfg["slots"][slot]
        wt = served_worktree(slot, main)
        if not wt.exists():
            run(["git", "worktree", "add", "--detach", str(wt), "main"], cwd=main, check=True)
            print(f"stage created: {wt}")
        print(f"--- {slot} ({sinfo['label']})")
        (auto if serve(slot, sinfo, wt, main) else manual).append(slot)
    print()
    if manual and plugin_reconnects():
        await_open(manual, a.quiet)
    elif manual:
        print(f"reconnect Studio on {', '.join(manual)}")
        if not a.quiet:
            notify("flow: reconnect Studio", port_list(manual))
    if auto:
        await_reconnect(auto, a.quiet)
    print("sessions then `flow push` again to refresh the stamp")


def cmd_ports(a):
    """Renumber the slots from the main place port: main + 1, main + 2, ... in slot order, skipping ports other
    projects or other programs use. Running servers move to their new port."""
    cfg = config()
    mp = main_port()
    mine = {s["port"] for s in cfg["slots"].values()}
    forget_snapshot()
    used = other_ports() | {mp} | {p for p in snapshot()[0] if p not in mine}
    plan, nxt = {}, mp + 1
    for n in cfg["slots"]:
        while nxt in used:
            nxt += 1
        plan[n] = nxt
        nxt += 1
    moves = {n: p for n, p in plan.items() if cfg["slots"][n]["port"] != p}
    for n, p in plan.items():
        old = cfg["slots"][n]["port"]
        print(f"{n} {cfg['slots'][n]['label']}: port {old}" + (f" -> {p}" if old != p else " (unchanged)"))
    if not moves:
        print(f"slot ports already count up from the main place port {mp}")
        return
    if a.dry_run:
        print("dry run: nothing changed. Run `flow ports` to renumber.")
        return
    user_only("ports")
    running = {n: served_worktree(n, main_checkout()) for n in moves if slot_report(cfg, n)[2]}
    for n in running:  # all first: a new port may be one another slot still has
        stop_slot(n)
    m = local()
    m["ports"].update(moves)
    save_local(m)
    cfg = config()
    for n, wt in running.items():
        print(f"--- {n} ({cfg['slots'][n]['label']})")
        serve(n, cfg["slots"][n], wt, main_checkout())
    print()
    if plugin_reconnects():
        print("rojo-flow's plugin looks the new ports up by itself; nothing to do in Studio")
        return
    print("Studio's Rojo plugin remembers the old port per place: enter the new port once in each of these places")
    for n in moves:
        print(f"  {cfg['slots'][n]['label']} (place {cfg['slots'][n]['placeId']}): localhost:{moves[n]}")
    if not a.quiet:
        notify("flow: connect Studio on the new ports", port_list(moves))


def process_table(name=None):
    """{pid: (parent pid, command line)} for every process (or every one with this exe name), via CIM."""
    where = f" -Filter \"Name='{name}'\"" if name else ""
    ps = (f"Get-CimInstance Win32_Process{where} | ForEach-Object "
          "{ \"$($_.ProcessId)`t$($_.ParentProcessId)`t$($_.CommandLine)\" }")
    p = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps], capture_output=True,
                       text=True, encoding="utf-8", errors="replace", creationflags=NO_WINDOW)
    table = {}
    for line in p.stdout.splitlines():
        parts = line.split("\t", 2)
        if len(parts) == 3 and parts[0].isdigit() and parts[1].isdigit():
            table[int(parts[0])] = (int(parts[1]), parts[2])
    return table


def heal():
    """Adopt servers this project started on a port no slot has (their launcher writes this project's
    `rojo-<slot>.log`, here or in flow 1.1's folder): the slot's port moves to it, no restart, so Studio stays
    connected. A server on the slot's own port needs nothing: running is decided by the port."""
    cfg = config()
    known = {s["port"] for s in cfg["slots"].values()} | other_ports() | {main_port()}
    strays = {port: pid for port, pid in rojo_listeners().items() if port not in known}
    if not strays:
        return
    table = process_table()
    dirs = "|".join(re.escape(str(d) + os.sep) for d in (HERE, LEGACY_ROOT / project_key()))
    log_re = re.compile(rf"(?:{dirs})rojo-([^\\/\"]+)\.log", re.I)
    m, st, changed = local(), state(), False
    for port, pid in strays.items():
        cur, slot = pid, None
        for _ in range(5):
            if cur not in table:
                break
            parent, line = table[cur]
            hit = log_re.search(line)
            if hit:
                slot = hit.group(1)
                break
            cur = parent
        if not slot or slot not in cfg["slots"] or rojo_listeners().get(cfg["slots"][slot]["port"]):
            continue
        old = cfg["slots"][slot]["port"]
        m["ports"][slot] = port
        st[slot] = {"pid": pid, "port": port, "worktree": str(stage_path(slot)), "started": time.time()}
        changed = True
        print(f"WARNING: {slot}'s server runs on port {port}, not {old}: flow lost track of it. Adopted it: "
              f"{slot} now uses port {port} (connect its Studio to localhost:{port}).")
    if changed:
        save_local(m)
        save_state(st)
        reconfig()


# ---------------------------------------------------------------- leases: one session per slot

def leases():
    return load_json(LEASES, {})


def save_leases(l):
    write_json(LEASES, l)


_MY_START = []


def my_start():
    """This process's start time, once (proc_start asks Windows)."""
    if not _MY_START:
        _MY_START.append(proc_start(os.getpid()))
    return _MY_START[0]


@contextlib.contextmanager
def lease_lock():
    """One claim at a time: three sessions running `flow doctor` at once all claimed the same slot."""
    path = HERE / "leases.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    end = time.time() + 20
    me = json.dumps({"pid": os.getpid(), "started": my_start()}).encode()
    while True:
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            try:
                os.write(fd, me)
            finally:
                os.close(fd)
            break
        except (FileExistsError, PermissionError):  # PermissionError: it is being deleted right now
            try:
                held = path.read_bytes()
                owner = json.loads(held) if held else None
                # left by a flow that was killed: its owner is gone (or, from an older flow, it's old)
                if (owner and not owner_alive(owner)) or time.time() - path.stat().st_mtime > 30:
                    if path.read_bytes() == held:
                        path.unlink(missing_ok=True)
                    continue
            except (OSError, ValueError):
                pass
            if time.time() > end:
                die(f"the slot leases are locked by another flow ({path}); try again")
            time.sleep(0.1)
    try:
        yield
    finally:
        patient(lambda: path.unlink(missing_ok=True))


STALE_HOURS = 2  # `flow release --stale` frees slots that saw no push for this long


def ago(t):
    s = time.time() - t
    return f"{s / 60:.0f} min ago" if s < 5400 else f"{s / 3600:.1f}h ago"


def proc_start(pid):
    """When a process started, or None when it isn't running. A pid alone can be another process by now."""
    if not WINDOWS:
        try:
            os.kill(pid, 0)
            return 1
        except OSError:
            return None
    import ctypes
    from ctypes import wintypes

    k32 = ctypes.WinDLL("kernel32")
    k32.OpenProcess.restype = wintypes.HANDLE
    h = k32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not h:
        return None
    try:
        code, t = wintypes.DWORD(), [ctypes.c_ulonglong() for _ in range(4)]
        k32.GetExitCodeProcess(wintypes.HANDLE(h), ctypes.byref(code))
        if code.value != 259:  # STILL_ACTIVE
            return None
        k32.GetProcessTimes(wintypes.HANDLE(h), *(ctypes.byref(x) for x in t))
        return t[0].value
    finally:
        k32.CloseHandle(wintypes.HANDLE(h))


def owner_alive(entry):
    """The process that wrote this lease, queue entry or play record still runs."""
    return bool(entry.get("pid")) and proc_start(entry["pid"]) == entry.get("started")


# A lease is {kind, tree, at}: "hold" (a session's, for interactive work) or "job" (one running command's). A
# running job adds {job, what, pid, started}, also to its own session's hold.
JOB_KEYS = ("job", "what", "pid", "started")


def booted():
    """When this machine started, or 0 when it can't be told."""
    if not WINDOWS:
        return 0
    import ctypes

    k32 = ctypes.WinDLL("kernel32")
    k32.GetTickCount64.restype = ctypes.c_ulonglong
    return time.time() - k32.GetTickCount64() / 1000


def job_live(lease):
    return bool(lease and lease.get("job")) and owner_alive(lease)


def hold_live(lease):
    return (bool(lease) and lease.get("kind") != "job" and Path(lease["tree"]).exists()
            and time.time() - lease["at"] < HOLD_MINUTES * 60 and lease["at"] > booted())


def lease_live(lease):
    return hold_live(lease) or job_live(lease)


def lease_of(tree):
    for slot, lease in leases().items():
        if same_path(lease["tree"], tree) and hold_live(lease) and slot in config()["slots"]:
            return slot
    return None


def touch_lease(slot, tree):
    l = leases()
    old = l.get(slot)
    l[slot] = {"kind": "hold", "tree": str(tree), "at": time.time()}
    if job_live(old):
        l[slot].update({k: old[k] for k in JOB_KEYS})
    save_leases(l)


def holder(lease):
    name = Path(lease["tree"]).name
    return f"{name}'s job ({lease['what']})" if job_live(lease) else name


def stage_served(cfg, slot):
    _, info, running, n = slot_report(cfg, slot)
    return running and is_stage(info["worktree"]), n


def claim(tree, want=None):
    """This worktree's slot: its live lease, else a free served stage (Studio-connected ones first)."""
    with lease_lock():
        cfg = config()
        have = lease_of(tree)
        if have and (not want or want == have):
            touch_lease(have, tree)
            return have, False
        if want:
            pick_slot(cfg, want)
            lease = leases().get(want)
            if lease and lease_live(lease) and not same_path(lease["tree"], tree):
                die(f"{want} is held by {holder(lease)}. Never take another session's Studio; "
                    "run `flow doctor` without a slot to get a free one.", 2)
            if have:
                release(have)
            touch_lease(want, tree)
            return want, True
        free = []
        for slot in cfg["slots"]:
            lease = leases().get(slot)
            if lease and lease_live(lease):
                continue
            served, n = stage_served(cfg, slot)
            if served:
                free.append((0 if n else 1, slot != cfg["default"], slot))
        if not free:
            die("no free Studio slot: every served stage is held by another session (or nothing is served). "
                "Ask the user to open another scratch place and run `flow slot <name> <placeId>` (it serves it too), "
                "or end a finished session with `flow release` in its worktree. Run `flow status` to show them.", 2)
        slot = sorted(free)[0][2]
        touch_lease(slot, tree)
        return slot, True


def release(slot):
    """End the hold on a slot. A job running there keeps the slot until it ends."""
    l = leases()
    if job_live(l.get(slot)):
        l[slot]["kind"] = "job"
    else:
        l.pop(slot, None)
    save_leases(l)


def cmd_release(a):
    slot = one_slot(a)
    if a.stale:
        user_only("release --stale")
        config()  # slot names for the output
        with lease_lock():
            l = leases()
            gone = [s for s, lease in l.items() if not job_live(lease)
                    and (not Path(lease["tree"]).exists() or time.time() - lease["at"] > a.older_than * 3600)]
            for s in gone:
                l.pop(s)
            save_leases(l)
        print(f"released {', '.join(gone)}" if gone else f"no slot is idle for over {a.older_than:g}h")
        return
    with lease_lock():
        if slot:
            user_only("release <slot>")
            release(slot)
            print(f"released {slot}")
            return
        slot = lease_of(toplevel())
        if not slot:
            print("this worktree holds no slot")
            return
        release(slot)
    print(f"released {slot}; another session can claim it now")


def cmd_status(a):
    heal()
    cfg = config()
    ls = leases()
    if a.json:
        rows = []
        for slot in cfg["slots"]:
            sinfo, info, running, n = slot_report(cfg, slot)
            lease = ls.get(slot)
            live = bool(lease and lease_live(lease))
            rows.append({"slot": slot, "label": sinfo["label"], "placeId": sinfo["placeId"], "port": sinfo["port"],
                         "running": running, "studioConnected": bool(n),
                         "stage": info["worktree"] if running else None, "crashed": not running and crashed(slot),
                         "heldBy": Path(lease["tree"]).name if live else None,
                         "job": lease["what"] if job_live(lease) else None,
                         "idleMinutes": round((time.time() - lease["at"]) / 60) if live else None})
        sys.stdout.write(json.dumps({"mainPort": main_port(), "default": cfg["default"], "slots": rows}) + "\n")
        return
    if not cfg["slots"]:
        print("no slots on this machine yet: flow slot <name> <placeId>")
    for slot in cfg["slots"]:
        sinfo, info, running, n = slot_report(cfg, slot)
        lease = ls.get(slot)
        held = ", free"
        if lease and lease_live(lease):
            held = (f", held by {holder(lease)}, started {ago(lease['at'])}" if job_live(lease) else
                    f", held by {holder(lease)} (last push or job {ago(lease['at'])})")
        head = f"{slot} {sinfo['label']} port {sinfo['port']} place {sinfo['placeId']}"
        if running:
            conn = "Studio connected" if n else "NO Studio connected" + (
                f" for {ago(info['alone']).replace(' ago', '')} (`flow open {slot}`)" if alone_note(slot, info, n) else "")
            print(f"{head}: running, {conn}, tree {Path(info['worktree']).name}{held}")
        elif listening(sinfo["port"]):
            pid = snapshot()[0][sinfo["port"]]
            print(f"{head}: not running; the port is taken by {snapshot()[2].get(pid, '?')} (pid {pid}). "
                  "Move the slots with `flow ports`")
        elif crashed(slot):
            print(f"{head}: not running, Rojo crashed ({log_path(slot)}):\n{log_tail(slot)}")
        else:
            print(f"{head}: not running")
    print(f"main place port {main_port()} (slots must differ)")
    known = {s["port"] for s in cfg["slots"].values()} | other_ports() | {main_port()}
    for port, pid in sorted(rojo_listeners().items()):
        if port not in known:
            print(f"WARNING: rojo on port {port} (pid {pid}) belongs to no slot of any project: a stale server. "
                  f"Stop it with `flow down --port {port}`")
    print(f"state: {HERE}")
    clash = [slot for slot, s in cfg["slots"].items() if s["port"] == main_port()]
    if clash:
        print(f"WARNING: {', '.join(clash)} use the main place's port; renumber with `flow ports`")
    reserved = {int(p) for p in project().get("reservedPorts") or []}
    clash = [slot for slot, s in cfg["slots"].items() if s["port"] in reserved]
    if clash:
        print(f"WARNING: {', '.join(clash)} use a port in reservedPorts ({project_file().name}); renumber with `flow ports`")
    with lease_lock():
        queued = waiting()
    for i, e in enumerate(queued, 1):
        print(f"queue {i}: {e['what']} from {Path(e['tree']).name}" + (f", wants {e['slot']}" if e["slot"] else ""))
    for p in plugin_problems():
        print(p)
    for line in owed_lines():
        print(f"main {line}")
    print("(connected = an open TCP connection to the port; heuristic)")


def list_slots():
    cfg = config()
    if not cfg["slots"]:
        print("no slots on this machine yet: flow slot <name> <placeId>")
    for n, s in cfg["slots"].items():
        print(f"{n} {s['label']} port {s['port']} place {s['placeId']}" + (" (default)" if n == cfg["default"] else ""))
    elsewhere = [n for n in (project().get("slots") or {}) if n not in cfg["slots"]]
    if elsewhere:
        print(f"(other devices only: {', '.join(elsewhere)})")
    print(f"(slots: {project_file().name}; ports: {LOCAL})")


def place_id(text):
    """A place id from a number or a pasted link (roblox.com/games/<id>/..., ...?placeId=<id>)."""
    if text is None:
        return None
    text = str(text).strip()
    if text.isdigit():
        return int(text)
    m = re.search(r"/games/(\d+)", text) or re.search(r"[?&]placeId=(\d+)", text, re.I)
    if not m:
        die(f"'{text}' is neither a place id nor a roblox.com/games/<id> link")
    return int(m.group(1))


def cmd_slot(a):
    """Add, update or remove a slot. Slots are saved in flow.json, so every device gets them; ports stay per
    machine. Adding one also puts its place in servePlaceIds and serves it."""
    if not a.name:
        return list_slots()
    user_only("slot")
    shared = dict(project().get("slots") or {})
    m = local()
    own = dict(m.get("slots") or {})
    if a.remove:
        if a.name not in shared and a.name not in own:
            die(f"no slot '{a.name}'")
        if a.name in config()["slots"] and stop_slot(a.name):
            print(f"stopped {a.name}'s server")
        if shared.pop(a.name, None) is not None:
            save_slots(shared)
        m = local()
        own.pop(a.name, None)
        m["slots"] = own
        m["ports"].pop(a.name, None)
        save_local(m)
        with lease_lock():
            release(a.name)
        print(f"removed slot {a.name}")
        return
    cur = own.get(a.name) or shared.get(a.name) or {}
    a.place = place_id(a.place)
    if a.place is None and not cur:
        die(f"give its place id: flow slot {a.name} <placeId>")
    before = config()["slots"].get(a.name)
    entry = dict(cur)
    if a.place:
        entry["placeId"] = a.place
    entry["label"] = a.label or cur.get("label") or a.name
    if a.here:
        entry["hosts"] = sorted(set(entry.get("hosts", [])) | {host()})
    machine_only = a.name in own
    if machine_only:
        own[a.name] = entry
    else:
        shared[a.name] = entry
        save_slots(shared)
    m = local()
    m["slots"] = own
    if a.port:
        others = {p for n, p in m["ports"].items() if n != a.name and n in config()["slots"]}
        if a.port in other_ports() | {main_port()} | others:
            die(f"port {a.port} is already taken (main place {main_port()}, other slots, reservedPorts or other projects)")
        m["ports"][a.name] = a.port
    save_local(m)
    cfg = config()
    if a.name not in cfg["slots"]:
        print(f"saved {a.name} in {project_file().name}; it's for {', '.join(entry.get('hosts', []))}, not this machine")
        return
    s = cfg["slots"][a.name]
    where = f"{LOCAL} (this machine only)" if machine_only else f"{project_file().name}: commit it so other devices get it"
    print(f"saved slot {a.name}: {s['label']}, place {s['placeId']}, port {s['port']} (in {where})")

    proj = main_checkout() / "default.project.json"
    if a.no_add:
        if s["placeId"] not in load_json(proj, {}).get("servePlaceIds", []):
            print(f"WARNING: place {s['placeId']} is not in default.project.json servePlaceIds; Studio will refuse to sync")
    elif add_place_ids(proj, [s["placeId"]]):
        print(f"added place {s['placeId']} to default.project.json servePlaceIds (commit it)")

    if a.no_up:
        print(f"next: flow up {a.name}, then connect that place to localhost:{s['port']} (once)")
        return
    if slot_report(cfg, a.name)[2] and before and (before["port"], before["placeId"]) == (s["port"], s["placeId"]):
        print(f"{a.name} is already served on port {s['port']}; nothing to restart")
        return
    check_origin(main_checkout())
    up_slots([a.name], quiet=a.quiet, open_studio=not a.no_open)


def cmd_register(a):
    """Reserve this project's main-place port (servePort) so no slot, here or in another project, shares it.
    Keeps the current servePort when nobody uses it, else moves it to the next free port."""
    user_only("register")
    path = main_checkout() / "default.project.json"
    cur = main_port()
    taken = other_ports() | {s["port"] for s in config()["slots"].values()}
    port = cur
    if cur in taken:
        port = max(taken | {cur, 37844}) + 1
        text = re.sub(r'("servePort"\s*:\s*)\d+', rf"\g<1>{port}", read_raw(path), count=1)
        write_raw(path, text)
        print(f"servePort {cur} is already used: changed default.project.json to {port}")
    cfg = reconfig()
    print(f"main place port {port}")
    if [s["port"] for s in cfg["slots"].values()] != list(range(port + 1, port + 1 + len(cfg["slots"]))):
        print(f"note: `flow ports` renumbers the slots from {port}")


def cmd_where(a):
    heal()
    cfg = config()
    tree = toplevel()
    slot = lease_of(tree)
    if not slot:
        die("this worktree holds no slot yet; `flow doctor` claims one", 2)
    sinfo = cfg["slots"][slot]
    _, info, running, n = slot_report(cfg, slot)
    sid, why = find_studio(sinfo["placeId"])
    if a.json:
        out = {"slot": slot, "label": sinfo["label"], "placeId": sinfo["placeId"], "port": sinfo["port"],
               "studioConnected": bool(n), "studioId": sid, "stage": info["worktree"] if running else None}
        sys.stdout.write(json.dumps(out) + "\n")
        return
    print(f"slot={slot} label={sinfo['label']} place={sinfo['placeId']} port={sinfo['port']} "
          f"studio={'connected' if n else 'NOT connected'} stage={info['worktree'] if running else '(not served)'}")
    if sid:
        print(f"studio_id={sid}: use it for every Studio call, never another one")
    else:
        print(f"no studio_id: {why}. Use the roblox-studio studio_id whose placeId is {sinfo['placeId']}, never another one")


def cmd_doctor(a):
    """Session preflight: claims this worktree's slot, then checks everything flow can check."""
    heal()
    tree = toplevel()
    if is_stage(tree) or same_path(tree, main_checkout()):
        die("run this in your session's own worktree, not the main checkout or a stage", 2)
    slot, new = claim(tree, one_slot(a))
    cfg = config()
    sinfo = cfg["slots"][slot]
    _, info, running, n = slot_report(cfg, slot)
    print(f"{'claimed' if new else 'holding'} {slot}: {sinfo['label']}, place {sinfo['placeId']}, port {sinfo['port']}")
    ok = True

    def line(good, msg, fix=""):
        nonlocal ok
        ok = ok and good
        print(f"{'ok  ' if good else 'FAIL'} {msg}" + (f"  -> {fix}" if fix and not good else ""))

    synced, msg = sync_with_main(tree)
    line(synced, msg, "resolve it: `git rebase main`, fix the conflicts, `git rebase --continue`, then doctor again")
    crash = " (it crashed: `flow status` shows the log)" if not running and crashed(slot) else ""
    line(running, f"rojo server on {slot} (port {sinfo['port']}){crash}", f"ask the user to run `flow up {slot}`")
    line(running and is_stage(info["worktree"]), f"{slot} serves its stage (the flow push target)",
         f"ask the user to run `flow up {slot}` (no --tree)")
    line(running and n > 0, f"Studio ({sinfo['label']}) connected to it",
         f"ask the user to open {sinfo['label']} in Studio (`flow open {slot}`): it syncs by itself; `flow wait` in "
         "the background" if plugin_reconnects() else
         f"ask the user to press Connect in {sinfo['label']} (port {sinfo['port']}); `flow wait` in the background")
    for tool in ("stylua", "rojo", "rojo-flow", "git", "blink", "rokit", "wally", "luau-lsp"):
        line(shutil.which(tool) is not None, f"{tool} on PATH", "run `rokit install` in the repo")
    good, msg = setup(tree)
    line(good, msg, "fix the install error above, then doctor again")
    sid, why = find_studio(sinfo["placeId"])
    line(bool(sid), f"Studio has {sinfo['label']} open (studio_id {sid})" if sid else f"Studio has {sinfo['label']} "
         f"open: {why}", f"ask the user to open {sinfo['label']} in Studio (`flow open {slot}`)")
    for p in plugin_problems():
        print(p)
    if sid:
        print(f"use studio_id {sid} for every Studio call this session, never another Studio")
    print(f"this hold ends after {HOLD_MINUTES} min without a push or a job; done earlier: `flow release`")
    if not ok:
        sys.exit(1)


def cmd_wait(a):
    heal()
    cfg = config()
    slot, sinfo = pick_slot(cfg, a.slot or lease_of(toplevel()))
    end = time.time() + a.timeout
    n = 0
    with busy(f"Waiting for Studio ({sinfo['label']}) to connect on port {sinfo['port']}"):
        while time.time() < end:
            _, info, running, n = slot_report(cfg, slot)
            if not running:
                die(f"{slot} server is not running. Ask the user to run: flow up {slot}", 2)
            if n:
                break
            note = alone_note(slot, info, n)
            if note:
                die(note, 3)
            time.sleep(2)
    if not n:
        die(f"timed out after {a.timeout}s waiting for Studio on port {sinfo['port']}", 3)
    print(f"Studio connected on port {sinfo['port']}")
    dst = served_tree(slot)
    path = dst / stamp_path() if dst else None
    if not path or not path.exists():
        return
    value = path.read_text(encoding="utf-8").strip()
    status, sid, detail = stamp_check(sinfo["placeId"], value)
    if status == "synced":
        print(f"Studio synced: {sinfo['label']} has the last stamp {value} ({detail}). studio_id {sid}")
    elif status == "stale":
        die(f"Studio ({sinfo['label']}) has stamp {detail!r}, not the last push's {value}: Rojo isn't syncing. "
            "Test nothing; `flow verify` checks again.", 5)
    else:
        print(f"note: flow couldn't read the stamp from Studio ({detail}); check {value} yourself")


def cmd_log(a):
    """Show a slot's Rojo log (this worktree's slot, else the default one); -f keeps following it."""
    cfg = config()
    slot, _ = pick_slot(cfg, a.slot or lease_of(toplevel()))
    path = log_path(slot)
    if not path.exists():
        die(f"{slot} has no Rojo log yet ({path})")
    clean = lambda t: re.sub(r"\x1b\[[0-9;]*m", "", t)  # noqa: E731
    with open(path, encoding="utf-8", errors="replace") as fh:
        lines = fh.read().splitlines()
        sys.stdout.write("\n".join(clean(l) for l in lines[-a.lines:]) + ("\n" if lines else ""))
        if not a.follow:
            return
        sys.stderr.write(f"(following {path}; Ctrl+C stops)\n")
        try:
            while True:
                chunk = fh.read()
                if chunk:
                    sys.stdout.write(clean(chunk))
                    sys.stdout.flush()
                else:
                    time.sleep(0.5)
        except KeyboardInterrupt:
            pass


def cmd_port(a):
    """Print a slot's port (or the main place's with `main`), for scripts."""
    if a.slot == "main":
        sys.stdout.write(f"{main_port()}\n")
        return
    cfg = config()
    slot, sinfo = pick_slot(cfg, a.slot or lease_of(toplevel()))
    sys.stdout.write(f"{sinfo['port']}\n")


UNIVERSES = Path.home() / ".flow" / "universes.json"


def universe_of(place):
    """The universe (experience) id of a place, which Studio needs to open it. Asked from Roblox once, cached."""
    cache = load_json(UNIVERSES, {})
    if str(place) in cache:
        return cache[str(place)]
    req = urllib.request.Request(f"https://apis.roblox.com/universes/v1/places/{place}/universe",
                                 headers={"User-Agent": "flow"})
    with urllib.request.urlopen(req, timeout=10) as r:
        uid = json.load(r).get("universeId")
    if uid:
        cache[str(place)] = uid
        write_json(UNIVERSES, cache)
    return uid


def cmd_open(a):
    """Open the slots' places in Studio (a new device: every scratch place in one go). Already open ones are
    skipped."""
    if a.force or a.all:
        user_only("open")
    cfg = config()
    names = slot_args(a)
    if a.all:
        targets = list(cfg["slots"])
    else:
        check_slots(cfg, names)
        targets = names or [pick_slot(cfg, None)[0]]
    targets = may_start("open", targets) or targets
    low_memory(cfg, targets, a.low_memory)
    if is_agent() and not all(can_open(cfg, x) for x in targets):
        die("a Studio may already have it open: flow can't see every open place", 3)
    open_places(cfg, targets, force=a.force)


def studio_handler():
    """The exe Windows runs for roblox-studio: links (Studio's launcher), or None."""
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_CLASSES_ROOT, r"roblox-studio\shell\open\command") as k:
            cmd = winreg.QueryValueEx(k, "")[0]
    except OSError:
        return None
    m = re.match(r'\s*"([^"]+)"|\s*(\S+)', cmd)
    exe = m and (m.group(1) or m.group(2))
    return exe if exe and Path(exe).exists() else None


def launch_studio(uri):
    """Open a roblox-studio: link with Studio's launcher. Under rokit, flow runs in a job that kills everything in
    it when flow exits, Studio included (it started and died at once), so there Studio is created outside it."""
    exe = studio_handler()
    if exe and in_job():
        try:
            create_outside_job(subprocess.list2cmdline([exe, uri]), Path(exe).parent, "Studio", show=True)
            return True
        except SystemExit:  # die() already said why
            return False
    try:
        if not exe:
            os.startfile(uri)
            return True
        env = {k: v for k, v in os.environ.items() if not k.upper().startswith(("_PYI", "_MEI"))}
        subprocess.Popen([exe, uri], env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, close_fds=True,
                         creationflags=0x00000008 | 0x00000200)  # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
        return True
    except OSError as e:
        print(f"WARNING: couldn't start Studio ({exe or uri}): {e}")
        return False


def open_places(cfg, targets, force=False):
    """Open the slots' places in Studio, skipping ones a Studio already has. Returns the slots it opened."""
    try:
        with StudioMCP() as mcp:
            already = {int(s.get("placeId") or 0) for s in mcp.studios()}
    except (StudioError, OSError, ValueError):
        already = set()
    opened = []
    for slot in targets:
        s = cfg["slots"][slot]
        if s["placeId"] in already and not force:
            print(f"{slot} {s['label']}: already open in Studio (--force opens it again)")
            continue
        try:
            uid = universe_of(s["placeId"])
        except Exception as e:
            print(f"WARNING: couldn't look up {slot}'s experience (place {s['placeId']}): {e}")
            continue
        if not uid:
            print(f"WARNING: Roblox knows no experience for {slot}'s place {s['placeId']}: wrong place id?")
            continue
        if opened:
            time.sleep(2)  # one Studio launch at a time
        if not launch_studio(f"roblox-studio:1+launchmode:edit+task:EditPlace+placeId:{s['placeId']}+universeId:{uid}"):
            continue
        opened.append(slot)
        running = slot_report(cfg, slot)[2]
        if not running:
            after = f"; `flow up {slot}` serves it"
        elif plugin_reconnects():
            after = "; it syncs by itself once loaded"
        else:
            after = f"; then connect Rojo to localhost:{s['port']}"
        print(f"opening {slot} {s['label']} (place {s['placeId']}) in Studio{after}")
    return opened


PIN_LINE = re.compile(r'^(?P<pre>[ \t]*flow[ \t]*=[ \t]*")(?P<repo>[\w.-]+/flow)@(?P<ver>[^"]+)"', re.M)


def latest_release(repo, timeout=10):
    req = urllib.request.Request(f"https://api.github.com/repos/{repo}/releases/latest",
                                 headers={"Accept": "application/vnd.github+json", "User-Agent": "flow"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)["tag_name"].lstrip("v")


def cmd_pin(a):
    """Pin the project's rokit.toml to the latest flow release (or the given version), then rokit install."""
    user_only("pin")
    main = main_checkout()
    path = main / "rokit.toml"
    text = read_raw(path) if path.exists() else "[tools]\n"
    m = PIN_LINE.search(text)
    repo = m.group("repo") if m else "riesegarder/flow"
    if a.version:
        ver = a.version.lstrip("v")
    else:
        try:
            ver = latest_release(repo)
        except Exception as e:
            die(f"couldn't ask GitHub for the latest {repo} release ({e}); give the version: flow pin 1.2.0")
    if m and m.group("ver") == ver:
        print(f"rokit.toml already pins flow {ver}")
        return
    nl = newline_of(text)
    if m:
        text = text[:m.start("ver")] + ver + text[m.end("ver"):]
    else:
        tools = re.search(r"^\[tools\][^\r\n]*\r?\n", text, re.M)
        line = f'flow = "{repo}@{ver}"{nl}'
        text = text[:tools.end()] + line + text[tools.end():] if tools else text.rstrip() + f"{nl}{nl}[tools]{nl}{line}"
    write_raw(path, text)
    print(f"pinned flow {m.group('ver') + ' -> ' if m else ''}{ver} in rokit.toml (commit it)")
    r = run(["rokit", "install"], cwd=main)
    print("rokit install: done" if r.returncode == 0 else f"WARNING: rokit install failed: {(r.stdout + r.stderr).strip()[-300:]}")


UPDATE_CACHE = Path.home() / ".flow" / "update.json"


def update_notice():
    """Once a day, ask GitHub for the latest flow release; say so when it's newer than this one."""
    if is_agent() or os.environ.get("FLOW_NO_UPDATE_CHECK"):
        return
    cache = load_json(UPDATE_CACHE, {})
    if time.time() - cache.get("checked", 0) > 86400:
        try:
            cache = {"checked": time.time(), "latest": latest_release("riesegarder/flow", timeout=3)}
        except Exception:
            cache = {"checked": time.time(), "latest": cache.get("latest")}
        try:
            write_json(UPDATE_CACHE, cache)
        except OSError:
            pass
    latest = cache.get("latest")
    if latest and semver(latest) and semver(latest) > semver(VERSION):
        sys.stderr.write(flowui.fmt(f"note: flow {latest} is out (this is {VERSION}): `flow pin` updates this "
                                    "project's rokit.toml") + "\n")


# ---------------------------------------------------------------- prune

def worktrees(main):
    out, cur = [], None
    for line in run(["git", "worktree", "list", "--porcelain"], cwd=main).stdout.splitlines():
        if line.startswith("worktree "):
            cur = {"path": Path(line[9:]), "branch": None, "head": None, "prunable": False}
            out.append(cur)
        elif line.startswith("HEAD "):
            cur["head"] = line[5:]
        elif line.startswith("branch "):
            cur["branch"] = line[7:].replace("refs/heads/", "")
        elif line.startswith("prunable"):
            cur["prunable"] = True
    return out


def unmerged(main, ref):
    p = run(["git", "cherry", "main", ref], cwd=main)
    return sum(1 for l in p.stdout.splitlines() if l.startswith("+"))


def remove_junctions(wt):
    for name in ("Packages", "ServerPackages", "DevPackages"):
        p = wt / name
        try:
            if p.is_junction() or p.is_symlink():
                os.rmdir(p)  # removes the link only, never the target's contents
        except OSError:
            pass


def cmd_prune(a):
    main = main_checkout()
    served = [Path(v["worktree"]) for v in state().values() if "worktree" in v]
    held = [Path(l["tree"]) for l in leases().values() if lease_live(l)]
    keep = set(a.keep or [])
    rows = []
    for w in worktrees(main)[1:]:
        name = w["path"].name
        label = w["branch"] or f"detached {w['head'][:7]}"
        if name in keep or w["branch"] in keep:
            rows.append((w, "KEEP", "--keep", label, ""))
            continue
        if any(same_path(w["path"], s) for s in served):
            rows.append((w, "KEEP", "served by flow", label, ""))
            continue
        if name != "flow-stage" and is_stage(w["path"]):
            rows.append((w, "KEEP", "a slot's stage", label, ""))
            continue
        if any(same_path(w["path"], s) for s in held):
            rows.append((w, "KEEP", "holds a Studio slot (flow release frees it)", label, ""))
            continue
        if w["prunable"] or not w["path"].exists():
            rows.append((w, "GONE", "folder missing", label, ""))
            continue
        age = run(["git", "log", "-1", "--format=%cr", w["head"]], cwd=main).stdout.strip()
        committed = int(run(["git", "log", "-1", "--format=%ct", w["head"]], cwd=main).stdout.strip() or 0)
        # git status rewrites the index, so its mtime is no signal; edited files are
        dirty = [l[3:].strip('"') for l in run(["git", "status", "--porcelain"], cwd=w["path"]).stdout.splitlines()
                 if l[3:].strip('"') != stamp_path() and l[3:] != ".claude/"]
        touched = committed
        for f in dirty:
            try:
                touched = max(touched, (w["path"] / f).stat().st_mtime)
            except OSError:
                pass
        if time.time() - touched < a.older_than * 3600:
            rows.append((w, "KEEP", f"active in the last {a.older_than:g}h (a session may be using it)", label, age))
            continue
        n = unmerged(main, w["head"])
        if dirty:
            shown = ", ".join(dirty[:2]) + (" ..." if len(dirty) > 2 else "")
            rows.append((w, "DIRTY", f"{len(dirty)} uncommitted: {shown}", label, age))
        elif n and not w["branch"]:
            rows.append((w, "ARCHIVE", f"{n} commit(s) not in main, detached: saved as flow-archive/{name}", label, age))
        elif n:
            rows.append((w, "REMOVE", f"{n} commit(s) not in main, kept on branch", label, age))
        else:
            rows.append((w, "REMOVE", "everything is in main", label, age))

    order = {"KEEP": 0, "DIRTY": 1, "ARCHIVE": 2, "REMOVE": 3, "GONE": 4}
    for w, act, why, label, age in sorted(rows, key=lambda r: (order[r[1]], str(r[0]["path"]))):
        if act == "DIRTY" and a.dirty:
            act = "REMOVE!"
        print(f"{act:8} {w['path'].name:42} {label:44} {age:16} {why}")

    todo = [r for r in rows if r[1] in ("REMOVE", "ARCHIVE", "GONE") or (r[1] == "DIRTY" and a.dirty)]
    skipped = sum(1 for r in rows if r[1] == "DIRTY" and not a.dirty)
    print(f"\n{len(todo)} to remove, {skipped} dirty kept (pass --dirty to discard their changes), "
          f"{sum(1 for r in rows if r[1] == 'KEEP')} kept")
    if not a.yes:
        print("dry run: nothing changed. Run `flow prune --yes` to do it.")
        return
    user_only("prune --yes")

    removed_branches = []
    for w, act, *_ in todo:
        if act == "GONE":
            continue
        if act == "ARCHIVE":
            run(["git", "branch", "-f", f"flow-archive/{w['path'].name}", w["head"]], cwd=main, check=True)
        remove_junctions(w["path"])
        r = run(["git", "worktree", "remove", "--force", str(w["path"])], cwd=main)
        if r.returncode != 0:
            print(f"failed {w['path'].name}: {r.stderr.strip()}")
            continue
        print(f"removed {w['path'].name}")
        if a.branches and w["branch"] and unmerged(main, w["branch"]) == 0:
            if run(["git", "branch", "-D", w["branch"]], cwd=main).returncode == 0:
                removed_branches.append(w["branch"])
    run(["git", "worktree", "prune"], cwd=main)
    if removed_branches:
        print(f"deleted {len(removed_branches)} fully-merged branch(es): {', '.join(removed_branches)}")
    print("done. Branches with work not in main were kept.")


# ---------------------------------------------------------------- stamp + push

def stamp_path():
    return project()["stamp"]["file"]


def stamp_lookup():
    parts = project()["stamp"]["instance"].split(".")
    steps = "".join(f' v = v and v:FindFirstChild("{part}")' for part in parts[1:])
    return f'local v = game:GetService("{parts[0]}"){steps}'


def stamp_luau():
    return f"{stamp_lookup()} return v and v.Value"


def served_tree(slot):
    cfg = config()
    slot, _ = pick_slot(cfg, slot)
    _, info, running, _ = slot_report(cfg, slot)
    return Path(info["worktree"]) if running else None


def tree_files(tree):
    """Tracked + untracked (not ignored) files that exist in tree's working copy, minus flow's own."""
    p = run(["git", "ls-files", "-z", "-co", "--exclude-standard"], cwd=tree)
    skip = lambda f: f.startswith(".claude/") or f == stamp_path()  # noqa: E731
    return {f for f in p.stdout.split("\0") if f and not skip(f) and (tree / f).is_file()}


def parents(path):
    parts = path.split("/")[:-1]
    return {"/".join(parts[:i]) for i in range(1, len(parts) + 1)}


def mirror(src, dst, place_ids=()):
    """Make dst's files equal src's working tree (HEAD plus uncommitted edits), changing only what differs.

    Rojo 7.7.1 panics (change_processor.rs:179 NotFound) when a folder disappears while it still handles the
    removal of the files in it, which `git checkout --force` + `git clean` did whenever the next session's branch
    lacked folders the last one had. So: delete the files, give Rojo a second, then remove the folders nothing
    needs any more one depth level at a time (deepest first), and write changed files in place (never temp file +
    rename). The stage's default.project.json keeps every slot's place in servePlaceIds."""
    head = run(["git", "rev-parse", "HEAD"], cwd=src, check=True).stdout.strip()
    want, have = tree_files(src), tree_files(dst)
    gone = sorted(have - want)
    for f in gone:
        (dst / f).unlink(missing_ok=True)
    needed = set().union(*(parents(f) for f in want)) if want else set()
    dirs = (set().union(*(parents(f) for f in gone)) - needed) if gone else set()
    for depth in sorted({d.count("/") for d in dirs}, reverse=True):
        time.sleep(1.0 if depth == max(d.count("/") for d in dirs) else 0.5)
        for d in (d for d in dirs if d.count("/") == depth):
            try:
                (dst / d).rmdir()  # only when empty: ignored files (packages, sourcemap) stay
            except OSError:
                pass
    changed, project_changed = 0, False
    for f in sorted(want):
        data = (src / f).read_bytes()
        if f == "default.project.json" and place_ids:
            try:
                text = data.decode("utf-8-sig")
                data = add_place_ids_text(text, place_ids)[0].encode("utf-8")
            except ValueError:
                pass
        t = dst / f
        if t.is_file():
            old = t.read_bytes()
            if old == data:
                continue
            if f == "default.project.json":
                project_changed = project_differs(old, data)
            with open(t, "r+b") as fh:
                fh.write(data)
                fh.truncate()
        else:
            t.parent.mkdir(parents=True, exist_ok=True)
            t.write_bytes(data)
        changed += 1
    run(["git", "reset", "-q", head], cwd=dst)  # HEAD and index follow; the files are already right
    return head, changed, len(gone), project_changed


def project_differs(old, new):
    """True when two default.project.json versions differ in more than formatting, servePort and servePlaceIds
    (flow serves on the slot's port and keeps every slot's place in the list itself)."""
    try:
        a, b = (json.loads(x.decode("utf-8-sig")) for x in (old, new))
    except ValueError:
        return True
    for d in (a, b):
        if isinstance(d, dict):
            d.pop("servePort", None)
            d.pop("servePlaceIds", None)
    return a != b


def blink_outputs(tree):
    text = (tree / "network.blink").read_text(encoding="utf-8")
    return [tree / m for m in re.findall(r'option\s+\w+Output\s*=\s*"([^"]+)"', text)]


def regen_blink(tree):
    """Regenerate the Blink networking files from network.blink so they always match the schemas."""
    tree = Path(tree)
    if not (tree / "network.blink").exists():
        return
    if not shutil.which("blink"):
        print("WARNING: blink not on PATH (rokit install): networking files NOT regenerated, may be stale")
        return
    outs = blink_outputs(tree)

    def content(o):  # git checks files out as CRLF, blink writes LF: compare without line endings
        return o.read_bytes().replace(b"\r\n", b"\n") if o.exists() else None

    before = [content(o) for o in outs]
    r = run(["blink", "network.blink"], cwd=tree)
    if r.returncode != 0:
        print(f"WARNING: blink failed, networking files may be stale:\n{(r.stdout + r.stderr).strip()[:600]}")
        return
    changed = [o.name for o, b in zip(outs, before) if content(o) != b]
    print(f"blink: regenerated {', '.join(changed)}" if changed else "blink: networking files up to date")


def restart_slot(slot, sinfo, dst, main, was_connected, why):
    """Serve the stage again on the same port. With the reconnecting plugin, wait until Studio is back; else
    tell the user to press Connect. Returns True when Studio is connected again."""
    print(why)
    print(f"restarting {slot}'s Rojo on port {sinfo['port']}")
    serve(slot, sinfo, dst, main)
    if not was_connected:
        return False
    if plugin_reconnects():
        return not await_reconnect([slot])
    notify("flow: reconnect Studio", f"{slot} [{sinfo['port']}]: Rojo restarted by a push")
    print(f"Ask the user to press Connect in {sinfo['label']} (port {sinfo['port']}); run `flow wait` in the "
          "background: it checks the stamp once Studio is back.")
    return False


def synced_source():
    """The worktree a push or job takes its code from, rebased onto local main first."""
    src = toplevel()
    main = main_checkout()
    if not same_path(src, main) and not is_stage(src):
        synced, msg = sync_with_main(src)
        if not synced:
            die(f"{msg}. Studio would run old code: resolve the rebase first "
                "(`git rebase main`, fix conflicts, `git rebase --continue`), then push again.", 2)
        if msg.startswith("REBASED"):
            print(msg)
    return src


def cmd_push(a):
    heal()
    src = synced_source()
    slot, new = claim(src, one_slot(a))
    cfg = config()
    sinfo = cfg["slots"][slot]
    if new:
        print(f"claimed {slot} ({sinfo['label']}, place {sinfo['placeId']})")
    lease = leases().get(slot)
    if job_live(lease):
        die(f"a job ({lease['what']}) is running this worktree's code on {slot}: pushing would change it under the "
            "job. Push again when it ends.", 3)
    report_stamp(slot, sinfo, push_files(src, slot, sinfo))


def push_files(src, slot, sinfo):
    """Mirror src onto the slot's stage and stamp it. Returns the stamp."""
    main = main_checkout()
    dst = served_tree(slot)
    if not dst:
        crash = f" (its Rojo crashed:\n{log_tail(slot)}\n)" if crashed(slot) else ""
        die(f"nothing is served on {slot}{crash}. Ask the user to run `flow up {slot}` in their terminal.", 2)
    touched, restart = 0, None
    was_connected = studio_connected(sinfo["port"])
    if same_path(src, dst):
        print("this tree is the served one; just stamping")
    elif not is_stage(dst):
        die(f"{slot} serves {dst.name}, a real worktree, not a stage: pushing would overwrite its files. "
            f"Ask the user to run `flow up {slot}` (no --tree) so its stage is served.", 2)
    else:
        with busy(f"Syncing {src.name} onto the {dst.name} stage"):
            head, changed, deleted, project_changed = mirror(src, dst, slot_place_ids())
        touched = changed + deleted
        print(f"pushed {src.name} @ {head[:7]} to {dst.name} ({changed} file(s) changed, {deleted} deleted)")
        # a restart costs nothing when nobody is connected or the plugin reconnects by itself (riesegarder/rojo)
        restart_ok = not was_connected or plugin_reconnects()
        # never reinstall under a running rojo: wally recreates the package folders and rojo stops syncing them
        if not packages_current(dst):
            if not restart_ok:
                die(f"the stage's packages don't match this push's wally.toml/wally.lock (or are still links). "
                    f"Ask the user to run `flow up {slot}` (installs, then restarts rojo), then push again.", 2)
            restart = "the packages changed (wally.toml/wally.lock): reinstalling them on the stage"
        elif project_changed:
            if restart_ok:
                restart = ("default.project.json changed: Rojo doesn't apply every project change (Workspace or "
                           "Lighting properties) to a connected place")
            else:
                print(f"WARNING: default.project.json changed. Rojo doesn't apply every project change (Workspace or "
                      f"Lighting properties) to a connected place: if Studio misses one, ask the user to run "
                      f"`flow restart {slot}` and reconnect.")
    regen_blink(dst)
    if touched:
        time.sleep(1.0)  # a panic comes while rojo processes the change events
        forget_snapshot()
        if not rojo_listeners().get(sinfo["port"]):
            tail = log_tail(slot)
            restart = f"WARNING: {slot}'s Rojo stopped during the push" + (f":\n{tail}" if tail else "")
    if restart:
        restart_slot(slot, sinfo, dst, main, was_connected, restart)
    return write_stamp(dst, src)


def cmd_stamp(a):
    a.slot = a.slot_pos = None
    return cmd_push(a)


def report_stamp(slot, sinfo, value, timeout=20):
    """Check Studio has this stamp: flow reads it back through the Studio MCP. Exits 5 when Studio has another
    one (Rojo isn't syncing). When flow can't read it, prints how to check by hand."""
    hints = [h.replace("{stamp}", value) for h in
             project()["stamp"].get("hint", ["2. Only then test: results from an unsynced place don't count."])]
    manual = (f"1. Edit datamodel, must return exactly the stamp above (else Rojo isn't synced: stop, wait for "
              f"reconnect): {stamp_luau()}")
    if not studio_connected(sinfo["port"]):
        ask = (f"ask the user to open {sinfo['label']} in Studio (`flow open {slot}`; it syncs by itself)"
               if plugin_reconnects() else f"ask the user to press Connect in {sinfo['label']} (port {sinfo['port']})")
        print(f"Studio isn't connected to {slot}: {ask} and run `flow wait` in the background; it checks the stamp "
              "once Studio is back.")
        print("\n".join([manual] + hints))
        return
    status, sid, detail = stamp_check(sinfo["placeId"], value, timeout)
    if status == "synced":
        print(f"Studio synced: {sinfo['label']} has this stamp ({detail}). studio_id {sid}: use it for every Studio "
              "call, never another one")
        print("\n".join(hints))
    elif status == "stale":
        die(f"Studio ({sinfo['label']}, studio_id {sid}) still has stamp {detail!r} after {timeout}s, not {value}: "
            f"Rojo isn't syncing it. Test nothing. If Studio shows Rojo disconnected, ask the user to press Connect "
            f"(port {sinfo['port']}), then run `flow verify`.", 5)
    else:
        print(f"note: flow couldn't read the stamp from Studio ({detail}). Pick the studio_id whose placeId is "
              f"{sinfo['placeId']} and check it yourself:")
        print("\n".join([manual] + hints))


def cmd_verify(a):
    """Check Studio has the stamp the last push wrote (after a reconnect, say)."""
    heal()
    cfg = config()
    slot, sinfo = pick_slot(cfg, one_slot(a) or lease_of(toplevel()))
    dst = served_tree(slot)
    if not dst:
        die(f"nothing is served on {slot}. Ask the user to run `flow up {slot}`.", 2)
    path = dst / stamp_path()
    if not path.exists():
        die(f"{slot}'s stage has no stamp yet: `flow push` writes one", 2)
    value = path.read_text(encoding="utf-8").strip()
    print(value)
    if not studio_connected(sinfo["port"]):
        die(f"Studio isn't connected to {slot} (port {sinfo['port']}). Ask the user to press Connect in "
            f"{sinfo['label']}; `flow wait` in the background.", 2)
    status, sid, detail = stamp_check(sinfo["placeId"], value, a.timeout)
    if status == "synced":
        print(f"Studio synced: {sinfo['label']} has this stamp ({detail}). studio_id {sid}")
    elif status == "stale":
        die(f"Studio ({sinfo['label']}) has stamp {detail!r}, not {value}: Rojo isn't syncing. Test nothing.", 5)
    else:
        die(f"flow couldn't read the stamp from Studio: {detail}", 6)


def stamp_base(src):
    head = run(["git", "rev-parse", "--short", "HEAD"], cwd=src).stdout.strip()
    dirty = [l for l in run(["git", "status", "--porcelain"], cwd=src).stdout.splitlines()
             if l[3:].strip('"') != stamp_path() and l[3:] != ".claude/"]
    return f"{src.name}@{head}{'+dirty' if dirty else ''}"


def stage_stamp(src, dst):
    """The stage's stamp when it already has src's exact code, else None. With uncommitted edits: when the last push
    to it was of exactly this tree (`flow push` remembers it)."""
    path = dst / stamp_path()
    base = stamp_base(src)
    if not path.exists():
        return None
    value = path.read_text(encoding="utf-8").strip()
    if base.endswith("+dirty"):
        rec = load_json(PUSHED, {}).get(str(Path(dst).resolve()).lower())
        return value if rec and rec.get("stamp") == value and rec.get("code") == code_id(src) else None
    return value if value.startswith(base + ":") else None


def write_stamp(root, src):
    common = Path(run(["git", "rev-parse", "--git-common-dir"], cwd=root).stdout.strip())
    if not common.is_absolute():
        common = root / common
    excl = common / "info" / "exclude"
    excl.parent.mkdir(parents=True, exist_ok=True)
    cur = excl.read_text(encoding="utf-8") if excl.exists() else ""
    if stamp_path() not in cur:
        excl.write_text(cur.rstrip("\n") + f"\n{stamp_path()}\n", encoding="utf-8")
    value = f"{stamp_base(src)}:{os.urandom(3).hex()}"
    (root / stamp_path()).parent.mkdir(parents=True, exist_ok=True)
    (root / stamp_path()).write_text(value, encoding="utf-8")
    with lease_lock():
        pushed = load_json(PUSHED, {})
        pushed[str(Path(root).resolve()).lower()] = {"code": code_id(src), "stamp": value, "at": time.time()}
        write_json(PUSHED, pushed)
    print(value)
    return value


# ---------------------------------------------------------------- jobs: one command takes a slot and gives it back

class LuauError(Exception):
    """The Luau code itself failed."""


def waiting(folder=None):
    """The queue in order of arrival (landing jobs before the others), without entries whose process is gone. Call
    it under lease_lock."""
    folder, out = folder or QUEUE, []
    for path in sorted(folder.glob("*.json")) if folder.exists() else []:
        e = load_json(path, None)
        if e and owner_alive(e):
            out.append(e)
        else:
            path.unlink(missing_ok=True)
    return sorted(out, key=lambda e: not e.get("first"))


def assign(entries, slots, ls):
    """{entry id: slot} for the waiting jobs, first come first served: a later job gets a slot only when the jobs
    before it can't use it or have another. slots: the served, connected ones in order of preference."""
    out, taken = {}, set()
    for e in entries:
        def rank(slot):
            lease = ls.get(slot)
            if slot in taken or (e["slot"] and slot != e["slot"]) or job_live(lease):
                return None
            if hold_live(lease):
                return 0 if same_path(lease["tree"], e["tree"]) else None
            return 1

        free = [s for s in slots if rank(s) is not None]
        if free:
            out[e["id"]] = min(free, key=rank)
            taken.add(out[e["id"]])
    return out


def ready_slots():
    """Slots whose stage is served with Studio connected, the default one first."""
    cfg = config()
    ok = []
    for slot in cfg["slots"]:
        served, n = stage_served(cfg, slot)
        if served and n:
            ok.append(slot)
    return sorted(ok, key=lambda s: s != cfg["default"])


# ---------------------------------------------------------------- sick slots, and bringing slots back

SICK_BACKOFF = (60, 120, 300, 600)  # seconds before a slot that failed is tried again
NOTICE_AFTER = float(os.environ.get("FLOW_NOTICE_AFTER") or 300)  # seconds without a way in before the user is told
GIVE_UP_AFTER = float(os.environ.get("FLOW_GIVE_UP_AFTER") or 900)  # seconds without a way in before a job fails
OPEN_WAIT = 240  # seconds a place may take to open in Studio and connect
REOPEN_PER_HOUR = 3  # a slot whose place keeps closing isn't reopened forever


def sick(slot):
    """Why a slot isn't used right now, or None. Its time to be tried again may have come."""
    e = load_json(SICK, {}).get(slot)
    return e if e and time.time() < e["next"] else None


def mark_sick(slot, error, pause=None):
    with lease_lock():
        all_ = load_json(SICK, {})
        old = all_.get(slot) or {"since": time.time(), "tries": 0}
        pause = pause or SICK_BACKOFF[min(old["tries"], len(SICK_BACKOFF) - 1)]
        all_[slot] = {"since": old["since"], "tries": old["tries"] + 1, "next": time.time() + pause, "error": str(error)}
        write_json(SICK, all_)
    studio_log(f"{slot} is sick: {error}; tried again in {pause}s")


def mark_well(slot):
    """A job got into this slot's Studio."""
    told = None
    with lease_lock():
        all_ = load_json(SICK, {})
        if all_.pop(slot, None):
            write_json(SICK, all_)
            studio_log(f"{slot} answers again")
        if NOTICE.exists():
            told = load_json(NOTICE, {})
            NOTICE.unlink(missing_ok=True)
    if told:
        notify("flow: Studio reachable again", f"{slot} answers; waiting jobs go on")


def no_way_in(msg):
    """Tell the user once that nothing reaches Studio, until something does again."""
    with lease_lock():
        if NOTICE.exists():
            return
        write_json(NOTICE, {"at": time.time(), "msg": msg})
    studio_log(f"told the user: {msg}")
    notify("flow: no way into Studio", msg)


def grant():
    """The user's running grant to bring slots up, or None."""
    g = load_json(GRANT, None)
    return g if g and time.time() < g["until"] else None


def granted_up(g, cfg):
    """The slots a grant brought up that still run."""
    return [x for x in g.get("used", []) if x in cfg["slots"] and slot_report(cfg, x)[2]]


def may_start(cmd, targets):
    """Agents may `flow up` / `flow open` slots only under the user's grant: never one that runs already or is in
    use, and no more than the grant's number at once."""
    if not is_agent():
        return
    g = grant()
    if not g:
        die(f"`flow {cmd}` is a manual command for the user, unless they allow it: when they said so in this session, "
            f"record it with `flow allow up --said \"<their words>\"`. Otherwise ask them to run `flow {cmd}`.", 4)
    cfg = config()
    start, why = [], []
    for slot in targets:
        _, _, running, n = slot_report(cfg, slot)
        lease = leases().get(slot)
        if running and not n and cmd == "up":
            why.append(f"{slot}'s server is up but no open Studio has its place: `flow open {slot}` opens it and keeps "
                       "the server")
        elif n or (running and cmd == "up"):
            why.append(f"{slot} is already up: starting it again would disconnect its Studio")
        elif lease and lease_live(lease) and not same_path(lease["tree"], toplevel()):
            why.append(f"{slot} is in use by {holder(lease)}")
        else:
            start.append(slot)
    if not start:
        die("; ".join(why), 2)
    for line in why:  # the others still start: one slot's state doesn't stop the rest
        print(f"skipped: {line}")
    note_started(start, cfg)
    return start


def note_started(targets, cfg):
    with lease_lock():
        g = grant()
        up = granted_up(g, cfg)
        more = [x for x in targets if x not in up]
        if len(up) + len(more) > g["max"]:
            ghosts = [x for x in up if not slot_report(cfg, x)[3]]
            die(f"the user allowed {g['max']} slot(s) at once and {', '.join(up) or 'none'} run(s) already"
                + (f"; {', '.join(ghosts)} ha{'s' if len(ghosts) == 1 else 've'} no Studio: `flow down "
                   f"{' '.join(ghosts)}` frees the seat" if ghosts else "")
                + f". If the user allowed more, record it: `flow allow up --max {len(up) + len(more)} --slots "
                  f"{' '.join(dict.fromkeys(g['slots'] + more))} --said \"<their words>\"`", 3)
        g["used"] = up + more
        g.setdefault("starts", []).extend({"slot": x, "at": time.time()} for x in more)
        write_json(GRANT, g)


def show_grant(g):
    return (f"sessions may bring up {g['max']} slot(s) ({', '.join(g['slots'])}) until "
            f"{time.strftime('%Y-%m-%d %H:%M', time.localtime(g['until']))}: \"{g['said']}\"" if g else
            "no grant: only the user brings slots up")


def cmd_allow(a):
    if a.off:
        GRANT.unlink(missing_ok=True)
        print("sessions may no longer bring slots up")
        return
    g = grant()
    if a.what is None:
        print(show_grant(g))
        return
    if not a.said or not a.said.strip():
        if a.max is None and not a.slots:
            print(show_grant(g))
        die("--said is needed: the user's own words from this session, quoted")
    cfg = config()
    check_slots(cfg, a.slots)
    slots = a.slots or [x for x in cfg["slots"] if slot_report(cfg, x)[2]] or list(cfg["slots"])
    if a.max is None:
        a.max = max(2, len(a.slots))  # the slots the user named, all at once
    write_json(GRANT, {"max": a.max, "until": time.time() + a.hours * 3600, "said": a.said.strip(), "at": time.time(),
                       "slots": slots, "session": session_ids(), "used": [], "starts": []})
    print(f"until {time.strftime('%Y-%m-%d %H:%M', time.localtime(time.time() + a.hours * 3600))} sessions may bring up "
          f"{a.max} of {', '.join(slots)} at once; `flow allow --off` ends it")


def studio_processes():
    return sum(n == "robloxstudiobeta.exe" for n in snapshot(fresh=True)[2].values())


def bring_back(want=None):
    """Under the user's grant: serve and open slots that went down (a restart, a crash). Returns the ones that are
    connected now. One flow does it at a time; the others just wait."""
    g = grant()
    if not g:
        return []
    cfg = config()
    with lease_lock():
        at = HERE / "bringing-back.json"
        other = load_json(at, None)
        if other and owner_alive(other):
            return []
        write_json(at, {"pid": os.getpid(), "started": proc_start(os.getpid())})
    back = []
    try:
        for slot in [want] if want else g["slots"]:
            if slot not in cfg["slots"] or slot not in g["slots"]:
                continue
            _, _, running, n = slot_report(cfg, slot)
            lease = leases().get(slot)
            recent = [x for x in g.get("starts", []) if x["slot"] == slot and time.time() - x["at"] < 3600]
            if n or (lease and lease_live(lease) and not same_path(lease["tree"], toplevel())):
                continue
            if len(recent) >= REOPEN_PER_HOUR:
                studio_log(f"{slot} was brought back {len(recent)} times this hour: left alone")
                continue
            if len([x for x in granted_up(grant(), cfg) if x != slot]) >= g["max"]:
                continue
            with lease_lock():
                now = grant()
                if not now:
                    break
                now["used"] = [x for x in granted_up(now, cfg) if x != slot] + [slot]
                now.setdefault("starts", []).append({"slot": slot, "at": time.time()})
                write_json(GRANT, now)
            print(f"bringing {slot} back (allowed by the user)")
            studio_log(f"bringing {slot} back")
            try:
                if not running:
                    up_slots([slot], quiet=True, open_studio=False)
                if not slot_report(cfg, slot)[3]:
                    await_open([slot], quiet=True, timeout=8, hint=False)  # Studio may have it open already
                if not slot_report(cfg, slot)[3] and can_open(cfg, slot):
                    if open_places(cfg, [slot]):
                        await_open([slot], quiet=True, timeout=OPEN_WAIT, hint=False)
            except SystemExit:  # die() said why
                continue
            if slot_report(cfg, slot)[3]:
                back.append(slot)
                with lease_lock():
                    all_ = load_json(SICK, {})
                    if all_.pop(slot, None):
                        write_json(SICK, all_)
    finally:
        (HERE / "bringing-back.json").unlink(missing_ok=True)
    return back


def can_open(cfg, slot):
    """Opening a place that a Studio already has would give two of them: only when flow can see what is open."""
    try:
        with StudioMCP() as mcp:
            seen = mcp.studios()
            return (len(seen) >= studio_processes()
                    and all(int(x.get("placeId") or 0) != cfg["slots"][slot]["placeId"] for x in seen))
    except (StudioError, OSError, ValueError):
        return not studio_processes()


def acquire(what, tree, want=None, wait=True, first=False, avoid=(), arrived=None):
    """Take a slot for one job, queueing when none is free. Returns (slot, job id). Sick slots and the ones in avoid
    are left alone. first: a landing's job, ahead of the others. arrived: when the job first queued (time_ns), so a
    job that tried a slot that didn't answer keeps its place."""
    if want:
        pick_slot(config(), want)
    pid = os.getpid()
    me = {"id": os.urandom(4).hex(), "what": what, "tree": str(tree), "slot": want, "pid": pid,
          "started": proc_start(pid), "at": time.time(), "first": first}
    path = QUEUE / f"{arrived or time.time_ns():020d}-{pid}.json"
    begun, seen, shown, tried = time.time(), 0, None, 0
    try:
        write_json(path, me)
        while True:
            served = ready_slots()
            ready = [x for x in served if x not in avoid and not sick(x)]
            with lease_lock():
                entries = waiting()
                l = leases()
                slot = assign(entries, ready, l).get(me["id"])
                if slot:
                    own = hold_live(l.get(slot))
                    l[slot] = {"kind": "hold" if own else "job", "tree": str(tree), "at": time.time(),
                               "job": me["id"], "what": what, "pid": pid, "started": me["started"]}
                    save_leases(l)
                    return slot, me["id"]
            ok = ready if not want else [x for x in ready if x == want]
            up = served if not want else [x for x in served if x == want]
            if ok:
                seen = time.time()
            elif up and not wait:
                why = "; ".join(f"{x}: {(sick(x) or {}).get('error', 'busy')}" for x in up)
                die(why, 4 if any(sick(x) for x in up) else 3)
            else:
                if not up and grant() and time.time() - tried > 30:
                    bring_back(want)
                    tried = time.time()
                    continue
                since = seen or begun
                gone = time.time() - since
                if up:  # served, but no way into it works
                    errors = load_json(SICK, {})
                    why = "; ".join(f"{x}: {errors[x]['error']}" for x in up if x in errors) or "every slot is busy"
                else:
                    why = f"{want + ' is not' if want else 'no slot is'} served with Studio connected (`flow status`)"
                limit = GIVE_UP_AFTER if up or grant() or open_runs() else 60 if seen else 0
                if gone > NOTICE_AFTER:
                    no_way_in(why)
                if gone > limit:
                    die(f"no Studio to run this in: {why}. "
                        + ("" if up else "Ask the user to run `flow up` and open the place."), 4)
                if shown != "no way":
                    print(f"waiting for a slot: {why}")
                    shown = "no way"
                time.sleep(1)
                continue
            if not wait:
                die("every usable slot is busy (`flow status`)", 3)
            pos = next((i for i, e in enumerate(entries, 1) if e["id"] == me["id"]), 1)
            if pos != shown:
                print(f"waiting for a slot: number {pos} in the queue")
                shown = pos
            time.sleep(1)
    finally:
        path.unlink(missing_ok=True)


def finish(slot, job):
    """Give a job's slot back; a session's own hold stays, counted from now."""
    with lease_lock():
        l = leases()
        lease = l.get(slot)
        if not lease or lease.get("job") != job:
            return
        if lease.get("kind") == "hold":
            for k in JOB_KEYS:
                lease.pop(k, None)
            lease["at"] = time.time()
        else:
            l.pop(slot)
        save_leases(l)


BUSY_WAIT = float(os.environ.get("FLOW_BUSY_WAIT") or 60)  # seconds a job waits for a busy Studio
SYNC_WAIT = 60  # seconds Rojo may take to bring a push into Studio
PLAY_WAIT = 120  # seconds play may take to start or stop
CHECK_WAIT = 15  # seconds the state may take to show a call whose reply was lost


def wait_until(mcp, sid, ready, limit, what):
    """Ask for the Studio state until ready(mode, datamodels), with growing pauses. Returns the mode."""
    end, pause = time.time() + limit, 0.3
    last = "no answer yet"
    with busy(what):
        while True:
            try:
                mode, dms = mcp.mode(sid)
                if ready(mode, dms):
                    return mode
                last = f"it is in {mode} mode"
            except StudioError as e:
                if e.kind == "refused":
                    raise
                last = str(e)
            if time.time() > end:
                raise StudioError(f"{what}: not after {limit:g}s ({last})", "busy")
            time.sleep(pause)
            pause = min(pause * 1.5, 5)


def set_play(mcp, sid, on):
    """Start or stop play. A lost reply is checked against the state, never repeated blind."""
    def done(mode, dms):
        return {"Server", "Client"} <= dms if on else mode == "Edit"

    what = "Starting play" if on else "Stopping play"
    for attempt in (1, 2):
        try:
            mcp.tool("start_stop_play", {"studio_id": sid, "is_start": on}, PLAY_WAIT)
        except StudioError as e:
            if e.kind not in ("lost", "busy"):
                raise
            studio_log(f"{what}: {e}; checking the state")
            try:
                wait_until(mcp, sid, done, CHECK_WAIT, what)
                return
            except StudioError as again:
                if attempt == 2 or again.kind == "refused":
                    raise
                continue
        wait_until(mcp, sid, done, PLAY_WAIT, what)
        return


PLAY_MARK = "FlowPlay"  # workspace attribute of a play session flow started: the job's id


def start_play(mcp, sid, slot, job):
    pid = os.getpid()
    with lease_lock():
        rec = load_json(PLAY, {})
        rec[slot] = {"job": job, "pid": pid, "started": proc_start(pid)}
        write_json(PLAY, rec)
    set_play(mcp, sid, True)
    mcp.luau(sid, f'workspace:SetAttribute("{PLAY_MARK}", "{job}")', "Server", read_only=True)  # safe to repeat
    open_play_log(mcp, sid, job)


# ---------------- the play log: every output line of play, in a file
# A tap in each datamodel, a script of the game (a Script on the server, a LocalScript on the client: a bindable a
# plugin made on the client never answers a later call), keeps every line, the history before it included, until flow
# takes them through its BindableFunction. flow takes them every few seconds while a job runs and once more before
# play stops, so a flood of one error never hides the first one.

LOG_TAP = """local T = game:GetService("TestService")
local B = Instance.new("BindableFunction")
B.Name = "FlowLog"
B.Archivable = false
local H, L = game:GetService("HttpService"), game:GetService("LogService")
local buf, head, tail, n, dropped = {}, 1, 1, 0, 0
local kinds = { [Enum.MessageType.MessageOutput] = "out", [Enum.MessageType.MessageInfo] = "info",
	[Enum.MessageType.MessageWarning] = "warn", [Enum.MessageType.MessageError] = "error" }
local function add(text, kind, t)
	if tail - head >= %(keep)d then
		dropped += 1
		return
	end
	text = tostring(text)
	if not utf8.len(text) then
		text = string.gsub(text, "[\\128-\\255]", "?")
	end
	if #text > 20000 then
		text = string.sub(text, 1, utf8.offset(text, 0, 20001) - 1) .. " ... (cut by flow)"
	end
	n += 1
	buf[tail] = { n, t, kinds[kind] or "out", text }
	tail += 1
end
for _, e in L:GetLogHistory() do
	add(e.message, e.messageType, e.timestamp)
end
L.MessageOut:Connect(function(text, kind)
	add(text, kind, DateTime.now().UnixTimestampMillis / 1000)
end)
B.OnInvoke = function(limit, ack)
	while head < tail and buf[head][1] <= ack do
		buf[head] = nil
		head += 1
	end
	local out, size, i = {}, 0, head
	while i < tail and size < limit do
		size += #buf[i][4] + 40
		table.insert(out, buf[i])
		i += 1
	end
	local d = dropped
	dropped = 0
	return H:JSONEncode({ lines = out, dropped = d, more = i < tail })
end
B.Parent = T
"""
# Lines stay in the tap until a later take acknowledges them (ack: the last line number flow wrote), so a lost answer
# loses nothing. The call runs in its own thread: called straight from the MCP's code, a client tap never answers.
LOG_TAKE = ('local T = game:GetService("TestService") local B = T:FindFirstChild("FlowLog") '
            'if not B then return "<<flowlog|" .. (if T:FindFirstChild("FlowLogTapping") then \'{"lines":[],"waiting":true}\' '
            'else "none") .. "|flowlog>>" end '
            'local got task.spawn(function() local ok, r = pcall(B.Invoke, B, %d, %d) '
            'got = if ok then r else game:GetService("HttpService"):JSONEncode({ lines = {}, error = tostring(r) }) end) '
            'local t0 = os.clock() while got == nil and os.clock() - t0 < 3 do task.wait(0.05) end '
            'return "<<flowlog|" .. (got or \'{"lines":[],"late":true}\') .. "|flowlog>>"')


def log_tap(dm):
    """Luau that puts the output tap into the running game, once. On the client it goes into ReplicatedFirst: a
    LocalScript put into PlayerScripts that early can be gone a moment later, and its bindable never answers."""
    kind, parent = game_parent(dm)
    if dm == "Client":
        parent = 'game:GetService("ReplicatedFirst")'
    return ('local T = game:GetService("TestService") '
            'if T:FindFirstChild("FlowLogTapping") then return "<<flowlog|tap|flowlog>>" end '
            f'local P = {parent} '
            f'if not P{" or not game:IsLoaded()" if dm == "Client" else ""} then error("no output tap yet: the game has not loaded") end '
            'local M = Instance.new("StringValue") M.Name = "FlowLogTapping" M.Archivable = false M.Parent = T '
            f'local S = Instance.new("{kind}") S.Name = "FlowLogTap" S.Archivable = false '
            f'S.Source = {luau_literal(LOG_TAP % {"keep": LOG_KEEP})} S.Parent = P '
            'return "<<flowlog|tap|flowlog>>"')
LOG_RESET = ('local T = game:GetService("TestService") for _, x in {T:FindFirstChild("FlowLog"), '
             'T:FindFirstChild("FlowLogTapping"), game:GetService("ServerScriptService"):FindFirstChild("FlowLogTap"), '
             'game:GetService("ReplicatedFirst"):FindFirstChild("FlowLogTap")} do x:Destroy() end return "reset"')
PUSHED = HERE / "pushed.json"  # {stage: {code, stamp}}: the exact tree each stage got last
LOG_KEEP = 50000  # lines a tap keeps for flow; more are counted as dropped
LOG_BYTES = 12000  # text per answer: JSON may grow it six times, and Studio cuts an answer at 100000 characters
LOG_EVERY = 2  # seconds between takes while a job runs
LOGS_KEPT = 100
PLAYLOG = None


class PlayLog:
    def __init__(self, job):
        self.path = HERE / "logs" / f"{job}.log"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.touch()
        self.at, self.lines, self.tapped, self.ended, self.acked = 0, 0, set(), False, {}
        self.since, self.warned, self.late = {}, set(), {}
        self.problems = {}  # (dm, kind, text): [count, order], errors and warnings outside [DevTest]
        for old in sorted(self.path.parent.glob("*.log"), key=lambda f: f.stat().st_mtime)[:-LOGS_KEPT]:
            old.unlink(missing_ok=True)

    def write(self, text):
        with open(self.path, "a", encoding="utf-8", newline="\n") as f:
            f.write(text)

    def tap(self, mcp, sid, dm):
        try:
            if "<<flowlog|tap" in mcp.luau(sid, log_tap(dm), dm, read_only=True):
                self.tapped.add(dm)
        except StudioError as e:
            studio_log(f"no output tap in {dm} yet: {e}")

    def take(self, mcp, sid, force=False):
        if self.ended or (not force and time.time() - self.at < LOG_EVERY):
            return
        self.at = time.time()
        for dm in ("Server", "Client"):
            if dm not in self.tapped:
                self.tap(mcp, sid, dm)
            if dm not in self.tapped:
                continue
            for _ in range(50):  # a flood: up to 600 kB at a time, the rest next time
                try:
                    got = mcp.luau(sid, LOG_TAKE % (LOG_BYTES, self.acked.get(dm, 0)), dm, read_only=True)
                    m = re.search(r"<<flowlog\|(.*)\|flowlog>>", got, re.S)
                    data = json.loads(m.group(1)) if m and m.group(1) != "none" else None
                except (StudioError, ValueError) as e:
                    self.write(f"-- flow couldn't read the {dm} output now: {e}\n")
                    break
                if data is None:
                    self.tapped.discard(dm)  # play ended
                    self.acked[dm] = 0
                    break
                if data.get("waiting"):
                    since = self.since.setdefault(dm, time.time())
                    if time.time() - since > 15 and dm not in self.warned:
                        self.warned.add(dm)
                        self.write(f"-- the {dm} tap hasn't started in {time.time() - since:.0f} s: its script failed "
                                   f"(see Studio's output), this log has no {dm} lines\n")
                    break
                if data.get("error"):
                    self.write(f"-- the {dm} tap failed: {data['error']}\n")
                    break
                if data.get("late"):
                    self.late[dm] = self.late.get(dm, 0) + 1
                    if self.late[dm] < 2:
                        break
                    self.write(f"-- the {dm} tap stopped answering: a new one takes over (lines since the last take "
                               "may be missing, or come twice)\n")
                    try:
                        mcp.luau(sid, LOG_RESET, dm, read_only=True)
                    except StudioError as e:
                        self.write(f"-- flow couldn't replace the {dm} tap: {e}\n")
                    self.tapped.discard(dm)
                    self.acked[dm], self.late[dm] = 0, 0
                    break
                self.late[dm] = 0
                self.add(dm, data)
                if not data.get("more"):
                    break

    def add(self, dm, data):
        out = []
        for seq, t, kind, text in data.get("lines") or []:
            if seq <= self.acked.get(dm, 0):
                continue  # sent again: a take's answer was lost
            self.acked[dm] = seq
            self.lines += 1
            stamp = time.strftime("%H:%M:%S", time.localtime(t)) + f".{int(t * 1000) % 1000:03d}"
            out.append(f"{stamp} {dm:<6} {kind:<5} " + text.replace("\n", "\n" + " " * 26) + "\n")
            if kind in ("warn", "error") and not text.startswith("[DevTest]"):
                p = self.problems.setdefault((dm, "warning" if kind == "warn" else "error", text), [0, self.lines])
                p[0] += 1
        if data.get("dropped"):
            out.append(f"-- {data['dropped']} {dm} line(s) dropped: flow didn't take them in time\n")
        self.write("".join(out))

    def console(self):
        """Errors and warnings in the order they first came, each once with its count."""
        return [{"dm": dm, "kind": kind, "text": text if len(text) <= 400 else text[:400] + " ...", "count": c}
                for (dm, kind, text), (c, _) in sorted(self.problems.items(), key=lambda x: x[1][1])]


def open_play_log(mcp, sid, job):
    """Start the play log of this job: play flow started, or play a job finds on."""
    global PLAYLOG
    if PLAYLOG is None:
        PLAYLOG = PlayLog(job)
        LAST["log"] = str(PLAYLOG.path)
        print(f"output log: {PLAYLOG.path} (every line of play's output, Server and Client)")
    PLAYLOG.take(mcp, sid, force=True)


def take_log(mcp, sid, force=False):
    if PLAYLOG is not None:
        PLAYLOG.take(mcp, sid, force)


def end_play_log():
    global PLAYLOG
    if PLAYLOG is not None:
        print(f"output log: {PLAYLOG.path} ({PLAYLOG.lines} line(s))")
        PLAYLOG = None


def forget_play(slot):
    with lease_lock():
        rec = load_json(PLAY, {})
        if rec.pop(slot, None):
            write_json(PLAY, rec)


def stop_play(mcp, sid, slot):
    if mcp.mode(sid)[0] != "Edit":
        take_log(mcp, sid, force=True)
        if PLAYLOG is not None:
            PLAYLOG.ended = True
        set_play(mcp, sid, False)
    forget_play(slot)


def keep_play(slot):
    """Leave play running for the session that holds the slot (`flow test --keep-play`)."""
    with lease_lock():
        rec = load_json(PLAY, {})
        if slot in rec:
            rec[slot]["kept"] = True
            write_json(PLAY, rec)


def stop_leftover_play(mcp, sid, slot, kept=False):
    """Stop play a job left running when it died, or kept (unless kept: the session that holds the slot uses it).
    Play that flow didn't start is never touched: the user, or a session through its own MCP, is in there."""
    rec = load_json(PLAY, {}).get(slot)
    if not rec or owner_alive(rec) or (kept and rec.get("kept")):
        return
    _, dms = mcp.mode(sid)
    if "Server" in dms:
        mark = mcp.luau(sid, f'return "mark=" .. tostring(workspace:GetAttribute("{PLAY_MARK}"))', "Server",
                        read_only=True)
        if f"mark={rec['job']}" in mark:
            studio_log(f"{slot}: stopping play left by job {rec['job']}")
            set_play(mcp, sid, False)
    forget_play(slot)


# The code runs in its own thread and leaves its result in a StringValue named after the job, so no single reply
# matters: a lost one is read again. A second start finds the StringValue and does nothing. The user's code starts
# on line 1, so line numbers in errors are right.
RUN_HEAD = ('local T, N = game:GetService("TestService"), "%(name)s" '
            'if T:FindFirstChild(N) then return "flowjob started" end '
            'local V = Instance.new("StringValue") V.Name = N V.Archivable = false V.Parent = T '
            'task.spawn(function() local R = table.pack(pcall(function() ')
RUN_DONE = '''
end))
local H, out = game:GetService("HttpService"), {}
for i = 2, R.n do
	local x = R[i]
	local ok, text = false, nil
	if typeof(x) == "table" then ok, text = pcall(H.JSONEncode, H, x) end
	out[i - 1] = if ok then text else tostring(x)
end
local text = table.concat(out, "\\t")
V.Value = if #text > 80000 then string.sub(text, 1, utf8.offset(text, 0, 80001) - 1) .. `\\n... cut by flow: {#text} bytes` else text
V:SetAttribute("ok", R[1])
V:SetAttribute("done", true)
end)'''
RUN_TAIL = RUN_DONE + '\nreturn "flowjob started"'
RUN_READ = ('local V = game:GetService("TestService"):FindFirstChild("%(name)s") if not V then return "<<flowjob|none|" end '
            'return "<<flowjob|" .. (if not V:GetAttribute("done") then "run" elseif V:GetAttribute("ok") then "ok" '
            'else "err") .. "|" .. V.Value .. "|flowjob>>"')


def parse_error(code):
    """Why code doesn't compile. Studio only says that it doesn't; stylua, when the project has it, knows where."""
    msg = "the code doesn't compile"
    if shutil.which("stylua"):
        p = subprocess.run(["stylua", "--check", "-"], input=code, capture_output=True, text=True, encoding="utf-8",
                           errors="replace", creationflags=NO_WINDOW)
        text = re.sub(r"\x1b\[[0-9;]*m", "", p.stderr).strip()
        if "pars" in text.lower():
            msg += ":\n" + text[:1000]
    return msg


def luau_literal(text):
    """A Luau string literal of any text."""
    out = []
    for ch in text:
        if ch in '"\\':
            out.append("\\" + ch)
        elif ch == "\n":
            out.append("\\n")
        elif ord(ch) < 32 or ord(ch) == 127:
            out.append(f"\\{ord(ch):03d}")
        else:
            out.append(ch)
    return '"' + "".join(out) + '"'


def game_parent(dm):
    """(class, Luau for the parent) of a script of the running game in this datamodel."""
    if dm == "Server":
        return "Script", 'game:GetService("ServerScriptService")'
    return "LocalScript", 'game:GetService("Players").LocalPlayer:FindFirstChildOfClass("PlayerScripts")'


def game_start(name, code, dm):
    """The code as a script of the running game (a Script on the server, a LocalScript in the player's
    PlayerScripts): `require` gives the game's own modules, with their live state. Code run straight from the MCP
    runs as a plugin and gets fresh copies of every module."""
    source = (f'local V = game:GetService("TestService"):WaitForChild("{name}") '
              "task.spawn(function() local R = table.pack(pcall(function() " + code + RUN_DONE)
    kind, parent = game_parent(dm)
    return (f'local T, N = game:GetService("TestService"), "{name}" '
            'if T:FindFirstChild(N) then return "flowjob started" end '
            f'local P = {parent} '
            'if not P then error("no place for the game script yet: the player has not loaded") end '
            'local V = Instance.new("StringValue") V.Name = N V.Archivable = false V.Parent = T '
            f'local S = Instance.new("{kind}") S.Name = N S.Archivable = false S.Source = {luau_literal(source)} '
            'S.Parent = P return "flowjob started"')


def run_luau(mcp, sid, code, dm="Edit", timeout=120, game=False):
    """Run code in a datamodel and return what it returned, as text. Raises LuauError when the code fails. game: as a
    script of the running game (play only), with the game's live modules."""
    name = {"name": f"FlowJob_{os.urandom(6).hex()}"}
    if game:
        try:  # a script that doesn't compile would only say so in the output: ask Studio first
            mcp.luau(sid, "if false then local function _()\n" + code + '\nend end return "flowcompiles"', dm,
                     read_only=True)
        except StudioError as e:
            if "failed to parse command code" in str(e).lower():
                raise LuauError(parse_error(code))
            raise

    def look():
        out = mcp.luau(sid, RUN_READ % name, dm, read_only=True)
        m = re.search(r"<<flowjob\|(\w+)\|(.*)", out, re.S)
        if not m:
            raise StudioError(f"unexpected answer from Studio: {out.strip()[:200]}", "lost")
        return m.group(1), m.group(2).rsplit("|flowjob>>", 1)[0]

    for attempt in (1, 2):
        try:
            out = mcp.luau(sid, game_start(name["name"], code, dm) if game else RUN_HEAD % name + code + RUN_TAIL, dm)
            if "flowjob started" not in out:  # it didn't compile
                raise LuauError(out.strip()[:2000])
            break
        except StudioError as e:
            if "failed to parse command code" in str(e).lower():
                raise LuauError(parse_error(code))
            if e.kind == "refused":
                raise LuauError(str(e))
            if e.kind != "lost" or attempt == 2:
                raise
            if look()[0] != "none":
                break
    end, quiet, pause = time.time() + timeout, time.time() + 30, 0.1
    while True:
        try:
            found, value = look()
            quiet = time.time() + 30
            if found == "none":
                raise LuauError("the code's thread is gone: play ended or the place closed while it ran")
            if found != "run":
                break
            take_log(mcp, sid)
        except StudioError as e:
            if e.kind == "refused" or time.time() > quiet:
                raise
        if time.time() > end:
            raise StudioError(f"the code still runs after {timeout:g}s (it goes on in Studio)", "busy")
        time.sleep(pause)
        pause = min(pause * 1.5, 1)
    clean = (f'for _, x in {{game:GetService("TestService"), game:GetService("ServerScriptService"), '
             f'game:GetService("Players").LocalPlayer and game:GetService("Players").LocalPlayer:FindFirstChildOfClass("PlayerScripts")}} do '
             f'local V = x:FindFirstChild("{name["name"]}") if V then V:Destroy() end end')
    try:
        mcp.luau(sid, clean, dm, read_only=True)  # safe to repeat
    except StudioError as e:
        studio_log(f"left {name['name']} in {dm}: {e}")
    if found == "err":
        raise LuauError(value)
    return value


EXIT = {"unreachable": 4, "lost": 4, "refused": 4, "slow": 4, "busy": 3, "stale": 5}
SLOW_PAUSES = tuple(float(x) for x in (os.environ.get("FLOW_SLOW_PAUSES") or "2 4 8").split())  # asking a slow Studio again
SLOW_BACKOFF = 15  # seconds a slot whose Studio answered too slowly is left alone (a gone one: SICK_BACKOFF)


@contextlib.contextmanager
def job_studio(what, a, fresh=False, src=None, first=False, capture=False):
    """Everything a Studio job needs: yields (mcp, sid, slot, job, in_play, stamp) with this worktree's code in that
    Studio. Edit mode: pushed when the stage doesn't have it yet. In play (only in the session's own held slot):
    refused unless the running code is this worktree's. fresh: play an earlier job kept is stopped first. A slot flow
    can't get into is left for another one (--slot: waits for it). The render quality is the job's (capture: the
    capture level) while it runs, and the resting one again after, whatever ends it."""
    heal()
    src = src or synced_source()
    if is_stage(src):
        die("run this in your session's own worktree, not a stage", 2)
    avoid, arrived, begun, missed = set(), time.time_ns(), time.time(), []
    while True:
        slot, job = acquire(what, src, a.slot, not a.no_wait, first, avoid, arrived)  # a retry keeps its place
        LAST.update(slot=slot, job=job)
        mcp, back = StudioMCP(), None
        try:
            try:
                mcp.__enter__()
                sid, in_play, value = ready_studio(mcp, src, slot, job, fresh)
                back = job_quality_on(mcp, sid, slot, a, capture, in_play)
            except (StudioError, OSError) as e:
                kind = getattr(e, "kind", "unreachable")
                studio_log(f"{what} on {slot}: {e}")
                missed.append(slot)
                if kind not in ("busy", "stale"):
                    mark_sick(slot, e, SLOW_BACKOFF if kind == "slow" else None)
                    if a.no_wait:
                        die(f"{slot}: {e}", EXIT[kind])
                    print(f"{slot}: {e}; " + ("trying again" if a.slot else "trying another slot"))
                    continue
                avoid.add(slot)
                if a.slot or a.no_wait or not set(ready_slots()) - avoid:
                    die(f"{slot}: {e}", EXIT[kind])
                print(f"{slot}: {e}; trying another slot")
                continue
            mark_well(slot)
            waited = time.time() - begun
            if waited > 20:
                LAST["waited"] = round(waited)
                print(f"{slot}: started after {waited:.0f}s waiting" + (
                    f" ({len(missed)} slot(s) didn't answer first: {', '.join(missed)})" if missed else " for a free slot"))
            if in_play:
                open_play_log(mcp, sid, job)
            try:
                yield mcp, sid, slot, job, in_play, value
            except StudioError as e:
                studio_log(f"{what} on {slot}: {e}")
                die(f"{slot}: {e}", EXIT[e.kind])
            return
        finally:
            if PLAYLOG is not None:
                try:
                    take_log(mcp, sid, force=True)  # play kept on: what came since the last take
                except (StudioError, OSError) as e:
                    studio_log(f"the play log's last take: {e}")
                end_play_log()
            if back is not None:
                quality_back(mcp, sid, slot, back)
            mcp.__exit__()
            finish(slot, job)


def job_quality_on(mcp, sid, slot, a, capture, in_play):
    """Set the job's render quality; returns the level to put back after the job (None: nothing to put back)."""
    level = job_quality(a, slot, capture)
    if level is None:
        return None
    try:
        was = set_quality(mcp, sid, level, "Client" if in_play else "Edit")
    except StudioError as e:
        if e.kind != "refused":
            raise
        die(f"{slot}: Studio refused the render quality ({e}). {project_file().name} \"studio\": "
            "{\"quality\": null, \"captureQuality\": null} leaves it alone", 1)
    LAST["quality"] = level
    rest = quality_levels(slot)[0]
    back = (rest, rest) if rest is not None else was
    return None if back == (level, level) else back


def quality_back(mcp, sid, slot, back):
    """Put the render quality back after a job; a Studio that doesn't answer gets it from its next job."""
    try:
        set_quality(mcp, sid, back)
    except (StudioError, OSError) as e:
        studio_log(f"{slot}: render quality not put back to {back}: {e}")
        flowui.builtins.print(f"flow: {slot}: couldn't put the render quality back to {back[0]} ({e}); the slot's next "
                              "job sets it", file=sys.stderr)


def ready_studio(mcp, src, slot, job, fresh):
    """(studio id, in play, stamp) of a slot's Studio once it has src's code and can take a job."""
    sinfo = config()["slots"][slot]
    held = leases().get(slot, {}).get("kind") == "hold"
    ids = mcp.studios_for(sinfo["placeId"])
    if not ids and studio_connected(sinfo["port"]):
        # Rojo still has this Studio: it is slow to answer (a busy machine), not gone. Ask again before giving up.
        begun = time.time()
        for pause in SLOW_PAUSES:
            time.sleep(pause)
            if pause == SLOW_PAUSES[-1]:
                mcp.restart()
            ids = mcp.studios_for(sinfo["placeId"])
            if ids:
                studio_log(f"{slot} answered after {time.time() - begun:.0f}s (slow, not gone)")
                break
        if not ids:
            raise StudioError(f"{sinfo['label']}'s Studio is connected to Rojo but didn't answer flow's MCP for "
                              f"{time.time() - begun:.0f}s (a slow or busy machine)", "slow")
    if not ids:
        raise StudioError(f"no open Studio has {sinfo['label']} (or Studio's MCP server is off)", "unreachable")
    sid = ids[0]
    stop_leftover_play(mcp, sid, slot, kept=held and not fresh)
    mode = wait_until(mcp, sid, lambda m, d: m == "Edit" or held, BUSY_WAIT,
                      f"Waiting for {sinfo['label']} to leave play (flow didn't start it)")
    dst = served_tree(slot)
    value = stage_stamp(src, dst) if dst else None
    if mode == "Edit":
        if not value:
            value = push_files(src, slot, sinfo)
        status, _, detail = stamp_check(sinfo["placeId"], value, SYNC_WAIT)
        if status == "stale":
            raise StudioError(f"Studio ({sinfo['label']}) has stamp {detail!r}, not {value}: Rojo isn't syncing. "
                              "Test nothing.", "stale")
        if status != "synced":
            raise StudioError(f"can't read the stamp: {detail}", "unreachable")
    else:
        have = mcp.luau(sid, f'{stamp_lookup()} return "{STAMP_TAG}" .. tostring(v and v.Value)', "Server",
                        read_only=True)
        if not value or f"{STAMP_TAG}{value}" not in have:
            die(f"{sinfo['label']} is in play with other code than this worktree's: stop play, then run this again.", 5)
    return sid, mode != "Edit", value


LAST = {}  # what the running command did, for the lane's journal: slot, job, note


# ---------------------------------------------------------------- render quality
# settings().Rendering is one per Studio process: set in Edit, play's Client and Server have it too.

QUALITY_SET = """local r, want = settings().Rendering, {%d, %d}
local function level(n) for _, l in Enum.QualityLevel:GetEnumItems() do if l.Value == n then return l end end end
local was = r.QualityLevel.Value .. "/" .. r.EditQualityLevel.Value
r.QualityLevel, r.EditQualityLevel = level(want[1]), level(want[2])
return "flowquality=" .. was"""


def quality_arg(text):
    """argparse type of --quality: a level 1-21."""
    try:
        n = int(text)
    except ValueError:
        n = 0
    if not 1 <= n <= 21:
        raise argparse.ArgumentTypeError("a quality level from 1 (lowest) to 21 (highest)")
    return n


def quality_levels(slot):
    """(resting, capture) render quality of a slot: its flow.json entry over "studio"; None = leave Studio alone."""
    p = project()
    studio, own = p.get("studio") or {}, (p.get("slots") or {}).get(slot) or {}
    out = []
    for key in ("quality", "captureQuality"):
        v = own.get(key, studio.get(key))
        if v is not None and (isinstance(v, bool) or not isinstance(v, int) or not 1 <= v <= 21):
            die(f"{project_file().name}: {key} {v!r} (slot {slot}) isn't a level from 1 to 21 or null", 2)
        out.append(v)
    return tuple(out)


def job_quality(a, slot, capture=False):
    """The level a job runs at: --quality, else the slot's capture or resting level."""
    rest, cap = quality_levels(slot)
    return getattr(a, "quality", None) or (cap if capture else rest)


def set_quality(mcp, sid, level, dm=None):
    """Set both Rendering levels (a level, or (QualityLevel, EditQualityLevel)); returns what they were, the same way.
    dm: the datamodel to run in (default: Edit when Studio has it, else Client)."""
    if dm is None:
        dms = mcp.mode(sid)[1]
        dm = "Edit" if "Edit" in dms else "Client" if "Client" in dms else "Server"
    q, e = level if isinstance(level, tuple) else (level, level)
    out = mcp.luau(sid, QUALITY_SET % (q, e), dm, read_only=True)  # safe to repeat
    m = re.search(r"flowquality=(\d+)/(\d+)", out)
    if not m:
        raise StudioError(f"setting the render quality answered: {out.strip()[:200]}", "refused")
    return int(m.group(1)), int(m.group(2))


def cmd_luau(a):
    if bool(a.file) == bool(a.code):
        die("give a Luau file or -e <code>")
    if a.file and not Path(a.file).is_file():
        die(f"no file {a.file}")
    code = a.code or read_raw(a.file)
    dm = a.dm or ("Server" if a.play else "Edit")
    if a.play and dm == "Edit":
        die("--play runs in Server or Client")
    start = time.time()
    with job_studio("flow luau", a) as (mcp, sid, slot, job, in_play, _):
        if dm == "Edit" and in_play:
            die(f"{slot} is in play, which has no Edit datamodel: stop play first", 3)
        started = dm != "Edit" and not in_play
        if started and not a.play:
            die(f"{slot} isn't in play: add --play", 2)
        result = error = None
        try:
            if started:
                start_play(mcp, sid, slot, job)
            result = run_luau(mcp, sid, code, dm, a.timeout, game=dm != "Edit" and not a.plugin)
        except LuauError as e:
            error = str(e)
        finally:
            if started:
                stop_play(mcp, sid, slot)
    if a.json:
        sys.stdout.write(json.dumps({"ok": error is None, "result": result, "error": error, "slot": slot, "dm": dm,
                                     "job": job, "seconds": round(time.time() - start, 1), "log": LAST.get("log")}) + "\n")
    elif error is None:
        flowui.builtins.print(result)
    if error is not None:
        die(f"Luau error ({slot}, {dm}): {error}", 1)


# ---------------------------------------------------------------- flow test: DevTest runs
# The project's DevTest (Studio only, server side) speaks through workspace attributes:
#   DevTestReady     the stamp of the running code, set once it listens
#   DevTestRun       flow's request: "<target>@<stamp>#<nonce>"
#   DevTestProgress  "12/285 Spec.case" while it runs, else nil
#   DevTestResult    JSON with the nonce: { pass, error?, cases = { { spec, name, pass, skipped?, error?, seconds? } } }

READY_WAIT = 60  # seconds DevTest may take to listen after play started
RESULTS_KEPT = 100


def luau_string(text):
    return json.dumps(text, ensure_ascii=False)


def attribute_text(mcp, sid, name, dm="Server"):
    """A workspace attribute's whole text: Studio cuts one answer at 100000 characters, so it is read in parts that
    never split a character."""
    out, at = "", 1
    while True:
        code = (f'local s, i = tostring(workspace:GetAttribute("{name}")), {at} local j = math.min(#s, i + 79999) '
                'while j < #s and bit32.band(string.byte(s, j + 1), 0xC0) == 0x80 do j -= 1 end '
                'return `<<part|{j + 1}|{#s}|{string.sub(s, i, j)}|part>>`')
        got = mcp.luau(sid, code, dm, read_only=True)
        m = re.search(r"<<part\|(\d+)\|(\d+)\|(.*)\|part>>", got, re.S)
        if not m:
            raise StudioError(f"unexpected answer from Studio: {got.strip()[:200]}", "lost")
        out, at = out + m.group(3), int(m.group(1))
        if at > int(m.group(2)):
            return out


def devtest_state(mcp, sid, nonce):
    """(stamp DevTest is ready with or None, the run with this nonce is done, progress)."""
    got = mcp.luau(sid, f'local W, R = workspace, workspace:GetAttribute("DevTestResult") return "<<devtest|" .. '
                   f'tostring(W:GetAttribute("DevTestReady")) .. "|" .. (if type(R) == "string" and '
                   f'string.find(R, "{nonce}", 1, true) then "done" else "run") .. "|" .. '
                   'tostring(W:GetAttribute("DevTestProgress") or "") .. "|devtest>>"', "Server", read_only=True)
    m = re.search(r"<<devtest\|(.*?)\|(done|run)\|(.*)\|devtest>>", got, re.S)
    if not m:
        raise StudioError(f"unexpected answer from Studio: {got.strip()[:200]}", "lost")
    return (None if m.group(1) == "nil" else m.group(1)), m.group(2) == "done", m.group(3)


def devtest_run(mcp, sid, target, stamp, timeout, deadline=None):
    """Run one DevTest target and return its result. Setting the same request twice runs it once. timeout: seconds
    without progress (a whole `all` takes as long as it takes); deadline: a time it must be done by (clips)."""
    nonce = os.urandom(6).hex()
    request = f"{target}@{stamp}#{nonce}"
    mcp.luau(sid, f"workspace:SetAttribute(\"DevTestRun\", {luau_string(request)})", "Server", read_only=True)
    start = time.time()
    quiet, shown, told, last, moved = start + 30, "", start, "nothing yet", start
    with busy(f"DevTest {target}"):
        while True:
            try:
                _, done, progress = devtest_state(mcp, sid, nonce)
                take_log(mcp, sid)
                quiet = time.time() + 30
                if done:
                    return json.loads(attribute_text(mcp, sid, "DevTestResult"))
                if progress and progress != last:
                    last, moved = progress, time.time()
                if progress and progress != shown and time.time() - told > 20:
                    print(f"  {progress}")
                    shown, told = progress, time.time()
            except StudioError as e:
                if e.kind == "refused" or time.time() > quiet:
                    raise StudioError(f"lost the run of {target} (last: {last}): {e}", e.kind)
            if time.time() - moved > timeout:
                raise StudioError(f"{target}: nothing moved for {timeout:g}s (last: {last})", "busy")
            if deadline and time.time() > deadline:
                raise StudioError(f"{target} ran past the clip's {project()['clip']['maxMinutes']:g} min "
                                  f"(flow.json clip.maxMinutes; last: {last})", "busy")
            time.sleep(1)


def devtest_cases(result):
    """A result's cases in one shape: wanted-opb's DevTest calls them results, with a list of failures."""
    out = []
    for c in result.get("cases") or result.get("results") or []:
        name = f"{c['spec']}.{c['name']}" if c.get("spec") else c["name"]
        error = c.get("error") or "\n".join(c.get("failures") or []) or c.get("summary") or "failed"
        out.append({"name": name, "pass": bool(c.get("pass")), "skipped": bool(c.get("skipped")),
                    "error": None if c.get("pass") or c.get("skipped") else error, "seconds": c.get("seconds")})
    return out


def failing(result):
    """What one run of a target failed with: its failed cases and their errors, or its own error."""
    if result.get("error"):
        return (("error", str(result["error"])),)
    return tuple(sorted((c["name"], c["error"] or "") for c in devtest_cases(result) if not c["pass"] and not c["skipped"]))


def devtest_tally(runs):
    """Every case over all runs: {name: {passes, runs, skipped, errors, seconds}}."""
    out = {}
    for result in runs:
        for c in devtest_cases(result):
            t = out.setdefault(c["name"], {"passes": 0, "runs": 0, "skipped": 0, "errors": [], "seconds": 0})
            if c["skipped"]:
                t["skipped"] += 1
                continue
            t["runs"] += 1
            t["passes"] += c["pass"]
            t["seconds"] = max(t["seconds"], c["seconds"] or 0)
            if c["error"] and c["error"] not in t["errors"]:
                t["errors"].append(c["error"])
    return out


CONSOLE = """local out, n = {}, 0
for _, e in game:GetService("LogService"):GetLogHistory() do
	local kind = if e.messageType == Enum.MessageType.MessageError then "error" elseif e.messageType == Enum.MessageType.MessageWarning then "warning" else nil
	if kind and e.timestamp >= %d and string.sub(e.message, 1, 9) ~= "[DevTest]" then
		n += 1
		if #out < 100 then table.insert(out, { kind = kind, text = if #e.message > 400 then string.sub(e.message, 1, utf8.offset(e.message, 0, 401) - 1) else e.message }) end
	end
end
return "<<console|" .. game:GetService("HttpService"):JSONEncode({ n = n, lines = out }) .. "|console>>" """


def console(mcp, sid, since=0):
    """Errors and warnings of the Server and Client output outside [DevTest], each text once with its count, in the
    order they first came. From the play log when the job has one (every line), else from Studio's log history. A
    console that can't be read is said, never an empty list."""
    if PLAYLOG is not None:
        take_log(mcp, sid, force=True)
        return PLAYLOG.console()
    out, seen = [], {}
    for dm in ("Server", "Client"):
        try:
            got = mcp.luau(sid, CONSOLE % since, dm, read_only=True)
            data = json.loads(re.search(r"<<console\|(.*)\|console>>", got, re.S).group(1))
        except (StudioError, ValueError, AttributeError) as e:
            out.append({"dm": dm, "kind": "error", "text": f"flow couldn't read the {dm} console: {e}", "count": 1})
            continue
        for line in data["lines"]:
            key = (dm, line["kind"], line["text"])
            if key not in seen:
                seen[key] = {"dm": dm, **line, "count": 0}
                out.append(seen[key])
            seen[key]["count"] += 1
        if data["n"] > len(data["lines"]):
            out.append({"dm": dm, "kind": "warning", "text": f"{data['n'] - len(data['lines'])} more lines", "count": 1})
    return out


def show_console(lines, limit=20):
    if lines:
        print(f"console outside [DevTest]: {len(lines)} different line(s), first ones first")
    for e in lines[:limit]:
        print(f"  {e['dm']} {e['kind']}{' x' + str(e['count']) if e['count'] > 1 else ''}: {e['text']}")
    if len(lines) > limit:
        print(f"  and {len(lines) - limit} more in the results file" + (f" and the output log {PLAYLOG.path}" if PLAYLOG else ""))


def save_results(job, data):
    folder = HERE / "results"
    path = folder / f"{job}.json"
    write_json(path, data)
    for old in sorted(folder.glob("*.json"), key=lambda f: f.stat().st_mtime)[:-RESULTS_KEPT]:
        old.unlink(missing_ok=True)
    return path


def devtest_ready(mcp, sid, stamp):
    """Wait until the running game's DevTest listens, with this worktree's code."""
    end = time.time() + READY_WAIT
    with busy("Waiting for DevTest"):
        while True:
            ready, _, progress = devtest_state(mcp, sid, "none")
            take_log(mcp, sid)
            if ready or time.time() > end:
                break
            time.sleep(1)
    if not ready:
        show_console(console(mcp, sid))
        die(f"DevTest isn't ready {READY_WAIT:g}s after play started: the game's start failed (errors above), or its "
            "DevTest is older than `flow test` (it sets no DevTestReady)", 1)
    if ready != stamp:
        die(f"the game in play has stamp {ready!r}, not {stamp}. Test nothing.", 5)
    if progress:
        die(f"DevTest is already running ({progress})", 3)


QUARANTINE = "docs/devtest-quarantine.json"  # {"Spec.case": {owner, date, reason}}: known failures


def quarantine(tree):
    return load_json(Path(tree) / QUARANTINE, {}, strict=True)


def quarantine_streaks(tally, known):
    """How often in a row each quarantined case passed; the ones that did three times may leave."""
    path = HERE / "quarantine.json"
    with lease_lock():
        old = load_json(path, {})
        new = {n: old.get(n, 0) for n in known}
        for n, t in tally.items():
            if n in known and t["runs"]:
                new[n] = new[n] + t["passes"] if t["passes"] == t["runs"] else 0
        write_json(path, new)
    return sorted(n for n, k in new.items() if k >= 3 and n in tally)


def run_tests(a, what, src=None, first=False):
    """Run DevTest targets; counts for the lane when its own specs ran."""
    bound = bound_lane(src or toplevel())
    with lane_doing(bound, "testing", what):
        got = run_targets(a, what, src, first)
    note_cases(bound, got["cases"], src or toplevel())
    if got["ok"]:
        pay_owed(src or toplevel(), a.targets)
    LAST["note"] = f"{got['passed']} passed, {len(got['failed'])} failed" + (
        ": " + ", ".join(f"{n} ({reason(got['failed'][n], 100)})" for n in sorted(got["failed"])[:3]) if got["failed"] else "")
    if bound and not first and not os.environ.get("FLOW_SHARD"):
        own = run_spec(bound[0])["lanes"][bound[1]].get("specs", [])
        red = sorted(n for n in got["failed"] if n.split(".", 1)[0] in {x.split(".", 1)[0] for x in own})
        ran = any(t.split(".", 1)[0] in {x.split(".", 1)[0] for x in own} or t == "all" for t in a.targets)
        if red or (ran and got["ok"]):
            count_red(*bound, code_id(src or toplevel()), red)
    return got


RETRY_MAX = 3  # failed cases a single run tries once more; more than that is no flake


def retry_cases(runs, known, a):
    """The cases of a single run (no --repeat) to run once more: a few failures, each a Spec.case DevTest can
    run alone. One that passes then is flaky, reported apart from passes and failures."""
    if a.repeat != 1 or getattr(a, "no_retry", False):
        return []
    red = [n for n, t in devtest_tally(runs).items() if t["passes"] < t["runs"] and n not in known]
    return red if 0 < len(red) <= RETRY_MAX and all("." in n for n in red) else []


def owe_specs(base, to, specs, tree):
    """A landing skipped its specs: main owes them until a passing `flow test` (or `flow health`) at or after it."""
    with lease_lock():
        owed = load_json(OWED, [])
        owed.append({"from": base, "to": to, "specs": list(specs) or ["all"], "at": time.time(),
                     "branch": git_out(["rev-parse", "--abbrev-ref", "HEAD"], tree)})
        write_json(OWED, owed)


def pay_owed(tree, targets):
    """Specs that passed on code at or after a landing are no longer owed by it. `all` pays everything; an owed
    `all` (a landing that named no specs) only `all` pays."""
    if not OWED.exists():
        return
    sha = head(Path(tree))
    with lease_lock():
        owed, left = load_json(OWED, []), []
        for e in owed:
            if run(["git", "merge-base", "--is-ancestor", e["to"], sha], cwd=tree).returncode == 0:
                e = {**e, "specs": [] if "all" in targets else [x for x in e["specs"] if x not in targets]}
            if e["specs"]:
                left.append(e)
        if left != owed:
            write_json(OWED, left)


def owed_lines():
    """What main owes, a line per landing that skipped its specs."""
    return [f"landed without Studio specs {e['from'][:7]}..{e['to'][:7]} ({e['branch']}, {ago(e['at'])}): owes "
            f"`flow test {' '.join(e['specs'])}`" for e in load_json(OWED, [])]


def run_targets(a, what, src, first):
    timeout = a.timeout or project()["devtest"]["timeout"]
    start, runs, lines, retries = time.time(), [], [], []
    known = quarantine(src or toplevel())
    with job_studio(what, a, fresh=True, src=src, first=first) as (mcp, sid, slot, job, in_play, stamp):
        since = int(time.time()) if in_play else 0
        code = src or toplevel()  # after the job's own rebase: the code that runs
        tree = None if changed_files_of(code) else git_out(["rev-parse", "HEAD^{tree}"], code) or None
        data = {"job": job, "slot": slot, "stamp": stamp, "targets": a.targets, "repeat": a.repeat, "at": start,
                "tree": tree}
        try:
            if not in_play:
                start_play(mcp, sid, slot, job)
            data["log"] = str(PLAYLOG.path) if PLAYLOG else None
            devtest_ready(mcp, sid, stamp)
            try:
                done = set()  # targets that failed the same way twice in a row: more repeats show nothing new
                for i in range(a.repeat):
                    for target in a.targets:
                        if target in done:
                            continue
                        runs.append({"target": target, **devtest_run(mcp, sid, target, stamp, timeout)})
                        if a.repeat > 1:
                            print(f"run {i + 1}/{a.repeat} of {target}: {runs[-1].get('summary') or runs[-1].get('error') or 'done'}")
                            mine = [r for r in runs if r["target"] == target]
                            if len(mine) >= 2 and failing(mine[-1]) and failing(mine[-1]) == failing(mine[-2]):
                                done.add(target)
                                print(f"{target} failed the same way twice in a row: no more runs of it")
                for name in retry_cases(runs, known, a):
                    print(f"{name} failed: running it once more")
                    try:
                        retries.append({"target": name, **devtest_run(mcp, sid, name, stamp, timeout)})
                    except StudioError as e:
                        retries.append({"target": name, "error": str(e)})
            finally:
                lines = console(mcp, sid, since)
                path = save_results(job, {**data, "seconds": round(time.time() - start, 1), "runs": runs,
                                          "retries": retries, "console": lines})
        finally:
            if not in_play and a.keep_play and runs:
                keep_play(slot)
                with lease_lock():
                    l = leases()
                    if l.get(slot, {}).get("job") == job:
                        l[slot]["kind"] = "hold"
                        save_leases(l)
            elif not in_play:
                stop_play(mcp, sid, slot)
    tally = devtest_tally(runs)
    errors = [f"{r['target']}: {r['error']}" for r in runs if r.get("error")]
    red = {n: t for n, t in tally.items() if t["passes"] < t["runs"]}
    again = devtest_tally([r for r in retries if not r.get("error")])
    flaky = {n: t for n, t in red.items() if n not in known and again.get(n, {}).get("passes")}
    failed = {n: t for n, t in red.items() if n not in known and n not in flaky}
    if not sum(t["runs"] for t in tally.values()) and not errors:
        errors.append("no case ran" + (": every one was skipped" if tally else ""))
    skipped = sum(t["skipped"] > 0 for t in tally.values())
    if not failed and not errors:  # a landing of exactly this tree trusts it
        write_json(path, {**load_json(path, {}), "ok": True})
    return {**data, "ok": not failed and not errors, "cases": tally, "failed": failed, "errors": errors, "flaky": flaky,
            "quarantined": {n: t for n, t in red.items() if n in known}, "skipped": skipped,
            "passed": len(tally) - len(red) - skipped, "leave": quarantine_streaks(tally, known), "console": lines,
            "seconds": round(time.time() - start, 1), "file": str(path), "kept": a.keep_play and not in_play}


def reason(t, width=200):
    """Why a case failed, in one line: the first line of its first error (the assertion's message and place)."""
    for e in t.get("errors") or []:
        for line in str(e).splitlines():
            if line.strip() and not line.strip().startswith("stack traceback"):
                line = re.sub(r"^\S*DevTest\.Specs\.", "", line.strip())  # the spec's own name says enough
                return line if len(line) <= width else line[:width - 3] + "..."
    return "no message"


def spec_seconds(tree):
    """{Spec: seconds} its cases took in the newest results that ran it, for splitting runs into even shards."""
    out = {}
    folder = HERE / "results"
    for f in sorted(folder.glob("*.json"), key=lambda x: x.stat().st_mtime) if folder.exists() else []:
        data = load_json(f, {})
        took = {}
        for r in data.get("runs") or []:
            for c in devtest_cases(r):
                spec = c["name"].split(".", 1)[0]
                took[spec] = took.get(spec, 0) + (c["seconds"] or 0)
        out.update(took)
    return out


def shard_targets(targets, tree, n):
    """The targets in n groups of about the same time: `all` becomes every spec, a "Spec.case" stays whole."""
    if "all" in targets:
        pats = [glob_re(g) for g in project()["tests"]["devtest"]]
        files = git_out(["ls-files", "--cached", "--others", "--exclude-standard"], tree).splitlines()
        targets = sorted({Path(f).stem for f in files if any(r.match(f) for r in pats)})
    took = spec_seconds(tree)
    groups = [[] for _ in range(max(1, min(n, len(targets))))]
    load = [0.0] * len(groups)
    for t in sorted(targets, key=lambda t: -took.get(t.split(".", 1)[0], 30)):
        i = load.index(min(load))
        groups[i].append(t)
        load[i] += took.get(t.split(".", 1)[0], 30)
    return [g for g in groups if g]


def run_sharded(a, what, src=None, first=False):
    """Run the targets as parallel `flow test` jobs, one per shard, each on its own slot, and join their results."""
    tree = src or toplevel()
    groups = shard_targets(a.targets, tree, a.shards)
    me = [sys.executable] + ([] if getattr(sys, "frozen", False) else [sys.argv[0]])
    print(f"{len(groups)} shard(s): " + "; ".join(" ".join(g) for g in groups))
    procs = []
    for g in groups:
        cmd = me + ["test", *g, "--json", "--repeat", str(a.repeat)] + (["--timeout", str(a.timeout)] if a.timeout else []) \
            + (["--no-retry"] if getattr(a, "no_retry", False) else []) + (["--first"] if first else []) \
            + (["--quality", str(a.quality)] if getattr(a, "quality", None) else [])
        procs.append(subprocess.Popen(cmd, cwd=tree, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                      encoding="utf-8", errors="replace", creationflags=NO_WINDOW,
                                      env={**os.environ, "FLOW_SHARD": "1", "FLOW_NO_SPINNER": "1"}))
    got = {"ok": True, "cases": {}, "failed": {}, "errors": [], "flaky": {}, "quarantined": {}, "skipped": 0, "passed": 0,
           "leave": [], "console": [], "seconds": 0, "file": [], "log": [], "slot": [], "stamp": None, "kept": False,
           "targets": a.targets}
    for i, (g, p) in enumerate(zip(groups, procs), 1):
        out, err = p.communicate()
        for line in err.splitlines():
            if line.strip() and not line.startswith("full output:"):
                flowui.builtins.print(f"[shard {i}] {line}", file=sys.stderr)
        try:
            one = json.loads(out.strip().splitlines()[-1])
        except (ValueError, IndexError):
            got["ok"] = False
            got["errors"].append(f"shard {i} ({' '.join(g)}) ended without a result (exit {p.returncode}): "
                                 + (err.strip().splitlines() or ["no output"])[-1][:300])
            continue
        got["ok"] = got["ok"] and one["ok"]
        for key in ("cases", "failed", "flaky", "quarantined"):
            got[key].update(one.get(key) or {})
        got["errors"] += one.get("errors") or []
        got["console"] += one.get("console") or []
        got["leave"] += one.get("leave") or []
        got["skipped"] += one.get("skipped", 0)
        got["passed"] += one.get("passed", 0)
        got["seconds"] = max(got["seconds"], one.get("seconds", 0))
        got["stamp"] = got["stamp"] or one.get("stamp")
        for key in ("file", "log", "slot"):
            if one.get(key):
                got[key].append(one[key])
    got["file"], got["slot"] = ", ".join(got["file"]), "+".join(got["slot"])
    seen = {}
    for c in got["console"]:  # every shard's game says the same things at its start: each line once, counts summed
        key = (c["dm"], c["kind"], c["text"])
        if key in seen:
            seen[key]["count"] += c["count"]
        else:
            seen[key] = dict(c)
    got["console"] = list(seen.values())
    LAST["note"] = f"{got['passed']} passed, {len(got['failed'])} failed in {len(groups)} shards" + (
        ": " + ", ".join(f"{n} ({reason(got['failed'][n], 100)})" for n in sorted(got["failed"])[:3]) if got["failed"] else "")
    if got["ok"] and "all" in a.targets:
        pay_owed(tree, ["all"])
    bound = bound_lane(tree)
    if bound and not first:
        own = {x.split(".", 1)[0] for x in run_spec(bound[0])["lanes"][bound[1]].get("specs", [])}
        red = sorted(n for n in got["failed"] if n.split(".", 1)[0] in own)
        if red or (got["ok"] and any(t.split(".", 1)[0] in own or t == "all" for t in a.targets)):
            count_red(*bound, code_id(tree), red)
    return got


def show_tests(a, got):
    def cases(word, some):
        for name, t in some.items():
            print(f"{word} {name}" + (f" ({t['passes']}/{t['runs']} passed)" if a.repeat > 1 else ""))
            for e in t["errors"]:
                print("  " + e.strip().replace("\n", "\n  "))

    cases("FAIL", got["failed"])
    cases("FLAKY (failed, then passed on retry):", got.get("flaky", {}))
    cases("quarantined, fails:", got["quarantined"])
    for e in got["errors"]:
        print(f"ERROR {e}")
    show_console(got["console"])
    tally = got["cases"]
    slow = sorted((n for n in tally if tally[n]["seconds"] >= 5), key=lambda n: -tally[n]["seconds"])[:5]
    if slow:
        print("slowest: " + ", ".join(f"{n} {tally[n]['seconds']:.1f}s" for n in slow))
    if got["leave"]:
        print(f"passed three times in a row, ready to leave the quarantine: {', '.join(got['leave'])}")
    if got["failed"]:  # last, by the totals: a reader that sees only the end still sees why
        print("why they failed:")
        for name, t in got["failed"].items():
            print(f"  FAIL {name}" + (f" ({t['passes']}/{t['runs']})" if a.repeat > 1 else "") + f": {reason(t)}")
    print(f"{'PASS' if got['ok'] else 'FAILED'}: {got['passed']} case(s) passed, {len(got['failed'])} failed"
          + (f", {len(got['flaky'])} flaky" if got.get("flaky") else "")
          + (f", {len(got['quarantined'])} quarantined" if got["quarantined"] else "")
          + (f", {got['skipped']} skipped" if got["skipped"] else "") + (f", {a.repeat} runs each" if a.repeat > 1 else "")
          + f" in {got['seconds']:.0f}s ({got['slot']}, {got['stamp']}); {got['file']}")


def cmd_test(a):
    if a.new_vs_base:
        return cmd_test_base(a)
    if not a.targets:
        die("flow test <Spec | \"Spec.case name\" | all> [...]")
    if a.repeat < 1:
        die("--repeat needs 1 or more")
    if a.shards > 1 and (a.keep_play or a.slot):
        die("--shards runs on several slots: not with --keep-play or --slot", 2)
    got = (run_sharded(a, "flow test " + " ".join(a.targets)) if a.shards > 1 else
           run_tests(a, "flow test " + " ".join(a.targets), first=a.first))
    if a.json:
        sys.stdout.write(json.dumps(got) + "\n")
    else:
        show_tests(a, got)
    if got["kept"]:
        print(f"play is still on in {got['slot']}, held for this worktree; its next `flow test` stops it")
    if not got["ok"]:
        sys.exit(5 if any("STALE CODE" in e for e in got["errors"]) else 1)


# ---------------------------------------------------------------- captures

CLIPS = "clips"  # next to the main checkout


def capture_path(name, ext):
    if not re.fullmatch(r"[\w.-]+", name):
        die("a capture's name has only letters, digits, - _ and .")
    folder = main_checkout().parent / CLIPS
    folder.mkdir(parents=True, exist_ok=True)
    return folder / (name if name.lower().endswith(ext) else name + ext)


def setup_code(path):
    if path and not Path(path).is_file():
        die(f"no file {path}")
    return read_raw(path) if path else None


AIM = """local yaw, pitch = %s, %s
local cam = workspace.CurrentCamera
local _, y = cam.CFrame:ToEulerAnglesYXZ()
local x = math.rad(pitch or 0)
cam.CameraType = Enum.CameraType.Scriptable
cam.CFrame = CFrame.new(cam.CFrame.Position) * CFrame.fromEulerAnglesYXZ(x, if yaw then math.rad(yaw) else y, 0)
return "aimed" """


def luau_number(v):
    return "nil" if v is None else repr(float(v))


@contextlib.contextmanager
def capture_studio(what, a):
    """A slot in play, with the setup run on the Client: what a clip or a screenshot needs."""
    setup = setup_code(a.setup)
    with job_studio(what, a, capture=True) as (mcp, sid, slot, job, in_play, stamp):
        try:
            if not in_play:
                start_play(mcp, sid, slot, job)
                devtest_ready(mcp, sid, stamp)
            if setup:
                try:
                    run_luau(mcp, sid, setup, "Client")
                except LuauError as e:
                    die(f"the setup failed: {e}", 1)
            if getattr(a, "yaw", None) is not None or getattr(a, "pitch", None) is not None:
                try:
                    run_luau(mcp, sid, AIM % (luau_number(a.yaw), luau_number(a.pitch)), "Client")
                except LuauError as e:
                    die(f"couldn't aim the camera: {e}", 1)
            yield mcp, sid, stamp, slot
        finally:
            if not in_play:
                stop_play(mcp, sid, slot)


def cmd_shot(a):
    import base64

    path = capture_path(a.name, ".jpg")
    with capture_studio("flow shot", a) as (mcp, sid, stamp, _):
        if a.seconds:
            time.sleep(a.seconds)
        args = {"studio_id": sid, "capture_id": f"flow_{os.urandom(4).hex()}"}
        image = next((c for c in mcp.call("screen_capture", args, 60) if c.get("type") == "image"), None)
        if not image:
            raise StudioError("the screenshot came back without an image", "refused")
        path.write_bytes(base64.b64decode(image["data"]))
    LAST["note"] = str(path)
    show_capture(a, path)


def cmd_clip(a):
    path = capture_path(a.name, ".mp4")
    result = None
    cap = project()["clip"]["maxMinutes"] * 60
    if (a.seconds or 0) > cap:
        die(f"a clip records {cap / 60:g} min at most (flow.json clip.maxMinutes): other sessions wait for the slot", 2)
    with capture_studio("flow clip", a) as (mcp, sid, stamp, _):
        video = {"studio_id": sid, "datamodel_type": "Client"}
        mcp.call("video_capture", {**video, "is_start": True}, 60)
        end = time.time() + cap
        try:
            if a.with_:
                result = devtest_run(mcp, sid, a.with_, stamp, a.timeout or project()["devtest"]["timeout"], end)
            if a.seconds or not a.with_:
                until = time.time() + max(0, min(a.seconds or 10, end - time.time()))
                while time.time() < until:
                    take_log(mcp, sid)
                    time.sleep(min(1, max(0, until - time.time())))
        finally:
            text = "\n".join(c.get("text", "") for c in mcp.call("video_capture", {**video, "is_start": False}, 120))
    made = video_file(text)
    if not made:
        die(f"no video came back: {text.strip()[:600]}", 4)
    shutil.copyfile(made, path)
    LAST["note"] = str(path)
    show_capture(a, path, text)
    failed = [c["name"] for c in devtest_cases(result or {}) if not c["pass"] and not c["skipped"]]
    if failed or (result or {}).get("error"):
        die(f"the case failed while it was recorded: {', '.join(failed) or result['error']}", 1)


def video_file(text):
    """The video's path in video_capture's answer (JSON with the files it wrote)."""
    for found in re.findall(r'"((?:[^"\\]|\\.)+?\.(?:mp4|webm))"', text) + re.findall(r"(\S+\.(?:mp4|webm))", text):
        try:
            path = Path(json.loads(f'"{found}"')) if "\\\\" in found else Path(found)
        except ValueError:
            continue
        if path.is_file():
            return path
    return None


def show_capture(a, path, detail=""):
    if a.json:
        sys.stdout.write(json.dumps({"path": str(path), "bytes": path.stat().st_size, "seconds": a.seconds}) + "\n")
    else:
        print(f"{path} ({path.stat().st_size / 1e6:.1f} MB)")


def cmd_console(a):
    """Errors and warnings of a slot that is in play now. Takes no slot."""
    slot = one_slot(a) or lease_of(toplevel()) or config()["default"]
    sinfo = pick_slot(config(), slot)[1]
    try:
        with StudioMCP() as mcp:
            ids = mcp.studios_for(sinfo["placeId"])
            if not ids:
                raise StudioError(f"no open Studio has {sinfo['label']}", "unreachable")
            if "Server" not in mcp.mode(ids[0])[1]:
                die(f"{slot} isn't in play", 2)
            lines = console(mcp, ids[0])
    except StudioError as e:
        die(f"{slot}: {e}", EXIT[e.kind])
    lines = [e for e in lines if e["kind"] == "error" or not a.errors]
    if a.json:
        sys.stdout.write(json.dumps(lines) + "\n")
    else:
        show_console(lines, 100) if lines else print("no errors or warnings")


# ---------------------------------------------------------------- runs: lanes, their states, record and landing
# A run is a set of lanes (one session each). Everything about it is in .git/flow/runs/<run>/: run.json (what was
# planned), state.json (where each lane is) and <lane>.jsonl (what it did). No session holds any of it, so a session,
# or every session, can be gone and start again from the files: `flow resume`.

LANE_STATES = ("planned", "coding", "landed", "blocked", "stopped")
MOVES = {("planned", "coding"), ("planned", "stopped"), ("coding", "landed"), ("coding", "blocked"),
         ("coding", "stopped"), ("blocked", "coding"), ("blocked", "stopped"), ("stopped", "coding"),
         ("landed", "coding")}
REASONS = ("studio_unreachable", "red_test_cap", "land_fail_cap", "conflict_cap", "stuck", "needs_human")
LIMITS = {"redTests": 4, "landFails": 3, "conflicts": 3, "stopBlocks": 3}
LIMIT_REASON = {"redTests": "red_test_cap", "landFails": "land_fail_cap", "conflicts": "conflict_cap"}
STUCK_AFTER = 45  # minutes without a flow command, a commit or an edit
JOURNALED = {"push", "verify", "luau", "test", "clip", "shot", "gate", "land", "doctor", "check", "health"}


def session_ids():
    return {"cli": os.environ.get("CLAUDE_CODE_SESSION_ID"), "app": os.environ.get("CLAUDE_CODE_HOST_SESSION_ID")}


def run_dir(name):
    if not re.fullmatch(r"[\w.-]+", name or ""):
        die("a run's name has only letters, digits, - _ and .")
    return RUNS / name


def load_kept(path):
    """A state file, or its second copy when a power cut broke it."""
    for p in (path, path.with_name(path.name + ".bak")):
        try:
            return json.loads(read_raw(p))
        except FileNotFoundError:
            continue
        except ValueError:
            studio_log(f"{p} is broken")
    return None


def write_kept(path, data):
    write_json(path, data)
    write_json(path.with_name(path.name + ".bak"), data)


def run_spec(name):
    spec = load_kept(run_dir(name) / "run.json")
    if spec is None:
        die(f"no run {name!r} on this machine (`flow run list`; `flow run start <file>` adds one)", 2)
    return spec


def run_state(name):
    return load_kept(run_dir(name) / "state.json") or {"lanes": {}}


def lane_entry(st, lane):
    return st["lanes"].get(lane) or {"state": "planned", "since": 0, "counts": {}}


@contextlib.contextmanager
def lane_edit(name, lane):
    """Change a lane's entry: what the block does to it is saved, under the lock."""
    with lease_lock():
        st = run_state(name)
        e = lane_entry(st, lane)
        yield e
        st["lanes"][lane] = e
        write_kept(run_dir(name) / "state.json", st)


def journal(name, lane, **line):
    path = run_dir(name) / f"{lane}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)

    def add():
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps({"t": round(time.time(), 1), "machine": host(), **line}, ensure_ascii=False) + "\n")
            f.flush()
            os.fsync(f.fileno())
    patient(add)


def journal_lines(name, lane):
    out = []
    try:
        text = read_raw(run_dir(name) / f"{lane}.jsonl")
    except FileNotFoundError:
        return out
    for l in text.splitlines():
        try:
            out.append(json.loads(l))
        except ValueError:  # cut off by a crash
            pass
    return out


def open_runs():
    if not RUNS.exists():
        return []
    out = []
    for d in sorted(RUNS.iterdir()):
        if (d / "run.json").exists() and not (load_kept(d / "state.json") or {}).get("closed"):
            out.append(d.name)
    return out


def set_state(name, lane, new, why="", need="", **more):
    with lane_edit(name, lane) as e:
        old = e["state"]
        if old == new:
            return e
        if (old, new) not in MOVES:
            die(f"{lane} is {old}: it can't become {new}", 2)
        e.update(state=new, since=time.time(), reason=why if new == "blocked" else None,
                 need=need if new == "blocked" else None, **more)
        e.pop("doing", None)
    journal(name, lane, event="state", old=old, new=new, why=why, need=need)
    return e


def lane_now(e):
    """The state to show: while a gate, test or landing runs, that. A dead process's doesn't count."""
    doing = e.get("doing")
    return doing["state"] if doing and e["state"] == "coding" and owner_alive(doing) else e["state"]


@contextlib.contextmanager
def lane_doing(bound, what, text):
    if not bound:
        yield
        return
    with lane_edit(*bound) as e:
        outer = e.get("doing") if owner_alive(e.get("doing") or {}) else None
        e["doing"] = {"state": what, "what": text, "pid": os.getpid(), "started": proc_start(os.getpid()),
                      "at": time.time()}
    try:
        yield
    finally:
        with lane_edit(*bound) as e:
            if e.get("doing", {}).get("pid") == os.getpid():
                e["doing"] = outer
                if not outer:
                    e.pop("doing")


def doing_now(bound, text):
    """What the lane's running command does now, for the board (the turn came, the specs run)."""
    if not bound:
        return
    with lane_edit(*bound) as e:
        if (e.get("doing") or {}).get("pid") == os.getpid():
            e["doing"]["what"] = text


def bound_lane(tree=None):
    """(run, lane) this worktree works on, or None."""
    tree = tree or toplevel()
    for name in open_runs():
        for lane, e in run_state(name)["lanes"].items():
            if e.get("tree") and same_path(e["tree"], tree):
                return name, lane
    return None


def which_lane(args, need=True):
    """(run, lane) from the arguments, else this worktree's."""
    if len(args) == 1 and len(open_runs()) == 1 and args[0] in run_spec(open_runs()[0])["lanes"]:
        return open_runs()[0], args[0]
    if len(args) >= 2:
        if args[1] not in run_spec(args[0])["lanes"]:
            die(f"{args[0]} has no lane {args[1]!r}: {', '.join(run_spec(args[0])['lanes'])}", 2)
        return args[0], args[1]
    bound = bound_lane()
    if not bound and need:
        die("this worktree is on no lane: `flow lane start <run> <lane>` first, or name the run and the lane", 2)
    return bound


def code_id(tree):
    """What code a worktree has: its commit, or with uncommitted edits the tree they make."""
    tree = Path(tree)
    if not changed_files_of(tree):
        return head(tree)
    with tempfile.TemporaryDirectory() as d:
        env = {**os.environ, "GIT_INDEX_FILE": str(Path(d) / "index")}
        for cmd in (["git", "read-tree", "HEAD"], ["git", "add", "-A"], ["git", "write-tree"]):
            p = subprocess.run(cmd, cwd=tree, env=env, capture_output=True, text=True, creationflags=NO_WINDOW)
            if p.returncode != 0:
                return head(tree)
        return "tree:" + p.stdout.strip()


def count_red(name, lane, code, red):
    """A run of the lane's own specs. Red runs count toward redTests only while they show no progress: the same
    cases fail after each change of the code. A run on code already counted (another slot, a repeat) adds nothing,
    and a change of what fails (fewer, others) starts the count again at 1: that is iterating, not being stuck. A
    green run ends it."""
    spec = run_spec(name)
    limit = {**LIMITS, **spec.get("limits", {}), **spec["lanes"][lane].get("limits", {})}["redTests"]
    with lane_edit(name, lane) as e:
        counts, last = e.setdefault("counts", {}), e.get("redLast") or {}
        if not red:
            counts["redTests"], e["redLast"] = 0, None
            return
        if last.get("code") == code:
            return
        n = counts["redTests"] = counts.get("redTests", 0) + 1 if last.get("failed") == red else 1
        e["redLast"] = {"code": code, "failed": red}
        state = e["state"]
    if n >= limit and state == "coding":
        cases = ", ".join(red[:4]) + (f" and {len(red) - 4} more" if len(red) > 4 else "")
        need = f"its own specs failed the same way {n} times in a row, with a code change before each: {cases}"
        set_state(name, lane, "blocked", LIMIT_REASON["redTests"], need)
        print(f"{lane} is now blocked ({need}): write what you know with `flow lane note`, and wait for the coordinator "
              "(`flow lane retry`)")


def counted(name, lane, what, add=True, at=None):
    """Count a failed attempt (add=False: one that worked starts over). Past its limit the lane is blocked. at: the
    commit it failed on; failing again on the same commit (another slot, a repeat) counts once."""
    spec = run_spec(name)
    limit = {**LIMITS, **spec.get("limits", {}), **spec["lanes"][lane].get("limits", {})}[what]
    with lane_edit(name, lane) as e:
        last = e.setdefault("countedAt", {})
        if add and at and last.get(what) == at:
            return
        last[what] = at if add else None
        n = e.setdefault("counts", {})[what] = e.get("counts", {}).get(what, 0) + 1 if add else 0
        at = e["state"]
    if add and n >= limit and at == "coding":
        need = {"redTests": f"its own specs failed {n} times in a row", "landFails": f"{n} landings failed their checks",
                "conflicts": f"{n} landings hit conflicts"}[what]
        set_state(name, lane, "blocked", LIMIT_REASON[what], need)
        print(f"{lane} is now blocked ({need}): write what you know with `flow lane note`, and wait for the coordinator "
              "(`flow lane retry`)")


# ---------------- the run file

def check_run(spec, name):
    lanes = spec.get("lanes")
    if not isinstance(lanes, dict) or not lanes:
        die(f"{name}: a run file needs lanes")
    for lane, c in lanes.items():
        if not re.fullmatch(r"[\w-]+", lane) or not isinstance(c, dict):
            die(f"{name}: lane {lane!r}: a name of letters, digits, - and _, with a block")
        for key in ("after", "landAfter"):
            for other in c.get(key, []):
                if other != "*" and other not in lanes:
                    die(f"{name}: {lane} has {key} {other!r}, which is no lane of it")
        unknown = set({**c.get("limits", {}), **spec.get("limits", {})}) - set(LIMITS)
        if unknown:
            die(f"{name}: unknown limits {', '.join(sorted(unknown))}")

    def needs(lane, seen=()):
        if lane in seen:
            die(f"{name}: these lanes wait for each other: {' -> '.join([*seen, lane])}")
        for other in gate_lanes(spec, lane, "after") + gate_lanes(spec, lane, "landAfter"):
            needs(other, (*seen, lane))

    for lane in lanes:
        needs(lane)


def gate_lanes(spec, lane, key):
    """The lanes this one waits for. "*" is every lane that ends (not a keeper, not one that waits for "*" too)."""
    c, out = spec["lanes"][lane], []
    for other in c.get(key, []):
        if other != "*":
            out.append(other)
            continue
        out += [x for x, d in spec["lanes"].items() if x != lane and not d.get("keepOpen")
                and "*" not in d.get("after", []) + d.get("landAfter", [])]
    return list(dict.fromkeys(out))


# ---------------- planning: does the plan fit the tools?

def accept_items(c):
    """A lane's accept list in one shape: {text, case?, human?}. A plain string is an item no case proves yet."""
    out = []
    for item in c.get("accept", []):
        if isinstance(item, str):
            out.append({"text": item})
        elif isinstance(item, dict) and str(item.get("text") or "").strip():
            out.append({"text": str(item["text"]), **({"case": str(item["case"])} if item.get("case") else {}),
                        **({"human": True} if item.get("human") else {}),
                        **({"doc": str(item["doc"])} if item.get("doc") else {})})
        else:
            die(f"an accept item is a string or {{\"text\": ..., \"case\": \"Spec.case\"}} / {{\"text\": ..., \"human\": "
                f"true}} / {{\"text\": ..., \"doc\": \"path\"}}: {item!r}")
    return out


def is_lune_case(case):
    return case.startswith("lune:")


def case_spec(case):
    """The spec a case belongs to: "Spec" of "Spec.case", the test file's stem of "lune:stem.case"."""
    return (case[5:] if is_lune_case(case) else case).split(".", 1)[0]


def repo_specs(root):
    """{"devtest": {Spec: path}, "lune": {stem: path}} of the specs in a checkout, by flow.json "tests" globs."""
    files = [f for f in git_out(["ls-files"], root).splitlines() if f]
    out = {"devtest": {}, "lune": {}}
    for kind in out:
        pats = [glob_re(g) for g in project()["tests"][kind]]
        for f in files:
            if any(p.match(f) for p in pats):
                name = Path(f).name
                stem = name[:-len(".spec.luau")] if name.endswith(".spec.luau") else Path(f).stem
                out[kind][stem] = f
    return out


def waves(spec):
    """{lane: wave number}: wave 1 starts at once, wave n after a lane of wave n-1 (`after` gates)."""
    memo = {}

    def wave(lane):
        if lane not in memo:
            memo[lane] = 1 + max([wave(x) for x in gate_lanes(spec, lane, "after")] or [0])
        return memo[lane]

    return {lane: wave(lane) for lane in spec["lanes"]}


def ordered(spec, a, b):
    """True when one of the lanes only starts or lands after the other: their edits never meet unrebased."""
    def before(x, y, seen=()):
        for k in ("after", "landAfter"):
            for z in gate_lanes(spec, y, k):
                if z == x or (z not in seen and before(x, z, (*seen, z))):
                    return True
        return False
    return before(a, b) or before(b, a)


def lane_files(root, c, tracked):
    """(the tracked files a lane's `files` globs name, the literal paths that don't exist yet)."""
    have, new = set(), set()
    for g in c.get("files", []):
        g = g.replace("\\", "/")
        if any(ch in g for ch in "*?"):
            pat = glob_re(g)
            have |= {f for f in tracked if pat.match(f)}
        elif g in tracked:
            have.add(g)
        elif any(f.startswith(g.rstrip("/") + "/") for f in tracked):
            have |= {f for f in tracked if f.startswith(g.rstrip("/") + "/")}
        else:
            new.add(g)
    return have, new


def plan_check(spec, name):
    """What flow can tell about a plan before it runs: [(level, text)], level "error", "warn" or "info"."""
    out = []
    lanes = spec["lanes"]
    root = main_checkout()
    try:
        slots = list(config()["slots"])
    except SystemExit:
        slots = []
    cap = spec.get("maxActiveLanes") or 2 * max(len(slots), 1)
    w = waves(spec)
    workers = [l for l in lanes if not lanes[l].get("keepOpen")]
    first = [l for l in workers if w[l] == 1]
    out.append(("info", f"{len(lanes)} lanes on {len(slots)} slot(s) ({', '.join(slots) or 'none'}); up to {cap} lanes "
                        "work at once (`maxActiveLanes`, default 2 per slot)"))
    for n in sorted(set(w.values())):
        names = [l for l in lanes if w[l] == n]
        out.append(("info", f"wave {n}: {', '.join(names)}" + (" (start at once)" if n == 1 else
                                                              " (start each when its gate opens: `flow board` lists it as ready)")))
    if len(first) > cap:
        out.append(("warn", f"{len(first)} lanes start at once but {len(slots)} slot(s) carry about {cap}: Studio jobs "
                            "queue, slots look sick under the load (p042: 12 lanes on 4 slots). Put later lanes `after` "
                            "earlier ones (waves), or split the run"))
    if not slots:
        out.append(("warn", "no Studio slots in flow.json: lanes can't run DevTest specs or clips"))
    tracked = set(f for f in git_out(["ls-files"], root).splitlines() if f)
    specs = repo_specs(root)
    files = {l: lane_files(root, lanes[l], tracked) for l in lanes}
    for l in workers:
        if "files" not in lanes[l]:
            out.append(("warn", f"{l}: no `files` list: flow can't see which lanes edit the same files"))
    names = list(workers)
    for i, a in enumerate(names):
        for b in names[i + 1:]:
            both = sorted((files[a][0] & files[b][0]) | (files[a][1] & files[b][1]))
            if both:
                calm = ordered(spec, a, b)
                out.append(("info" if calm else "warn",
                            f"{a} and {b} both edit {', '.join(both[:4])}{' and more' if len(both) > 4 else ''}"
                            + (": they land in order, the later one rebases" if calm else
                               ": a conflict waits at landing. Give the file to one lane, make a small shared-edits lane "
                               "the others wait for, or `landAfter`")))
    unmapped, human, mapped = [], [], 0
    for l in workers:
        c = lanes[l]
        items = accept_items(c)
        if not items and not c.get("specs"):
            out.append(("warn", f"{l}: no accept items and no specs: nothing proves its work"))
        for it in items:
            if it.get("human"):
                human.append(f"{l}: {it['text']}")
            elif it.get("doc"):
                mapped += 1
            elif it.get("case"):
                mapped += 1
                kind = "lune" if is_lune_case(it["case"]) else "devtest"
                s = case_spec(it["case"])
                if s not in specs[kind] and not any(Path(f).stem.split(".")[0] == s for f in files[l][1]):
                    out.append(("info", f"{l}: {it['case']} is in a new {kind} spec {s} (the lane writes it)"))
                if not is_lune_case(it["case"]) and "." not in it["case"]:
                    out.append(("error", f"{l}: case {it['case']!r} names no case: \"Spec.case name\" or "
                                         "\"lune:stem.test name\""))
            else:
                unmapped.append(f"{l}: {it['text']}")
        for s in c.get("specs", []):
            if s.split(".", 1)[0] not in specs["devtest"]:
                out.append(("info", f"{l}: spec {s} doesn't exist yet (new?)"))
    total = mapped + len(unmapped) + len(human)
    if total:
        out.append(("info", f"accept: {total} item(s), {mapped} mapped to a case or a doc, {len(human)} for a human"
                            + (f", {len(unmapped)} not mapped" if unmapped else "")))
    for u in unmapped:
        out.append(("warn", f"not mapped to a case (`report ok` will refuse it): {u}"))
    for h in human:
        out.append(("info", f"Test in Studio: {h}"))
    d = spec.get("discord")
    if d:
        out.append(("info", f"discord: posting goes on at `flow run start` into the thread \"{d.get('thread', name)}\" for "
                            f"{d.get('hours', 16):g}h and off at `flow run close`; lanes post by hand (`ctx post --as <lane>`)"))
    return out


def show_plan(found):
    for level, text in found:
        print(("ERROR: " if level == "error" else "WARNING: " if level == "warn" else "  ") + text)
    return not any(level == "error" for level, _ in found)


def run_export(name, dest):
    """A run's files (plan, state, journals, queued posts) into a folder that travels (the memory repo), to go on
    with it on another machine: `flow run import <folder>` there."""
    run_spec(name)
    if not dest:
        die("flow run export <run> <folder>")
    out = Path(dest) / name
    if out.exists():
        shutil.rmtree(out)
    shutil.copytree(run_dir(name), out, ignore=shutil.ignore_patterns("*.bak", "seen.json"))
    write_json(out / "exported.json", {"machine": host(), "at": time.time(), "main": head(main_checkout(), "main")})
    print(f"exported {name} to {out}: on the other machine, `flow run import {out}`")


def run_import(folder):
    """Merge a run another machine exported: journals are joined (each line once, by time), each lane takes the
    state that changed last, and the run's plan comes along when this machine hasn't got it."""
    src = Path(folder)
    if not (src / "run.json").exists() or not (src / "state.json").exists():
        die(f"{src} isn't an exported run (no run.json and state.json)")
    spec = load_json(src / "run.json", {}, strict=True)
    name = spec.get("run") or src.name
    check_run(spec, name)
    there = load_json(src / "exported.json", {})
    dst = run_dir(name)
    dst.mkdir(parents=True, exist_ok=True)
    with lease_lock():
        if not (dst / "run.json").exists():
            write_kept(dst / "run.json", spec)
        theirs, mine = load_json(src / "state.json", {}, strict=True), run_state(name)
        took = []
        for lane, e in (theirs.get("lanes") or {}).items():
            here = mine["lanes"].get(lane)
            if not here or (e.get("since") or 0) > (here.get("since") or 0):
                mine["lanes"][lane] = e
                took.append(f"{lane} {e.get('state')}")
        for key, pick in (("started", min), ("closed", max)):
            got = [x for x in (mine.get(key), theirs.get(key)) if x]
            if got:
                mine[key] = pick(got)
        write_kept(dst / "state.json", mine)
        for f in src.glob("*.jsonl"):
            lines = {}
            for path in (dst / f.name, f):
                if path.exists():
                    for raw in read_raw(path).splitlines():
                        if raw.strip():
                            lines.setdefault(raw.strip(), json.loads(raw).get("t", 0))
            (dst / f.name).write_text("".join(l + "\n" for l, _ in sorted(lines.items(), key=lambda x: x[1])),
                                      encoding="utf-8")
        for f in (src / "posts").rglob("*.json") if (src / "posts").exists() else []:
            target = dst / f.relative_to(src)
            if not target.exists() and not (dst / "posts" / "sent" / f.name).exists():
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(f, target)
    print(f"imported {name} from {there.get('machine', 'another machine')}"
          + (f" ({clock(there['at'])}, main was {there['main'][:7]})" if there.get("at") else "") + ": "
          + (", ".join(took) if took else "no lane was newer there"))
    print("lane worktrees and branches stay on the machine that made them: `git fetch` theirs, or go on from main")


def cmd_run(a):
    if a.action == "list":
        for name in open_runs():
            print(f"{name}: " + ", ".join(f"{l} {lane_now(lane_entry(run_state(name), l))}" for l in run_spec(name)["lanes"]))
        if not open_runs():
            print("no run is open on this machine")
        return
    if not a.target:
        die(f"flow run {a.action} needs a " + ("run file" if a.action in ("start", "check") else
                                               "folder" if a.action == "import" else "run"))
    if a.action == "export":
        return run_export(a.target, a.dest)
    if a.action == "import":
        return run_import(a.target)
    if a.action == "close":
        spec = run_spec(a.target)
        with lease_lock():
            st = run_state(a.target)
            st["closed"] = time.time()
            write_kept(run_dir(a.target) / "state.json", st)
        print(f"{a.target} is closed; its files stay in {run_dir(a.target)}")
        if spec.get("discord") and st.get("discordOn"):
            discord_off()
        return
    if not Path(a.target).is_file():
        die(f"no file {a.target}")
    spec = load_json(a.target, {}, strict=True)
    name = spec.get("run") or Path(a.target).stem
    check_run(spec, name)
    if a.action == "check":
        print(f"{name}: the plan against this machine's tools")
        if not show_plan(plan_check(spec, name)):
            sys.exit(1)
        return
    known = run_dir(name) / "run.json"
    with lease_lock():
        before = load_kept(known)
        st = run_state(name)
        gone = [l for l, e in st["lanes"].items() if l not in spec["lanes"] and e["state"] in ("coding", "blocked")]
        if gone:
            die(f"{name}: {', '.join(gone)} already works and isn't in the new file", 2)
        st.pop("closed", None)
        st.setdefault("started", time.time())
        for lane in spec["lanes"]:
            st["lanes"].setdefault(lane, lane_entry(st, lane))
        write_kept(known, {**spec, "run": name, "file": str(Path(a.target).resolve())})
        write_kept(run_dir(name) / "state.json", st)
    print(f"{name}: {len(spec['lanes'])} lanes" + (" (updated)" if before else "") + f", state in {run_dir(name)}")
    show_plan([x for x in plan_check(spec, name) if x[0] != "info" or x[1].startswith(("wave", "Test in Studio"))])
    for other in open_runs():
        if other != name and time.time() - max([run_state(other).get("started") or 0] + [
                last_sign(other, l, lane_entry(run_state(other), l)) for l in run_spec(other)["lanes"]]) > QUIET_RUN_HOURS * 3600:
            print(f"WARNING: run {other} is still open but quiet for over {QUIET_RUN_HOURS}h: `flow run close {other}`")
    g = grant()
    if g:
        print(f"a grant is running: {show_grant(g)}. `flow allow up --said ...` replaces it, `flow allow --off` ends it")
    if before is None and spec.get("discord") and discord_on(spec["discord"], name):
        with lease_lock():
            st = run_state(name)
            st["discordOn"] = time.time()
            write_kept(run_dir(name) / "state.json", st)


QUIET_RUN_HOURS = 12


def discord_on(d, name):
    """The run file's Discord thread: posting on for the whole run, from here, so no lane has to turn it on. Lanes
    post by hand (`ctx post --as <lane>`); `flow run close` turns it off again."""
    thread, hours = d.get("thread") or name, d.get("hours", 16)
    if not shutil.which("ctx"):
        print("WARNING: the run file asks for Discord but `ctx` isn't installed here: nothing will be posted")
        return False
    p = subprocess.run(["ctx", "post", "--on", f"{hours:g}h", "--thread", thread], cwd=main_checkout(),
                       capture_output=True, text=True, encoding="utf-8", errors="replace", creationflags=NO_WINDOW)
    said = (p.stdout + p.stderr).strip()
    print(f"discord: {said}" if p.returncode == 0 else f"WARNING: `ctx post --on` failed, nothing will be posted: {said}")
    return p.returncode == 0


def discord_off():
    if not shutil.which("ctx"):
        return
    p = subprocess.run(["ctx", "post", "--off"], cwd=main_checkout(), capture_output=True, text=True, encoding="utf-8",
                       errors="replace", creationflags=NO_WINDOW)
    print(f"discord: {(p.stdout + p.stderr).strip()}")


# ---------------- lanes

def cmd_lane(a):
    args = list(a.args)
    if a.action == "start":
        if len(args) != 2:
            die("flow lane start <run> <lane>, in the lane's own worktree")
        name, lane = which_lane(args)
        tree = toplevel()
        if same_path(tree, main_checkout()) or is_stage(tree):
            die("run this in the lane's own worktree", 2)
        other = bound_lane(tree)
        if other and other != (name, lane):
            die(f"this worktree already works on {other[1]} of {other[0]}", 2)
        e = lane_entry(run_state(name), lane)
        if e.get("tree") and not same_path(e["tree"], tree) and Path(e["tree"]).exists() and not a.take:
            die(f"{lane} is worked on in {e['tree']}. Go on there, or take it over with --take (its branch: {e.get('branch')})", 2)
        branch = git_out(["rev-parse", "--abbrev-ref", "HEAD"], tree)
        if e["state"] == "planned":
            set_state(name, lane, "coding", "started")
        elif e["state"] != "coding":
            die(f"{lane} is {e['state']}" + (f" ({e.get('reason')}: {e.get('need')})" if e.get("reason") else "")
                + f": `flow lane retry {name} {lane} --reason ...` opens it again", 2)
        with lane_edit(name, lane) as e:
            e.update(tree=str(tree), branch=branch)
            ids = session_ids()
            if any(ids.values()):
                e["session"] = ids
                e.setdefault("sessions", [])
                if ids not in e["sessions"]:
                    e["sessions"].append(ids)
        journal(name, lane, event="session", tree=str(tree), branch=branch, session=session_ids())
        catch_up(tree)
        if needs_setup(tree) and not served_by_a_slot(tree):
            ok, msg = worktree_setup(tree)  # a new worktree: every check would fail on that, not on the code
            print(msg if ok else f"WARNING: setup failed: {msg}")
        lane_card(name, lane)
        return
    if a.action == "note":
        name, lane = which_lane([])
        text = " ".join(args).strip()
        if not text:
            die("flow lane note \"<what is done, what is next>\"")
        journal(name, lane, event="note", text=text)
        print(f"noted on {lane}")
        return
    status = None
    if a.action == "report":
        if not args or args[-1] not in ("ok", "needs_human", "failed"):
            die("flow lane report [run lane] ok|needs_human|failed --summary \"...\"")
        status = args.pop()
    name, lane = which_lane(args)
    e = lane_entry(run_state(name), lane)
    if a.action == "show":
        lane_card(name, lane)
    elif a.action == "report":
        if not (a.summary or "").strip():
            die("a report needs --summary")
        details = load_json(a.details, {}, strict=True) if a.details else None
        problems, excused = [], {}
        if status == "ok":
            problems = proof_problems(name, lane, e, a)
            why = {"unmapped": a.unmapped, "vacuous": a.vacuous_ok, "unproven": a.unchecked, "base": a.unchecked}
            excused = {k: why[k] for k in dict.fromkeys(k for k, _ in problems) if why.get(k)}
            left = [(k, t) for k, t in problems if k not in excused]
            if left:
                for _, t in left:
                    print(f"  {t}")
                hints = {"unmapped": "--unmapped \"<why no case proves it>\"", "vacuous": "--vacuous-ok \"<why>\"",
                         "unproven": "run the case (`flow test \"Spec.case\" --repeat 5`), or --unchecked \"<why>\"",
                         "base": "`flow test --new-vs-base`, or --unchecked \"<why>\""}
                die(f"{lane} isn't reported: its accept items and new cases aren't proven ({len(left)} above). Fix them, "
                    "or say why in the report: " + "; ".join(hints[k] for k in dict.fromkeys(k for k, _ in left)), 2)
        with lane_edit(name, lane) as e:
            e["report"] = {"status": status, "summary": a.summary.strip(), "details": details, "at": time.time(),
                           "tests": a.test or [], "proof": problems, "excused": excused}
        journal(name, lane, event="report", status=status, summary=a.summary.strip())
        if status == "needs_human" and e["state"] == "coding":
            set_state(name, lane, "blocked", "needs_human", a.summary.strip())
        elif status == "failed" and e["state"] in ("coding", "blocked"):
            set_state(name, lane, "stopped", a.summary.strip())
        elif status == "ok" and e["state"] == "coding" and not run_spec(name)["lanes"][lane].get("keepOpen"):
            set_state(name, lane, "landed", "reported ok")  # done: the gates of the lanes after it open
        print(f"{lane}: reported {status}" + (f" ({len(problems)} proof gap(s) explained: {', '.join(excused)})"
                                               if problems else ""))
        landed = e.get("landed") or []
        if landed:
            print("landed: " + ", ".join(f"{x['from'][:7]}..{x['to'][:7]}" for x in landed))
        tree = e.get("tree")
        ahead = not_on_main(tree) if status == "ok" and tree and Path(tree).exists() else 0
        if ahead:
            print(f"WARNING: {ahead} commit(s) of {lane}'s branch aren't on main: they don't land unless you `flow land` "
                  "them (a done lane may still land a follow-up)")
    elif a.action in ("stop", "block"):
        if not (a.reason or "").strip():
            die(f"flow lane {a.action} needs --reason")
        if a.action == "stop":
            set_state(name, lane, "stopped", a.reason.strip())
        else:
            if a.reason not in REASONS:
                die(f"--reason is one of {', '.join(REASONS)}")
            set_state(name, lane, "blocked", a.reason, a.summary or "")
        print(f"{lane} is {'stopped' if a.action == 'stop' else 'blocked'}")
    elif a.action == "allow-land":
        with lane_edit(name, lane) as e:
            e["landEarly"] = a.reason or "the coordinator allowed it"
        journal(name, lane, event="note", text=f"may land before its gates: {a.reason or ''}".strip())
        print(f"{lane} may land before {', '.join(open_gates(name, lane, 'landAfter') + open_gates(name, lane, 'after')) or 'its gates'}")
    elif a.action == "retry":
        if e["state"] not in ("blocked", "stopped", "landed"):
            die(f"{lane} is {e['state']}: nothing to retry", 2)
        set_state(name, lane, "coding", f"retry: {a.reason or ''}".strip(), counts={}, redLast=None)
        print(f"{lane} goes on")


def catch_up(tree):
    """A lane's worktree with no commits of its own and nothing uncommitted moves up to main: an agent's worktree is
    cut from whatever base its harness had, often an older main."""
    if git_out(["remote"], tree):
        run(["git", "fetch", "--quiet", "origin", "main"], cwd=tree)
    target = "main"
    if git_out(["rev-parse", "--verify", "--quiet", "origin/main"], tree) and count(tree, "main..origin/main") \
            and not count(tree, "origin/main..main"):
        target = "origin/main"  # local main is only behind: origin has the newest
    behind = count(tree, f"HEAD..{target}")
    if not behind or count(tree, f"{target}..HEAD") or changed_files_of(tree):
        return
    old = head(tree)
    if run(["git", "merge", "--ff-only", "--quiet", target], cwd=tree).returncode != 0:
        print(f"WARNING: the worktree is {behind} commit(s) behind {target} and couldn't move up: `git merge --ff-only {target}`")
        return
    print(f"moved up to {target}: {old[:7]} -> {head(tree)[:7]} (the worktree was cut {behind} commit(s) behind it, "
          "with no commits of its own)")


def changed_files_of(tree):
    p = run(["git", "status", "--porcelain"], cwd=tree)
    return [l[3:] for l in p.stdout.splitlines() if l.strip()]


def mid_rebase(tree):
    d = git_out(["rev-parse", "--path-format=absolute", "--git-dir"], tree)
    return bool(d) and any((Path(d) / x).exists() for x in ("rebase-merge", "rebase-apply"))


def clock(t):
    return time.strftime("%m-%d %H:%M", time.localtime(t)) if t else "-"


def line_text(l):
    """One journal line for people."""
    head = clock(l["t"])
    if l.get("event") == "state":
        return f"{head} {l['old']} -> {l['new']}" + (f": {l['why']}" if l.get("why") else "") + (f" ({l['need']})" if l.get("need") else "")
    if l.get("event") == "note":
        return f"{head} note: {l['text']}"
    if l.get("event") == "report":
        return f"{head} report {l['status']}: {l['summary']}"
    if l.get("event") == "session":
        return f"{head} started in {Path(l['tree']).name} ({l['branch']})"
    if l.get("event") == "landed":
        return f"{head} landed {l['from'][:7]}..{l['to'][:7]}" + (" (follow-up)" if l.get("followup") else "")
    if l.get("event") == "rebased":
        return f"{head} flow rebased the branch onto main ({l['old']} -> {l['new']}, {l['behind']} behind): hashes changed"
    where = f" on {l['slot']}" if l.get("slot") else ""
    return (f"{head} {l.get('cmd', l.get('event', '?'))}: " + ("ok" if not l.get("code") else f"exit {l['code']}")
            + f"{where}, {l.get('seconds', 0):.0f}s" + (f" ({l['waited']}s of it waiting for a slot)" if l.get("waited") else "")
            + (f", {l['note']}" if l.get("note") else ""))


def next_step(name, lane, e, spec):
    if e["state"] == "planned":
        return f"not started: its agent runs `flow lane start {name} {lane}` in the lane's own worktree"
    if e["state"] == "blocked":
        return f"blocked ({e.get('reason')}): {e.get('need') or ''}. `flow lane retry {name} {lane} --reason ...` when solved"
    if e["state"] == "stopped":
        return "stopped: its branch stays for review"
    if e["state"] == "landed":
        return "done (reported ok): nothing left; a small follow-up may still `flow land`"
    tree = e.get("tree")
    if not tree or not Path(tree).exists():
        return f"its worktree is gone: make one from {e.get('branch')} and `flow lane start {name} {lane}` there"
    if mid_rebase(tree):
        return "a rebase is half done there: finish it (`git status`), then go on"
    waits = open_gates(name, lane, "after")
    if waits:
        return f"waits for {', '.join(waits)}: `flow gate --wait` in the background"
    tests = [l for l in journal_lines(name, lane) if l.get("cmd", "").startswith(("test", "land"))]
    dirty = changed_files_of(tree)
    if dirty:
        return f"go on with the {len(dirty)} uncommitted file(s), commit, `flow test`, then `flow land`"
    if tests and tests[-1].get("code"):
        return f"its last `flow {tests[-1]['cmd'][:60]}` failed (exit {tests[-1]['code']}): fix that"
    ahead = not_on_main(tree)
    if not ahead and count(tree, "main..HEAD"):
        return ("its commits are on main under other hashes (landed after a rebase, maybe on another machine): the next "
                "step, or `flow lane report ok --summary \"...\"` when the lane is done")
    if not ahead and e.get("landed"):
        return (f"landed {len(e['landed'])} time(s), nothing left on the branch: the next step, or `flow lane report ok "
                "--summary \"...\"` when the lane is done")
    if not ahead:
        return "nothing committed yet: build it from its brief"
    return f"{ahead} commit(s) not on main: finish the acceptance list, `flow test`, then `flow land`"


def lane_card(name, lane):
    """Everything a lane's agent needs to start or go on with it."""
    spec, st = run_spec(name), run_state(name)
    c, e = spec["lanes"][lane], lane_entry(st, lane)
    print(f"{name} / {lane}: {lane_now(e)}" + (f" ({e.get('reason')}: {e.get('need')})" if e.get("reason") else "")
          + (f", since {clock(e['since'])}" if e.get("since") else ""))
    for key, value in (("plan", spec.get("plan")), ("brief", c.get("brief")), ("tasks", c.get("tasks")),
                       ("decisions", spec.get("decisions")), ("specs", c.get("specs")), ("after", c.get("after")),
                       ("land after", c.get("landAfter")), ("notes", c.get("notes"))):
        if value:
            print(f"  {key}: {value if isinstance(value, str) else ', '.join(map(str, value))}")
    for it in accept_items(c):
        runs = (e.get("cases") or {}).get(it.get("case") or "", [])
        print(f"  accept: {it['text']}" + (" [for a human: Test in Studio]" if it.get("human") else
                                          f" [doc {it['doc']}]" if it.get("doc") else
                                          f" [{it['case']}" + (f", last {runs[-1]['passes']}/{runs[-1]['runs']}" if runs else ", not run")
                                          + "]" if it.get("case") else " [no case maps it: `report ok` asks why]"))
    tree = e.get("tree")
    if tree:
        there = Path(tree).exists()
        print(f"  worktree: {tree}" + ("" if there else " (gone)") + f", branch {e.get('branch')}")
        if there:
            dirty = changed_files_of(tree)
            print(f"  {not_on_main(tree)} commit(s) not on main, {len(dirty)} uncommitted file(s)"
                  + (": " + ", ".join(dirty[:8]) if dirty else ""))
    if e.get("report"):
        print(f"  report: {e['report']['status']}: {e['report']['summary']}")
    lines = journal_lines(name, lane)
    notes = [l for l in lines if l.get("event") == "note"][-3:]
    shown = notes + [l for l in lines if l.get("event") != "note"][-8:]
    for l in sorted(shown, key=lambda l: l["t"]):
        print(f"    {line_text(l)}")
    if lane_now(e) not in ("landed", "stopped"):
        print("  heartbeat: `flow lane note \"doing X, Y left\"` at each step of long work (clips, test runs): "
              "`flow board` shows the last one, so nobody reads your log")
        print("  Discord: never post yourself. `flow post \"...\" --file clip.mp4` queues a post; the coordinator posts it")
    print(f"  next: {next_step(name, lane, e, spec)}")


# ---------------- gates

def open_gates(name, lane, key):
    """The lanes this one still waits for."""
    spec, st = run_spec(name), run_state(name)
    c = spec["lanes"][lane]
    left = [x for x in gate_lanes(spec, lane, key) if lane_entry(st, x)["state"] not in ("landed", "stopped")]
    if left and key == "after":
        if c.get("orAt") and time.time() >= next_time(c["orAt"], st.get("started", 0)):
            return []
        if c.get("orQuiet") and all(time.time() - last_sign(name, x, lane_entry(st, x)) > duration(c["orQuiet"])
                                    for x in left if lane_entry(st, x)["state"] != "planned") and any(
                                        lane_entry(st, x)["state"] != "planned" for x in left):
            return []
    return left


def duration(text):
    m = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*([smh])\s*", str(text))
    if not m:
        die(f"{text!r} is no duration like 45m or 2h")
    return float(m.group(1)) * {"s": 1, "m": 60, "h": 3600}[m.group(2)]


def next_time(text, after):
    """The first HH:MM after a moment."""
    h, m = map(int, text.split(":"))
    t = time.localtime(after)
    at = time.mktime((t.tm_year, t.tm_mon, t.tm_mday, h, m, 0, 0, 0, -1))
    return at if at > after else at + 86400


def cmd_gate(a):
    name, lane = which_lane(a.args)
    key = "landAfter" if a.land else "after"
    left = open_gates(name, lane, key)
    if left and a.wait:
        print(f"{lane} waits for {', '.join(left)}")
        with lane_doing((name, lane), "gated", ", ".join(left)):
            end = time.time() + a.timeout * 60 if a.timeout else None
            while left and not (end and time.time() > end):
                time.sleep(2)
                left = open_gates(name, lane, key)
    if left:
        print(f"closed: {', '.join(left)} not landed or stopped")
        sys.exit(3)
    stopped = [x for x in gate_lanes(run_spec(name), lane, key) if lane_entry(run_state(name), x)["state"] == "stopped"]
    print(f"open: {lane} may " + ("land" if a.land else "go on") + (f" (stopped without landing: {', '.join(stopped)})" if stopped else ""))


# ---------------- the board

def last_sign(name, lane, e):
    """When a lane last did anything: a journal line, a commit, an edit."""
    t = e.get("since") or 0
    path = run_dir(name) / f"{lane}.jsonl"
    if path.exists():
        t = max(t, path.stat().st_mtime)
    tree = e.get("tree")
    if tree and Path(tree).exists():
        t = max(t, float(git_out(["log", "-1", "--format=%ct"], tree) or 0))
        for f in changed_files_of(tree)[:200]:
            try:
                t = max(t, (Path(tree) / f.strip('"')).stat().st_mtime)
            except OSError:
                pass
    return t


def stuck(name, lane, e, spec):
    after = spec["lanes"][lane].get("stuckAfter", spec.get("stuckAfter", STUCK_AFTER)) * 60
    return (lane_now(e) == "coding" and not open_gates(name, lane, "after")
            and time.time() - last_sign(name, lane, e) > after and not elsewhere(name, lane, e))


def not_on_main(tree):
    """Commits of a branch whose changes aren't on main: by content, so a branch rebased and landed elsewhere (other
    hashes, maybe another machine) counts 0."""
    return unmerged(tree, "HEAD")


def elsewhere(name, lane, e):
    """Why a quiet lane isn't stuck here: it was last seen on another machine, or its commits are all on main under
    other hashes. None when neither."""
    lines = journal_lines(name, lane)
    seen = next((l.get("machine") for l in reversed(lines) if l.get("machine")), None)
    if seen and seen != host():
        return f"last seen on {seen}"
    tree = e.get("tree")
    if tree and Path(tree).exists() and count(tree, "main..HEAD") and not not_on_main(tree):
        return "its commits are on main under other hashes (landed after a rebase)"
    return None


def over_time(name, lane, e, spec):
    """Hours a lane has worked past its budget (`maxHours`, the lane's or the run's), or 0."""
    hours = spec["lanes"][lane].get("maxHours", spec.get("maxHours"))
    began = next((l["t"] for l in journal_lines(name, lane) if l.get("event") == "session"), None)
    if not hours or not began or e["state"] != "coding":
        return 0
    return max(0.0, (time.time() - began) / 3600 - float(hours))


def board(name):
    spec, st = run_spec(name), run_state(name)
    lanes = []
    for lane in spec["lanes"]:
        e = lane_entry(st, lane)
        gates = open_gates(name, lane, "after") if e["state"] in ("planned", "coding") else []
        lanes.append({"lane": lane, "state": lane_now(e), "since": e.get("since"), "reason": e.get("reason"),
                      "ready": e["state"] == "planned" and not gates, "overTime": round(over_time(name, lane, e, spec), 1),
                      "need": e.get("need"), "waitsFor": gates, "doing": (e.get("doing") or {}).get("what")
                      if lane_now(e) != e["state"] else None, "stuck": stuck(name, lane, e, spec),
                      "branch": e.get("branch"), "tree": e.get("tree"), "session": (e.get("session") or {}).get("app"),
                      "lastSign": last_sign(name, lane, e), "counts": e.get("counts") or {},
                      "elsewhere": elsewhere(name, lane, e) if e["state"] == "coding" else None,
                      "landed": e.get("landed") or [], "report": e.get("report"),
                      "note": next(({"text": l["text"], "at": l.get("t")} for l in reversed(journal_lines(name, lane))
                                    if l.get("event") == "note"), None) if lane_now(e) not in ("landed", "stopped") else None,
                      "accept": spec["lanes"][lane].get("accept", [])})
    cfg, ls = config(), leases()
    trees = {}  # worktree -> its lane: the app reuses old folder names, so a folder says nothing about the lane
    for x in open_runs():
        for lane, e in run_state(x)["lanes"].items():
            if e.get("tree"):
                trees[os.path.normcase(str(Path(e["tree"]).resolve()))] = lane

    def who(tree):
        lane = trees.get(os.path.normcase(str(Path(tree).resolve())))
        return f"lane {lane} ({Path(tree).name})" if lane else Path(tree).name

    slots = []
    for slot in cfg["slots"]:
        _, info, running, n = slot_report(cfg, slot)
        lease = ls.get(slot)
        bad = load_json(SICK, {}).get(slot)
        slots.append({"slot": slot, "up": running, "connected": bool(n), "sick": bad["error"] if bad else None,
                      "sickSince": bad["since"] if bad else None,
                      "aloneSince": (info or {}).get("alone") if alone_note(slot, info, n, running) else None,
                      "job": lease["what"] if job_live(lease) else None,
                      "jobSince": lease["at"] if job_live(lease) else None,
                      "heldBy": who(lease["tree"]) if lease and lease_live(lease) else None})
    with lease_lock():
        queued, landing = waiting(), waiting(LAND)
    health = load_json(HEALTH, None)
    return {"run": name, "lanes": lanes, "slots": slots, "queue": [f"{e['what']} ({who(e['tree'])})" for e in queued],
            "landing": [who(e["tree"]) + (" landing now" if e.get("turn") else "") for e in landing],
            "landingHold": landing_hold(), "health": health and {**health, "behind": count(main_checkout(), f"{health['sha']}..main")},
            "host": host_memory(),
            "notice": load_json(NOTICE, None), "quarantine": sorted(quarantine(main_checkout())),
            "owed": load_json(OWED, []), "posts": queued_posts(name), "newestPost": newest_post(name),
            "grant": {k: grant()[k] for k in ("max", "until", "said")} if grant() else None}


LOW_MEMORY_GB = float(os.environ.get("FLOW_LOW_MEMORY_GB") or 2)  # under this much free RAM Studios answer slowly, slots look sick


def host_memory():
    """(free GB, total GB) of this machine's RAM, or None where flow can't tell."""
    if not WINDOWS:
        return None
    import ctypes

    class Status(ctypes.Structure):
        _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong), ("ullTotalPhys", ctypes.c_ulonglong),
                    ("ullAvailPhys", ctypes.c_ulonglong), ("ullTotalPageFile", ctypes.c_ulonglong),
                    ("ullAvailPageFile", ctypes.c_ulonglong), ("ullTotalVirtual", ctypes.c_ulonglong),
                    ("ullAvailVirtual", ctypes.c_ulonglong), ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]

    s = Status()
    s.dwLength = ctypes.sizeof(Status)
    if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(s)):
        return None
    return round(s.ullAvailPhys / 2 ** 30, 1), round(s.ullTotalPhys / 2 ** 30, 1)


def claude_memory():
    """(processes, GB) of Claude Code sessions on this machine: idle ones keep their memory until archived."""
    if not WINDOWS:
        return None
    p = run(["tasklist", "/FI", "IMAGENAME eq claude.exe", "/FO", "CSV", "/NH"])
    sizes = [int(re.sub(r"\D", "", row[-1]) or 0) for row in csv.reader(p.stdout.splitlines()) if len(row) >= 5]
    return (len(sizes), round(sum(sizes) / 2 ** 20, 1)) if sizes else None


def memory_note():
    """What else holds the RAM, when it's low: the Claude Code sessions."""
    c = claude_memory()
    return (f"; {c[0]} Claude Code processes hold {c[1]:g} GB (archive finished sessions to free it)"
            if c and c[1] >= 1 else "")


def low_memory(cfg, targets, anyway=False):
    """Opening one more Studio (1.3 to 2.4 GB each) on a full machine makes every slot slow: refused under
    LOW_MEMORY_GB free, unless --low-memory. Slots whose Studio is already connected open nothing."""
    m = host_memory()
    more = [x for x in targets if not slot_report(cfg, x)[3]]
    if not m or m[0] >= LOW_MEMORY_GB or not more:
        return
    text = (f"only {m[0]:g} GB of {m[1]:g} GB RAM free{memory_note()}: another Studio ({', '.join(more)}) would make "
            "every slot answer slowly and look sick. Close a Studio or idle sessions first")
    if not anyway:
        die(text + ", or add --low-memory to open it anyway", 3)
    print(f"WARNING: {text}")


def show_board(b):
    working = [l for l in b["lanes"] if l["state"] not in ("planned", "landed", "stopped", "blocked")]
    gated = [l for l in b["lanes"] if l["waitsFor"]]
    ready = [l["lane"] for l in b["lanes"] if l.get("ready")]
    print(f"run {b['run']}: {len(working)} lane(s) working, {len(gated)} waiting at gates, "
          f"{sum(l['state'] in ('landed', 'stopped') for l in b['lanes'])} done")
    if ready:
        print(f"  ready to start (gate open, not started): {', '.join(ready)}: start an agent for each, in its own "
              "worktree")
    for l in b["lanes"]:
        print(f"  {l['lane']}: {l['state']}" + (f" ({l['doing']})" if l["doing"] else "")
              + (f" {l['reason']}: {l['need']}" if l["reason"] else "")
              + (f", waits for {', '.join(l['waitsFor'])}" if l["waitsFor"] else "")
              + (", STUCK" if l["stuck"] else "") + (f", {l['elsewhere']}" if l.get("elsewhere") else "")
              + (f", {l['overTime']:g}h OVER its time budget" if l.get("overTime") else "")
              + (f", last sign {ago(l['lastSign'])}" if l["lastSign"] and l["state"] not in ("landed", "stopped", "planned") else "")
              + (f", {l['branch']}" if l["branch"] else "")
              + (f", report {l['report']['status']}" if l["report"] else "")
              + (f"\n      note{' ' + ago(l['note']['at']) if l['note'].get('at') else ''}: {l['note']['text']}"
                 if l.get("note") else ""))
    for x in b["slots"]:
        print(f"  slot {x['slot']}: " + ("not up" if not x["up"] else "connected" if x["connected"] else "Studio not connected"
                                        + (f" for {ago(x['aloneSince']).replace(' ago', '')}: `flow open {x['slot']}`"
                                           if x.get("aloneSince") else ""))
              + (f", SICK: {x['sick']}" if x["sick"] else "") + (f", {x['heldBy']}" if x["heldBy"] else "")
              + (f": {x['job']}" if x["job"] else "") + (f", started {ago(x['jobSince'])}" if x.get("jobSince") else ""))
    if b.get("posts"):
        print(f"  posts: {len(b['posts'])} queued by lanes for Discord ({', '.join(dict.fromkeys(x['lane'] for x in b['posts']))}): "
              "`flow posts`")
    if b["queue"]:
        print(f"  queue: {', '.join(b['queue'])}")
    if b["landing"]:
        print(f"  landing: {', '.join(b['landing'])}")
    if b.get("landingHold"):
        print(f"  landings held since {clock(b['landingHold']['at'])}" + (
            f", except {', '.join(b['landingHold']['except'])}" if b["landingHold"].get("except") else "")
              + ": `flow landings resume`")
    if b.get("host"):
        free, total = b["host"]
        print(f"  host: {free:g} GB of {total:g} GB RAM free" + (f" (LOW: Studios answer slowly, slots look sick{memory_note()})"
                                                                 if free < LOW_MEMORY_GB else ""))
    h = b["health"]
    if h:
        print(f"  main health at {h['sha'][:7]} ({clock(h['at'])}" + (f", {h['behind']} commit(s) behind main" if h.get("behind") else "")
              + "): " + ("passes" if h["ok"] else f"{len(h['failed'])} failing: "
              + ", ".join(h["failed"][:5])) + (f"; new since {h['since'][:7]}: {', '.join(h['new'][:5])}" if h.get("new") else ""))
    if b["quarantine"]:
        print(f"  quarantine: {len(b['quarantine'])} case(s)")
    for line in owed_lines():
        print(f"  main {line}")
    if b["notice"]:
        print(f"  told the user {clock(b['notice']['at'])}: {b['notice']['msg']}")
    if b["grant"]:
        print(f"  sessions may bring up {b['grant']['max']} slot(s) until {clock(b['grant']['until'])}")


def one_run(a):
    if getattr(a, "run", None):
        run_spec(a.run)
        return a.run
    runs = open_runs()
    bound = bound_lane()
    if bound:
        return bound[0]
    if len(runs) == 1:
        return runs[0]
    die("no run is open on this machine" if not runs else f"which run? {', '.join(runs)} (--run)", 2)


SLOT_EVENT_AFTER = 10  # minutes a slot stays sick before `--wait-event --lanes` wakes anyone for it


def board_marks(b, lanes_only=False):
    """What an event is: a change in one of these. lanes_only: a slot only counts once it was sick for a while (a
    busy machine makes slots flap), and a lane going back to work is no event."""
    marks = {}
    for l in b["lanes"]:
        state = l["state"] if l["state"] in ("blocked", "landed", "stopped") else "ready" if l.get("ready") else "working"
        marks[f"lane {l['lane']}"] = (state + (f" {l['reason']}: {l['need']}" if l["reason"] else "") + (" STUCK" if l["stuck"] else "")
                                      + (" OVER its time budget" if l.get("overTime") else ""))
        if l["landed"]:
            marks[f"landing of {l['lane']}"] = l["landed"][-1]["to"]
        if l["report"]:
            marks[f"report of {l['lane']}"] = f"{l['report']['status']}: {l['report']['summary']}"
    for x in b["slots"]:
        long_sick = x["sick"] and time.time() - (x.get("sickSince") or 0) > SLOT_EVENT_AFTER * 60
        marks[f"slot {x['slot']}"] = "sick: " + x["sick"] if x["sick"] and (long_sick or not lanes_only) else "ok"
    marks["health"] = ", ".join(b["health"]["failed"]) if b["health"] else ""
    marks["post"] = b.get("newestPost") or ""
    marks["notice"] = b["notice"]["msg"] if b["notice"] else ""
    return marks


def cmd_board(a):
    name = one_run(a)
    b = board(name)
    if a.wait_event:
        path = run_dir(name) / "seen.json"  # what the coordinator was told: survives the session
        end = time.time() + a.timeout * 60
        while True:
            marks = board_marks(b, a.lanes)
            seen = load_kept(path)
            if seen is None:
                seen = {k: v for k, v in marks.items() if v in ("working", "ok", "")}
            new = [k for k in marks if marks[k] != seen.get(k, "" if not k.startswith(("lane", "slot")) else "working" if k.startswith("lane") else "ok")]
            if a.lanes:  # a lane back at work, or a slot well again, wakes nobody
                new = [k for k in new if not (k.startswith("lane") and marks[k] == "working")
                       and not (k.startswith("slot") and marks[k] == "ok")]
            if new or time.time() > end:
                write_kept(path, marks)
                print("event: " + "; ".join(("new post from a lane: `flow posts`" if k == "post" else f"{k} {marks[k]}").strip()
                                            for k in new) if new else f"no event in {a.timeout:g} min")
                break
            time.sleep(5)
            b = board(name)
    if a.json:
        sys.stdout.write(json.dumps(b) + "\n")
    else:
        show_board(b)


# ---------------- the post queue: lanes never post, the coordinator does

POST_CHARS = 700  # what one Discord post (ctx post) takes without --long


def post_dir(name, sent=False):
    """A run's post queue, or (name None) the one for work outside runs."""
    return (run_dir(name) if name else HERE) / "posts" / ("sent" if sent else "")


def queued_posts(name, sent=False):
    folder = post_dir(name, sent)
    return sorted((load_json(f, {}) for f in folder.glob("*.json")), key=lambda x: x.get("id", "")) if folder.exists() else []


def newest_post(name):
    ids = [x.get("id", "") for x in queued_posts(name) + queued_posts(name, sent=True)]
    return max(ids) if ids else ""


def cmd_post(a):
    """A post from a lane or a builder, queued for the coordinator, who alone posts to Discord."""
    tree = toplevel()
    bound = bound_lane(tree)
    if not bound and same_path(tree, main_checkout()):
        die("`flow post` is for lanes and builders in their own worktrees: it queues a post for the coordinator. The "
            "coordinator posts itself (`ctx post`), after `flow posts`", 2)
    name, lane = bound or (None, tree.name)
    text = " ".join(a.text).strip()
    if not text and not a.file:
        die('flow post "<what happened>" [--file clip.mp4 ...]')
    files = []
    for f in a.file or []:
        path = Path(f).resolve()
        if not path.is_file():
            die(f"no file {f}")
        files.append(str(path))
    pid = f"{time.strftime('%m%d-%H%M%S')}-{lane}-{os.urandom(2).hex()}"
    write_json(post_dir(name) / f"{pid}.json", {"id": pid, "lane": lane, "text": text, "files": files, "at": time.time(),
                                                "run": name})
    if name:
        journal(name, lane, event="note", text=f"queued post {pid}: {text[:120]}")
    print(f"queued {pid} for the coordinator ({len(text)} characters, {len(files)} file(s)); it posts it, not you")
    if len(text) > POST_CHARS:
        print(f"WARNING: over {POST_CHARS} characters: the coordinator will cut or split it. Short posts read better")


def all_posts(a):
    """The posts queued in the run named, else in every open run and outside runs."""
    names = [a.run] if a.run else [*open_runs(), None]
    return [x for n in names for x in queued_posts(n)]


def cmd_posts(a):
    """The coordinator's side of the queue: what lanes and builders want posted, and marking what it posted."""
    if a.run:
        run_spec(a.run)
    if a.action == "sent":
        if not a.ids:
            die("flow posts sent <id ...> (the ids `flow posts` shows)")
        for pid in a.ids:
            data = next((x for x in all_posts(a) if x.get("id") == pid), None)
            if not data:
                die(f"no queued post {pid}", 2)
            src = post_dir(data.get("run")) / f"{pid}.json"
            write_json(post_dir(data.get("run"), sent=True) / src.name, {**data, "sent": time.time()})
            src.unlink()
        print(f"marked {len(a.ids)} post(s) sent")
        return
    end = time.time() + (a.timeout or 0) * 60
    got = all_posts(a)
    while a.wait and not got and time.time() < end:  # a background command: returns when a post comes
        time.sleep(2)
        got = all_posts(a)
    if a.json:
        sys.stdout.write(json.dumps(got) + "\n")
        return
    if not got:
        print("no posts queued" + (f" in {a.timeout:g} min" if a.wait else ""))
    for x in got:
        print(f"{x['id']} ({x['lane']}" + (f" of {x['run']}" if x.get("run") else "") + f", {ago(x['at'])}):"
              + (f" {x['text']}" if x.get("text") else ""))
        for f in x.get("files") or []:
            print(f"  file: {f}" + ("" if Path(f).exists() else " (GONE)"))
    if got:
        print("post each with `ctx post` (you are the only one who posts), then `flow posts sent <id ...>`")


def cmd_why(a):
    name, lane = which_lane(a.args)
    lines = journal_lines(name, lane)
    if not lines:
        print(f"{lane} has done nothing yet")
    for l in lines:
        print(line_text(l))


def cmd_report(a):
    """The run's morning report as Markdown: what landed, what proves it, what needs a person, then each lane."""
    name = a.run_pos or one_run(a)
    spec, st = run_spec(name), run_state(name)
    main = main_checkout()
    lanes = list(spec["lanes"])
    entries = {l: lane_entry(st, l) for l in lanes}
    out = [f"# Run {name}", "",
           f"Started {clock(st.get('started'))}" + (f", closed {clock(st['closed'])}" if st.get("closed") else ", still open")
           + ". Agent checks are not verification: lanes \"passed automated checks\" at most, until someone tests them.",
           "", "| Lane | State | Report | Landed | Accept |", "| --- | --- | --- | --- | --- |"]
    human, attention, use = [], [], {}
    for l in lanes:
        e, c = entries[l], spec["lanes"][l]
        items = accept_items(c)
        mapped = [i for i in items if (i.get("case") or i.get("doc")) and not i.get("human")]
        rep = e.get("report") or {}
        out.append(f"| {l} | {lane_now(e)}" + (f" ({e.get('reason')})" if e.get("reason") else "") + " | "
                   + (rep.get("status") or "-") + " | " + (", ".join(f"`{x['from'][:7]}..{x['to'][:7]}`" for x in e.get("landed") or []) or "-")
                   + " | " + (f"{len(mapped)}/{len(items)} by cases" + (", with gaps" if rep.get("proof") else "")
                              if items else "-") + " |")
        human += [f"{l}: {i['text']}" for i in items if i.get("human")] + [f"{l}: {t}" for t in rep.get("tests") or []]
        if e["state"] == "blocked":
            attention.append(f"{l} is blocked ({e.get('reason')}): {e.get('need') or ''}")
        elif e["state"] in ("coding", "planned") and not c.get("keepOpen"):
            attention.append(f"{l} didn't finish: {lane_now(e)}" + (", STUCK" if stuck(name, l, e, spec) else ""))
        for k, why in (rep.get("excused") or {}).items():
            attention.append(f"{l} reported ok with {k}: {why}")
        for k, t in rep.get("proof") or []:
            attention.append(f"{l}: {t}")
        for x in e.get("landed") or []:
            for f in weakened_between(main, x["from"], x["to"]):
                attention.append(f"{l} changed tests in {x['from'][:7]}..{x['to'][:7]}: {f}")
    out += ["", "## Test in Studio", ""] + ([f"- {h}" for h in human] or ["- (nothing listed by the plan or the lanes)"])
    owed = owed_lines()
    h = load_json(HEALTH, None)
    out += ["", "## Needs a person", ""] + ([f"- {x}" for x in attention + [f"main {o}" for o in owed]] or ["- nothing"])
    out += ["", "## Main", "", f"- main is at `{head(main, 'main')[:7]}`" + (
        f"; DevTest all at `{h['sha'][:7]}` ({clock(h['at'])}" + (f", {count(main, h['sha'] + '..main')} commit(s) behind main"
                                                                  if count(main, h['sha'] + '..main') else "")
        + "): " + ("passes" if h["ok"] else f"{len(h['failed'])} failing: "
                                                                    + ", ".join(h["failed"][:8])) if h else "; `flow health` never ran")]
    for l in lanes:
        e, c = entries[l], spec["lanes"][l]
        lines = journal_lines(name, l)
        rep = e.get("report") or {}
        out += ["", f"## {l}: {lane_now(e)}" + (f" ({e.get('reason')}: {e.get('need')})" if e.get("reason") else ""), ""]
        if rep:
            out.append(f"- Report {rep.get('status')}: {rep.get('summary')}")
        for x in e.get("landed") or []:
            out.append(f"- Landed `{x['from'][:7]}..{x['to'][:7]}` {clock(x['at'])}" + (" (follow-up)" if x.get("followup") else "")
                       + ("" if x.get("pushed") else " NOT pushed"))
        for it in accept_items(c):
            how = ("for a human" if it.get("human") else f"doc {it['doc']}" if it.get("doc") else
                   "not mapped" if not it.get("case") else it["case"])
            runs = (e.get("cases") or {}).get(it.get("case") or "", [])
            got = f": last {runs[-1]['passes']}/{runs[-1]['runs']}" if runs else ""
            out.append(f"- Accept \"{it['text']}\": {how}{got}")
        for case, b in sorted((e.get("base") or {}).items()):
            out.append(f"- New case {case}: " + ("VACUOUS (passes on base)" if b["result"] == "vacuous" else "fails on base"))
        if spec.get("decisions"):
            out.append(f"- Decisions: {spec['decisions'].rstrip('/')}/{l}.md")
        studio = sum(x.get("seconds") or 0 for x in lines if x.get("slot"))
        gated = sum(x.get("seconds") or 0 for x in lines if str(x.get("cmd", "")).startswith("gate"))
        tests = [x for x in lines if str(x.get("cmd", "")).startswith("test")]
        for x in lines:
            if x.get("slot"):
                use[x["slot"]] = use.get(x["slot"], 0) + (x.get("seconds") or 0)
        out.append(f"- Studio jobs {studio / 60:.0f} min, waiting at gates {gated / 60:.0f} min, {len(tests)} test runs "
                   f"({sum(bool(x.get('code')) for x in tests)} red), {len(e.get('landed') or [])} landing(s)")
        shown = [x for x in lines if x.get("event") in ("state", "report", "landed", "note") or x.get("code")]
        out += [f"  - {line_text(x)}" for x in shown[-15:]]
    out += ["", "## Slots", ""] + [f"- {x}: {t / 60:.0f} min of jobs" for x, t in sorted(use.items())]
    text = "\n".join(out) + "\n"
    if a.out:
        Path(a.out).parent.mkdir(parents=True, exist_ok=True)
        Path(a.out).write_text(text, encoding="utf-8")
        print(f"wrote {a.out}")
    else:
        flowui.builtins.print(text)


# ---------------- proof: accept items, new cases, the stop gate

NEW_CASE_RUNS = 5  # a case the lane added must pass this many runs in a row (runs.md: 5/5)
CASE_KEPT = 8  # results kept per case on a lane


def note_cases(bound, tally, tree):
    """Each case's result on the lane: what `report ok` reads to see an accept item proven."""
    if not bound:
        return
    sha = head(Path(tree))
    with lane_edit(*bound) as e:
        cases = e.setdefault("cases", {})
        for n, t in tally.items():
            if t["runs"]:
                cases[n] = (cases.get(n, []) + [{"passes": t["passes"], "runs": t["runs"], "at": time.time(),
                                                  "head": sha}])[-CASE_KEPT:]


def last_code_change(tree):
    """When the branch's code last changed (author time: a rebase keeps it): its newest commit off main that touches
    more than docs."""
    for line in git_out(["log", "--format=%H %at", "main..HEAD"], tree).splitlines():
        sha, at = line.split()
        names = git_out(["diff-tree", "--no-commit-id", "--name-only", "-r", sha], tree).splitlines()
        if any(not (n.startswith("docs/") or n.endswith(".md")) for n in names):
            return float(at)
    return 0.0


def lune_results(tree, stems):
    """{"lune:stem.test": passed} from the project's Lune runner, for the test files of these stems."""
    cmd = project()["tests"].get("luneRun")
    if not cmd or not shutil.which(cmd.split()[0]):
        return {}
    p = subprocess.run(cmd.split() + [f"{s}.spec" for s in sorted(stems)], cwd=tree, capture_output=True, text=True,
                       encoding="utf-8", errors="replace", creationflags=NO_WINDOW)
    out, stem = {}, None
    for raw in (p.stdout + p.stderr).splitlines():
        line = re.sub(r"\x1b\[[0-9;]*m", "", raw).rstrip()
        m = re.match(r"^\s*([✓✗])\s{2,}(.*?)(?:\s+\d+(?:\.\d+)?s)?$", line)  # a case is indented; the summary isn't
        if m and stem:
            out[f"lune:{stem}.{m.group(2).strip()}"] = m.group(1) == "✓"
        elif line.strip().endswith(".spec.luau"):
            stem = Path(line.strip()).name[:-len(".spec.luau")]
    return out


def case_proof(e, case, since, need):
    """(proven, how) of one DevTest case from the lane's recorded runs after its last code change."""
    runs = [r for r in (e.get("cases") or {}).get(case, []) if r["at"] >= since]
    if not runs:
        return False, "no run since the code last changed" if (e.get("cases") or {}).get(case) else "never ran"
    if runs[-1]["passes"] < runs[-1]["runs"]:
        return False, f"last run {runs[-1]['passes']}/{runs[-1]['runs']}"
    best = max((r for r in runs if r["passes"] == r["runs"]), key=lambda r: r["runs"])
    if best["runs"] < need:
        return False, f"{best['runs']}/{best['runs']}, a new case needs {need}/{need} (`--repeat {need}`)"
    return True, f"{best['passes']}/{best['runs']}"


def spec_texts(tree, rev, kind):
    """{stem: text} of a revision's specs of one kind."""
    specs = repo_specs_at(tree, rev)[kind]
    return {s: git_out(["show", f"{rev}:{p}"], tree) for s, p in specs.items()}


def repo_specs_at(tree, rev):
    files = [f for f in git_out(["ls-tree", "-r", "--name-only", rev], tree).splitlines() if f]
    out = {"devtest": {}, "lune": {}}
    for kind in out:
        pats = [glob_re(g) for g in project()["tests"][kind]]
        for f in files:
            if any(p.match(f) for p in pats):
                name = Path(f).name
                out[kind][name[:-len(".spec.luau")] if name.endswith(".spec.luau") else Path(f).stem] = f
    return out


LUNE_CASE = re.compile(r"\bt\.test\(\s*\"((?:[^\"\\]|\\.)*)\"")
DEVTEST_CASE = re.compile(r"^\s*name\s*=\s*\"((?:[^\"\\]|\\.)*)\"", re.M)


def new_cases(tree, e=None):
    """The cases this branch added (not on its merge base): {"devtest": [Spec.case], "lune": [lune:stem.case]},
    and the spec files they are in."""
    base = git_out(["merge-base", "HEAD", "main"], tree)
    changed = set(git_out(["diff", "--name-only", base, "HEAD"], tree).splitlines())
    now, then = repo_specs_at(tree, "HEAD"), repo_specs_at(tree, base)
    out, paths = {"devtest": [], "lune": []}, set()
    for kind, pattern in (("devtest", DEVTEST_CASE), ("lune", LUNE_CASE)):
        for stem, path in now[kind].items():
            if path not in changed:
                continue
            text = git_out(["show", f"HEAD:{path}"], tree)
            old = git_out(["show", f"{base}:{then[kind][stem]}"], tree) if stem in then[kind] else ""
            if text == old:
                continue
            seen = pattern.findall(text)
            if kind == "devtest" and e and e.get("cases"):  # DevTest's own names beat a regex over the file
                seen = [n.split(".", 1)[1] for n in e["cases"] if n.split(".", 1)[0] == stem] or seen
            for n in dict.fromkeys(seen):
                if f'"{n}"' not in old:
                    out[kind].append(f"{stem}.{n}" if kind == "devtest" else f"lune:{stem}.{n}")
                    paths.add(path)
    return out, sorted(paths), base


def cmd_test_base(a):
    """Every case this branch added, run on its merge base (main's code plus the new spec files): it must fail there,
    or it proves nothing about this branch's code (VACUOUS)."""
    tree = toplevel()
    bound = bound_lane(tree)
    e = lane_entry(run_state(bound[0]), bound[1]) if bound else None
    found, paths, base = new_cases(tree, e)
    if a.targets:
        keep = {t.split(".", 1)[0] for t in a.targets}
        found = {k: [c for c in v if case_spec(c) in keep] for k, v in found.items()}
    if not any(found.values()):
        print("this branch adds no test cases: nothing to run on its base")
        return
    main = main_checkout()
    temp = main / ".claude" / "worktrees" / f"flow-base-{os.getpid()}"
    run(["git", "worktree", "add", "--quiet", "--force", "--detach", str(temp), base], cwd=main, check=True)
    result = {}
    try:
        for path in paths:
            (temp / path).parent.mkdir(parents=True, exist_ok=True)
            (temp / path).write_bytes((tree / path).read_bytes())
        if found["lune"]:
            got = lune_results(temp, {case_spec(c) for c in found["lune"]})
            for c in found["lune"]:
                result[c] = "vacuous" if got.get(c) else "fails"
        if found["devtest"]:
            print(f"on base {base[:7]} with this branch's spec files: {', '.join(found['devtest'])}")
            job = argparse.Namespace(targets=found["devtest"], repeat=1, keep_play=False, timeout=a.timeout, slot=a.slot,
                                     no_wait=a.no_wait, json=False, no_retry=True, quality=a.quality)
            got = run_targets(job, "flow test --new-vs-base", temp, False)
            for c in found["devtest"]:
                t = got["cases"].get(c)
                result[c] = "vacuous" if t and t["runs"] and t["passes"] == t["runs"] else "fails"
    finally:
        run(["git", "worktree", "remove", "--force", str(temp)], cwd=main)
    sha = head(tree)
    if bound:
        with lane_edit(*bound) as e:
            e.setdefault("base", {}).update({c: {"result": r, "at": time.time(), "head": sha} for c, r in result.items()})
    for c, r in sorted(result.items()):
        print(("VACUOUS " if r == "vacuous" else "fails on base (good) ") + c)
    bad = [c for c, r in result.items() if r == "vacuous"]
    LAST["note"] = f"{len(result) - len(bad)} new case(s) fail on base, {len(bad)} VACUOUS"
    if bad:
        print(f"{len(bad)} new case(s) pass without this branch's code: they don't test it. Make them fail on base "
              "(assert what the feature changes), or `flow lane report ok --vacuous-ok \"<why>\"` when that is right "
              "(e.g. \"nothing breaks when X\")")
        sys.exit(1)


def proof_problems(name, lane, e, a):
    """What keeps `report ok` from saying the lane is proven: [(kind, text)]."""
    c = run_spec(name)["lanes"][lane]
    tree = Path(e["tree"]) if e.get("tree") and Path(e["tree"]).exists() else None
    if c.get("keepOpen") or not tree:
        return []
    out = []
    since = last_code_change(tree)
    found, _, _ = new_cases(tree, e)
    new = set(found["devtest"]) | set(found["lune"])
    items = accept_items(c)
    lune = {it["case"] for it in items if it.get("case") and is_lune_case(it["case"])}
    lune_got = lune_results(tree, {case_spec(x) for x in lune}) if lune else {}
    if lune_got:  # kept on the lane like DevTest's, for the card and the run report
        sha = head(tree)
        with lane_edit(name, lane) as x:
            cases = x.setdefault("cases", {})
            for k, ok in lune_got.items():
                cases[k] = (cases.get(k, []) + [{"passes": int(ok), "runs": 1, "at": time.time(), "head": sha}])[-CASE_KEPT:]
    for it in items:
        if it.get("human"):
            continue
        if it.get("doc"):
            if not doc_done(tree, it["doc"]):
                out.append(("unproven", f"\"{it['text']}\": {it['doc']} isn't committed on the branch"))
            continue
        if not it.get("case"):
            out.append(("unmapped", f"\"{it['text']}\": no case proves it"))
            continue
        case = it["case"]
        if is_lune_case(case):
            ok = lune_got.get(case)
            if not ok:
                out.append(("unproven", f"\"{it['text']}\": {case} " + ("fails" if ok is False else "didn't run")))
            continue
        ok, how = case_proof(e, case, since, NEW_CASE_RUNS if case in new else 1)
        if not ok:
            out.append(("unproven", f"\"{it['text']}\": {case}: {how}"))
    checked = e.get("base") or {}
    for case in sorted(new):
        b = checked.get(case)
        if not b:
            out.append(("base", f"{case} is new and wasn't run on base: `flow test --new-vs-base`"))
        elif b["result"] == "vacuous":
            out.append(("vacuous", f"{case} passes on base too (VACUOUS): it doesn't test this branch's code"))
    return out


def doc_done(tree, path):
    """A doc accept item is done when its file is committed (main's copy counts once the lane landed it)."""
    return run(["git", "cat-file", "-e", f"HEAD:{path.replace(chr(92), '/').lstrip('/')}"], cwd=tree).returncode == 0


def stop_gate(h):
    """Claude Code's Stop hook for lane sessions: None lets the session end its turn, else why it may not."""
    cwd = h.get("cwd") or os.getcwd()
    p = run(["git", "rev-parse", "--show-toplevel"], cwd=cwd) if Path(cwd).is_dir() else None
    if not p or p.returncode != 0:
        return None
    tree = Path(p.stdout.strip())
    bound = bound_lane(tree)
    if not bound:
        return None
    name, lane = bound
    e = lane_entry(run_state(name), lane)
    if e["state"] != "coding" or e.get("report"):
        return None
    if lane_now(e) != "coding":  # a gate wait, a test or a landing of its own still runs: it wakes the session
        return None
    with lease_lock():
        live = [x for x in waiting() if same_path(x["tree"], tree)]
        live += [x for x in leases().values() if job_live(x) and same_path(x["tree"], tree)]
    if live:
        return None
    spec = run_spec(name)
    waits = open_gates(name, lane, "after")
    left = (f"waits for {', '.join(waits)} and no `flow gate --wait` runs: start it in the background (it wakes you "
            "when the gate opens), then end the turn" if waits else next_step(name, lane, e, spec))
    done = [l for l in journal_lines(name, lane) if l.get("event") != "stop"]
    sig = f"{head(tree)}|{len(done)}|{','.join(sorted(changed_files_of(tree)))}"
    limit = {**LIMITS, **spec.get("limits", {}), **spec["lanes"][lane].get("limits", {})}["stopBlocks"]
    with lane_edit(name, lane) as e:
        last = e.get("stopBlocks") or {}
        n = last.get("n", 0) + 1 if last.get("sig") == sig else 1
        e["stopBlocks"] = {"n": n, "sig": sig, "at": time.time()}
    journal(name, lane, event="stop", n=n, left=left)
    if n > limit:
        set_state(name, lane, "blocked", "stuck", f"ended its turn {n} times without finishing or reporting: {left}")
        return None
    return (f"lane {lane} of run {name} isn't finished, so this session goes on ({n}/{limit}). Next: {left}. When the "
            f"lane is done and landed: `flow lane report ok --summary \"...\"`. If it can't be done: `flow lane report "
            f"needs_human --summary \"<what it needs>\"`.")


def cmd_hook(a):
    """`flow hook stop`: Claude Code's Stop hook (JSON on stdin). Prints a block decision for a lane session that
    would end its turn with its lane unfinished; silent for every other session."""
    import threading

    got = {}

    def read():
        try:
            got["text"] = sys.stdin.read()
        except (OSError, ValueError):
            pass

    t = threading.Thread(target=read, daemon=True)
    t.start()
    t.join(2)
    try:
        h = json.loads(got.get("text") or "{}")
    except ValueError:
        h = {}
    cwd = h.get("cwd")
    if cwd and Path(cwd).is_dir() and not os.environ.get("FLOW_HOOK_HOP"):
        common = git_out(["rev-parse", "--path-format=absolute", "--git-common-dir"], cwd)
        if not common:
            return
        if not _COMMON or not same_path(common, _COMMON):  # the session works in another repo: flow's state is there
            me = [sys.executable] + ([] if getattr(sys, "frozen", False) else [sys.argv[0]])
            p = subprocess.run(me + ["hook", a.event], cwd=cwd, input=got.get("text") or "", capture_output=True,
                               text=True, encoding="utf-8", errors="replace", env={**os.environ, "FLOW_HOOK_HOP": "1"},
                               creationflags=NO_WINDOW)
            sys.stdout.write(p.stdout)
            return
    if a.event == "post-guard":
        reason = post_guard(h)
        if reason:
            flowui.builtins.print(json.dumps({"hookSpecificOutput": {
                "hookEventName": "PreToolUse", "permissionDecision": "deny", "permissionDecisionReason": reason}}))
        return
    if not _COMMON:
        return
    try:
        reason = stop_gate(h)
    except SystemExit:
        return
    if reason:
        flowui.builtins.print(json.dumps({"decision": "block", "reason": reason}))


POSTING = re.compile(r"(?<![\w.-])ctx(?:\.exe)?['\"]?\s+post\b")


def post_guard(h):
    """Claude Code's PreToolUse hook: only the coordinator posts to Discord. A subagent, or any session working in a
    lane's worktree, is refused `ctx post` and told to queue it with `flow post`."""
    tool = h.get("tool_input") or {}
    command = tool.get("command") if isinstance(tool, dict) else None
    if h.get("tool_name") not in ("Bash", "PowerShell") or not isinstance(command, str) or not POSTING.search(command):
        return None
    lane = None
    if _COMMON:
        try:
            cwd = h.get("cwd")
            lane = bound_lane(toplevel(cwd if cwd and Path(cwd).is_dir() else None))
        except SystemExit:
            lane = None
    if not (h.get("agent_id") or h.get("agent_type") or lane):
        return None
    return ("Only the coordinator posts to Discord" + (f" (this is lane {lane[1]} of run {lane[0]})" if lane else
            " (this is a subagent)") + ": queue it with `flow post \"<text>\" --file <clip>` instead. The "
            "coordinator sees it on `flow board` and posts it.")


ASSERTION = re.compile(r"\bt\.(ok|eq|near|throws|waitFor|fail|equal|expect)\b|\bassert\w*\s*\(|\bexpect\s*\(")
NUMBER = re.compile(r"(?<![\w.])-?\d+(?:\.\d+)?")


def removed_lines(root, base, path, to=None):
    """{line number in base: text} of the lines a change takes out of a file."""
    p = run(["git", "diff", "-U0", base, *([to] if to else []), "--", path], cwd=root)
    out, cur = {}, 0
    for line in p.stdout.splitlines():
        m = re.match(r"@@ -(\d+)", line)
        if m:
            cur = int(m.group(1))
        elif line.startswith("-") and not line.startswith("---"):
            out[cur] = line[1:]
            cur += 1
    return out


def is_test_file(path):
    return any(glob_re(g).match(path) for kind in ("devtest", "lune") for g in project()["tests"][kind])


def weakened(root, base, path, to=None):
    """What a change takes out of a test file: removed assertions, removed or renamed cases, changed numbers in an
    assertion (a looser bound, a longer wait). [(base line, text)]."""
    if not is_test_file(path):
        return []
    gone = removed_lines(root, base, path, to)
    if not gone:
        return []
    if to:
        now = git_out(["show", f"{to}:{path}"], root)
    else:
        now = (root / path).read_text(encoding="utf-8", errors="replace") if (root / path).exists() else ""
    kept = {" ".join(l.split()) for l in now.splitlines()}
    shapes = {NUMBER.sub("#", " ".join(l.split())) for l in now.splitlines() if ASSERTION.search(l)}
    out = []
    for ln, line in gone.items():
        s = " ".join(line.split())
        if not s or s.startswith("--") or s in kept:
            continue
        for pattern in (DEVTEST_CASE, LUNE_CASE):
            for n in pattern.findall(line):
                if f'"{n}"' not in now:
                    out.append((ln, f"case \"{n}\" removed or renamed"))
        if ASSERTION.search(line):
            if NUMBER.sub("#", s) in shapes:
                out.append((ln, f"numbers changed in an assertion (looser?): `{s[:100]}`"))
            else:
                out.append((ln, f"assertion removed: `{s[:100]}`"))
    return out


def weakened_between(root, a, b):
    """Test weakenings a landed range made, as lines for the report."""
    files = git_out(["diff", "--name-only", "--diff-filter=MD", a, b], root).splitlines()
    return [f"{f}:{ln} (before) {text}" for f in files if f for ln, text in weakened(root, a, f, b)]


# ---------------- landing

def dirty_files(tree):
    p = run(["git", "status", "--porcelain", "--untracked-files=no"], cwd=tree)
    return [l[3:] for l in p.stdout.splitlines() if l.strip()]


def head(tree, ref="HEAD"):
    return git_out(["rev-parse", "--verify", "--quiet", ref], tree)


def refresh_main(main):
    """Local main, clean and not behind origin. Returns False when origin can't be reached."""
    branch = git_out(["rev-parse", "--abbrev-ref", "HEAD"], main)
    if branch != "main":
        die(f"the main checkout is on {branch!r}, not main: {main}", 2)
    dirty = dirty_files(main)
    if dirty:
        die(f"the main checkout has uncommitted changes ({', '.join(dirty[:5])}): {main}", 2)
    if not git_out(["remote"], main):
        return False
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0")
    try:
        ok = subprocess.run(["git", "fetch", "--quiet", "origin", "main"], cwd=main, capture_output=True, timeout=60,
                            env=env, creationflags=NO_WINDOW).returncode == 0
    except subprocess.TimeoutExpired:
        ok = False
    if not ok:
        print("WARNING: couldn't fetch origin: landing on local main, the next landing pushes it")
        return False
    if count(main, "main..origin/main"):
        p = run(["git", "merge", "--ff-only", "origin/main"], cwd=main)
        if p.returncode != 0:
            die(f"local main and origin/main went apart; that needs a person: {main}", 2)
    return True


GIT_BUSY = ("index.lock", "another git process")  # another git (the app's status watcher, a job) has the worktree


def git_run(args, tree):
    """git, tried again for a few seconds while another git process holds the worktree's lock."""
    for pause in (0, 1, 2, 3, 5):
        time.sleep(pause)
        p = run(["git", *args], cwd=tree)
        if p.returncode == 0 or not any(x in p.stdout + p.stderr for x in GIT_BUSY):
            break
    return p


def generated_files(tree):
    """The files flow makes again instead of merging: Blink's output."""
    tree = Path(tree)
    if not (tree / "network.blink").exists():
        return set()
    return {os.path.relpath(o, tree).replace("\\", "/") for o in blink_outputs(tree)}


def rebase_error(text):
    """Why a rebase that hit no conflict didn't happen, in words."""
    low = text.lower()
    if "unstaged changes" in low or "uncommitted changes" in low or "would be overwritten" in low:
        return "the worktree has uncommitted changes (edited while this waited?): commit or stash them, then again"
    if any(x in low for x in GIT_BUSY):
        return "another git process held this worktree's index.lock for over 10s: try again"
    return text.strip()[-1500:] or "git rebase failed"


def rebase_on_main(tree, autostash=False):
    """Rebase onto local main. Blink's generated files are made again, never merged, and the sourcemap is made again
    when files came or went. Returns (conflicting files, error, git's output); on a conflict or an error the rebase is
    undone."""
    tree = Path(tree)
    before, branch = head(tree), git_out(["symbolic-ref", "--quiet", "--short", "HEAD"], tree)
    p = git_run(["rebase", *(["--autostash"] if autostash else []), "main"], tree)
    outs, said = generated_files(tree), p.stdout + p.stderr
    for _ in range(200):
        if p.returncode == 0:
            refresh_sourcemap(tree, before)
            return [], None, said
        files = [l for l in git_out(["diff", "--name-only", "--diff-filter=U"], tree).splitlines() if l]
        if not files or set(files) - outs:
            if mid_rebase(tree):
                run(["git", "rebase", "--abort"], cwd=tree)
            back_on(tree, branch, before)
            return (files, None, said) if files else ([], rebase_error(p.stdout + p.stderr), said)
        regen_blink(tree)
        git_run(["add", "--", *files], tree)
        p = git_run(["-c", "core.editor=true", "rebase", "--continue"], tree)
        said += p.stdout + p.stderr
    run(["git", "rebase", "--abort"], cwd=tree)
    back_on(tree, branch, before)
    return [], "the rebase doesn't end", said


def back_on(tree, branch, sha):
    """After an undone rebase: the branch checked out again at its old commit, never a detached HEAD (an abort that
    lost the race with another git process left one in p042)."""
    if not branch or git_out(["symbolic-ref", "--quiet", "--short", "HEAD"], tree) == branch:
        return
    if head(tree, f"refs/heads/{branch}") != sha:
        run(["git", "branch", "--force", branch, sha], cwd=tree)
    p = run(["git", "checkout", "--quiet", branch], cwd=tree)
    if p.returncode != 0:
        print(f"WARNING: the rebase was undone but {branch} isn't checked out again: `git checkout {branch}` "
              f"(it is at {sha[:7]})")


def served_by_a_slot(tree):
    return any(same_path(info.get("worktree") or "", tree) for info in state().values() if isinstance(info, dict))


def refresh_sourcemap(tree, before):
    """After a rebase brought in new, moved or removed files: the sourcemap again, so luau-lsp knows them (a stale one
    fails every check on modules the lane never touched)."""
    tree = Path(tree)
    if not before or not (tree / "sourcemap.json").exists() or not (tree / "default.project.json").exists():
        return
    if not git_out(["diff", "--name-only", "--diff-filter=ADR", before, "HEAD"], tree) or not shutil.which("rojo"):
        return
    if served_by_a_slot(tree):
        return
    r = run(["rojo", "sourcemap", "default.project.json", "-o", "sourcemap.json"], cwd=tree)
    print("sourcemap: made again (the rebase brought in new or removed files)" if r.returncode == 0 else
          f"WARNING: the rebase brought in new files and `rojo sourcemap` failed: {(r.stdout + r.stderr).strip()[-300:]}")


def conflicts_with_main(tree):
    """The files this branch and local main both change in ways git can't merge (generated ones aside), without
    touching the worktree. None when git can't tell (older than 2.38)."""
    p = run(["git", "merge-tree", "--write-tree", "--name-only", "--no-messages", "main", "HEAD"], cwd=tree)
    if p.returncode not in (0, 1) or not p.stdout.strip():
        return None
    files = [l for l in p.stdout.splitlines()[1:] if l.strip()]
    return [f for f in dict.fromkeys(files) if f not in generated_files(tree)] if p.returncode == 1 else []


WATCH_EVERY = float(os.environ.get("FLOW_WATCH_EVERY") or 15)  # seconds between looks at main while a landing waits


def landing_hold():
    """The coordinator's hold on landings ({at, except: [lanes]}), or None."""
    return load_json(LAND_HOLD, None)


def land_entry(e):
    """A waiting landing, for people: its lane (or worktree) and what it does."""
    return (f"{e['lane']} ({Path(e['tree']).name})" if e.get("lane") else Path(e["tree"]).name) + (
        " landing now" if e.get("turn") else "")


@contextlib.contextmanager
def landing_turn(tree, lane=None, watch=None):
    """One landing at a time, in order of arrival (`flow landings next` puts one first). A dead one's turn is over.
    While landings are held only the lanes the hold names go. watch(): called every WATCH_EVERY seconds of waiting; it
    may leave the queue by dying."""
    pid = os.getpid()
    path = LAND / f"{time.time_ns():020d}-{pid}.json"
    me = {"id": os.urandom(4).hex(), "tree": str(tree), "pid": pid, "started": proc_start(pid), "at": time.time(),
          "lane": lane}
    write_json(path, me)
    shown, looked = None, time.time()
    try:
        while True:
            with lease_lock():
                line = waiting(LAND)
                mine = next((e for e in line if e["id"] == me["id"]), me)
                if mine.get("cancel"):
                    die("taken out of the landing queue (`flow landings cancel`): nothing landed", 3)
                hold = landing_hold()
                go = [e for e in line if not hold or e.get("lane") in hold.get("except", [])]
                if not any(e.get("turn") for e in line) and go and go[0]["id"] == me["id"]:
                    write_json(path, {**mine, "turn": True})
                    break
            at = next((i for i, e in enumerate(line) if e["id"] == me["id"]), 0)
            pos = sum(1 for i, e in enumerate(line) if e["id"] != me["id"] and (i < at or e.get("turn")))
            text = (f"landings are on hold (`flow landings`): this one waits, number {pos + 1} in the queue"
                    if hold and all(e["id"] != me["id"] for e in go) else f"waiting to land: number {pos} in the queue")
            if text != shown:
                print(text)
                shown = text
            if watch and time.time() - looked > WATCH_EVERY:
                watch()
                looked = time.time()
            time.sleep(1)
        yield
    finally:
        path.unlink(missing_ok=True)


def cmd_landings(a):
    """The landing queue: see it, hold it, put a lane first, take one out."""
    with lease_lock():
        line = waiting(LAND)
        hold = landing_hold()
        if a.action in ("next", "cancel"):
            if not a.lane:
                die(f"flow landings {a.action} <lane>")
            hits = [e for e in line if e.get("lane") == a.lane or Path(e["tree"]).name == a.lane]
            if not hits:
                die(f"no landing of {a.lane} is waiting" + (f": {', '.join(land_entry(e) for e in line)}" if line
                                                            else ": the queue is empty"), 2)
            for e in hits:
                p = next(LAND.glob(f"*-{e['pid']}.json"), None)
                if p:
                    write_json(p, {**e, **({"first": True} if a.action == "next" else {"cancel": True})})
            print(f"{a.lane}: " + ("lands next" if a.action == "next" else "taken out of the queue"))
            return
        if a.action == "hold":
            write_json(LAND_HOLD, {"at": time.time(), "except": a.lane_list or []})
            print("landings are on hold" + (f", except {', '.join(a.lane_list)}" if a.lane_list else "")
                  + ": the one landing now finishes; `flow landings resume` lets the rest go")
            return
        if a.action == "resume":
            LAND_HOLD.unlink(missing_ok=True)
            print("landings go on")
            return
    if hold:
        print(f"on hold since {clock(hold['at'])}" + (f", except {', '.join(hold['except'])}" if hold.get("except") else ""))
    for i, e in enumerate(sorted(line, key=lambda e: not e.get("turn"))):
        print(f"  {i}. {land_entry(e)}, waiting {ago(e['at']).replace(' ago', '')}")
    if not line:
        print("no landing waits")


def cmd_land(a):
    tree, main = toplevel(), main_checkout()
    if same_path(tree, main) or is_stage(tree):
        die("run this in the worktree whose branch should land", 2)
    bound = bound_lane(tree)
    if a.cancel:
        with lease_lock():
            mine = [e for e in waiting(LAND) if same_path(e["tree"], tree)]
            for e in mine:
                p = next(LAND.glob(f"*-{e['pid']}.json"), None)
                if p:
                    write_json(p, {**e, "cancel": True})
        print("this worktree's landing leaves the queue" if mine else "no landing of this worktree waits")
        return
    lane = run_spec(bound[0])["lanes"][bound[1]] if bound else {}
    followup = False
    if bound:
        e = lane_entry(run_state(bound[0]), bound[1])
        if e["state"] not in ("coding", "landed"):
            die(f"{bound[1]} is {e['state']}" + (f" ({e.get('reason')}: {e.get('need')})" if e.get("reason") else "")
                + ": nothing lands from it", 2)
        followup = e["state"] == "landed"
        left = [] if e.get("landEarly") else open_gates(*bound, "landAfter") + open_gates(*bound, "after")
        if left:
            die(f"{bound[1]} lands only after {', '.join(left)}: `flow gate --land --wait` first (the coordinator can "
                f"let it land now: `flow lane allow-land {bound[0]} {bound[1]} --reason ...`)", 3)
    if mid_rebase(tree):
        die("a rebase is half done here: finish it or `git rebase --abort`, then land", 2)
    dirty = changed_files_of(tree)  # new files too: a lane that forgot `git add` would land nothing
    if dirty:
        die(f"commit (or remove) first: {', '.join(dirty[:8])}", 2)
    specs = a.spec or lane.get("specs") or []
    if bound and not specs and not lane.get("accept") and not lane.get("keepOpen"):
        print(f"WARNING: {bound[1]} has no specs and no accept: nothing proves its work")
    if followup:
        print(f"{bound[1]} reported done: this is a follow-up landing, the lane stays done")
    # first what needs no Studio and no turn: a conflict or a failing check costs seconds here, not a wait in line
    with lane_doing(bound, "landing", "checking before the queue"):
        refresh_main(main)
        if not count(tree, "main..HEAD"):
            print("every commit of this branch is already on main")
            return
        conflicts, error, _ = rebase_on_main(tree)
        if error:
            die(f"couldn't rebase onto main: {error}", 2)
        if conflicts:
            if bound:
                counted(*bound, "conflicts")
            die(f"rebasing onto main conflicts in {', '.join(conflicts)}. Nothing changed. Run `git rebase main`, "
                "fix them, `git rebase --continue`, then land again.", 2)
        land_checks(a, tree, bound)
        checked = head(tree)
    seen_main = [head(main)]

    def watch():
        """While this waits: main moved, and the move conflicts with this branch? Then waiting is no use."""
        now = head(main)
        if now == seen_main[0]:
            return
        seen_main[0] = now
        files = conflicts_with_main(tree)
        if files:
            die(f"main moved while this waited and now conflicts with this branch in {', '.join(files)}: out of the "
                "landing queue. `git rebase main`, fix them, `git rebase --continue`, then land again.", 2)

    with lane_doing(bound, "landing", "waiting to land"), landing_turn(tree, bound and bound[1], watch):
        doing_now(bound, "its turn: checks and specs")
        for attempt in (1, 2, 3):
            online = refresh_main(main)
            base = head(main)
            if not count(tree, "main..HEAD"):
                print("every commit of this branch is already on main")
                break
            if count(tree, "HEAD..main"):  # main moved since the checks: those were on other code
                conflicts, error, _ = rebase_on_main(tree)
                if error:
                    die(f"couldn't rebase onto main: {error}", 2)
                if conflicts:  # main moved under a waiting landing: not this lane's doing, so not counted
                    die(f"main moved while this waited; rebasing onto it conflicts in {', '.join(conflicts)}. Nothing "
                        "changed. Run `git rebase main`, fix them, `git rebase --continue`, then land again.", 2)
                if not count(tree, "main..HEAD"):
                    print("every commit of this branch is already on main")
                    break
            if head(tree) != checked:
                land_checks(a, tree, bound)
                checked = head(tree)
            land_specs(a, tree, bound, specs)
            if head(main) != base or (online and head(main, "refs/remotes/origin/main") not in ("", base)
                                      and count(main, "main..origin/main")):
                print("main moved while this was checked: once more")
                continue
            to = head(tree)
            p = run(["git", "merge", "--ff-only", to], cwd=main)
            if p.returncode != 0:
                die(f"couldn't move main to {to[:7]}: {(p.stdout + p.stderr).strip()[-400:]}", 2)
            pushed = push_main(main, base) if online else None
            if pushed is False:
                print("origin/main moved while this landed: once more")
                continue
            print(f"landed {base[:7]}..{to[:7]} on main" + (" and pushed" if pushed else " (NOT pushed)"))
            LAST["note"] = f"{base[:7]}..{to[:7]}"
            if a.no_studio:
                owe_specs(base, to, specs, tree)
                print(f"specs owed: {', '.join(specs) or 'all'} (on `flow board` until a `flow test` of them passes "
                      "at or after this landing)")
            if bound:
                with lane_edit(*bound) as e:
                    e.setdefault("landed", []).append({"from": base, "to": to, "at": time.time(), "pushed": bool(pushed),
                                                       **({"followup": True} if followup else {})})
                journal(*bound, event="landed", **{"from": base, "to": to}, pushed=bool(pushed),
                        **({"followup": True} if followup else {}))
            break
        else:
            die("main kept moving: try again", 3)
        if bound:
            for what in LIMIT_REASON:
                counted(*bound, what, add=False)
    if bound and not followup and not lane.get("keepOpen"):
        print(f"{bound[1]} stays open for more landings: `flow lane report ok --summary \"...\"` when it is done "
              "(that opens the gates of the lanes after it)")
    h = load_json(HEALTH, None)
    if not bound and (not h or h["sha"] != head(main)) and not (h and only_docs(main, h["sha"], head(main))):
        print("main's health isn't measured yet at this commit: run `flow health` (DevTest all on main) in the "
              "background")


def trusted_pass(tree, specs):
    """A passing `flow test` of these specs (or all) on exactly this tree, from the last few hours: (its file, when)."""
    want = git_out(["rev-parse", "HEAD^{tree}"], tree)
    if not want or changed_files_of(tree):
        return None
    folder = HERE / "results"
    for path in sorted(folder.glob("*.json"), key=lambda f: f.stat().st_mtime, reverse=True) if folder.exists() else []:
        if time.time() - path.stat().st_mtime > TRUST_HOURS * 3600:
            break
        r = load_json(path, {})
        if r.get("tree") != want or not r.get("ok"):
            continue
        targets = set(r.get("targets") or [])
        if "all" in targets or set(specs) <= targets:
            return path, r.get("at") or path.stat().st_mtime
    return None


TRUST_HOURS = 6  # a passing run of a lane's specs on the very same tree is trusted this long at its landing


def land_specs(a, tree, bound, specs):
    """The lane's specs on the code that lands, unless they passed on exactly this tree already. Studio going away
    in the middle is tried once more on another slot."""
    if not specs or a.no_studio:
        return
    known = trusted_pass(tree, specs)
    if known:
        print(f"specs: {', '.join(specs)} passed on exactly this code {ago(known[1])} ({known[0].name}): not run again")
        return
    print(f"specs: {', '.join(specs)}")
    for attempt in (1, 2):
        job = argparse.Namespace(targets=list(specs), repeat=1, keep_play=False, timeout=None, slot=a.slot,
                                 no_wait=False, json=False)
        try:
            got = run_tests(job, "flow land " + " ".join(specs), src=tree, first=True)
        except SystemExit as e:
            if e.code != 4 or attempt == 2 or a.slot:
                raise
            print("Studio went away during the specs: once more, on another slot")
            continue
        show_tests(job, got)
        if not got["ok"]:
            if bound:
                counted(*bound, "landFails")
            die("not landed: its specs fail on the rebased code", 1)
        return


def land_checks(a, tree, bound):
    """The project's checks on the rebased code. Dies when something fails."""
    def failed(what):
        if bound:
            counted(*bound, "landFails")
        die(f"not landed: {what}", 1)

    checks = project()["land"]["checks"] + (run_spec(bound[0]).get("checks", []) if bound else [])
    if checks and needs_setup(tree) and not served_by_a_slot(tree):
        ok, msg = worktree_setup(tree)  # a new worktree: the checks would fail on that, not on the code
        print(msg if ok else f"setup failed: {msg}")
    if not checks:
        print("WARNING: no land checks: flow.json \"land\": {\"checks\": [...]} names the project's own (lint, types)")
    for cmd in dict.fromkeys(checks):
        print(f"check: {cmd}")
        with busy(cmd):  # plain output: a spinner's frames would bury the one line that says what failed
            p = subprocess.run(cmd, cwd=tree, shell=True, capture_output=True, text=True, encoding="utf-8",
                               errors="replace", creationflags=NO_WINDOW,
                               env={**os.environ, "FLOW_NO_SPINNER": "1", "NO_COLOR": "1"})
        to_outfile(f"--- output of `{cmd}` ---\n{(p.stdout + p.stderr).strip()}\n--- end of `{cmd}` ---")
        if p.returncode != 0:
            text = (p.stdout + p.stderr).strip()
            print(text[-4000:])
            if len(text) > 4000 and OUTFILE:
                print(f"(its whole output: {OUTFILE})")
            lines = [l.strip() for l in text.splitlines() if l.strip()]
            first = next((l for l in lines if re.search(r"error|✗|fail|unknown", l, re.I)), lines[-1] if lines else "")
            LAST["note"] = f"check `{cmd}` failed: {first[:160]}"  # `flow why` says what, not only "exit 1"
            failed(f"`{cmd}` failed: {first[:300]}")
    left = dirty_files(tree)
    outs = generated_files(tree)
    if left and not set(left) - outs:  # the schema and main's merged cleanly, the generated files must match it
        run(["git", "commit", "-q", "-m", "regenerate networking", "--", *left], cwd=tree, check=True)
    elif left:
        failed(f"the checks changed {', '.join(left[:5])}")


def push_main(main, base):
    """Push local main. True: pushed. None: origin can't be reached, main stays ahead. False: origin moved, main is
    back at base."""
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0")
    out = ""
    for pause in (0, 5, 20):
        time.sleep(pause)
        try:
            p = subprocess.run(["git", "push", "--quiet", "origin", "main"], cwd=main, capture_output=True, text=True,
                               encoding="utf-8", errors="replace", timeout=300, env=env, creationflags=NO_WINDOW)
        except subprocess.TimeoutExpired:
            out = "timed out"
            continue
        if p.returncode == 0:
            return True
        out = (p.stdout + p.stderr).strip()
        run(["git", "fetch", "--quiet", "origin", "main"], cwd=main)
        if count(main, "main..origin/main"):
            run(["git", "reset", "--quiet", "--keep", base], cwd=main, check=True)  # only undoes this fast-forward
            return False
    print(f"WARNING: main isn't pushed ({out[-300:]}); the next landing pushes it, or `git push origin main`")
    return None


# ---------------- main's health

def cmd_health(a):
    """DevTest all on main, in its own worktree. Remembers the result and which landing a new failure came with."""
    main = main_checkout()
    tree = main / ".claude" / "worktrees" / "flow-main-health"
    while True:
        sha, last = head(main, "main"), load_json(HEALTH, None)
        if last and last["sha"] == sha and not a.force:
            if not a.watch:
                show_health(last)
                sys.exit(0 if last["ok"] else 1)
            time.sleep(10)
            continue
        if last and last["sha"] != sha and not a.force and not a.targets and only_docs(main, last["sha"], sha):
            data = {**last, "sha": sha, "at": time.time(), "new": [], "carried": last.get("carried") or last["sha"]}
            write_json(HEALTH, data)
            print(f"main {sha[:7]}: only files that never reach Studio changed since {last['sha'][:7]} "
                  f"(flow.json health.ignore): its result stands")
            if not a.watch:
                show_health(data)
                sys.exit(0 if data["ok"] else 1)
            continue
        if not tree.exists():
            run(["git", "worktree", "prune"], cwd=main)
            run(["git", "worktree", "add", "--quiet", "--force", "--detach", str(tree), sha], cwd=main, check=True)
        run(["git", "checkout", "--quiet", "--force", "--detach", sha], cwd=tree, check=True)
        job = argparse.Namespace(targets=a.targets or ["all"], repeat=1, keep_play=False, timeout=None, slot=a.slot,
                                 no_wait=False, json=False, shards=a.shards, no_retry=False)
        got = (run_sharded(job, "flow health", src=tree, first=True) if a.shards > 1 and not a.slot else
               run_tests(job, "flow health", src=tree, first=True))
        failed = sorted(got["failed"]) + got["errors"]
        before = set((last or {}).get("failed", []))
        data = {"sha": sha, "since": last["sha"] if last else sha, "at": time.time(), "ok": got["ok"], "failed": failed,
                "new": [x for x in failed if x not in before] if last else [], "quarantined": sorted(got["quarantined"]),
                "file": got["file"]}
        write_json(HEALTH, data)
        show_tests(job, got)
        show_health(data)
        a.force = False
        LAST["note"] = "passes" if got["ok"] else f"{len(failed)} failing"
        if data["new"] or not a.watch:
            sys.exit(0 if got["ok"] else 1)


def only_docs(tree, old, new):
    """Every file that changed between two commits is one Studio never sees (flow.json health.ignore)."""
    p = run(["git", "diff", "--name-only", f"{old}..{new}"], cwd=tree)
    if p.returncode != 0:
        return False
    pats = [glob_re(g) for g in project()["health"]["ignore"]]
    files = [l.strip() for l in p.stdout.splitlines() if l.strip()]
    return bool(files) and all(any(r.match(f) for r in pats) for f in files)


def show_health(h):
    print(f"main {h['sha'][:7]}: " + ("passes" if h["ok"] else f"{len(h['failed'])} failing: {', '.join(h['failed'])}"))
    if h.get("new"):
        print(f"new since {h['since'][:7]}: {', '.join(h['new'])}. Landed since: `git log --oneline {h['since'][:7]}..{h['sha'][:7]}`")
    for line in owed_lines():
        print(f"main {line}")


# ---------------- after a restart

def clean_locks():
    """Lock files a power cut left: git's and flow's, only ones older than this start of the machine."""
    up, gone = booted(), []
    folders = [Path(git_out(["rev-parse", "--path-format=absolute", "--git-common-dir"]))]
    folders += list((folders[0] / "worktrees").glob("*")) if (folders[0] / "worktrees").exists() else []
    for d in folders:
        for path in [d / "index.lock", d / "HEAD.lock", *d.glob("refs/heads/**/*.lock")]:
            try:
                if path.stat().st_mtime < up:
                    path.unlink()
                    gone.append(str(path))
            except OSError:
                pass
    return gone


def cmd_resume(a):
    """What to do after a restart of the machine, the app or a session: everything from files. --show changes
    nothing: no locks removed, no slots brought back, no session recorded."""
    for path in [] if a.show else clean_locks():
        print(f"removed a lock a crash left: {path}")
    bound = bound_lane()
    cfg = config()
    down = [x for x in (grant() or {}).get("slots", list(cfg["slots"])) if not slot_report(cfg, x)[3]]
    if down and grant() and not a.show:
        for slot in bring_back():
            print(f"{slot} is back")
        down = [x for x in grant()["slots"] if not slot_report(cfg, x)[3]] if grant() else down
    if down:
        print(f"not connected: {', '.join(down)}" + ("" if grant() else
              " (no grant: the user runs `flow up " + " ".join(down) + "`, or says sessions may: `flow allow up --said ...`)"))
    main = main_checkout()
    if git_out(["remote"], main) and count(main, "origin/main..main"):
        print(f"local main has {count(main, 'origin/main..main')} commit(s) that aren't pushed: `git -C \"{main}\" push origin main`")
    if bound and not a.all:
        if a.show:
            lane_card(*bound)
            return
        with lane_edit(*bound) as e:
            ids = session_ids()
            if any(ids.values()):
                e["session"] = ids
                if ids not in e.setdefault("sessions", []):
                    e["sessions"].append(ids)
        lane_card(*bound)
        return
    names = [a.run] if a.run else open_runs()
    if not names:
        print("no run is open on this machine")
    for name in names:
        show_board(board(name))
        spec, st = run_spec(name), run_state(name)
        print("to go on:")
        for lane in spec["lanes"]:
            e = lane_entry(st, lane)
            if e["state"] in ("landed", "stopped"):
                continue
            print(f"  {lane}: " + (f"worktree {e['tree']}" if e.get("tree") else "not started"))
            print(f"    {next_step(name, lane, e, spec)}")


def cmd_studio(a):
    """Which Studios flow can reach, and through which exe. Reads only, takes no slot."""
    cfg = config()
    want = one_slot(a)
    if want:
        pick_slot(cfg, want)
    rows, exe, why = [], None, None
    try:
        with StudioMCP() as mcp:
            exe = mcp.path
            studios = mcp.studios()
            for slot in [want] if want else cfg["slots"]:
                place = cfg["slots"][slot]["placeId"]
                sid = next((s["id"] for s in studios if int(s.get("placeId") or 0) == place), None)
                mode, err = None, None if sid else "no open Studio has this place (or its MCP server is off)"
                if sid:
                    try:
                        mode = mcp.mode(sid)[0]
                    except StudioError as e:
                        err = str(e)
                rows.append({"slot": slot, "placeId": place, "studioId": sid, "mode": mode, "error": err})
    except (StudioError, OSError, ValueError) as e:
        why = str(e)
    if a.json:
        sys.stdout.write(json.dumps({"exe": exe, "error": why, "slots": rows}) + "\n")
    else:
        print(f"Studio MCP: {exe}" if exe else f"Studio MCP: {why}")
        for r in rows:
            print(f"{r['slot']}: " + (f"reachable, {r['mode']} mode, studio_id {r['studioId']}" if not r["error"]
                                      else f"not reachable: {r['error']}"))
            if r["error"]:
                _, info, running, n = slot_report(cfg, r["slot"])
                note = alone_note(r["slot"], info, n, running)
                if note:
                    print(f"  {note}")
    if why or not any(not r["error"] for r in rows) or (want and rows[0]["error"]):
        sys.exit(4)


# ---------------------------------------------------------------- check

SERVER_ONLY = r"\bPrivateServerId\b|\bPrivateServerOwnerId\b|GetService\(\"(DataStoreService|MessagingService)\"\)"
FIND = []


def luau_defs():
    """Roblox type definitions for luau-lsp: FLOW_LUAU_DEFS, else the newest file the editor extension keeps
    up to date (old ones stop parsing when luau-lsp updates)."""
    env = os.environ.get("FLOW_LUAU_DEFS")
    if env:
        return Path(env) if Path(env).exists() else None
    local = main_checkout() / ".luau" / "globalTypes.d.luau"  # e.g. downloaded by the project's setup script
    if local.exists():
        return local
    appdata = Path(os.environ.get("APPDATA") or Path.home())
    found = []
    for editor in ("Code", "Cursor", "Code - Insiders"):
        found += (appdata / editor / "User" / "globalStorage" / "johnnymorganz.luau-lsp").glob("globalTypes*.d.luau")
    return max(found, key=lambda p: p.stat().st_mtime) if found else None


DIAG = re.compile(r"^(?P<path>.+?\.luau)(?: \[[^\]]*\])?\((?P<line>\d+),\d+\): (?P<kind>\w+): (?P<msg>.*)$")


def type_check(root, luau, added_by_file):
    """luau-lsp on the changed files; only diagnostics on added lines count. Returns a status line."""
    lsp = shutil.which("luau-lsp")
    if not lsp:
        return "type check skipped: luau-lsp not on PATH (rokit install)"
    defs = luau_defs()
    if not defs:
        return "type check skipped: no Roblox definitions (put them at .luau/globalTypes.d.luau in the main checkout, or set FLOW_LUAU_DEFS)"
    p = run([lsp, "analyze", "--sourcemap=sourcemap.json", f"--definitions={defs}", "--platform=roblox"] + luau, cwd=root)
    out = p.stdout + p.stderr
    if "Failed to read definitions file" in out:
        return f"type check skipped: {defs.name} doesn't parse with this luau-lsp (update the editor extension)"
    wanted = {f.replace("\\", "/"): f for f in luau}
    diags, cur = [], None
    for raw in out.splitlines():
        m = DIAG.match(raw)
        if m:
            path = m.group("path").replace("\\", "/")
            path = os.path.relpath(path, root).replace("\\", "/") if os.path.isabs(path) else path
            cur = [path, int(m.group("line")), m.group("kind"), m.group("msg")]
            diags.append(cur)
        elif cur and raw[:1] in ("\t", " "):
            cur[3] += " " + raw.strip()
        else:
            cur = None
    shown = 0
    for path, ln, kind, msg in diags:
        if path not in wanted or ln not in added_by_file.get(wanted[path], {}):
            continue
        finding("ERROR" if kind == "TypeError" else "WARN", path, ln, f"type:{kind}", msg[:300])
        shown += 1
    return f"type check: {len(luau)} file(s) analyzed, {shown} finding(s) on changed lines"


def finding(sev, path, line, rule, msg):
    FIND.append((sev, path, line, rule, msg))


# ---------------------------------------------------------------- project rules (flow.rules.json)

def glob_re(pattern):
    """Glob to regex: ** crosses folders, * stays inside one."""
    out, i = "", 0
    while i < len(pattern):
        if pattern.startswith("**/", i):
            out += "(?:.*/)?"
            i += 3
        elif pattern.startswith("**", i):
            out += ".*"
            i += 2
        elif pattern[i] == "*":
            out += "[^/]*"
            i += 1
        elif pattern[i] == "?":
            out += "[^/]"
            i += 1
        else:
            out += re.escape(pattern[i])
            i += 1
    return re.compile("^" + out + "$")


def load_rules(root):
    """The project's own rules (flow.json "rules"), so the flow tool itself never needs editing.
    Line rule: {id, severity, pattern, message, paths?, except?, unless?, unlessPrev?, on?}; on: "removed" checks
    the lines a change takes out instead of the ones it adds (a deleted assertion); with multiline: true the
    pattern runs over the whole file and a match counts when an added line is within 2 lines of it.
    File rule: {id, severity, mustMatch, message, paths?, except?}.
    Returns compiled rules; a broken rule is itself an error finding."""
    raw = project().get("rules", [])
    src = project().get("_file", "flow.json")
    rules = []
    for r in raw:
        rid = r.get("id", "?")
        if r.get("severity") == "off":
            continue
        try:
            rules.append({
                "id": rid,
                "sev": "ERROR" if r.get("severity", "error") == "error" else "WARN",
                "msg": r.get("message", rid),
                "paths": [glob_re(g) for g in r.get("paths", ["src/**/*.luau"])],
                "except": [glob_re(g) for g in r.get("except", [])],
                "pattern": re.compile(r["pattern"]) if "pattern" in r else None,
                "unless": re.compile(r["unless"]) if "unless" in r else None,
                "unlessPrev": re.compile(r["unlessPrev"]) if "unlessPrev" in r else None,
                "multiline": bool(r.get("multiline")),
                "must": re.compile(r["mustMatch"], re.M) if "mustMatch" in r else None,
                "on": r.get("on", "added"),
            })
        except Exception as e:
            finding("ERROR", src, 0, "rules", f"rule '{rid}' is invalid: {e}")
    return rules


def apply_rules(rules, path, text, added):
    for r in rules:
        if r["on"] == "removed" or not any(g.match(path) for g in r["paths"]) or any(g.match(path) for g in r["except"]):
            continue
        if r["pattern"] and r["multiline"]:
            for m in r["pattern"].finditer(text):
                first = text[:m.start()].count("\n") + 1
                last = text[:m.end()].count("\n") + 1
                if any(first - 2 <= k <= last + 2 for k in added):
                    finding(r["sev"], path, first, r["id"], r["msg"])
        elif r["pattern"]:
            lines = text.splitlines()
            for ln, line in added.items():
                if is_comment(line) or not r["pattern"].search(line):
                    continue
                if r["unless"] and r["unless"].search(line):
                    continue
                prev = lines[ln - 2] if 2 <= ln <= len(lines) + 1 else ""
                if r["unlessPrev"] and r["unlessPrev"].search(prev):
                    continue
                finding(r["sev"], path, ln, r["id"], r["msg"])
        if r["must"] and added and not r["must"].search(text):
            finding(r["sev"], path, 0, r["id"], r["msg"])


FINDING_LINE = re.compile(r"^(ERROR|WARN)\s+(\S*?)(?::(\d+))?\s+\[([^\]]+)\]\s+(.*)$")


def run_checks(root, base, added_by_file):
    """The project's own check scripts (flow.json "checks": [{id, run: [cmd, ...]}]). Each gets a JSON file
    path as its last argument: {base, files: {path: [added line numbers]}}, and prints findings as
    `ERROR path:line [rule] message` or `WARN ...`. Other output is ignored."""
    checks = project().get("checks", [])
    if not checks:
        return
    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8") as f:
        json.dump({"base": base, "files": {k: sorted(v) for k, v in added_by_file.items()}}, f)
        tmp = f.name
    try:
        for c in checks:
            cid = c.get("id", "check")
            cmd = list(c.get("run", []))
            exe = shutil.which(cmd[0]) if cmd else None
            if not exe:
                finding("ERROR", "", 0, cid, f"check '{cid}' can't run: {cmd[0] if cmd else 'no run'} not found")
                continue
            p = run([exe] + cmd[1:] + [tmp], cwd=root, label=f"Running the {cid} check")
            found = 0
            for line in (p.stdout or "").splitlines():
                m = FINDING_LINE.match(re.sub(r"\x1b\[[0-9;]*m", "", line).strip())
                if m:
                    finding(m.group(1), m.group(2), int(m.group(3) or 0), m.group(4), m.group(5))
                    found += 1
            if p.returncode not in (0, 1) or (p.returncode == 1 and not found):
                finding("ERROR", "", 0, cid, f"check '{cid}' failed: {(p.stdout + p.stderr).strip()[-300:]}")
    finally:
        os.unlink(tmp)


def changed_files(root, base):
    names = set()
    for args in (["diff", "--name-only", "--diff-filter=AMR", base],
                 ["ls-files", "--others", "--exclude-standard"]):
        p = run(["git"] + args, cwd=root)
        names.update(l.strip() for l in p.stdout.splitlines() if l.strip())
    return sorted(names)


def added_lines(root, base, path):
    full = root / path
    tracked = run(["git", "cat-file", "-e", f"{base}:{path}"], cwd=root).returncode == 0
    if not tracked:
        text = full.read_text(encoding="utf-8", errors="replace").splitlines()
        return {i + 1: l for i, l in enumerate(text)}
    p = run(["git", "diff", "-U0", base, "--", path], cwd=root)
    out, cur = {}, 0
    for line in p.stdout.splitlines():
        m = re.match(r"@@ -\d+(?:,\d+)? \+(\d+)", line)
        if m:
            cur = int(m.group(1))
        elif line.startswith("+") and not line.startswith("+++"):
            out[cur] = line[1:]
            cur += 1
    return out


def is_comment(line):
    return line.strip().startswith("--")


def builtin(rule):
    """Severity of a built-in rule from flow.json "builtin": "error", "warn" or "off"."""
    sev = project()["builtin"].get(rule, "off")
    return None if sev == "off" else ("ERROR" if sev == "error" else "WARN")


def ignored(path):
    """flow.json "ignore": files the built-in checks and the type check skip (Lune scripts aren't Roblox code)."""
    return any(glob_re(g).match(path) for g in project().get("ignore", []))


def scan_file(root, base, path, text, added, rules=()):
    lines = text.splitlines()
    sev = {k: builtin(k) for k in ("output", "unused", "const", "server-only")}
    logger = re.search(r"(?:const|local)\s+print\b[^\n]*=\s*prefixedlogger\(", text)
    names_re = re.compile(r"^\s*(?:local|const)\s+(?:function\s+)?([A-Za-z_]\w*(?:\s*,\s*[A-Za-z_]\w*)*)\s*[=(:]")

    apply_rules(rules, path, text, added)
    if ignored(path):
        return

    for ln, line in added.items():
        if is_comment(line):
            continue
        if sev["output"] and not logger and re.search(r"(?<![\w.:])(print|warn)\(", line):
            finding(sev["output"], path, ln, "output", "use prefixedlogger, not print/warn")
        if sev["server-only"] and "/Shared/" in path and re.search(SERVER_ONLY, line) and not re.search(r"IsServer|isServer", line):
            finding(sev["server-only"], path, ln, "server-only",
                    "server-only API in a shared module; guard it with RunService:IsServer() (clients warn or error)")
        m = re.match(r"^\s*local\s+([A-Za-z_]\w*)\s*=", line)
        if sev["const"] and m and not re.match(r"^\s*local\s+\w+\s*=\s*function", line):
            name = m.group(1)
            rest = "\n".join(l for i, l in enumerate(lines, 1) if i != ln)
            if not re.search(rf"(?<![\w.:]){name}\s*(=|\+=|-=|\*=|/=|\.\.=)(?!=)", rest):
                finding(sev["const"], path, ln, "const", f"'{name}' is never reassigned, use const")
        m = names_re.match(line) if sev["unused"] else None
        if m:
            for name in re.split(r"\s*,\s*", m.group(1)):
                if name.startswith("_"):
                    continue
                if len(re.findall(rf"(?<![\w.]){re.escape(name)}(?!\w)", text)) <= 1:
                    finding(sev["unused"], path, ln, "unused", f"'{name}' is declared and never used")


def cmd_check(a):
    root = toplevel()
    if a.base:
        base = a.base
    else:
        mb = run(["git", "merge-base", "HEAD", "main"], cwd=root)
        base = mb.stdout.strip() if mb.returncode == 0 and mb.stdout.strip() else "HEAD"
    # Blink output is regenerated from network.blink (as up and push do), so it only differs from the base when
    # the schema changed or the committed copy was stale: never an edit to flag
    blink = set()
    if (root / "network.blink").exists():
        regen_blink(root)
        blink = {os.path.relpath(o, root).replace("\\", "/") for o in blink_outputs(root)}
    files = a.files or changed_files(root, base)
    files = [f.replace("\\", "/") for f in files]
    if not files:
        print("nothing changed against", base[:10])
        return
    luau = [f for f in files if f.endswith(".luau") and (root / f).exists() and f not in blink]

    for f in files:
        if f in blink:
            continue
        if any(f.startswith(g) or f.endswith(g) for g in project()["generated"]):
            finding("ERROR", f, 0, "generated", "generated file touched; leave it alone")

    rules = load_rules(root)
    added_by_file = {}
    for f in luau:
        text = (root / f).read_text(encoding="utf-8", errors="replace")
        added_by_file[f] = added_lines(root, base, f)
        scan_file(root, base, f, text, added_by_file[f], rules)

    run_checks(root, base, added_by_file)

    weak = builtin("tests-weakened")
    taken = [r for r in rules if r["on"] == "removed" and r["pattern"]]
    if weak or taken:
        gone_files = [f for f in git_out(["diff", "--name-only", "--diff-filter=D", base], root).splitlines() if f]
        for f in dict.fromkeys(files + gone_files):
            if weak:
                for ln, text in weakened(root, base, f):
                    finding(weak, f, 0, "tests-weakened", f"line {ln} before: {text}. If it is right, say why in your report")
            hits = [r for r in taken if any(g.match(f) for g in r["paths"]) and not any(g.match(f) for g in r["except"])]
            if hits:
                for ln, line in removed_lines(root, base, f).items():
                    for r in hits:
                        if not is_comment(line) and r["pattern"].search(line) and not (r["unless"] and r["unless"].search(line)):
                            finding(r["sev"], f, 0, r["id"], f"line {ln} before (removed): {r['msg']}")

    types = "type check skipped: no luau files changed"
    if luau:
        ok, msg = setup(root)
        typed = [f for f in luau if not ignored(f)]
        if not typed:
            types = "type check skipped: only ignored files changed"
        else:
            types = type_check(root, typed, added_by_file) if ok else f"type check skipped: {msg}"

    style = []
    if luau:
        # files named on the command line skip .styluaignore unless told otherwise
        p = run(["stylua", "--check", "--respect-ignores"] + luau, cwd=root)
        if p.returncode != 0:
            out = re.sub(r"\x1b\[[0-9;]*m", "", p.stdout + p.stderr)
            style = sorted(set(re.findall(r"^Diff in (.+?):\s*$", out, re.M)))
            if not style:
                finding("ERROR", "", 0, "stylua", f"stylua failed: {out.strip()[:300]}")
            for f in style:
                f = os.path.relpath(f, root) if os.path.isabs(f) else f
                finding("ERROR", f.replace("\\", "/"), 0, "stylua", f'not formatted, run: stylua "{f}"')

    order = {"ERROR": 0, "WARN": 1}
    for sev, path, ln, rule, msg in sorted(FIND, key=lambda x: (order[x[0]], x[1], x[2])):
        loc = f"{path}:{ln}" if ln else path
        print(f"{sev} {loc} [{rule}] {msg}")
    errs = sum(1 for f in FIND if f[0] == "ERROR")
    warns = len(FIND) - errs
    print(f"checked {len(files)} files ({len(luau)} luau, {len(rules)} project rules, {len(project().get('checks', []))} project checks) against {base[:10]}: {errs} errors, {warns} warnings")
    print(types)
    print("not covered: behavior, feel, VFX")
    if errs:
        sys.exit(1)


def cmd_project(a):
    """A project command from flow.json "commands": {name: {run: [cmd, ...], help?, defaultArgs?}}.
    defaultArgs are added when no positional argument is given."""
    spec = project()["commands"][a.cmd]
    args = list(a.args)
    if not any(not x.startswith("-") for x in args):
        args = list(spec.get("defaultArgs", [])) + args
    cmd = list(spec["run"])
    exe = shutil.which(cmd[0]) or die(f"{cmd[0]} not found on PATH (rokit install)")
    sys.exit(subprocess.call([exe] + cmd[1:] + args, cwd=main_checkout() if spec.get("inMain") else toplevel()))


def project_commands():
    try:
        return project().get("commands", {}) if run(["git", "rev-parse", "--git-dir"]).returncode == 0 else {}
    except SystemExit:
        return {}


# commands that run or look at Rojo servers (Windows only for now) and need the repo's slot state
SERVER_CMDS = {"up", "down", "restart", "update", "status", "doctor", "where", "wait", "push", "stamp", "release",
               "ports", "slot", "register", "prune", "verify", "open", "log", "port", "luau", "test", "studio", "shot",
               "clip", "console", "allow", "run", "lane", "gate", "land", "landings", "board", "why", "report", "health",
               "resume"}
# commands after which this machine's old slots are saved in flow.json (never from an agent)
ADOPT_CMDS = {"up", "slot", "status", "ports", "register", "restart", "update", "down", "open"}


OUT_CMDS = JOURNALED | {"report", "run", "lane", "board", "resume"}  # their whole output also goes to a file
OUTS_KEPT = 200
OUTFILE = None
ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")


class Tee:
    """A stream that also writes into the command's output file (no colors, no spinner frames). A reader that went
    away never stops the file."""

    def __init__(self, stream, f):
        self.stream, self.f, self.dead = stream, f, False

    def write(self, s):
        if not self.dead:
            try:
                self.stream.write(s)
            except (OSError, ValueError):
                self.dead = True
        if "\r" not in s:  # spinner frames
            try:
                self.f.write(ANSI.sub("", s))
                self.f.flush()
            except (OSError, ValueError):
                pass
        return len(s)

    def flush(self):
        for x in (self.stream, self.f):
            try:
                x.flush()
            except (OSError, ValueError):
                pass

    def isatty(self):
        return not self.dead and self.stream.isatty()

    def __getattr__(self, name):
        return getattr(self.stream, name)


def tee_output(cmd):
    """Everything the command prints also goes to .git/flow/out/<time>-<cmd>.txt: a terminal or an agent's tool
    that shows only the last lines loses nothing. Its path is printed first and last."""
    global OUTFILE
    folder = HERE / "out"
    try:
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"{time.strftime('%m%d-%H%M%S')}-{cmd}-{os.getpid()}.txt"
        f = open(path, "w", encoding="utf-8", newline="\n")
    except OSError:
        return
    f.write("flow " + " ".join(sys.argv[1:]) + f"\n{time.strftime('%Y-%m-%d %H:%M:%S')} in {os.getcwd()}\n\n")
    OUTFILE = path
    sys.stdout, sys.stderr = Tee(sys.stdout, f), Tee(sys.stderr, f)
    flowui.builtins.print(f"full output: {path}", file=sys.stderr)
    for old in sorted(folder.glob("*.txt"), key=lambda x: x.stat().st_mtime)[:-OUTS_KEPT]:
        try:
            old.unlink()
        except OSError:
            pass


def to_outfile(text):
    """Text only the output file gets (a check's whole output, where the terminal shows its end)."""
    if OUTFILE is not None and isinstance(sys.stdout, Tee):
        try:
            sys.stdout.f.write(ANSI.sub("", text).rstrip("\n") + "\n")
            sys.stdout.f.flush()
        except (OSError, ValueError):
            pass


def log_lane(cmd, code, began):
    """What a lane's session just ran, in the lane's journal."""
    bound = bound_lane()
    if bound:
        journal(*bound, cmd=" ".join(sys.argv[sys.argv.index(cmd):])[:200], code=code,
                seconds=round(time.time() - began, 1), **LAST)


def main():
    ap = argparse.ArgumentParser(prog="flow", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--version", action="version", version=f"flow {VERSION}")
    sub = ap.add_subparsers(dest="cmd", required=True)

    def slot_option(s, text="this slot"):
        s.add_argument("slot_pos", nargs="?", metavar="slot", help=text)
        s.add_argument("--slot", help=argparse.SUPPRESS)  # flow <= 1.1 spelling

    def job_options(s, capture=False):
        s.add_argument("--slot", help="only this slot (default: any free connected one)")
        s.add_argument("--quality", type=quality_arg, metavar="1-21", help="Studio's render quality for this job (default "
                       + ("flow.json studio.captureQuality, 21" if capture else "flow.json studio.quality, 1")
                       + "); the resting level is set again after")
        s.add_argument("--no-wait", action="store_true", help="exit 3 instead of queueing when no slot is free")
        s.add_argument("--json", action="store_true", help="machine-readable")

    s = sub.add_parser("up", help="serve slots' stages (the default slot when none is given)")
    s.add_argument("slots", nargs="*", help="slot names")
    s.add_argument("--slot", help=argparse.SUPPRESS)
    s.add_argument("--tree", help="serve this worktree (.claude/worktrees/<name>) instead of the stage; push then refuses")
    s.add_argument("--base", default="main")
    s.add_argument("--all", action="store_true", help="serve every slot's stage")
    s.add_argument("--no-open", action="store_true", help="don't open places Studio doesn't have open yet")
    s.add_argument("--quiet", action="store_true", help="no toast notification")
    s.add_argument("--low-memory", action="store_true", help=f"open Studios even with under {LOW_MEMORY_GB} GB RAM free")
    s.set_defaults(fn=cmd_up)
    s = sub.add_parser("slot", help="list slots, or add/update one (saved in flow.json) and serve it")
    s.add_argument("name", nargs="?")
    s.add_argument("place", nargs="?", help="place id, or a roblox.com/games/<id> link")
    s.add_argument("--label")
    s.add_argument("--port", type=int, help="this machine's port for the slot")
    s.add_argument("--here", action="store_true", help="only this machine uses the slot (adds its name to hosts)")
    s.add_argument("--remove", action="store_true", help="remove the slot (stops its server)")
    s.add_argument("--no-up", action="store_true", help="don't serve it now")
    s.add_argument("--no-add", action="store_true", help="don't add the place to default.project.json servePlaceIds")
    s.add_argument("--no-open", action="store_true", help="don't open the place in Studio after serving it")
    s.add_argument("--quiet", action="store_true", help="no toast notification")
    s.set_defaults(fn=cmd_slot)
    s = sub.add_parser("ports", help="renumber the slot ports from the main place port (moves running servers)")
    s.add_argument("--dry-run", action="store_true", help="only show the new ports")
    s.add_argument("--quiet", action="store_true", help="no toast notification")
    s.set_defaults(fn=cmd_ports)
    s = sub.add_parser("register", help="reserve this project's main-place port so slots never share it")
    s.set_defaults(fn=cmd_register)
    s = sub.add_parser("release", help="free this worktree's Studio slot for other sessions")
    slot_option(s, "free this slot instead (user only)")
    s.add_argument("--stale", action="store_true", help="free every slot that saw no push for a while (user only)")
    s.add_argument("--older-than", type=float, default=STALE_HOURS, help=f"hours, for --stale (default {STALE_HOURS})")
    s.set_defaults(fn=cmd_release)
    s = sub.add_parser("open", help="open the slots' places in Studio (the default slot when none is given)")
    s.add_argument("slots", nargs="*", help="slot names")
    s.add_argument("--all", action="store_true", help="every slot's place")
    s.add_argument("--force", action="store_true", help="open it even when a Studio already has it")
    s.add_argument("--low-memory", action="store_true", help=f"open it even with under {LOW_MEMORY_GB} GB RAM free")
    s.set_defaults(fn=cmd_open)
    s = sub.add_parser("pin", help="pin this project's rokit.toml to the latest flow release (or VERSION)")
    s.add_argument("version", nargs="?")
    s.set_defaults(fn=cmd_pin)
    s = sub.add_parser("log", help="a slot's Rojo log (this worktree's slot, else the default)")
    s.add_argument("slot", nargs="?")
    s.add_argument("-n", "--lines", type=int, default=40)
    s.add_argument("-f", "--follow", action="store_true", help="keep printing new lines")
    s.set_defaults(fn=cmd_log)
    s = sub.add_parser("port", help="print a slot's port (`main`: the main place's), for scripts")
    s.add_argument("slot", nargs="?")
    s.set_defaults(fn=cmd_port)
    s = sub.add_parser("down", help="stop slots' servers and close their places in Studio, or every one with `down all`")
    s.add_argument("slots", nargs="*", help="slot names, or all")
    s.add_argument("--slot", help=argparse.SUPPRESS)
    s.add_argument("--all", action="store_true", help="stop every slot's server")
    s.add_argument("--no-close", action="store_true", help="keep the places open in Studio")
    s.add_argument("--port", type=int, help="stop whatever rojo listens on this port (a stale server)")
    s.set_defaults(fn=cmd_down)

    for name, pull, text in (("restart", False, "restart the running servers (or the given slots, or all with --all)"),
                             ("update", True, "pull origin/main into local main, then restart the running servers")):
        s = sub.add_parser(name, help=text)
        s.add_argument("slots", nargs="*", help="slot names")
        s.add_argument("--all", action="store_true", help="restart every slot, not only the running ones")
        s.add_argument("--quiet", action="store_true", help="no toast notification")
        s.set_defaults(pull=pull, fn=cmd_restart)
    s = sub.add_parser("status")
    s.add_argument("--json", action="store_true", help="machine-readable")
    s.set_defaults(fn=cmd_status)
    s = sub.add_parser("prune", help="list (default) or remove stale worktrees; the served one is always kept")
    s.add_argument("--yes", action="store_true", help="actually remove (user only)")
    s.add_argument("--dirty", action="store_true", help="also remove worktrees with uncommitted changes (loses them)")
    s.add_argument("--branches", action="store_true", help="also delete branches whose commits are all in main")
    s.add_argument("--keep", nargs="*", help="worktree folder or branch names to keep")
    s.add_argument("--older-than", type=float, default=3, help="keep worktrees active within this many hours (default 3)")
    s.set_defaults(fn=cmd_prune)
    s = sub.add_parser("doctor", help="session preflight: claim a free Studio slot, check server, Studio, tools")
    slot_option(s, "claim this slot (only if the user said so)")
    s.set_defaults(fn=cmd_doctor)
    s = sub.add_parser("where", help="this worktree's slot, Studio place, studio_id and stage")
    s.add_argument("--json", action="store_true", help="machine-readable")
    s.set_defaults(fn=cmd_where)
    s = sub.add_parser("verify", help="check Studio has the stamp the last push wrote")
    slot_option(s, "this slot instead of this worktree's")
    s.add_argument("--timeout", type=int, default=20)
    s.set_defaults(fn=cmd_verify)
    s = sub.add_parser("wait")
    s.add_argument("slot", nargs="?")
    s.add_argument("--timeout", type=int, default=600)
    s.set_defaults(fn=cmd_wait)
    s = sub.add_parser("push", help="mirror this worktree (HEAD + uncommitted edits) onto the served stage, then stamp")
    slot_option(s, "claim this slot first (only if the user said so)")
    s.set_defaults(fn=cmd_push)
    s = sub.add_parser("stamp", help="write a fresh FlowStamp so Studio's synced copy can be verified")
    s.set_defaults(fn=cmd_stamp)
    s = sub.add_parser("post", help="(lanes, builders) queue a post for the coordinator, who alone posts to Discord")
    s.add_argument("text", nargs="*", help="what to post")
    s.add_argument("--file", action="append", help="a clip or picture to post with it (again for more)")
    s.set_defaults(fn=cmd_post)
    s = sub.add_parser("posts", help="(coordinator) the posts lanes queued; `flow posts sent <id ...>` after posting")
    s.add_argument("action", nargs="?", choices=["show", "sent"], default="show")
    s.add_argument("ids", nargs="*")
    s.add_argument("--run", help="only this run's (default: every open run's and the ones outside runs)")
    s.add_argument("--wait", action="store_true", help="wait until a post is queued (run it in the background)")
    s.add_argument("--timeout", type=float, default=30, help="--wait: minutes at most (default 30)")
    s.add_argument("--json", action="store_true", help="machine-readable")
    s.set_defaults(fn=cmd_posts)
    s = sub.add_parser("luau", help="run Luau in a slot's Studio with this worktree's code, print what it returns")
    s.add_argument("file", nargs="?", help="a Luau file")
    s.add_argument("-e", "--code", help="Luau code instead of a file")
    s.add_argument("--dm", choices=["Edit", "Server", "Client"], help="datamodel (default Edit; Server with --play)")
    s.add_argument("--play", action="store_true", help="start play first if needed, and stop it again after")
    s.add_argument("--plugin", action="store_true", help="in play: run as a plugin (Studio's command bar: its own "
                   "module copies, plugin APIs) instead of as a script of the game (its live modules)")
    s.add_argument("--timeout", type=float, default=120, help="seconds the code may run (default 120)")
    job_options(s)
    s.set_defaults(fn=cmd_luau)
    s = sub.add_parser("test", help="run DevTest specs in a slot's Studio with this worktree's code")
    s.add_argument("targets", nargs="*", metavar="target", help="Spec, \"Spec.case name\" or all")
    s.add_argument("--new-vs-base", action="store_true", help="run the cases this branch added on its merge base: each "
                   "must fail there (else VACUOUS); `flow lane report ok` asks for it")
    s.add_argument("--repeat", type=int, default=1, help="run the targets this many times, report passes per case")
    s.add_argument("--keep-play", action="store_true", help="leave play running and hold the slot")
    s.add_argument("--timeout", type=float, help="seconds without progress (default 300, flow.json devtest.timeout)")
    s.add_argument("--no-retry", action="store_true", help="a failed case isn't run once more (to see raw flakiness)")
    s.add_argument("--shards", type=int, default=1, help="split the targets (`all`: every spec) into this many parallel "
                   "jobs, each on its own slot, by how long each spec took last time")
    s.add_argument("--first", action="store_true", help=argparse.SUPPRESS)  # a health shard keeps health's queue place
    job_options(s)
    s.set_defaults(fn=cmd_test)
    for name, fn, text in (("shot", cmd_shot, "a screenshot of play with this worktree's code, saved in clips/"),
                           ("clip", cmd_clip, "a video of play with this worktree's code, saved in clips/")):
        s = sub.add_parser(name, help=text)
        s.add_argument("name", help="the file's name")
        s.add_argument("--setup", help="a Luau file run on the Client first (camera, overlay)")
        s.add_argument("--seconds", type=float, default=0, help="how long to record (default 10 without --with), or to "
                       "wait before the screenshot")
        s.add_argument("--yaw", type=float, help="after --setup: turn the camera to this yaw (degrees) and hold it there")
        s.add_argument("--pitch", type=float, help="after --setup: tilt the camera (degrees, negative looks down) and "
                       "hold it there, e.g. -45 for something at the character's feet")
        if name == "clip":
            s.add_argument("--with", dest="with_", metavar="Spec.case", help="record while this DevTest target runs")
            s.add_argument("--timeout", type=float, help="seconds the target may go without progress")
        job_options(s, capture=True)
        s.set_defaults(fn=fn)
    s = sub.add_parser("console", help="errors and warnings of a slot that is in play")
    slot_option(s)
    s.add_argument("--errors", action="store_true", help="errors only")
    s.add_argument("--json", action="store_true", help="machine-readable")
    s.set_defaults(fn=cmd_console)
    s = sub.add_parser("allow", help="`flow allow up`: sessions may bring slots up, when the user said so")
    s.add_argument("what", nargs="?", choices=["up"])
    s.add_argument("--max", type=int, help="slots at once (default: as many as --slots names, at least 2)")
    s.add_argument("--hours", type=float, default=12, help="for how long (default 12)")
    s.add_argument("--said", help="the user's own words, quoted")
    s.add_argument("--slots", nargs="*", default=[], help="which slots (default: the ones that run now, else all)")
    s.add_argument("--off", action="store_true", help="end it")
    s.set_defaults(fn=cmd_allow)
    s = sub.add_parser("run", help="parallel runs: check <run file> (the plan against slots, files, cases), start <run "
                       "file>, list, close <run>, export <run> <folder>, import <folder> (moving machines)")
    s.add_argument("action", choices=["check", "start", "list", "close", "export", "import"])
    s.add_argument("target", nargs="?", help="the run file, the run (close, export) or the exported folder (import)")
    s.add_argument("dest", nargs="?", help="export: the folder to write the run into (one that travels: the memory repo)")
    s.set_defaults(fn=cmd_run)
    s = sub.add_parser("lane", help="a run's lane: start <run> <lane>, note, report ok|needs_human|failed, stop, block, "
                       "retry, show, allow-land (the coordinator lets it land before its gates)")
    s.add_argument("action", choices=["start", "note", "report", "stop", "block", "retry", "show", "allow-land"])
    s.add_argument("args", nargs="*")
    s.add_argument("--test", action="append", help="report: a step only a person can judge (feel, look), for the run "
                   "report's Test in Studio list; repeat it")
    s.add_argument("--unmapped", help="report ok: why some accept items have no case")
    s.add_argument("--vacuous-ok", help="report ok: why a new case may pass on base (\"nothing breaks when X\")")
    s.add_argument("--unchecked", help="report ok: why a case didn't run (5/5 for new ones) or wasn't run on base")
    s.add_argument("--take", action="store_true", help="start: take the lane over from another worktree")
    s.add_argument("--summary", help="report: what happened, in a line or two; block: what it needs")
    s.add_argument("--details", help="report: a JSON file")
    s.add_argument("--reason", help="stop, block, retry: why")
    s.set_defaults(fn=cmd_lane)
    s = sub.add_parser("gate", help="may this lane go on (or land)? exit 3 while it can't")
    s.add_argument("args", nargs="*", metavar="run lane", help="default: this worktree's lane")
    s.add_argument("--wait", action="store_true", help="return when it may")
    s.add_argument("--land", action="store_true", help="the landing gate (landAfter)")
    s.add_argument("--timeout", type=float, help="minutes to wait at most")
    s.set_defaults(fn=cmd_gate)
    s = sub.add_parser("land", help="land this branch on main: rebase, checks, its specs, push; one landing at a time")
    s.add_argument("--spec", nargs="*", help="DevTest specs to run (default: the lane's)")
    s.add_argument("--slot", help="run the specs in this slot")
    s.add_argument("--no-studio", action="store_true",
                   help="skip the specs (the user said so): main owes them, on `flow board`, until they pass")
    s.add_argument("--keep-open", action="store_true", help=argparse.SUPPRESS)  # lanes stay open until report ok
    s.add_argument("--cancel", action="store_true", help="take this worktree's waiting landing out of the queue")
    s.set_defaults(fn=cmd_land)
    s = sub.add_parser("landings", help="the landing queue: show, hold [--except lane...], resume, next <lane>, "
                       "cancel <lane>")
    s.add_argument("action", nargs="?", default="show", choices=["show", "hold", "resume", "next", "cancel"])
    s.add_argument("lane", nargs="?", help="next, cancel: the lane (or worktree folder)")
    s.add_argument("--except", dest="lane_list", nargs="*", help="hold: these lanes still land")
    s.set_defaults(fn=cmd_landings)
    s = sub.add_parser("board", help="a run at a glance: lanes, slots, queues, main's health")
    s.add_argument("--run")
    s.add_argument("--wait-event", action="store_true", help="return when something needs judgment (for coordinators)")
    s.add_argument("--lanes", action="store_true", help="with --wait-event: only lane events and slots sick for "
                   f"{SLOT_EVENT_AFTER}+ min, not every slot flap")
    s.add_argument("--timeout", type=float, default=30, help="minutes --wait-event waits at most (default 30)")
    s.add_argument("--json", action="store_true", help="machine-readable")
    s.set_defaults(fn=cmd_board)
    s = sub.add_parser("why", help="a lane's history")
    s.add_argument("args", nargs="*", metavar="run lane")
    s.set_defaults(fn=cmd_why)
    s = sub.add_parser("report", help="a run's record as Markdown")
    s.add_argument("run_pos", nargs="?", metavar="run")
    s.add_argument("--out", help="write it to this file")
    s.set_defaults(fn=cmd_report)
    s = sub.add_parser("health", help="DevTest all on main; remembers new failures and the landings before them")
    s.add_argument("targets", nargs="*", help="instead of all")
    s.add_argument("--watch", action="store_true", help="after every landing, until something new fails (the keeper's)")
    s.add_argument("--force", action="store_true", help="also when this commit was measured")
    s.add_argument("--slot")
    s.add_argument("--shards", type=int, default=1, help="split DevTest over this many slots at once (see flow test)")
    s.set_defaults(fn=cmd_health)
    s = sub.add_parser("resume", help="after a restart: bring slots back (when allowed), say where every lane is")
    s.add_argument("--run")
    s.add_argument("--all", action="store_true", help="the whole run, also from a lane's worktree")
    s.add_argument("--show", action="store_true", help="only say where everything is: change nothing")
    s.set_defaults(fn=cmd_resume)
    s = sub.add_parser("studio", help="`flow studio check`: which Studios flow can reach, and how")
    s.add_argument("action", choices=["check"])
    slot_option(s)
    s.add_argument("--json", action="store_true", help="machine-readable")
    s.set_defaults(fn=cmd_studio)
    s = sub.add_parser("hook", help="Claude Code hooks (JSON on stdin): `stop` (Stop: lanes finish their work), "
                       "`post-guard` (PreToolUse: only the coordinator posts)")
    s.add_argument("event", choices=["stop", "post-guard"])
    s.set_defaults(fn=cmd_hook)
    s = sub.add_parser("check")
    s.add_argument("files", nargs="*")
    s.add_argument("--base")
    s.set_defaults(fn=cmd_check)
    for name, spec in project_commands().items():
        if name in sub.choices:
            continue
        s = sub.add_parser(name, help=spec.get("help", "project command (flow.json)"))
        s.add_argument("args", nargs=argparse.REMAINDER)
        s.set_defaults(fn=cmd_project)
    a = ap.parse_args()
    if getattr(a, "json", False):  # stdout carries only the JSON
        globals()["print"] = lambda *x, **k: flowui.builtins.print(*x, file=sys.stderr, **k)
    if a.cmd == "pin" and not _COMMON:
        die("not inside a git repo")
    if a.cmd in SERVER_CMDS:
        if not WINDOWS:
            die(f"`flow {a.cmd}` runs Rojo servers and is Windows only for now; `flow check` works everywhere")
        if not _COMMON:
            die("not inside a git repo")
        migrate()
        if a.cmd in ADOPT_CMDS:
            adopt_slots()
    began, code = time.time(), 0
    if a.cmd in OUT_CMDS and _COMMON:
        tee_output(a.cmd)
    try:
        a.fn(a)
    except SystemExit as e:
        code = e.code if isinstance(e.code, int) else int(bool(e.code))
        raise
    except BaseException:
        code = 130
        raise
    finally:
        if a.cmd in JOURNALED and _COMMON:
            log_lane(a.cmd, code, began)
        if OUTFILE is not None:
            flowui.builtins.print(f"full output: {OUTFILE}", file=sys.stderr)
    if a.cmd not in ("port", "pin") and not getattr(a, "json", False):
        update_notice()


if __name__ == "__main__":
    main()
