"""flow's real commands in throwaway repos, with a fake StudioMCP.exe that fails in every way seen so far."""
import json
import os
import subprocess
import sys

import pytest

pytestmark = pytest.mark.skipif(os.name != "nt", reason="the server commands are Windows only")


def luau(world, tree, *args, **env):
    rc, out, err = world.flow(tree, "luau", "-e", "return 5", "--json", *args, **env)
    return rc, json.loads(out) if out.strip() else None, err


def test_runs_with_this_worktrees_code(world):
    tree = world.session("a")
    (tree / "a.luau").write_text("return 2\n")
    rc, out, err = luau(world, tree)
    assert rc == 0 and out["result"] == "return 5", err
    assert (world.stage(out["slot"]) / "a.luau").read_text() == "return 2\n"
    assert world.state("leases.json") == {} and world.queue() == []


def test_the_same_code_isnt_pushed_again(world):
    tree = world.session("a")
    assert "pushed" in luau(world, tree)[2]
    assert "pushed" not in luau(world, tree)[2]
    (tree / "a.luau").write_text("return 3\n")  # uncommitted: the stamp can't tell, so push
    assert "pushed" in luau(world, tree)[2]


def test_plain_output_is_only_the_result(world):
    rc, out, _ = world.flow(world.session("a"), "luau", "-e", "return 5")
    assert rc == 0 and out.strip().splitlines()[-1] == "return 5"


def test_a_luau_error_exits_1(world):
    rc, _, err = world.flow(world.session("a"), "luau", "-e", "error('no')")
    assert rc == 1 and "error('no')" in err and world.state("leases.json") == {}


def test_code_that_doesnt_compile_exits_1(world):
    rc, _, err = world.flow(world.session("a"), "luau", "-e", "SYNTAX")
    assert rc == 1 and "doesn't compile" in err


def test_code_that_runs_too_long_exits_3(world):
    rc, _, err = world.flow(world.session("a"), "luau", "-e", "sleep 30", "--timeout", "1")
    assert rc == 3 and "still runs" in err


# ------------------------------------------------------------- slots and the queue

def test_two_run_at_once_and_the_third_waits(world):
    trees = [world.session(n) for n in "abc"]
    first = [world.start(t, "luau", "-e", "sleep 6", "--json") for t in trees[:2]]
    world.until(lambda: sum("job" in l for l in world.state("leases.json").values()) == 2)
    third = world.start(trees[2], "luau", "-e", "return 9", "--json")
    world.until(lambda: len(world.queue()) == 1)
    outs = [p.communicate(timeout=60) for p in [*first, third]]
    assert [p.returncode for p in [*first, third]] == [0, 0, 0], outs
    assert {json.loads(o[0])["slot"] for o in outs[:2]} == {"s1", "s2"}
    assert "number 1 in the queue" in outs[2][1]
    assert world.state("leases.json") == {} and world.queue() == []


def test_no_wait_exits_3(world):
    world.connect("s1")
    p = world.start(world.session("a"), "luau", "-e", "sleep 8")
    world.until(lambda: world.state("leases.json").get("s1", {}).get("job"))
    rc, _, err = luau(world, world.session("b"), "--no-wait")
    assert rc == 3 and "busy" in err and world.queue() == []
    assert p.wait(60) == 0


def test_a_killed_job_frees_its_slot(world):
    world.connect("s1")
    p = world.start(world.session("a"), "luau", "-e", "sleep 60")
    world.until(lambda: world.state("leases.json").get("s1", {}).get("job"))
    p.kill()
    p.wait(10)
    rc, out, err = luau(world, world.session("b"), "--no-wait")
    assert rc == 0 and out["slot"] == "s1", err


def test_a_killed_job_leaves_the_queue(world):
    world.connect("s1")
    running = world.start(world.session("a"), "luau", "-e", "sleep 6")
    world.until(lambda: world.state("leases.json").get("s1", {}).get("job"))
    waiter = world.start(world.session("b"), "luau", "-e", "return 1")
    world.until(lambda: len(world.queue()) == 1)
    waiter.kill()
    waiter.wait(10)
    rc, out, err = luau(world, world.session("c"))
    assert rc == 0, err
    assert running.wait(60) == 0 and world.queue() == []


def test_a_hold_outlives_its_jobs(world):
    tree = world.session("a")
    assert world.flow(tree, "push", "--slot", "s2")[0] == 0
    rc, out, err = luau(world, tree)
    assert rc == 0 and out["slot"] == "s2", err
    lease = world.state("leases.json")["s2"]
    assert lease["kind"] == "hold" and "job" not in lease


def test_push_waits_for_the_own_job(world):
    tree = world.session("a")
    assert world.flow(tree, "push", "--slot", "s1")[0] == 0
    p = world.start(tree, "luau", "-e", "sleep 6")
    world.until(lambda: world.state("leases.json")["s1"].get("job"))
    rc, _, err = world.flow(tree, "push")
    assert rc == 3 and "under the job" in err
    assert p.wait(60) == 0 and world.flow(tree, "push")[0] == 0


def test_nothing_served_exits_4(world):
    world.connect()
    rc, _, err = luau(world, world.session("a"))
    assert rc == 4 and "no slot is served" in err and world.queue() == []


def test_status_shows_jobs_and_the_queue(world):
    world.connect("s1")
    world.start(world.session("a"), "luau", "-e", "sleep 300", "--timeout", "300")
    world.until(lambda: world.state("leases.json").get("s1", {}).get("job"))
    world.start(world.session("b"), "luau", "-e", "return 1")
    world.until(lambda: len(world.queue()) == 1)
    out = world.flow(world.main, "status")[1]
    assert "a's job (flow luau)" in out and "queue 1: flow luau from b" in out
    rows = json.loads(world.flow(world.main, "status", "--json")[1])["slots"]
    assert rows[0]["job"] == "flow luau"


# ------------------------------------------------------------- 1.4: every way into Studio

@pytest.mark.parametrize("how", ["drop", "lose", "crash"])
@pytest.mark.parametrize("tool", ["list_roblox_studios", "get_studio_state", "execute_luau"])
def test_one_bad_call_doesnt_fail_the_job(world, how, tool):
    world.fail(**{tool: [how]})
    rc, out, err = luau(world, world.session("a"))
    assert rc == 0 and out["result"] == "return 5", err
    assert "fresh exe" in world.log() and "fresh exe" not in err  # worked around, so nobody is told


@pytest.mark.parametrize("how", ["drop", "lose", "crash", "hang"])
def test_a_lost_start_never_runs_the_code_twice(world, how):
    tree = world.session("a")
    assert luau(world, tree)[0] == 0  # the stage has the code now, so the next job's first Luau is its stamp check
    before = sum(s.get("runs", 0) for s in world.studios().values())
    world.fail(execute_luau=["pass", how])
    rc, out, err = luau(world, tree)
    assert rc == 0, err
    assert sum(s.get("runs", 0) for s in world.studios().values()) - before == 1
    assert json.loads((world.fake / "fail.json").read_text())["execute_luau"] == []  # it did go wrong


def test_an_exe_that_hangs_at_the_start_is_replaced_by_the_next(world):
    other = world.root / "other.bat"
    other.write_text(world.exe.read_text())
    world.exes = f"{world.exe}{os.pathsep}{other}"
    for how in ("hang", "crash"):
        world.fail(initialize=[how])
        rc, _, err = luau(world, world.session(how), DRIVE_MCP_START="8")
        assert rc == 0, err


def test_no_exe_answers_exits_4_and_frees_the_slot(world):
    world.fail(initialize=["always:crash"])
    rc, _, err = luau(world, world.session("a"))
    assert rc == 4 and "no StudioMCP.exe answers" in err
    assert world.state("leases.json") == {}


def test_a_busy_studio_is_waited_out(world):
    world.fail(get_studio_state=["busy"])
    assert luau(world, world.session("a"), FLOW_BUSY_WAIT="10")[0] == 0


def test_a_stale_stamp_exits_5(world):
    for slot in world.PLACES:
        world.studio(slot, stamp=str(world.root / "elsewhere.txt"))
    rc, _, err = world.flow(world.session("a"), "luau", "-e", "return 5", timeout=90)
    assert rc == 5 and "Test nothing" in err


def test_play_by_hand_is_never_stopped(world):
    for slot in world.PLACES:
        world.studio(slot, mode="Play")
    rc, _, err = luau(world, world.session("a"))
    assert rc == 3 and "flow didn't start it" in err
    assert {s["mode"] for s in world.studios().values()} == {"Play"}


def test_play_starts_and_stops(world):
    rc, out, err = luau(world, world.session("a"), "--play")
    assert rc == 0 and out["dm"] == "Server", err
    s = world.studio(out["slot"])
    assert s["mode"] == "Edit" and s["plays"] == 1 and world.state("play.json") == {}


def test_play_stops_after_an_error_too(world):
    world.connect("s1")
    rc, _, _ = world.flow(world.session("a"), "luau", "-e", "error('x')", "--play")
    assert rc == 1 and world.studio("s1")["mode"] == "Edit"


def test_server_without_play_says_so(world):
    rc, _, err = luau(world, world.session("a"), "--dm", "Server")
    assert rc == 2 and "--play" in err


@pytest.mark.parametrize("how", ["drop", "lose", "crash", "hang"])
def test_a_lost_play_reply_is_checked_first(world, how):
    world.connect("s1")
    world.fail(start_stop_play=[how])
    rc, _, err = luau(world, world.session("a"), "--play")
    assert rc == 0, err
    assert world.studio("s1")["plays"] == 1 and world.studio("s1")["mode"] == "Edit"


def test_play_left_by_a_killed_job_is_stopped(world):
    world.connect("s1")
    p = world.start(world.session("a"), "luau", "-e", "sleep 60", "--play")
    world.until(lambda: world.studio("s1").get("runs"))
    p.kill()
    p.wait(10)
    assert world.studio("s1")["mode"] == "Play"
    rc, _, err = luau(world, world.session("b"))
    assert rc == 0, err
    assert world.studio("s1")["mode"] == "Edit" and "stopping play left by" in world.log()


def test_play_by_hand_after_a_killed_job_is_left_alone(world):
    world.connect("s1")
    p = subprocess.Popen([sys.executable, "-c", "pass"])
    p.wait()
    world.write_state("play.json", {"s1": {"job": "dead", "pid": p.pid, "started": 1}})
    world.studio("s1", mode="Play", mark=None)
    assert luau(world, world.session("a"))[0] == 3
    assert world.studio("s1")["mode"] == "Play"


def test_the_session_that_holds_a_slot_can_use_its_own_play(world):
    tree = world.session("a")
    assert world.flow(tree, "push", "--slot", "s1")[0] == 0
    world.studio("s1", mode="Play")
    rc, out, err = luau(world, tree, "--dm", "Server")
    assert rc == 0 and out["slot"] == "s1", err
    assert world.studio("s1")["mode"] == "Play"  # its own play, not the job's: left running
    (tree / "a.luau").write_text("return 7\n")
    rc, _, err = luau(world, tree, "--dm", "Server")
    assert rc == 5 and "other code" in err


# ------------------------------------------------------------- flow studio check

def test_studio_check(world):
    rc, out, _ = world.flow(world.main, "studio", "check")
    assert rc == 0 and "s1: reachable, Edit mode" in out
    data = world.studios()
    data.pop("id-s2")
    world.studios(data)
    rc, out, _ = world.flow(world.main, "studio", "check", "s2")
    assert rc == 4 and "no open Studio" in out
    assert json.loads(world.flow(world.main, "studio", "check", "--json")[1])["slots"][0]["mode"] == "Edit"


def test_studio_check_with_no_exe(world):
    world.fail(initialize=["always:crash"])
    rc, out, _ = world.flow(world.main, "studio", "check")
    assert rc == 4 and "no StudioMCP.exe answers" in out
