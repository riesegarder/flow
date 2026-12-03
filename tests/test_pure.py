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
