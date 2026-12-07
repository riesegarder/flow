"""A stand-in for StudioMCP.exe: JSON-RPC over stdio, its state in FAKE_DIR/studio.json (shared by every fake exe,
like the one Studio the real ones talk to). FAKE_DIR/fail.json says what goes wrong next: {tool: [how, ...]}, each
used once ("always:<how>" stays). How:
  drop   do the work, answer "Target is not reachable"      lose   don't do the work, answer the same
  hang   do the work, never answer                          crash  exit before doing the work
  busy / error   answer an error
For "initialize": hang, crash."""
import base64
import json
import os
import re
import sys
import time
from contextlib import contextmanager
from pathlib import Path

DIR = Path(os.environ["FAKE_DIR"])


@contextmanager
def locked():
    path = DIR / "fake.lock"
    end = time.time() + 20
    while True:
        if time.time() > end:
            os._exit(2)  # never outlive the test
        try:
            os.close(os.open(path, os.O_CREAT | os.O_EXCL))
            break
        except (FileExistsError, PermissionError):
            time.sleep(0.005)
    try:
        yield
    finally:
        for _ in range(200):
            try:
                path.unlink()
                break
            except PermissionError:
                time.sleep(0.005)


def read(name):
    return json.loads((DIR / name).read_text(encoding="utf-8")) if (DIR / name).exists() else {}


def write(name, data):
    (DIR / name).write_text(json.dumps(data), encoding="utf-8")


def next_failure(tool):
    plan = read("fail.json")
    left = plan.get(tool) or []
    if not left:
        return None
    if left[0].startswith("always:"):
        return left[0][7:]
    how = left.pop(0)
    write("fail.json", plan)
    return how


def crash():
    (DIR / "fake.lock").unlink(missing_ok=True)  # it may be held, and os._exit skips cleanup
    os._exit(1)


class ToolError(Exception):
    pass


CASES = {"Good.one": 0.2, "Good.two": 0.2, "Bad.fails": 0.2, "Slow.long": 30, "Slow.ok": 4}
SKIPPED = {"Good.skip"}


def spec_files(studio):
    """Cases of the spec files in the code Studio has (DevTest/Specs/<Spec>.luau, `name = "..."`): one passes when its
    name says "always", or when the feature's code (feature.luau) is there too."""
    stage = Path(studio["stamp"]).parents[1]
    out = {}
    for f in sorted((stage / "DevTest" / "Specs").glob("*.luau")):
        for n in re.findall(r'name = "([^"]+)"', f.read_text()):
            out[f"{f.stem}.{n}"] = "always" in n or (stage / "feature.luau").exists()
    return out


def devtest(studio, code, dm):
    """The game's side of `flow test`: a DevTest whose flaky case (Flaky.sometimes) fails every second time."""
    now = time.time()
    run = studio.get("devtest")
    if run and now >= run["done"] and not studio.get("result"):
        studio["result"] = json.dumps({"nonce": run["nonce"], **run["result"]}, ensure_ascii=False)
    if 'SetAttribute("DevTestRun"' in code:
        request = json.loads(re.search(r'"DevTestRun", (".*")\)', code).group(1))
        if run and run["request"] == request:
            return ""
        body, nonce = request.rsplit("#", 1)
        target, stamp = body.split("@", 1)
        files = spec_files(studio)
        names = [n for n in [*CASES, "Flaky.sometimes", *SKIPPED, *files] if target in ("all", n, n.split(".")[0])]
        result, took = {"cases": [], "pass": False}, 0
        if target == "Stale":
            result["error"] = "STALE CODE: other stamp"
        elif target == "Huge":
            result["cases"] = [{"spec": "Huge", "name": f"c{i}", "pass": True, "seconds": 0, "error": "é" * 90}
                               for i in range(1500)]
        elif not names:
            result["error"] = f'no spec named "{target}" in DevTest/Specs'
        for n in names:
            spec, name = n.split(".")
            took += CASES.get(n, 0)
            if n == "Flaky.sometimes":
                studio["flaky"] = studio.get("flaky", 0) + 1
            ok = n != "Bad.fails" and (n != "Flaky.sometimes" or studio["flaky"] % 2 == 1)
            if n in files:
                ok = files[n]
            case = {"spec": spec, "name": name, "pass": ok, "seconds": CASES.get(n, 0)}
            if n in SKIPPED:
                case.update(skipped=True, **{"pass": False})
            elif not ok:
                case["error"] = "it broke\n  at line 3"
            result["cases"].append(case)
        studio.update(result=None, requests=studio.get("requests", 0) + 1, devtest={
            "request": request, "nonce": nonce, "done": now + took, "names": names, "result": result})
        return ""
    if "<<devtest|" in code:
        ready = "nil" if studio.get("noready") else studio.get("running", Path(studio["stamp"]).read_text().strip())
        done = "done" if run and studio.get("result") and run["nonce"] in code else "run"
        busy = run and not studio.get("result")
        return f"<<devtest|{ready}|{done}|{'1/%d %s' % (len(run['names']), run['names'][0]) if busy and run['names'] else ''}|devtest>>"
    if "<<part|" in code:  # like Studio: 100000 characters at most
        data, at = studio["result"].encode(), int(re.search(r"workspace:GetAttribute\(\"DevTestResult\"\)\), (\d+)", code).group(1))
        end = min(len(data), at + 79999)
        while end < len(data) and data[end] & 0xC0 == 0x80:
            end -= 1
        return f"<<part|{end + 1}|{len(data)}|{data[at - 1:end].decode()}|part>>"[:100000]
    if "<<console|" in code:
        lines = [{"kind": "error", "text": "boom in Gun"}] * 2 if dm == "Server" else []
        return "<<console|" + json.dumps({"n": len(lines), "lines": lines}) + "|console>>"
    return None


def luau(studio, code, dm):
    dms = ["Edit"] if studio["mode"] == "Edit" else ["Client", "Server"]
    if dm not in dms:
        raise ToolError(f"{dm} datamodel is not available in {studio['mode']} mode")
    if dm in ("Server", "Client") and (hit := devtest(studio, code, dm)) is not None:
        return hit
    if "flowquality=" in code:  # settings().Rendering: one per Studio, whichever datamodel sets it
        want = [int(x) for x in re.search(r"Rendering, \{(\d+), (\d+)\}", code).groups()]
        if len(studio.get("qualities", [])) >= studio.get("qualityBreaksAfter", 1e9):
            raise ToolError("Quality broke")
        was = studio.get("quality") or [5, 5]
        studio["quality"] = want
        studio.setdefault("qualities", []).append([*want, dm, studio["mode"]])
        return f"flowquality={was[0]}/{was[1]}"
    if "<<flowlog|tap" in code:  # flow's output tap: a few lines of the game's own when it starts
        logs = studio.setdefault("logq", {})
        if dm not in logs:
            now = time.time()
            lines = ([[now, "out", "game started"], [now, "error", "boom in Gun"], [now, "error", "boom in Gun"],
                      [now, "out", "[DevTest] ready"]] if dm == "Server"
                     else [[now, "out", "client hello"]]) + studio.get("extraLog", [])
            logs[dm] = [[i + 1, *line] for i, line in enumerate(lines)]  # numbered, like the tap
        return "<<flowlog|tap|flowlog>>"
    if 'return "reset"' in code:  # flow replaces a tap that stopped answering
        studio.setdefault("logq", {}).pop(dm, None)
        return "reset"
    if "B.Invoke, B" in code:  # the lines after the acknowledged one, 400 at a time; a late tap answers nothing
        logs = studio.setdefault("logq", {})
        if dm not in logs:
            return "<<flowlog|none|flowlog>>"
        if studio.get("lateTap") == dm:
            return '<<flowlog|{"lines":[],"late":true}|flowlog>>'
        ack = int(re.search(r"B\.Invoke, B, \d+, (\d+)\)", code).group(1))
        logs[dm] = [l for l in logs[dm] if l[0] > ack]
        return "<<flowlog|" + json.dumps({"lines": logs[dm][:400], "dropped": 0, "more": len(logs[dm]) > 400}) + "|flowlog>>"
    if '"flowcompiles"' in code:
        if "SYNTAX" in code:
            raise ToolError("sabuiltin_Assistant.rbxm.Tools.ExecuteLuauTool:101: Failed to parse command code")
        return "flowcompiles"
    jobs = studio.setdefault("jobs", {})
    name = re.search(r"FlowJob_\w+", code)
    game = re.search(r'Instance\.new\("(Script|LocalScript)"\).*?S\.Source = (".*") S\.Parent = P', code, re.S)
    if game:  # a script of the running game: its source is a Luau string
        code = re.sub(r'\\(\d{3}|.)', lambda m: chr(int(m.group(1))) if m.group(1).isdigit() else
                      {"n": "\n"}.get(m.group(1), m.group(1)), game.group(2)[1:-1])
        studio.setdefault("scripts", []).append([game.group(1), dm])
    if "task.spawn(function() local R" in code:
        if name.group() in jobs:
            return "flowjob started"
        body = code.split("pcall(function() ", 1)[1].split("\nend))", 1)[0]
        if "SYNTAX" in body:
            raise ToolError("sabuiltin_Assistant.rbxm.Tools.ExecuteLuauTool:101: Failed to parse command code")
        sleep = re.search(r"sleep (\d+(?:\.\d+)?)", body)
        jobs[name.group()] = {"done": time.time() + (float(sleep.group(1)) if sleep else 0),
                              "ok": "error(" not in body, "value": body.strip(), "dm": dm}
        studio["runs"] = studio.get("runs", 0) + 1
        studio.setdefault("ran", []).append(body.strip()[:2000])
        return "flowjob started"
    if "<<flowjob" in code:
        job = jobs.get(name.group())
        if not job:
            return "<<flowjob|none|"
        state = "run" if time.time() < job["done"] else "ok" if job["ok"] else "err"
        return f"<<flowjob|{state}|{job['value']}|flowjob>>"
    if "Destroy()" in code:
        jobs.pop(name.group(), None)
        return ""
    if "SetAttribute" in code:
        studio["mark"] = re.search(r'"FlowPlay", "(\w+)"', code).group(1)
        return ""
    if "GetAttribute" in code:
        return f"mark={studio.get('mark') or 'nil'}"
    if "flowstamp=" in code:
        path = Path(studio["stamp"])
        return "flowstamp=" + (path.read_text(encoding="utf-8") if path.exists() else "nil")
    raise ToolError(f"the fake doesn't know this code: {code[:200]}")


def call(name, args):
    data = read("studio.json")
    if name == "list_roblox_studios":
        return json.dumps({"studios": [{"id": i, "placeId": s["placeId"], "mode": s["mode"]}
                                       for i, s in data.items()]})
    studio = data.get(args.get("studio_id"))
    if not studio:
        raise ToolError("The requested `studio_id` is not connected")
    if name == "get_studio_state":
        out = (f"- Current Studio Mode: {studio['mode']}\n- Available DataModels: "
               + ("Edit" if studio["mode"] == "Edit" else "Client, Server"))
    elif name == "start_stop_play":
        if args["is_start"] == (studio["mode"] == "Play"):
            raise ToolError("already in that mode")
        studio["mode"] = "Play" if args["is_start"] else "Edit"
        studio["plays"] = studio.get("plays", 0) + (1 if args["is_start"] else 0)
        studio["mark"] = studio["devtest"] = studio["result"] = None
        studio["logq"] = {}
        out = "ok"
    elif name == "screen_capture":
        return [{"type": "image", "mimeType": "image/jpeg", "data": base64.b64encode(b"jpeg").decode()}]
    elif name == "video_capture":
        if args["is_start"]:
            return "recording"
        video = DIR / "made" / "video.mp4"
        video.parent.mkdir(exist_ok=True)
        video.write_bytes(b"mp4")
        return json.dumps({"artifacts": {"video": str(video), "manifest": str(DIR / "made" / "m.json")}})
    else:
        out = luau(studio, args["code"], args["datamodel_type"])
    write("studio.json", data)
    return out


def handle(msg):
    if msg["method"] == "initialize":
        with locked():
            how = next_failure("initialize")
        if how == "crash":
            crash()
        if how == "hang":
            return None
        return {"protocolVersion": "2025-11-25", "capabilities": {}, "serverInfo": {"name": "fake", "version": "1"}}
    if msg["method"] != "tools/call":
        return None
    name, args = msg["params"]["name"], msg["params"]["arguments"]
    with locked():
        how = next_failure(name)
        if how == "crash":
            crash()
        unreachable = {"content": [{"type": "text", "text": "Target is not reachable"}], "isError": True}
        if how == "lose":
            return unreachable
        if how == "busy":
            return {"content": [{"type": "text", "text": "Place is not open"}], "isError": True}
        if how == "error":
            return {"content": [{"type": "text", "text": "something broke"}], "isError": True}
        try:
            text, bad = call(name, args), False
        except ToolError as e:
            text, bad = str(e), True
    if how == "drop":
        return unreachable
    if how == "hang":
        return None
    return {"content": text if isinstance(text, list) else [{"type": "text", "text": text}], "isError": bad}


def answer(msg):
    result = handle(msg)
    if result is not None and "id" in msg:
        sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": msg["id"], "result": result}) + "\n")
        sys.stdout.flush()


for line in sys.stdin:
    answer(json.loads(line))
os._exit(0)
