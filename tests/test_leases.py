"""Leases and the queue, without processes or Studio."""
import os
import subprocess
import sys
import time

import flow
import pytest

ME = os.getpid()


def job(tree, what="flow luau", pid=ME, started=None, kind="job"):
    return {"kind": kind, "tree": str(tree), "at": time.time(), "job": "j1", "what": what, "pid": pid,
            "started": flow.proc_start(pid) if started is None else started}


def hold(tree, minutes=0):
    return {"kind": "hold", "tree": str(tree), "at": time.time() - minutes * 60}


def entry(id, tree, slot=None):
    return {"id": id, "tree": str(tree), "slot": slot}


@pytest.fixture
def trees(tmp_path):
    out = []
    for n in ("a", "b", "c"):
        (tmp_path / n).mkdir()
        out.append(tmp_path / n)
    return out


def test_a_dead_process_holds_nothing(trees):
    p = subprocess.Popen([sys.executable, "-c", "pass"])
    started = flow.proc_start(p.pid)
    p.wait()
    assert not flow.job_live(job(trees[0], pid=p.pid, started=started or 1))


@pytest.mark.skipif(os.name != "nt", reason="start times are read on Windows")
def test_a_reused_pid_is_another_process(trees):
    assert flow.job_live(job(trees[0]))
    assert not flow.job_live(job(trees[0], started=1))


def test_holds_end_by_themselves(trees, monkeypatch):
    monkeypatch.setattr(flow, "booted", lambda: 0)  # a CI machine has only just started
    assert flow.hold_live(hold(trees[0], minutes=29))
    assert not flow.hold_live(hold(trees[0], minutes=31))
    assert not flow.hold_live(hold(trees[0] / "gone"))


def test_a_lease_from_flow_1_3_is_a_hold(trees):
    assert flow.hold_live({"tree": str(trees[0]), "at": time.time()})


def test_a_running_job_keeps_an_expired_hold(trees):
    lease = {**job(trees[0], kind="hold"), "at": time.time() - 3600}
    assert not flow.hold_live(lease) and flow.lease_live(lease)


def test_first_come_first_served(trees):
    a, b, c = trees
    got = flow.assign([entry("1", a), entry("2", b), entry("3", c)], ["s1", "s2"], {})
    assert got == {"1": "s1", "2": "s2"}


def test_a_later_job_doesnt_overtake(trees):
    a, b, _ = trees
    assert flow.assign([entry("1", a), entry("2", b)], ["s1"], {}) == {"1": "s1"}


def test_a_job_waiting_for_one_slot_leaves_the_others(trees):
    a, b, c = trees
    got = flow.assign([entry("1", a, "s1"), entry("2", b)], ["s1", "s2"], {"s1": job(c)})
    assert got == {"2": "s2"}


def test_holds_are_for_their_own_session(trees):
    a, b, _ = trees
    ls = {"s1": hold(a), "s2": hold(b)}
    assert flow.assign([entry("1", b)], ["s1", "s2"], ls) == {"1": "s2"}


def test_a_session_prefers_the_slot_it_holds(trees):
    a, _, _ = trees
    assert flow.assign([entry("1", a)], ["s1", "s2"], {"s2": hold(a)}) == {"1": "s2"}


def test_an_own_slot_with_a_job_running_is_taken(trees):
    a, _, _ = trees
    assert flow.assign([entry("1", a)], ["s1"], {"s1": job(a, kind="hold")}) == {}


def test_release_keeps_a_running_job(trees, tmp_path, monkeypatch):
    monkeypatch.setattr(flow, "LEASES", tmp_path / "leases.json")
    flow.save_leases({"s1": job(trees[0], kind="hold"), "s2": hold(trees[0])})
    flow.release("s1")
    flow.release("s2")
    assert flow.leases().keys() == {"s1"} and flow.leases()["s1"]["kind"] == "job"


def test_touching_a_hold_keeps_its_job(trees, tmp_path, monkeypatch):
    monkeypatch.setattr(flow, "LEASES", tmp_path / "leases.json")
    flow.save_leases({"s1": job(trees[0], kind="hold")})
    flow.touch_lease("s1", trees[0])
    assert flow.job_live(flow.leases()["s1"])


def test_the_exes_are_tried_in_order(tmp_path, monkeypatch):
    def exe(name, age):
        d = tmp_path / "Versions" / name
        d.mkdir(parents=True)
        (d / "StudioMCP.exe").touch()
        os.utime(d / "StudioMCP.exe", (time.time() - age,) * 2)
        return str(d / "StudioMCP.exe")

    old, running, newest = exe("old", 300), exe("running", 200), exe("newest", 100)
    monkeypatch.delenv("FLOW_STUDIO_MCP", raising=False)
    monkeypatch.setattr(flow, "ROBLOX_DIR", tmp_path)
    monkeypatch.setattr(flow, "process_path", lambda pid: str(tmp_path / "Versions" / "running" / "RobloxStudioBeta.exe"))
    monkeypatch.setattr(flow, "snapshot", lambda fresh=False: ({}, {}, {7: "robloxstudiobeta.exe"}))
    monkeypatch.setattr(flow, "local", lambda: {"studioMcp": old})
    assert flow.StudioMCP.exes() == [running, newest, old]  # the running Studio's own comes first
    monkeypatch.setattr(flow, "snapshot", lambda fresh=False: ({}, {}, {}))
    assert flow.StudioMCP.exes() == [old, newest, running]  # none runs: the last one that worked


@pytest.mark.skipif(os.name != "nt", reason="Windows only")
def test_process_names_lists_this_process():
    assert flow.process_names()[ME] == os.path.basename(sys.executable).lower()
