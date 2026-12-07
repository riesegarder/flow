"""Sick slots, the grant, runs, landing and recovery: flow's real commands in throwaway repos with a fake Studio."""
import json
import os
import subprocess
import sys
import time

import pytest
from conftest import NO_WINDOW, TESTS, git

pytestmark = pytest.mark.skipif(os.name != "nt", reason="the server commands are Windows only")

RUN = {"run": "r1", "plan": "docs/plan.md", "lanes": {
    "keeper": {"keepOpen": True},
    "one": {"specs": ["Good"], "accept": ["it works"]},
    "two": {"after": ["one"], "specs": ["Good"]},
    "three": {"landAfter": ["one"], "accept": ["x"]},
    "review": {"after": ["*"], "accept": ["y"]}}}


def out_of(*cmd, cwd):
    return subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, creationflags=NO_WINDOW).stdout.strip()


def commit(tree, name, text="return 1\n"):
    (tree / name).write_text(text)
    git(tree, "add", "-A")
    git(tree, "commit", "-qm", name)


def settings(world, **more):
    path = world.main / "flow.json"
    path.write_text(json.dumps({**json.loads(path.read_text()), **more}))
    git(world.main, "commit", "-qam", "settings")


def origin(world):
    bare = world.root / "origin.git"
    git(world.root, "init", "-q", "--bare", "-b", "main", str(bare))
    git(world.main, "remote", "add", "origin", str(bare))
    git(world.main, "push", "-q", "-u", "origin", "main")
    return bare


def start_run(world, spec=RUN):
    path = world.root / "r1.json"
    path.write_text(json.dumps(spec))
    rc, out, err = world.flow(world.main, "run", "start", str(path))
    assert rc == 0, out + err


def lane(world, name, tree=None):
    tree = tree or world.session(name)
    rc, out, err = world.flow(tree, "lane", "start", "r1", name)
    assert rc == 0, out + err
    return tree


def entry(world, name):
    return world.state("runs/r1/state.json")["lanes"][name]


def board(world):
    return json.loads(world.flow(world.main, "board", "--json")[1])


# ------------------------------------------------------------- slots flow can't get into

def test_a_job_leaves_a_sick_slot_and_nobody_is_told(world):
    data = world.studios()
    data.pop("id-s1")
    world.studios(data)
    rc, out, err = world.flow(world.session("a"), "luau", "-e", "return 5", "--json", FLOW_NOTICE_AFTER="0.5")
    assert rc == 0 and json.loads(out)["slot"] == "s2", err
    assert "s1" in world.state("sick.json") and world.drove("notices") == [] and world.state("leases.json") == {}


def test_no_way_in_is_told_once_and_the_way_back_too(world):
    data = world.studios()
    world.studios({})
    for n in ("a", "b"):
        rc, _, err = world.flow(world.session(n), "luau", "-e", "return 5", FLOW_NOTICE_AFTER="1")
        assert rc == 4 and "no Studio" in err, err
    assert len(world.drove("notices")) == 1 and "s1" in world.drove("notices")[0]
    world.studios(data)
    rc, _, err = world.flow(world.session("c"), "luau", "-e", "return 5", DRIVE_BACKOFF="0.1", FLOW_GIVE_UP_AFTER="90")
    assert rc == 0, err
    assert len(world.drove("notices")) == 2 and "reachable again" in world.drove("notices")[1]
    assert not (world.main / ".git/flow/notice.json").exists()


def test_a_job_for_one_slot_waits_until_it_answers(world):
    data = world.studios()
    world.studios({k: v for k, v in data.items() if k != "id-s1"})
    p = world.start(world.session("a"), "luau", "-e", "return 5", "--slot", "s1", "--json", DRIVE_BACKOFF="0.5",
                    FLOW_GIVE_UP_AFTER="60")
    world.until(lambda: "s1" in world.state("sick.json"))
    world.studios(data)
    out, err = p.communicate(timeout=240)
    assert p.returncode == 0 and json.loads(out)["slot"] == "s1", err
    assert world.state("sick.json") == {}


def test_agents_bring_slots_up_only_when_allowed(world):
    world.close("s1")
    world.close("s2")
    tree = world.session("a")
    rc, _, err = world.flow(tree, "up", "s1", "--quiet")
    assert rc == 4 and "flow allow up" in err
    assert world.flow(tree, "allow", "up")[0] == 1  # no words of the user's
    rc, out, err = world.flow(tree, "allow", "up", "--max", "1", "--said", "yes, flow up is ok")
    assert rc == 0 and "1 of s1, s2" in out, err
    assert world.flow(tree, "up", "s1", "--quiet", "--no-open")[0] == 0
    assert world.drove("up") == ["s1"]
    world.connect("s1")
    rc, _, err = world.flow(tree, "up", "s2", "--quiet", "--no-open")
    assert rc == 3 and "allowed 1" in err
    rc, _, err = world.flow(tree, "up", "s1", "--quiet")
    assert rc == 2 and "already up" in err
    assert world.flow(tree, "down", "s1")[0] == 4
    assert world.flow(tree, "allow", "--off")[0] == 0
    assert world.flow(tree, "up", "s2", "--quiet")[0] == 4


def test_a_job_brings_a_slot_back_when_allowed(world):
    tree = world.session("a")
    assert world.flow(tree, "allow", "up", "--max", "1", "--said", "go ahead")[0] == 0
    world.close("s1")
    world.close("s2")
    rc, out, err = world.flow(tree, "luau", "-e", "return 5", "--json")
    assert rc == 0 and json.loads(out)["slot"] == "s1", err
    assert world.drove("opened") == ["s1"]


def test_a_place_that_keeps_closing_isnt_reopened_forever(world):
    tree = world.session("a")
    assert world.flow(tree, "allow", "up", "--max", "1", "--said", "go ahead")[0] == 0
    for _ in range(4):
        world.close("s1") if "id-s1" in world.studios() else None
        world.close("s2") if "id-s2" in world.studios() else None
        world.flow(tree, "luau", "-e", "return 5", "--slot", "s1")
    assert world.drove("opened") == ["s1"] * 3


def test_an_expired_grant_allows_nothing(world):
    world.close("s1")
    world.write_state("grant.json", {"max": 2, "until": time.time() - 1, "said": "x", "slots": ["s1"], "used": []})
    assert world.flow(world.session("a"), "up", "s1", "--quiet")[0] == 4


# ------------------------------------------------------------- lanes and gates

def test_a_run_file_is_checked(world):
    for bad in ({"lanes": {}}, {"lanes": {"a": {"after": ["b"]}}},
                {"lanes": {"a": {"after": ["b"]}, "b": {"after": ["a"]}}}, {"lanes": {"a": {"limits": {"nope": 1}}}}):
        path = world.root / "bad.json"
        path.write_text(json.dumps(bad))
        assert world.flow(world.main, "run", "start", str(path))[0] == 1


def test_gates_open_when_the_lane_before_landed(world):
    start_run(world)
    one, two = lane(world, "one"), lane(world, "two")
    rc, out, _ = world.flow(two, "gate")
    assert rc == 3 and "one" in out
    p = world.start(two, "gate", "--wait")
    world.until(lambda: {l["lane"]: l["state"] for l in board(world)["lanes"]}["two"] == "gated")
    commit(one, "one.luau")
    rc, out, err = world.flow(one, "land")
    assert rc == 0 and "landed" in out and "stays open" in out, out + err
    assert world.flow(two, "gate")[0] == 3  # a landing isn't the end of a lane: its report is
    rc, out, err = world.flow(one, "lane", "report", "ok", "--summary", "done", "--unmapped", "a test lane")
    assert rc == 0 and "landed: " in out, out + err
    out, err = p.communicate(timeout=240)
    assert p.returncode == 0 and "open" in out, err
    b = {l["lane"]: l for l in board(world)["lanes"]}
    assert b["one"]["state"] == "landed" and b["two"]["state"] == "coding" and b["review"]["waitsFor"] == ["two", "three"]


def test_states_only_move_as_allowed(world):
    start_run(world)
    tree = lane(world, "one")
    assert world.flow(tree, "lane", "retry", "--reason", "x")[0] == 2  # coding: nothing to retry
    assert world.flow(tree, "lane", "report", "ok")[0] == 1  # no summary
    assert world.flow(tree, "lane", "report", "great", "--summary", "x")[0] == 1
    assert world.flow(tree, "lane", "report", "needs_human", "--summary", "which colour?")[0] == 0
    e = entry(world, "one")
    assert e["state"] == "blocked" and e["reason"] == "needs_human" and e["need"] == "which colour?"
    assert world.flow(tree, "land")[0] == 2
    assert world.flow(world.main, "lane", "retry", "r1", "one", "--reason", "blue")[0] == 0
    assert entry(world, "one")["state"] == "coding"
    assert world.flow(world.main, "lane", "stop", "r1", "two", "--reason", "cut")[0] == 0
    assert world.flow(world.session("two"), "lane", "start", "r1", "two")[0] == 2
    why = world.flow(tree, "why")[1]
    assert "planned -> coding" in why and "blocked -> coding: retry: blue" in why


def test_red_tests_past_the_cap_block_the_lane(world):
    spec = json.loads(json.dumps(RUN))
    spec["limits"] = {"redTests": 2}
    spec["lanes"]["one"]["specs"] = ["Flaky", "Bad"]
    start_run(world, spec)
    tree = lane(world, "one")
    assert world.flow(tree, "test", "Good.one")[0] == 0  # not its own spec
    for _ in range(2):  # the same commit on two slots, or twice: one red counted
        assert world.flow(tree, "test", "Bad")[0] == 1
    assert entry(world, "one")["counts"]["redTests"] == 1
    commit(tree, "fix.luau")
    assert world.flow(tree, "test", "Bad")[0] == 1  # a change, and the same case fails the same way
    e = entry(world, "one")
    assert (e["state"], e["reason"]) == ("blocked", "red_test_cap")
    board = world.flow(world.main, "board")[1]
    assert "2 times in a row" in board and "Bad.fails" in board
    assert world.flow(world.main, "lane", "retry", "r1", "one")[0] == 0
    assert entry(world, "one")["counts"] == {}


def test_red_runs_that_change_what_fails_are_iterating_not_stuck(world):
    spec = json.loads(json.dumps(RUN))
    spec["limits"] = {"redTests": 2}
    spec["lanes"]["one"]["specs"] = ["Bad", "Feat"]
    start_run(world, spec)
    tree = lane(world, "one")
    assert world.flow(tree, "test", "Bad")[0] == 1
    (tree / "DevTest" / "Specs").mkdir(parents=True)
    (tree / "DevTest" / "Specs" / "Feat.luau").write_text('return { cases = { { name = "needs the feature" } } }\n')
    commit(tree, "spec.luau")
    assert world.flow(tree, "test", "Bad", "Feat")[0] == 1  # two fail now: something else, it starts again
    commit(tree, "feature.luau")
    assert world.flow(tree, "test", "Bad", "Feat")[0] == 1  # one again: fewer
    assert entry(world, "one")["counts"]["redTests"] == 1 and entry(world, "one")["state"] == "coding"
    (tree / "b.luau").write_text("return 2\n")  # an uncommitted change is a change too
    assert world.flow(tree, "test", "Bad", "Feat")[0] == 1
    assert entry(world, "one")["state"] == "blocked"
    assert world.flow(world.main, "lane", "retry", "r1", "one")[0] == 0
    assert world.flow(tree, "test", "Good")[0] == 0 and entry(world, "one")["counts"] == {}


def test_a_quiet_lane_is_stuck_once(world):
    spec = {**RUN, "stuckAfter": 0.05}
    start_run(world, spec)
    lane(world, "one")
    time.sleep(4)
    assert {l["lane"]: l["stuck"] for l in board(world)["lanes"]} == {
        "keeper": False, "one": True, "two": False, "three": False, "review": False}
    rc, out, _ = world.flow(world.main, "board", "--wait-event", "--timeout", "0.05")
    assert rc == 0 and "lane one working STUCK" in out
    rc, out, _ = world.flow(world.main, "board", "--wait-event", "--timeout", "0.02")
    assert "no event" in out


def test_a_coordinator_is_woken_by_events(world):
    start_run(world)
    tree = lane(world, "one")
    rc, out, _ = world.flow(world.main, "board", "--wait-event", "--timeout", "0.05")
    assert "lane keeper ready" in out and "lane three ready" in out  # not started yet: the coordinator starts them
    p = world.start(world.main, "board", "--wait-event", "--timeout", "2")
    time.sleep(3)
    assert p.poll() is None
    assert world.flow(tree, "lane", "report", "needs_human", "--summary", "help")[0] == 0
    out, err = p.communicate(timeout=240)
    assert p.returncode == 0 and "lane one blocked needs_human: help" in out, err


# ------------------------------------------------------------- landing

def test_two_landings_go_one_after_the_other(world):
    bare = origin(world)
    start_run(world)
    trees = [lane(world, "one"), lane(world, "keeper")]
    for t, n in zip(trees, "xy"):
        commit(t, f"{n}.luau")
    ps = [world.start(t, "land") for t in trees]
    for p in ps:
        out, err = p.communicate(timeout=240)
        assert p.returncode == 0 and "and pushed" in out, out + err
    assert out_of("git", "rev-parse", "main", cwd=bare) == out_of("git", "rev-parse", "main", cwd=world.main)
    assert {(world.main / f"{n}.luau").exists() for n in "xy"} == {True}
    assert entry(world, "one")["state"] == "coding" and len(entry(world, "one")["landed"]) == 1


def test_a_lane_lands_in_steps_and_ends_with_its_report(world):
    start_run(world)
    one = lane(world, "one")
    for step in "ab":
        commit(one, f"step-{step}.luau")
        rc, out, err = world.flow(one, "land")
        assert rc == 0 and "landed" in out, out + err
    assert entry(world, "one")["state"] == "coding" and len(entry(world, "one")["landed"]) == 2
    commit(one, "step-c.luau")
    rc, out, _ = world.flow(one, "lane", "report", "ok", "--summary", "a and b", "--unmapped", "a test lane")
    assert rc == 0 and "1 commit(s) of one's branch aren't on main" in out
    assert entry(world, "one")["state"] == "landed"
    rc, out, err = world.flow(one, "land")  # a follow-up after the report
    assert rc == 0 and "follow-up" in out, out + err
    assert (world.main / "step-c.luau").exists() and entry(world, "one")["state"] == "landed"
    assert "(follow-up)" in world.flow(one, "why")[1]


def test_a_failing_check_fails_before_the_landing_queue(world):
    settings(world, land={"checks": ["findstr yes b.luau"]})
    assert world.flow(world.main, "landings", "hold")[0] == 0  # nothing would get a turn
    tree = world.session("a")
    commit(tree, "b.luau", "no\n")
    rc, out, err = world.flow(tree, "land", timeout=60)
    assert rc == 1 and "findstr" in err and "waiting to land" not in out, out + err


def test_the_coordinator_holds_orders_and_empties_the_landing_queue(world):
    start_run(world)
    one, two = lane(world, "one"), lane(world, "keeper")
    assert world.flow(world.main, "landings", "hold")[0] == 0
    commit(one, "x.luau")
    commit(two, "y.luau")
    p1 = world.start(one, "land")
    world.until(lambda: "one" in world.flow(world.main, "landings")[1])
    p2 = world.start(two, "land")
    world.until(lambda: "keeper" in world.flow(world.main, "landings")[1])
    assert "on hold" in world.flow(world.main, "landings")[1]
    assert world.flow(world.main, "landings", "cancel", "one")[0] == 0
    out, err = p1.communicate(timeout=60)
    assert p1.returncode == 3 and "taken out of the landing queue" in err, out + err
    assert world.flow(world.main, "landings", "hold", "--except", "keeper")[0] == 0
    out, err = p2.communicate(timeout=120)
    assert p2.returncode == 0 and "landed" in out, out + err
    assert not (world.main / "x.luau").exists() and (world.main / "y.luau").exists()
    assert world.flow(world.main, "landings", "resume")[0] == 0
    assert world.flow(one, "land")[0] == 0 and (world.main / "x.luau").exists()


def test_a_waiting_landing_leaves_when_main_moves_into_a_conflict(world):
    start_run(world)
    tree = lane(world, "one")
    assert world.flow(world.main, "landings", "hold")[0] == 0
    commit(tree, "a.luau", "return 10\n")
    p = world.start(tree, "land")
    world.until(lambda: "one" in world.flow(world.main, "landings")[1])
    commit(world.main, "a.luau", "return 20\n")
    out, err = p.communicate(timeout=60)
    assert p.returncode == 2 and "main moved while this waited" in err and "a.luau" in err, out + err
    assert entry(world, "one").get("counts", {}).get("conflicts", 0) == 0  # main moved: not the lane's doing


def test_specs_that_passed_on_the_same_code_arent_run_again_at_landing(world):
    start_run(world)
    tree = lane(world, "one")
    commit(tree, "x.luau")
    assert world.flow(tree, "test", "Good")[0] == 0
    rc, out, err = world.flow(tree, "land")
    assert rc == 0 and "passed on exactly this code" in out and "landed" in out, out + err
    tree = lane(world, "keeper")
    commit(tree, "y.luau")
    assert world.flow(tree, "test", "Good")[0] == 0
    commit(world.main, "z.luau")  # main moved: the landing's code is new, so the specs run
    rc, out, err = world.flow(tree, "land", "--spec", "Good")
    assert rc == 0 and "passed on exactly this code" not in out and "PASS" in out, out + err


def test_a_conflict_changes_nothing_and_counts(world):
    start_run(world)
    tree = lane(world, "one")
    commit(tree, "a.luau", "return 10\n")
    commit(world.main, "a.luau", "return 20\n")
    before = out_of("git", "rev-parse", "HEAD", cwd=tree)
    rc, _, err = world.flow(tree, "land")
    assert rc == 2 and "a.luau" in err
    assert out_of("git", "rev-parse", "HEAD", cwd=tree) == before and out_of("git", "status", "--porcelain", cwd=tree) == ""
    assert entry(world, "one")["counts"]["conflicts"] == 1


def test_nothing_red_lands(world):
    settings(world, land={"checks": ["findstr o b.luau"]})
    spec = json.loads(json.dumps(RUN))
    spec["checks"] = ["findstr two b.luau"]
    spec["lanes"]["one"]["specs"] = ["Bad"]
    start_run(world, spec)
    tree = lane(world, "one")
    base = out_of("git", "rev-parse", "main", cwd=world.main)
    commit(tree, "b.luau", "one\n")
    rc, out, err = world.flow(tree, "land")
    assert rc == 1 and "findstr" in err
    commit(tree, "b.luau", "two\n")
    rc, out, err = world.flow(tree, "land")
    assert rc == 1 and "FAIL Bad.fails" in out
    assert out_of("git", "rev-parse", "main", cwd=world.main) == base and entry(world, "one")["counts"]["landFails"] == 2


def test_uncommitted_work_doesnt_land(world):
    tree = world.session("a")
    (tree / "new.luau").write_text("return 1\n")
    rc, _, err = world.flow(tree, "land")
    assert rc == 2 and "new.luau" in err


def test_landing_takes_in_what_origin_got_meanwhile(world):
    bare = origin(world)
    other = world.root / "other"
    git(world.root, "clone", "-q", str(bare), str(other))
    commit(other, "theirs.luau")
    git(other, "push", "-q", "origin", "main")
    tree = world.session("a")
    commit(tree, "mine.luau")
    rc, out, err = world.flow(tree, "land")
    assert rc == 0 and "and pushed" in out, out + err
    assert (world.main / "theirs.luau").exists() and (world.main / "mine.luau").exists()


def test_a_landing_without_origin_stays_local(world):
    bare = origin(world)
    bare.rename(world.root / "away")
    tree = world.session("a")
    commit(tree, "mine.luau")
    rc, out, err = world.flow(tree, "land")
    assert rc == 0 and "NOT pushed" in out, out + err
    (world.root / "away").rename(bare)
    tree = world.session("b")
    commit(tree, "more.luau")
    assert "and pushed" in world.flow(tree, "land", )[1]
    assert out_of("git", "rev-parse", "main", cwd=bare) == out_of("git", "rev-parse", "main", cwd=world.main)


def test_a_killed_landing_frees_its_turn_and_lands_again(world):
    start_run(world)
    tree = lane(world, "one")
    commit(tree, "x.luau")
    p = world.start(tree, "land")
    world.until(lambda: any(s.get("plays") for s in world.studios().values()))
    p.kill()
    p.wait(10)
    assert {l["lane"]: l["state"] for l in board(world)["lanes"]}["one"] == "coding"
    rc, out, err = world.flow(tree, "land")
    assert rc == 0, out + err
    assert entry(world, "one")["state"] == "coding" and len(entry(world, "one")["landed"]) == 1


def test_a_landing_test_goes_before_waiting_ones(world):
    world.connect("s1")
    start_run(world)
    tree = lane(world, "one")
    commit(tree, "x.luau")
    first = world.start(world.session("a"), "luau", "-e", "sleep 300", "--timeout", "300")
    world.until(lambda: world.state("leases.json").get("s1", {}).get("job"))
    later = world.start(world.session("b"), "luau", "-e", "return 1")
    world.until(lambda: len(world.queue()) == 1)
    land = world.start(tree, "land")
    world.until(lambda: len(world.queue()) == 2)
    first.kill()
    world.until(lambda: "flow land" in world.state("leases.json").get("s1", {}).get("what", ""))
    assert later.poll() is None
    for p in (land, later):
        p.communicate(timeout=240)
        assert p.returncode == 0


def test_main_health_names_what_is_new(world):
    rc, out, err = world.flow(world.main, "health", "Good")
    assert rc == 0 and "passes" in out, out + err
    commit(world.main, "broken.luau")
    rc, out, err = world.flow(world.main, "health", "Good", "Bad")
    assert rc == 1 and "new since" in out and "Bad.fails" in out, out + err
    assert world.state("main-health.json")["new"] == ["Bad.fails"]
    rc, out, _ = world.flow(world.main, "health")  # measured already
    assert rc == 1 and "Bad.fails" in out


def test_a_quarantined_case_is_reported_apart(world):
    tree = world.session("a")
    (tree / "docs").mkdir()
    (tree / "docs/devtest-quarantine.json").write_text(json.dumps({
        "Bad.fails": {"owner": "keeper", "reason": "old"}, "Good.one": {"owner": "keeper", "reason": "was flaky"}}))
    for _ in range(3):
        rc, out, err = world.flow(tree, "test", "Good", "Bad")
        assert rc == 0 and "quarantined, fails: Bad.fails" in out, out + err
    assert "ready to leave the quarantine: Good.one" in out


# ------------------------------------------------------------- from files

def test_a_session_goes_on_from_the_files(world):
    start_run(world)
    tree = lane(world, "one")
    assert world.flow(tree, "lane", "note", "half done: the gun is next")[0] == 0
    assert world.flow(tree, "test", "Bad")[0] == 1
    p = world.start(tree, "test", "Slow.long")
    world.until(lambda: {l["lane"]: l["state"] for l in board(world)["lanes"]}["one"] == "testing")
    p.kill()
    p.wait(10)
    rc, out, err = world.flow(tree, "resume", CLAUDE_CODE_HOST_SESSION_ID="local_new")
    assert rc == 0 and "r1 / one: coding" in out and "note: half done: the gun is next" in out, out + err
    assert "test Bad: exit 1" in out and "next: its last `flow test Bad` failed" in out
    assert "accept: it works" in out and entry(world, "one")["session"]["app"] == "local_new"
    rc, out, _ = world.flow(world.main, "resume")
    assert "one: worktree" in out and "two: not started" in out


def test_a_state_file_broken_by_a_power_cut_is_restored(world):
    start_run(world)
    tree = lane(world, "one")
    assert world.flow(tree, "lane", "note", "x")[0] == 0
    path = world.main / ".git/flow/runs/r1/state.json"
    path.write_bytes(b"\0" * path.stat().st_size)
    assert world.flow(tree, "lane", "show")[0] == 0
    assert json.loads(path.with_name("state.json.bak").read_text())["lanes"]["one"]["state"] == "coding"


def test_a_hold_from_before_a_restart_is_over():
    import flow

    lease = {"kind": "hold", "tree": os.getcwd(), "at": flow.booted() - 1}
    if time.time() - flow.booted() < 1700:
        pytest.skip("this machine just started")
    assert not flow.hold_live(lease) and 0 < flow.booted() < time.time()


def test_locks_a_crash_left_are_removed_at_resume(world):
    lock = world.main / ".git" / "index.lock"
    lock.touch()
    os.utime(lock, (1, 1))
    assert "removed a lock" in world.flow(world.main, "resume")[1] and not lock.exists()
    lock.touch()  # a git that runs now
    assert "removed a lock" not in world.flow(world.main, "resume")[1] and lock.exists()


def test_resume_brings_slots_back_when_allowed(world):
    assert world.flow(world.main, "allow", "up", "--said", "bring them up if the PC restarts")[0] == 0
    world.close("s1")
    world.close("s2")
    rc, out, err = world.flow(world.main, "resume")
    assert rc == 0 and "s1 is back" in out and "s2 is back" in out, out + err
    assert world.drove("opened") == ["s1", "s2"]


def test_resume_without_a_grant_asks_for_the_user(world):
    world.close("s1")
    rc, out, _ = world.flow(world.main, "resume")
    assert rc == 0 and "flow up s1" in out and world.drove("up") == []


def test_the_report_has_every_lane(world):
    start_run(world)
    tree = lane(world, "one")
    world.flow(tree, "test", "Good")
    assert world.flow(tree, "lane", "report", "ok", "--summary", "works", "--unmapped", "a test lane")[0] == 0
    out = world.flow(world.main, "report", "r1")[1]
    assert "## one: landed" in out and "1 test runs (0 red)" in out and "Report ok: works" in out and "## review: planned" in out and "| one | landed | ok |" in out


# ------------------------------------------------------------- captures

def test_shot_and_clip_are_files(world):
    tree = world.session("a")
    rc, out, err = world.flow(tree, "shot", "look", "--json")
    assert rc == 0 and open(json.loads(out)["path"], "rb").read() == b"jpeg", err
    rc, out, err = world.flow(tree, "clip", "move", "--with", "Good.one", "--json")
    assert rc == 0 and json.loads(out)["path"].endswith("move.mp4"), err
    assert (world.root / "clips" / "move.mp4").read_bytes() == b"mp4"
    rc, _, err = world.flow(tree, "clip", "bad", "--with", "Bad.fails")
    assert rc == 1 and "failed while it was recorded" in err
    assert {s["mode"] for s in world.studios().values()} == {"Edit"}


# ------------------------------------------------------------- 2026-12-03 gaps

def test_a_grant_covers_every_slot_the_user_named(world):
    slots = {**json.loads((world.main / "flow.json").read_text())["slots"], "s3": {"placeId": 1003, "label": "s3"}}
    settings(world, slots=slots)
    tree = world.session("a")
    rc, out, err = world.flow(tree, "allow", "up", "--slots", "s1", "s2", "s3", "--said", "all three")
    assert rc == 0 and "3 of s1, s2, s3" in out, out + err
    rc, out, _ = world.flow(tree, "allow")
    assert rc == 0 and "may bring up 3 slot(s)" in out and "all three" in out
    rc, out, err = world.flow(tree, "allow", "up")  # no words: says what holds now, and what's missing
    assert rc == 1 and "may bring up 3" in out and "--said is needed" in err


def test_a_refused_grant_says_how_to_raise_it(world):
    world.close("s2")
    tree = world.session("a")
    assert world.flow(tree, "allow", "up", "--max", "1", "--said", "one")[0] == 0
    world.write_state("grant.json", {**world.state("grant.json"), "used": ["s1"]})
    rc, _, err = world.flow(tree, "up", "s2", "--quiet", "--no-open")
    assert rc == 3 and "allowed 1" in err and "flow allow up --max 2" in err, err


def test_a_server_without_studio_says_so_and_how_to_fix_it():
    import flow
    assert flow.alone_note("z2", {"alone": time.time() - 60}, 0) == ""  # Studio may still be loading
    note = flow.alone_note("z2", {"alone": time.time() - 600}, 0)
    assert "no Studio for 10 min" in note and "`flow open z2`" in note
    assert flow.alone_note("z2", {"alone": time.time() - 600}, 1) == ""
    assert flow.alone_note("z2", {"alone": time.time() - 600}, 0, running=False) == ""


def test_a_landing_without_specs_owes_them_until_they_pass(world):
    tree = world.session("a")
    commit(tree, "mine.luau")
    rc, out, err = world.flow(tree, "land", "--no-studio", "--spec", "Good")
    assert rc == 0 and "specs owed: Good" in out, out + err
    owed = world.state("specs-owed.json")
    assert [e["specs"] for e in owed] == [["Good"]] and owed[0]["branch"] == "a"
    assert "owes `flow test Good`" in world.flow(tree, "status")[1]
    assert world.flow(tree, "test", "Good.one")[0] == 0  # one case doesn't pay a spec
    assert world.state("specs-owed.json") != []
    assert world.flow(tree, "test", "Good")[0] == 0
    assert world.state("specs-owed.json") == []


def test_a_landing_naming_no_specs_owes_all(world):
    tree = world.session("a")
    commit(tree, "mine.luau")
    assert world.flow(tree, "land", "--no-studio")[0] == 0
    assert world.state("specs-owed.json")[0]["specs"] == ["all"]
    assert world.flow(tree, "test", "Good")[0] == 0
    assert world.state("specs-owed.json")[0]["specs"] == ["all"]


def test_a_case_that_passes_on_retry_is_flaky_not_failed(world):
    tree = world.session("a")
    assert world.flow(tree, "test", "Flaky")[0] == 0  # passes the first time
    rc, out, err = world.flow(tree, "test", "Flaky")  # fails, then passes when run once more
    assert rc == 0 and "FLAKY (failed, then passed on retry): Flaky.sometimes" in out and "1 flaky" in out, out + err
    assert world.flow(tree, "test", "Flaky", "--no-retry")[0] == 1


def test_a_real_failure_fails_again_on_retry(world):
    rc, out, _ = world.flow(world.session("a"), "test", "Bad")
    assert rc == 1 and "FAIL Bad.fails" in out and "running it once more" in out and "flaky" not in out


def test_the_board_shows_a_lanes_last_note(world):
    start_run(world)
    tree = lane(world, "one")
    assert world.flow(tree, "lane", "note", "clips 2 of 5 done")[0] == 0
    b = board(world)
    assert next(l for l in b["lanes"] if l["lane"] == "one")["note"]["text"] == "clips 2 of 5 done"
    assert "note 0 min ago: clips 2 of 5 done" in world.flow(world.main, "board")[1]


def test_a_shot_can_aim_the_camera(world):
    tree = world.session("a")
    rc, out, err = world.flow(tree, "shot", "feet", "--pitch", "-45", "--json")
    assert rc == 0, out + err
    aimed = [code for s in world.studios().values() for code in s.get("ran", []) if "Scriptable" in code]
    assert aimed and "local yaw, pitch = nil, -45.0" in aimed[0]


def test_a_clip_holds_its_slot_only_so_long(world):
    settings(world, clip={"maxMinutes": 0.05})
    tree = world.session("a")
    rc, _, err = world.flow(tree, "clip", "long", "--seconds", "60")
    assert rc == 2 and "clip.maxMinutes" in err
    rc, _, err = world.flow(tree, "clip", "slow", "--with", "Slow.long")
    assert rc != 0 and "ran past the clip's 0.05 min" in err, err
    assert world.state("leases.json") == {} or all(not v.get("job") for v in world.state("leases.json").values())


def qualities(world, slot):
    """The render quality levels a slot's Studio was set to, in order: [(QualityLevel, EditQualityLevel), ...]."""
    return [tuple(q[:2]) for q in world.studio(slot).get("qualities", [])]


def test_every_job_rests_at_quality_1(world):
    rc, out, err = world.flow(world.session("a"), "luau", "-e", "return 5", "--slot", "s1", "--json")
    assert rc == 0, err
    assert qualities(world, "s1") == [(1, 1)]  # already the resting level after it: nothing put back
    assert world.studio("s1")["qualities"][0][2] == "Edit"


def test_a_capture_runs_at_21_and_puts_1_back(world):
    tree = world.session("a")
    rc, _, err = world.flow(tree, "shot", "look", "--slot", "s1")
    assert rc == 0, err
    assert qualities(world, "s1") == [(21, 21), (1, 1)]
    assert [q[3] for q in world.studio("s1")["qualities"]] == ["Edit", "Edit"]  # set before play, back after it
    rc, _, err = world.flow(tree, "clip", "bad", "--with", "Bad.fails", "--slot", "s2")
    assert rc == 1 and "failed while it was recorded" in err
    assert qualities(world, "s2") == [(21, 21), (1, 1)]


def test_quality_flag_is_for_that_job_only(world):
    tree = world.session("a")
    assert world.flow(tree, "luau", "-e", "return 5", "--quality", "7", "--slot", "s1")[0] == 0
    assert world.flow(tree, "clip", "c", "--seconds", "0.1", "--quality", "12", "--slot", "s1")[0] == 0
    assert world.flow(tree, "test", "Good.one", "--quality", "4", "--slot", "s1")[0] == 0
    assert qualities(world, "s1") == [(7, 7), (1, 1), (12, 12), (1, 1), (4, 4), (1, 1)]
    for bad in ("0", "22", "high"):
        rc, _, err = world.flow(tree, "luau", "-e", "return 5", "--quality", bad)
        assert rc == 2 and "1 (lowest) to 21 (highest)" in err


def test_the_quality_is_put_back_when_the_job_fails(world):
    tree = world.session("a")
    rc, _, err = world.flow(tree, "luau", "-e", "error('no')", "--quality", "9", "--slot", "s1")
    assert rc == 1 and "error('no')" in err
    rc, _, err = world.flow(tree, "luau", "-e", "sleep 30", "--timeout", "1", "--quality", "9", "--slot", "s1")
    assert rc == 3 and "still runs" in err
    rc, _, err = world.flow(tree, "clip", "slow", "--with", "Slow.long", "--timeout", "1", "--slot", "s1")
    assert rc != 0
    assert qualities(world, "s1") == [(9, 9), (1, 1), (9, 9), (1, 1), (21, 21), (1, 1)]
    assert world.studio("s1")["mode"] == "Edit" and world.state("leases.json") == {}


def test_quality_that_cant_be_put_back_warns_and_keeps_the_jobs_result(world):
    world.studio("s1", qualityBreaksAfter=1)
    rc, _, err = world.flow(world.session("a"), "luau", "-e", "return 5", "--quality", "9", "--slot", "s1")
    assert rc == 0 and "couldn't put the render quality back to 1" in err and "next job sets it" in err
    assert qualities(world, "s1") == [(9, 9)]


def test_a_studio_that_refuses_the_quality_fails_the_job_and_says_how_to_turn_it_off(world):
    world.studio("s1", qualityBreaksAfter=0)
    rc, _, err = world.flow(world.session("a"), "luau", "-e", "return 5", "--slot", "s1")
    assert rc == 1 and "refused the render quality" in err and '"quality": null' in err
    assert world.state("leases.json") == {}


def test_quality_levels_come_from_flow_json_and_a_slot_can_have_its_own(world):
    slots = json.loads((world.main / "flow.json").read_text())["slots"]
    slots["s1"]["quality"] = 2
    settings(world, studio={"quality": 3, "captureQuality": 15}, slots=slots)
    tree = world.session("a")
    assert world.flow(tree, "luau", "-e", "return 5", "--slot", "s1")[0] == 0
    assert world.flow(tree, "shot", "look", "--slot", "s2")[0] == 0
    assert qualities(world, "s1") == [(2, 2)] and qualities(world, "s2") == [(15, 15), (3, 3)]


def test_null_quality_leaves_studio_alone_and_a_flag_puts_back_what_was_there(world):
    settings(world, studio={"quality": None, "captureQuality": None})
    tree = world.session("a")
    assert world.flow(tree, "shot", "look", "--slot", "s1")[0] == 0
    assert qualities(world, "s1") == []
    world.studio("s1", quality=[4, 6])
    assert world.flow(tree, "luau", "-e", "return 5", "--quality", "20", "--slot", "s1")[0] == 0
    assert qualities(world, "s1") == [(20, 20), (4, 6)]


def test_a_bad_quality_in_flow_json_is_named(world):
    settings(world, studio={"quality": 30})
    rc, _, err = world.flow(world.session("a"), "luau", "-e", "return 5")
    assert rc == 2 and "quality 30" in err and "1 to 21" in err


# ------------------------------------------------------------- planning and proof

PROOF = {"run": "r1", "lanes": {
    "one": {"files": ["feature.luau", "DevTest/Specs/Feat.luau"],
            "accept": [{"text": "the feature works", "case": "Feat.needs the feature"},
                       {"text": "it feels right", "human": True}]},
    "two": {"after": ["one"], "files": ["b.luau"], "accept": [{"text": "good", "case": "Good.one"}]}}}


def run_file(world, spec):
    path = world.root / "plan.json"
    path.write_text(json.dumps(spec))
    return str(path)


def test_run_check_sizes_the_plan_to_the_slots_and_the_files(world):
    many = {"run": "big", "lanes": {f"l{i}": {"files": ["shared.luau"] if i < 2 else [f"f{i}.luau"],
                                             "accept": ["works"] if i == 0 else [{"text": "x", "case": f"S{i}.c"}]}
                                     for i in range(6)}}
    rc, out, err = world.flow(world.main, "run", "check", run_file(world, many))
    assert rc == 0, out + err
    assert "6 lanes start at once but 2 slot(s) carry about 4" in out
    assert "l0 and l1 both edit shared.luau" in out and "not mapped to a case" in out and "wave 1: l0" in out
    many["lanes"]["l3"]["accept"] = [{"text": "x", "case": "NoCase"}]
    rc, out, _ = world.flow(world.main, "run", "check", run_file(world, many))
    assert rc == 1 and "names no case" in out
    rc, out, _ = world.flow(world.main, "run", "check", run_file(world, PROOF))
    assert rc == 0 and "wave 2: two" in out and "Test in Studio: one: it feels right" in out, out


def test_report_ok_needs_each_accept_item_proven_and_new_cases_failing_on_base(world):
    start_run(world, PROOF)
    one = lane(world, "one")
    (one / "DevTest" / "Specs").mkdir(parents=True)
    (one / "DevTest" / "Specs" / "Feat.luau").write_text(
        'return {\n\tcases = {\n\t\t{\n\t\t\tname = "needs the feature",\n\t\t},\n\t\t{\n\t\t\tname = "always passes",'
        '\n\t\t},\n\t},\n}\n')
    commit(one, "feature.luau")
    rc, out, err = world.flow(one, "lane", "report", "ok", "--summary", "done")
    assert rc == 2 and "never ran" in out and "wasn't run on base" in out, out + err
    assert world.flow(one, "test", "Feat", "--repeat", "5")[0] == 0
    rc, out, err = world.flow(one, "test", "--new-vs-base")
    assert rc == 1 and "VACUOUS Feat.always passes" in out and "fails on base (good) Feat.needs the feature" in out, out + err
    assert entry(world, "one")["base"]["Feat.always passes"]["result"] == "vacuous"
    rc, out, err = world.flow(one, "lane", "report", "ok", "--summary", "done")
    assert rc == 2 and "VACUOUS" in out and "--vacuous-ok" in err, out + err
    rc, out, err = world.flow(one, "lane", "report", "ok", "--summary", "done", "--vacuous-ok", "it guards the setup",
                              "--test", "the jump feels right")
    assert rc == 0, out + err
    assert entry(world, "one")["state"] == "landed" and entry(world, "one")["report"]["excused"] == {
        "vacuous": "it guards the setup"}
    report = world.flow(world.main, "report", "r1")[1]
    assert "one: it feels right" in report and "one: the jump feels right" in report and "VACUOUS" in report


def test_a_change_after_the_last_run_needs_a_new_run(world):
    start_run(world, PROOF)
    two = lane(world, "two", world.session("two"))
    world.flow(world.main, "lane", "stop", "r1", "one", "--reason", "not in this test")
    assert world.flow(two, "test", "Good")[0] == 0
    time.sleep(1.1)  # commit times have seconds
    commit(two, "b.luau")
    rc, out, _ = world.flow(two, "lane", "report", "ok", "--summary", "done")
    assert rc == 2 and "no run since the code last changed" in out, out
    assert world.flow(two, "test", "Good")[0] == 0
    assert world.flow(two, "lane", "report", "ok", "--summary", "done")[0] == 0


def hook(world, tree, **more):
    p = subprocess.run([sys.executable, str(TESTS / "drive.py"), "hook", "stop"],
                       cwd=tree, env=world.env(), input=json.dumps({"cwd": str(tree), "session_id": "s", **more}),
                       capture_output=True, text=True, encoding="utf-8", creationflags=NO_WINDOW)
    assert p.returncode == 0, p.stderr
    return json.loads(p.stdout) if p.stdout.strip() else None


def test_the_stop_hook_keeps_an_unfinished_lane_going(world):
    start_run(world)
    assert hook(world, world.main) is None  # the coordinator, or anyone not on a lane
    assert hook(world, world.session("free")) is None
    one = lane(world, "one")
    commit(one, "x.luau")
    got = hook(world, one)
    assert got["decision"] == "block" and "lane one of run r1 isn't finished" in got["reason"], got
    assert "flow land" in got["reason"] and "(1/3)" in got["reason"]
    assert "(2/3)" in hook(world, one)["reason"] and "(3/3)" in hook(world, one)["reason"]
    assert hook(world, one) is None  # the fourth time with nothing done: let it end, and tell the coordinator
    assert entry(world, "one")["state"] == "blocked" and entry(world, "one")["reason"] == "stuck"


def test_the_stop_hook_lets_a_waiting_or_reported_lane_end(world):
    start_run(world)
    two = lane(world, "two")
    assert "flow gate --wait" in hook(world, two)["reason"]
    p = world.start(two, "gate", "--wait")
    world.until(lambda: entry(world, "two").get("doing"))
    assert hook(world, two) is None
    p.kill()
    three = lane(world, "three")
    assert world.flow(three, "lane", "report", "needs_human", "--summary", "needs a decision")[0] == 0
    assert hook(world, three) is None


def test_ready_lanes_wake_the_coordinator_and_the_coordinator_may_let_one_land_early(world):
    start_run(world)
    one = lane(world, "one")
    world.flow(world.main, "board", "--wait-event", "--lanes", "--timeout", "0.05")
    assert world.flow(one, "lane", "report", "ok", "--summary", "done", "--unmapped", "a test lane")[0] == 0
    rc, out, _ = world.flow(world.main, "board", "--wait-event", "--lanes", "--timeout", "1")
    ready = out.split("ready to start (gate open, not started): ")[1].split("\n")[0]
    assert "lane two ready" in out and "two" in ready, out
    three = lane(world, "three")
    world.flow(world.main, "lane", "retry", "r1", "one", "--reason", "more")
    commit(three, "t.luau")
    rc, out, err = world.flow(three, "land")
    assert rc == 3 and "allow-land" in err
    assert world.flow(world.main, "lane", "allow-land", "r1", "three", "--reason", "only its own files")[0] == 0
    rc, out, err = world.flow(three, "land")
    assert rc == 0 and "landed" in out, out + err


def test_a_lane_cut_from_an_older_main_moves_up_at_start(world):
    start_run(world)
    tree = world.session("one")
    commit(world.main, "newer.luau")
    rc, out, err = world.flow(tree, "lane", "start", "r1", "one")
    assert rc == 0 and "moved up to main" in out, out + err
    assert (tree / "newer.luau").exists()
    other = world.session("three")  # its own commit: left alone
    commit(other, "mine.luau")
    commit(world.main, "newest.luau")
    rc, out, _ = world.flow(other, "lane", "start", "r1", "three")
    assert rc == 0 and "moved up" not in out and not (other / "newest.luau").exists()


def test_the_board_speaks_of_agents_not_sessions(world):
    start_run(world)
    out = world.flow(world.main, "board")[1] + world.flow(world.main, "resume")[1]
    assert "session" not in out.replace("Claude Code sessions", ""), out


DOCS = {"run": "r1", "lanes": {"one": {"accept": [{"text": "baseline numbers", "doc": "docs/baseline.md"}]}}}


def test_a_doc_accept_item_needs_its_file_committed(world):
    path = world.root / "r1.json"
    path.write_text(json.dumps(DOCS))
    rc, out, err = world.flow(world.main, "run", "check", str(path))
    assert "not mapped" not in out + err, out + err
    start_run(world, DOCS)
    one = lane(world, "one")
    rc, out, _ = world.flow(one, "lane", "report", "ok", "--summary", "done")
    assert rc == 2 and "docs/baseline.md isn't committed" in out, out
    (one / "docs").mkdir()
    commit(one, "docs/baseline.md", "numbers\n")
    rc, out, err = world.flow(one, "lane", "report", "ok", "--summary", "done")
    assert rc == 0, out + err
    assert "doc docs/baseline.md" in world.flow(world.main, "report", "r1")[1]


def test_lanes_queue_posts_and_the_coordinator_sends_them(world):
    start_run(world)
    one = lane(world, "one")
    rc, _, err = world.flow(world.main, "post", "hello")
    assert rc == 2 and "for lanes" in err
    clip = one / "clip.mp4"
    clip.write_bytes(b"mp4")
    world.flow(world.main, "board", "--wait-event", "--timeout", "0.05")  # what happened so far is seen
    waiting = world.start(world.main, "board", "--wait-event", "--timeout", "2")
    time.sleep(3)
    rc, out, err = world.flow(one, "post", "grid landed, clip attached", "--file", str(clip))
    assert rc == 0 and "queued" in out, out + err
    assert "new post from a lane" in waiting.communicate(timeout=240)[0]
    assert "1 queued by lanes" in world.flow(world.main, "board")[1]
    got = json.loads(world.flow(world.main, "posts", "--json")[1])
    assert [(x["lane"], x["text"], x["files"]) for x in got] == [("one", "grid landed, clip attached", [str(clip)])]
    rc, out, _ = world.flow(world.main, "posts")
    assert "ctx post" in out and str(clip) in out
    assert world.flow(world.main, "posts", "sent", got[0]["id"])[0] == 0
    assert json.loads(world.flow(world.main, "posts", "--json")[1]) == []
    assert "queued by lanes" not in world.flow(world.main, "board")[1]


def guard(world, tree, command, **more):
    p = subprocess.run([sys.executable, str(TESTS / "drive.py"), "hook", "post-guard"], cwd=tree, env=world.env(),
                       input=json.dumps({"cwd": str(tree), "tool_name": "Bash", "tool_input": {"command": command}, **more}),
                       capture_output=True, text=True, encoding="utf-8", creationflags=NO_WINDOW)
    assert p.returncode == 0, p.stderr
    return json.loads(p.stdout)["hookSpecificOutput"]["permissionDecision"] if p.stdout.strip() else None


def test_only_the_coordinator_posts(world):
    start_run(world)
    one = lane(world, "one")
    assert guard(world, world.main, 'ctx post "status"') is None
    assert guard(world, one, 'cd x && ctx post "landed"') == "deny"
    assert guard(world, world.main, "ctx post hi", agent_id="a1", agent_type="feature-builder") == "deny"
    assert guard(world, one, "ctx pulse") is None and guard(world, one, "flow post hi") is None


def test_health_keeps_its_result_when_only_docs_changed(world):
    assert world.flow(world.main, "health", "Good")[0] == 0
    runs = sum(s.get("plays", 0) for s in world.studios().values())
    (world.main / "docs").mkdir()
    commit(world.main, "docs/notes.md", "words\n")
    rc, out, err = world.flow(world.main, "health")
    assert rc == 0 and "its result stands" in out, out + err
    assert sum(s.get("plays", 0) for s in world.studios().values()) == runs
    assert world.state("main-health.json")["sha"] == out_of("git", "rev-parse", "HEAD", cwd=world.main)


def test_a_builder_outside_a_run_queues_and_the_coordinator_waits_for_it(world):
    tree = world.session("builder")
    waiting = world.start(world.main, "posts", "--wait", "--timeout", "2", "--json")
    time.sleep(3)
    rc, out, err = world.flow(tree, "post", "shield landed")
    assert rc == 0 and "queued" in out, out + err
    got = json.loads(waiting.communicate(timeout=240)[0])
    assert [(x["lane"], x["text"], x["run"]) for x in got] == [("builder", "shield landed", None)]
    assert world.flow(world.main, "posts", "sent", got[0]["id"])[0] == 0
    assert "no posts queued" in world.flow(world.main, "posts")[1]


def test_a_run_moves_to_another_machine_and_back(world, tmp_path):
    start_run(world)
    one = lane(world, "one")
    assert world.flow(one, "lane", "note", "half done on the laptop")[0] == 0
    out_dir = tmp_path / "memory"
    rc, out, err = world.flow(world.main, "run", "export", "r1", str(out_dir))
    assert rc == 0 and "flow run import" in out, out + err
    exported = out_dir / "r1"
    assert (exported / "state.json").exists() and (exported / "one.jsonl").exists()
    # the other machine went on: one landed there, with a journal line of its own
    st = json.loads((exported / "state.json").read_text())
    st["lanes"]["one"].update(state="landed", since=time.time() + 5)
    (exported / "state.json").write_text(json.dumps(st))
    with open(exported / "one.jsonl", "a") as f:
        f.write(json.dumps({"t": time.time() + 5, "machine": "OTHER-PC", "event": "note", "text": "landed on the PC"}) + "\n")
    rc, out, err = world.flow(world.main, "run", "import", str(exported))
    assert rc == 0 and "one landed" in out, out + err
    assert entry(world, "one")["state"] == "landed"
    why = world.flow(world.main, "why", "r1", "one")[1]
    assert why.count("half done on the laptop") == 1 and "landed on the PC" in why


def test_a_lane_last_seen_on_another_machine_isnt_stuck(world):
    spec = json.loads(json.dumps(RUN))
    spec["stuckAfter"] = 0.01
    start_run(world, spec)
    lane(world, "one")
    path = world.main / ".git" / "flow" / "runs" / "r1" / "one.jsonl"
    with open(path, "a") as f:
        f.write(json.dumps({"t": time.time(), "machine": "OTHER-PC", "event": "note", "text": "there"}) + "\n")
    time.sleep(2)
    board = world.flow(world.main, "board")[1]
    assert "last seen on OTHER-PC" in board and "STUCK" not in board.split("one:")[1].split("\n")[0], board


def test_commits_on_main_under_other_hashes_count_as_landed(world):
    start_run(world)
    one = lane(world, "one")
    commit(one, "feature.luau", "return 7\n")
    commit(world.main, "other.luau")  # main moved meanwhile, so the pick gets another hash
    git(world.main, "cherry-pick", out_of("git", "rev-parse", "HEAD", cwd=one))  # landed elsewhere, other hash
    out = world.flow(one, "lane", "show")[1]
    assert "0 commit(s) not on main" in out and "under other hashes" in out, out


def test_resume_show_changes_nothing(world):
    start_run(world)
    one = lane(world, "one")
    lock = world.main / ".git" / "index.lock"
    lock.write_text("")
    os.utime(lock, (1, 1))  # older than this start of the machine: a crash left it
    rc, out, err = world.flow(one, "resume", "--show")
    assert rc == 0 and "r1 / one" in out and lock.exists(), out + err
    lock.unlink()


def test_the_board_says_how_old_main_health_is(world):
    assert world.flow(world.main, "health", "Good")[0] == 0
    commit(world.main, "later.luau")
    start_run(world)
    assert "1 commit(s) behind main" in world.flow(world.main, "board")[1]
