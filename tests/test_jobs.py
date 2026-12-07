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
    def pushed():
        return any(l.startswith("pushed") for l in luau(world, tree)[2].splitlines())

    assert pushed()
    assert not pushed()
    (tree / "a.luau").write_text("return 3\n")  # uncommitted: a new tree, so push
    assert pushed()
    assert not pushed()  # the same uncommitted tree: the stage has it
    (tree / "a.luau").write_text("return 4\n")
    assert pushed()


def test_kept_play_takes_jobs_with_uncommitted_edits(world):
    tree = world.session("a")
    (tree / "a.luau").write_text("return 8\n")
    rc, out, err = devtest(world, tree, "Good", "--keep-play")
    assert rc == 0, err
    rc, again, err = luau(world, tree, "--dm", "Server")
    assert rc == 0 and again["slot"] == out["slot"], err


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
    outs = [p.communicate(timeout=240) for p in [*first, third]]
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
    assert p.wait(240) == 0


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
    assert p.wait(240) == 0 and world.flow(tree, "push")[0] == 0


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
    assert luau(world, tree)[0] == 0  # the stage has the code now: the next job's stamp check, its quality, then the start
    before = sum(s.get("runs", 0) for s in world.studios().values())
    world.fail(execute_luau=["pass", "pass", how])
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
    rc, _, err = world.flow(world.session("a"), "luau", "-e", "return 5")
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


# ------------------------------------------------------------- flow test

def devtest(world, tree, *args, **env):
    rc, out, err = world.flow(tree, "test", *args, "--json", **env)
    return rc, json.loads(out) if out.strip() else None, err


def test_devtest_passes_and_stops_play(world):
    rc, out, err = devtest(world, world.session("a"), "Good")
    assert rc == 0 and out["ok"] and out["cases"]["Good.one"]["passes"] == 1, err
    assert out["cases"]["Good.skip"]["skipped"] == 1
    assert world.studio(out["slot"])["mode"] == "Edit"
    assert world.state("leases.json") == {} and world.state("play.json") == {}
    assert out["console"] == [{"dm": "Server", "kind": "error", "text": "boom in Gun", "count": 2}]
    saved = json.loads(open(out["file"], encoding="utf-8").read())
    assert saved["runs"][0]["target"] == "Good" and saved["stamp"] == out["stamp"]


def test_devtest_failure_exits_1(world):
    rc, out, err = world.flow(world.session("a"), "test", "Good", "Bad")
    assert rc == 1 and "FAIL Bad.fails" in out and "at line 3" in out and "FAILED: 2 case(s) passed, 1 failed" in out, err
    assert "boom in Gun" in out and {s["mode"] for s in world.studios().values()} == {"Edit"}


def test_devtest_one_case(world):
    rc, out, _ = devtest(world, world.session("a"), "Good.two")
    assert rc == 0 and list(out["cases"]) == ["Good.two"]


def test_devtest_repeat_counts_passes(world):
    rc, out, err = devtest(world, world.session("a"), "Flaky", "--repeat", "3")
    assert rc == 1 and (out["cases"]["Flaky.sometimes"]["passes"], out["cases"]["Flaky.sometimes"]["runs"]) == (2, 3), err


def test_devtest_unknown_spec_exits_1(world):
    rc, out, _ = devtest(world, world.session("a"), "Nope")
    assert rc == 1 and "no spec named" in out["errors"][0]


def test_devtest_stale_exits_5(world):
    assert devtest(world, world.session("a"), "Stale")[0] == 5
    for slot in world.PLACES:
        world.studio(slot, running="other@1:2")
    rc, _, err = devtest(world, world.session("b"), "Good")
    assert rc == 5 and "Test nothing" in err and {s["mode"] for s in world.studios().values()} == {"Edit"}


def test_devtest_not_ready_shows_the_console(world):
    for slot in world.PLACES:
        world.studio(slot, noready=True)
    rc, out, err = world.flow(world.session("a"), "test", "Good")
    assert rc == 1 and "isn't ready" in err and "boom in Gun" in out
    assert {s["mode"] for s in world.studios().values()} == {"Edit"} and world.state("leases.json") == {}


def test_devtest_timeout_exits_3_and_names_the_case(world):
    rc, _, err = world.flow(world.session("a"), "test", "Slow.long", "--timeout", "3")
    assert rc == 3 and "Slow.long" in err and {s["mode"] for s in world.studios().values()} == {"Edit"}


@pytest.mark.parametrize("how", ["drop", "lose", "crash", "hang"])
def test_devtest_survives_a_lost_call_and_runs_once(world, how):
    world.connect("s1")
    tree = world.session("a")
    assert luau(world, tree)[0] == 0
    # the stamp, the quality, the play mark, the output taps and their first takes (Server, Client), ready, the request
    world.fail(execute_luau=["pass"] * 8 + [how])
    rc, out, err = devtest(world, tree, "Good.one")
    assert rc == 0, err
    assert world.studio("s1")["requests"] == 1
    assert json.loads((world.fake / "fail.json").read_text())["execute_luau"] == []


def test_devtest_reads_a_result_longer_than_one_answer(world):
    rc, out, err = devtest(world, world.session("a"), "Huge")
    assert rc == 0 and len(out["cases"]) == 1500, err


def test_devtest_keep_play_holds_the_slot(world):
    tree = world.session("a")
    rc, out, err = devtest(world, tree, "Good", "--keep-play")
    slot = out["slot"]
    assert rc == 0 and world.studio(slot)["mode"] == "Play" and world.state("leases.json")[slot]["kind"] == "hold", err
    rc, again, err = luau(world, tree, "--dm", "Server")
    assert rc == 0 and again["slot"] == slot and world.studio(slot)["mode"] == "Play", err
    rc, out, err = devtest(world, tree, "Good")
    assert rc == 0 and world.studio(slot)["plays"] == 2 and world.studio(slot)["mode"] == "Edit", err


def test_kept_play_of_an_ended_hold_is_stopped(world):
    world.connect("s1")
    assert devtest(world, world.session("a"), "Good", "--keep-play")[0] == 0
    world.write_state("leases.json", {})
    rc, _, err = luau(world, world.session("b"))
    assert rc == 0 and world.studio("s1")["mode"] == "Edit", err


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


def test_a_lock_left_by_a_killed_flow_is_taken_over(world):
    gone = subprocess.Popen([sys.executable, "-c", "pass"], creationflags=0x08000000 if os.name == "nt" else 0)
    gone.wait()
    world.write_state("leases.lock", {"pid": gone.pid, "started": 1})  # fresh, but its owner is dead
    rc, out, err = luau(world, world.session("a"))
    assert rc == 0, err  # not "locked by another flow" after 20 s


# ------------------------------------------------------------- the game's own scripts, the play log, output files

def test_luau_in_play_runs_as_a_script_of_the_game(world):
    world.connect("s1")
    tree = world.session("a")
    rc, out, err = luau(world, tree, "--play")
    assert rc == 0 and out["result"] == "return 5", err
    rc, out, err = luau(world, tree, "--play", "--dm", "Client")
    assert rc == 0 and out["result"] == "return 5", err
    rc, out, err = luau(world, tree, "--play", "--plugin")
    assert rc == 0, err
    assert world.studio("s1")["scripts"] == [["Script", "Server"], ["LocalScript", "Client"]]  # not the --plugin one
    rc, _, err = world.flow(tree, "luau", "-e", "SYNTAX", "--play")
    assert rc == 1 and "doesn't compile" in err and world.studio("s1")["mode"] == "Edit"
    rc, _, err = world.flow(tree, "luau", "-e", "error('in the game')", "--play")
    assert rc == 1 and "in the game" in err


def test_the_play_log_keeps_every_line_and_the_first_error_of_a_flood(world):
    flood = [[1.0, "error", "NaN velocity: the first one"]] + [[1.0, "error", f"clamp error {i % 3}"] for i in range(1500)]
    for slot in world.PLACES:
        world.studio(slot, extraLog=flood)
    rc, out, err = devtest(world, world.session("a"), "Good")
    assert rc == 0, err
    assert f"output log: {out['log']}" in err
    text = open(out["log"], encoding="utf-8").read()
    assert "game started" in text and "client hello" in text and text.count("clamp error") == 3000  # Server and Client
    assert [c["text"] for c in out["console"]][:2] == ["boom in Gun", "NaN velocity: the first one"]
    assert out["console"][2]["count"] == 500


def test_luau_in_play_names_its_log(world):
    rc, out, err = luau(world, world.session("a"), "--play")
    assert rc == 0 and out["log"] and "game started" in open(out["log"], encoding="utf-8").read(), err


def test_the_whole_output_goes_to_a_file_and_the_end_says_why(world):
    rc, out, err = world.flow(world.session("a"), "test", "Good", "Bad")
    assert rc == 1
    path = next(l for l in err.splitlines() if l.startswith("full output: ")).split(": ", 1)[1]
    assert err.strip().splitlines()[-1] == f"full output: {path}"
    text = open(path, encoding="utf-8").read()
    assert "flow test Good Bad" in text and "FAIL Bad.fails" in text and "\x1b" not in text
    tail = out.strip().splitlines()
    assert tail[-2] == "  FAIL Bad.fails: it broke" and tail[-3] == "why they failed:", out


def test_a_tap_that_stops_answering_is_replaced(world):
    for slot in world.PLACES:
        world.studio(slot, lateTap="Client")
    rc, out, err = luau(world, world.session("a"), "--play", "-e", "sleep 6")
    assert rc == 0, err
    text = open(out["log"], encoding="utf-8").read()
    assert "the Client tap stopped answering" in text and "game started" in text


def test_shards_run_on_both_slots_and_join_their_results(world):
    rc, out, err = devtest(world, world.session("a"), "Good", "Bad", "Flaky", "--shards", "2")
    assert rc == 1 and out["slot"] in ("s1+s2", "s2+s1"), err
    assert set(out["cases"]) >= {"Good.one", "Bad.fails", "Flaky.sometimes"} and list(out["failed"]) == ["Bad.fails"]
    assert len(out["log"]) == 2 and "[shard 1]" in err and "[shard 2]" in err
    assert {s["mode"] for s in world.studios().values()} == {"Edit"} and world.state("leases.json") == {}
    rc, text, _ = world.flow(world.session("b"), "test", "Good", "Flaky", "--shards", "2")
    assert "2 shard(s)" in text and "case(s) passed" in text
