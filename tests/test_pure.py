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
