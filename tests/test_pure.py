"""Small pieces of flow that need no repo, no Studio and no process."""
import io
import sys

import flow
import flowui


def test_a_rebase_that_didnt_start_says_why_not_conflicts():
    assert "uncommitted changes" in flow.rebase_error("error: cannot rebase: You have unstaged changes.\nerror: Please")
    assert "index.lock" in flow.rebase_error("fatal: Unable to create '.git/index.lock': File exists.\nAnother git "
                                             "process seems to be running in this repository")
    long = "x" * 3000 + " the end"
    assert flow.rebase_error(long).endswith("the end")  # git's own words, not cut mid-word at 300


def test_a_target_that_fails_the_same_way_twice_is_one_failure():
    one = {"cases": [{"spec": "A", "name": "a", "pass": False, "error": "never came"},
                     {"spec": "A", "name": "b", "pass": True}]}
    other = {"cases": [{"spec": "A", "name": "a", "pass": False, "error": "came too late"}]}
    assert flow.failing(one) == flow.failing(dict(one)) != flow.failing(other)
    assert flow.failing({"cases": [{"spec": "A", "name": "a", "pass": True}]}) == ()
    assert flow.failing({"error": "lost the run"}) == (("error", "lost the run"),)


def test_down_closes_only_the_studios_with_the_slots_place():
    studio = r"C:\Roblox\Versions\v1\RobloxStudioBeta.exe"
    table = {
        10: (1, f"{studio} roblox-studio:1+launchmode:edit+task:EditPlace+placeId:82700716017263+universeId:5"),
        11: (1, f'"{studio}" roblox-studio:1+launchtime:9+userId:7+launchmode:edit+task:EditPlace+placeId:1001+u'),
        12: (1, f"{studio} roblox-studio:1+launchmode:edit+placeId:182700716017263+universeId:5"),  # longer id
        13: (1, f"{studio}"),  # opened from Studio's start page
        14: (1, r"C:\Roblox\Versions\v1\RobloxStudioLauncherBeta.exe roblox-studio:1+placeId:82700716017263"),
        15: (1, "powershell -Command placeId:82700716017263"),
    }
    assert flow.studios_with(table, 82700716017263) == [10]
    assert flow.studios_with(table, 1001) == [11]
    assert flow.studios_with(table, 1001, clients={11, 13, 12}) == [11, 13]  # 12 names another place
    assert flow.studios_with(table, 5) == []


class Closed(io.StringIO):
    def write(self, s):
        raise OSError(22, "Invalid argument")


def test_a_closed_pipe_doesnt_kill_flow(monkeypatch):
    monkeypatch.setattr(sys, "stdout", Closed())
    flowui.say("waiting to land: number 2 in the queue")  # no exception: the work goes on, unseen
    flowui.say("and again")
    assert not isinstance(sys.stdout, Closed)


def git(cwd, *args):
    import subprocess
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "core.autocrlf=false", *args], cwd=cwd,
                   check=True, capture_output=True)


def test_a_weakened_test_is_seen(tmp_path):
    spec = tmp_path / "tests" / "jump.spec.luau"
    spec.parent.mkdir()
    spec.write_text('return function(t)\n\tt.test("jumps high", function()\n\t\tt.eq(height(), 10)\n'
                    '\t\tt.near(speed(), 5, 0.1)\n\tend)\n\tt.test("lands", function()\n\t\tt.ok(landed())\n\tend)\nend\n')
    git(tmp_path, "init", "-q", "-b", "main")
    git(tmp_path, "add", "-A")
    git(tmp_path, "commit", "-qm", "one")
    spec.write_text('return function(t)\n\tt.test("jumps high", function()\n\t\tt.near(speed(), 5, 3)\n\tend)\nend\n')
    found = [text for _, text in flow.weakened(tmp_path, "HEAD", "tests/jump.spec.luau")]
    assert any("assertion removed" in x and "t.eq(height(), 10)" in x for x in found), found
    assert any("numbers changed" in x and "t.near(speed(), 5, 0.1)" in x for x in found), found
    assert any('case "lands" removed' in x for x in found), found
    assert flow.weakened(tmp_path, "HEAD", "src/jump.luau") == []  # not a test file


def test_an_undone_rebase_leaves_the_branch_checked_out(tmp_path):
    (tmp_path / "a").write_text("1")
    git(tmp_path, "init", "-q", "-b", "work")
    git(tmp_path, "add", "-A")
    git(tmp_path, "commit", "-qm", "one")
    sha = flow.head(tmp_path)
    git(tmp_path, "checkout", "-q", "--detach")
    flow.back_on(tmp_path, "work", sha)
    assert flow.git_out(["symbolic-ref", "--short", "HEAD"], tmp_path) == "work"


def test_quality_flag_takes_levels_1_to_21():
    import argparse
    import pytest
    assert flow.quality_arg("1") == 1 and flow.quality_arg("21") == 21
    for bad in ("0", "22", "-3", "1.5", "max"):
        with pytest.raises(argparse.ArgumentTypeError):
            flow.quality_arg(bad)


def test_quality_levels_slot_over_studio_and_the_flag_over_both(monkeypatch):
    import argparse
    import pytest
    cfg = {"studio": {"quality": 1, "captureQuality": 21}, "slots": {"z1": {"placeId": 1, "captureQuality": 18},
                                                                     "z2": {"placeId": 2, "quality": None}}}
    monkeypatch.setattr(flow, "_PROJECT", cfg)
    assert flow.quality_levels("z1") == (1, 18) and flow.quality_levels("z2") == (None, 21)
    assert flow.quality_levels("z9") == (1, 21)
    none, five = argparse.Namespace(), argparse.Namespace(quality=5)
    assert flow.job_quality(none, "z1") == 1 and flow.job_quality(none, "z1", capture=True) == 18
    assert flow.job_quality(five, "z1") == 5 and flow.job_quality(five, "z1", capture=True) == 5
    assert flow.job_quality(none, "z2") is None
    for bad in (0, 22, "1", True, 2.5):
        monkeypatch.setattr(flow, "_PROJECT", {"studio": {"quality": bad}})
        with pytest.raises(SystemExit):
            flow.quality_levels("z1")


def test_set_quality_runs_where_studio_has_a_datamodel_and_reads_what_was_there():
    import pytest

    class Mcp:
        def __init__(self, dms, answer="flowquality=3/4"):
            self.dms, self.answer, self.calls = dms, answer, []

        def mode(self, sid):
            return ("Edit" if "Edit" in self.dms else "Play"), set(self.dms)

        def luau(self, sid, code, dm, read_only=False):
            self.calls.append((dm, code, read_only))
            return self.answer

    m = Mcp({"Edit"})
    assert flow.set_quality(m, "s", 21) == (3, 4)
    assert m.calls[0][0] == "Edit" and "Rendering, {21, 21}" in m.calls[0][1] and m.calls[0][2]
    m = Mcp({"Client", "Server"})
    flow.set_quality(m, "s", (2, 7))
    assert m.calls[0][0] == "Client" and "Rendering, {2, 7}" in m.calls[0][1]
    with pytest.raises(flow.StudioError):
        flow.set_quality(Mcp({"Edit"}, "nope"), "s", 1)
