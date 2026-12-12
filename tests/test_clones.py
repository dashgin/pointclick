import os
import time

from pointclick import server


def clone(root, name, age):
    d = root / "com.google.Chrome.code_sign_clone" / f"code_sign_clone.{name}"
    (d / "Google Chrome.app").mkdir(parents=True)
    t = time.time() - age
    os.utime(d, (t, t))
    return d


def test_sweep_removes_old_unused_copies_only(tmp_path):
    stale = clone(tmp_path, "stale", 3600)
    used = clone(tmp_path, "used", 3600)
    fresh = clone(tmp_path, "fresh", 5)
    opened = {f"{used}/Google Chrome.app/Contents/MacOS/Google Chrome Helper"}
    removed = server._sweep_clones(tmp_path, lambda: opened)
    assert removed == [stale]
    assert not stale.exists() and used.exists() and fresh.exists()


def test_sweep_deletes_nothing_when_it_cannot_tell_what_is_open(tmp_path):
    stale = clone(tmp_path, "stale", 3600)
    assert server._sweep_clones(tmp_path, lambda: None) == []
    assert stale.exists()


def test_a_name_prefix_is_not_a_match(tmp_path):
    a = clone(tmp_path, "abc", 3600)
    clone(tmp_path, "abcd", 3600)
    opened = {f"{tmp_path}/com.google.Chrome.code_sign_clone/code_sign_clone.abcd/x"}
    assert server._sweep_clones(tmp_path, lambda: opened) == [a]
