import subprocess
from pathlib import Path

import pytest

from solomon import gitsync, gitwatch

from test_gitwatch import repo, sh, with_remote


def out(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def other_clone(tmp_path, bare, name="other"):
    dest = tmp_path / name
    subprocess.run(["git", "clone", "-q", str(bare), str(dest)], check=True)
    return dest


def push_from_other(tmp_path, bare, files, message="外 change", trailer=""):
    o = other_clone(tmp_path, bare, "other" + str(len(list(tmp_path.iterdir()))))
    for n, c in files.items():
        (o / n).write_text(c)
    sh(o, "add", "-A")
    sh(o, "commit", "-qm", message + (("\n\n" + trailer) if trailer else ""))
    sh(o, "push", "-q", "origin", "main")
    return o


def fetch(work):
    sh(work, "fetch", "-q")


def test_states_synced_ahead_behind_no_remote_no_upstream_detached(tmp_path):
    work, bare = with_remote(tmp_path)
    assert gitsync.status(work)["state"] == "synced"
    (work / "a.txt").write_text("2\n"); sh(work, "commit", "-qam", "mine")
    assert gitsync.status(work)["state"] == "ahead"
    sh(work, "push", "-q")
    push_from_other(tmp_path, bare, {"b.txt": "x\n"})
    fetch(work)
    st = gitsync.status(work)
    assert st["state"] == "behind" and st["behind"] == 1 and st["can_update"] and st["update_mode"] == "ff"
    solo = repo(tmp_path / "solo")
    assert gitsync.status(solo)["state"] == "no_remote"
    sh(work, "checkout", "-q", "-b", "side")
    assert gitsync.status(work)["state"] == "no_upstream"
    sh(work, "checkout", "-q", "--detach")
    assert gitsync.status(work)["state"] == "detached"


def test_incoming_commits_guess_which_tool_made_them(tmp_path):
    work, bare = with_remote(tmp_path)
    push_from_other(tmp_path, bare, {"b.txt": "1\n"}, "from claude", "Co-Authored-By: Claude Sonnet <noreply@anthropic.com>")
    push_from_other(tmp_path, bare, {"c.txt": "1\n"}, "from codex", "Co-Authored-By: Codex <codex@openai.com>")
    push_from_other(tmp_path, bare, {"d.txt": "1\n"}, "plain edit")
    fetch(work)
    inc = gitsync.incoming(work)
    assert [c["source"] for c in inc] == ["사람/기타", "GPT/Codex", "Claude"] and inc[2]["subject"] == "from claude"
    assert gitsync.guess_source("Dave", "d@gmail.com") == "사람/기타"
    assert gitsync.guess_source("Antigravity Agent", "") == "Antigravity/Gemini" and gitsync.guess_source("x", "y", "Co-authored-by: Cursor") == "Cursor/Copilot"
    assert gitsync.guess_source("Solomon", "solomon@localhost") == "Solomon"


def test_update_fast_forward_needs_confirm_keeps_my_uncommitted_files_and_leaves_a_restore_point(tmp_path):
    work, bare = with_remote(tmp_path)
    old = out(work, "rev-parse", "HEAD")
    push_from_other(tmp_path, bare, {"b.txt": "remote\n"})
    (work / "notes.txt").write_text("my draft\n")                              # 새 파일(커밋 안 함)은 그대로 남아야 한다
    fetch(work)
    with pytest.raises(gitsync.SyncError) as e:
        gitsync.update(work, "ff", confirm=False)
    assert e.value.status == 400
    res = gitsync.update(work, "ff", confirm=True)
    assert res["ok"] and res["mode"] == "ff" and out(work, "rev-parse", "HEAD") != old
    assert (work / "b.txt").read_text() == "remote\n" and (work / "notes.txt").read_text() == "my draft\n"
    pts = gitsync.restore_points(work)
    assert pts and pts[0]["head"] == old and pts[0]["label"] == "받기 전" and pts[0]["has_snapshot"]
    assert gitsync.status(work)["state"] == "synced"


def test_update_refuses_when_remote_touches_my_uncommitted_file(tmp_path):
    work, bare = with_remote(tmp_path)
    push_from_other(tmp_path, bare, {"a.txt": "remote change\n"})
    (work / "a.txt").write_text("my change\n")
    fetch(work)
    st = gitsync.status(work)
    assert st["state"] == "behind" and not st["can_update"] and st["overlap"] == ["a.txt"]
    with pytest.raises(gitsync.SyncError) as e:
        gitsync.update(work, "ff", confirm=True)
    assert e.value.status == 409 and (work / "a.txt").read_text() == "my change\n"


def test_diverged_merges_only_when_proven_clean(tmp_path):
    work, bare = with_remote(tmp_path)
    push_from_other(tmp_path, bare, {"b.txt": "remote\n"})
    (work / "c.txt").write_text("local\n"); sh(work, "add", "-A"); sh(work, "commit", "-qm", "local only")
    fetch(work)
    st = gitsync.status(work)
    assert st["state"] == "diverged" and st["can_update"] and st["update_mode"] == "merge" and st["merge"]["clean"] is True
    res = gitsync.update(work, "merge", confirm=True)
    assert res["mode"] == "merge" and len(out(work, "rev-list", "--parents", "-1", "HEAD").split()) == 3        # 부모 2개 = 합침 커밋
    assert (work / "b.txt").exists() and (work / "c.txt").exists() and gitsync.status(work)["state"] == "ahead"


def test_diverged_with_conflict_is_blocked_before_touching_anything(tmp_path):
    work, bare = with_remote(tmp_path)
    push_from_other(tmp_path, bare, {"a.txt": "remote\n"})
    (work / "a.txt").write_text("local\n"); sh(work, "commit", "-qam", "local")
    fetch(work)
    head = out(work, "rev-parse", "HEAD")
    st = gitsync.status(work)
    assert st["state"] == "diverged" and not st["can_update"] and st["merge"]["clean"] is False and "a.txt" in st["merge"]["files"]
    with pytest.raises(gitsync.SyncError):
        gitsync.update(work, "", confirm=True)
    assert out(work, "rev-parse", "HEAD") == head and not (work / ".git" / "MERGE_HEAD").exists()


def test_diverged_with_uncommitted_edits_is_blocked(tmp_path):
    work, bare = with_remote(tmp_path)
    push_from_other(tmp_path, bare, {"b.txt": "remote\n"})
    (work / "c.txt").write_text("local\n"); sh(work, "add", "-A"); sh(work, "commit", "-qm", "local")
    (work / "a.txt").write_text("edit\n")
    fetch(work)
    st = gitsync.status(work)
    assert not st["can_update"] and any("커밋하지 않은 수정" in b for b in st["blockers"])


def test_restore_point_keeps_uncommitted_work_and_can_branch_or_reset(tmp_path):
    work = repo(tmp_path / "w")
    (work / "a.txt").write_text("committed v2\n"); sh(work, "commit", "-qam", "v2")
    (work / "a.txt").write_text("unsaved edit\n")
    (work / "new.txt").write_text("new file\n")
    res = gitsync.restore_create(work, "실험 전")
    pid = res["point"]["id"]
    assert res["point"]["dirty_files"] == 2 and (work / "a.txt").read_text() == "unsaved edit\n"          # 파일은 건드리지 않음
    sh(work, "checkout", "--", "a.txt"); (work / "new.txt").unlink()
    (work / "a.txt").write_text("committed v3\n"); sh(work, "commit", "-qam", "v3")
    with pytest.raises(gitsync.SyncError):
        gitsync.restore_to(work, pid, "branch", confirm=False)
    with pytest.raises(gitsync.SyncError):
        gitsync.restore_to(work, "../../etc", "branch", confirm=True)
    r = gitsync.restore_to(work, pid, "branch", "working", confirm=True)                                    # 커밋 안 한 작업 보관본을 새 브랜치로
    assert r["branch"].endswith("-wt") and (work / "a.txt").read_text() == "unsaved edit\n" and (work / "new.txt").exists()
    sh(work, "checkout", "-q", "main")
    r2 = gitsync.restore_to(work, pid, "reset", confirm=True)                                               # 브랜치를 그 시점 커밋으로
    assert (work / "a.txt").read_text() == "committed v2\n" and out(work, "log", "-1", "--format=%s") == "v2"
    back = gitsync.restore_to(work, r2["before"], "reset", confirm=True)                                    # 되돌리기를 다시 되돌림
    assert (work / "a.txt").read_text() == "committed v3\n" and out(work, "log", "-1", "--format=%s") == "v3" and back["ok"]


def test_branch_mode_restore_refuses_with_uncommitted_changes_and_reset_snapshots_dirty_state(tmp_path):
    work = repo(tmp_path / "w")
    (work / "a.txt").write_text("v2\n"); sh(work, "commit", "-qam", "v2")
    pid = gitsync.restore_create(work, "v2")["point"]["id"]
    (work / "a.txt").write_text("dirty\n")
    with pytest.raises(gitsync.SyncError) as e:
        gitsync.restore_to(work, pid, "branch", confirm=True)
    assert e.value.status == 409
    r = gitsync.restore_to(work, pid, "reset", confirm=True)                                                # reset 은 허용하되 지금 상태를 먼저 보관
    before = next(p for p in gitsync.restore_points(work) if p["id"] == r["before"])
    assert before["has_snapshot"] and out(work, "show", before["snap"] + ":a.txt") == "dirty"


def test_automatic_points_are_pruned_but_named_ones_stay(tmp_path):
    work = repo(tmp_path / "w")
    gitsync.restore_create(work, "keep me")
    p, info = gitsync._ready(work)
    for i in range(gitsync.KEEP_AUTO + 5):
        gitsync.make_point(p, f"auto {i}", auto=True, info=info)
    pts = gitsync.restore_points(work)
    assert sum(1 for x in pts if x["auto"]) == gitsync.KEEP_AUTO and any(x["label"] == "keep me" for x in pts)


def test_branches_list_create_switch_and_remote_only(tmp_path):
    work, bare = with_remote(tmp_path)
    o = other_clone(tmp_path, bare)
    sh(o, "checkout", "-q", "-b", "gpt/login"); (o / "g.txt").write_text("g\n"); sh(o, "add", "-A"); sh(o, "commit", "-qm", "gpt work"); sh(o, "push", "-q", "-u", "origin", "gpt/login")
    fetch(work)
    b = gitsync.branches(work)
    assert b["current"] == "main" and [x["name"] for x in b["local"]] == ["main"] and [x["name"] for x in b["remote_only"]] == ["origin/gpt/login"]
    gitsync.branch_create(work, "solomon/autofix-20261121-aaaa")
    assert {x["name"]: x["auto"] for x in gitsync.branches(work)["local"]} == {"main": False, "solomon/autofix-20261121-aaaa": True}      # Solomon 자동 브랜치는 표시용으로 구분
    res = gitsync.branch_create(work, "claude/idea")
    assert res["branch"] == "claude/idea" and out(work, "symbolic-ref", "--short", "HEAD") == "main"
    with pytest.raises(gitsync.SyncError) as e:
        gitsync.branch_create(work, "claude/idea")
    assert e.value.status == 409
    for bad in ("-x", "a..b", "x y", "a/", ".hid", "ok.lock", "a@{b"):
        with pytest.raises(gitsync.SyncError):
            gitsync.branch_create(work, bad)
    (work / "a.txt").write_text("dirty\n")
    with pytest.raises(gitsync.SyncError) as e2:
        gitsync.branch_switch(work, "claude/idea", True)
    assert e2.value.status == 409
    sh(work, "checkout", "--", "a.txt")
    with pytest.raises(gitsync.SyncError):
        gitsync.branch_switch(work, "claude/idea", False)
    assert gitsync.branch_switch(work, "claude/idea", True)["branch"] == "claude/idea"
    r = gitsync.branch_switch(work, "origin/gpt/login", True)                                              # 원격에만 있는 브랜치는 추적 브랜치로 만들어 이동
    assert r["branch"] == "gpt/login" and (work / "g.txt").exists() and out(work, "rev-parse", "--abbrev-ref", "@{u}") == "origin/gpt/login"
    assert any(p["label"].endswith("이동 전") for p in gitsync.restore_points(work))
    with pytest.raises(gitsync.SyncError):
        gitsync.branch_switch(work, "nonexistent", True)


def test_external_changes_baseline_then_commits_branch_and_files_are_noticed(tmp_path):
    work = repo(tmp_path / "w")
    first = gitsync.external_changes(work)
    assert first["known"] is False and gitsync.external_changes(work)["changed"] is False
    assert gitsync.external_brief(gitwatch.inspect(work))["changed"] is False
    (work / "b.txt").write_text("b\n"); sh(work, "add", "-A"); sh(work, "commit", "-qm", "tool commit\n\nCo-Authored-By: Claude <noreply@anthropic.com>")
    sh(work, "checkout", "-q", "-b", "other-line")
    (work / "c.txt").write_text("edit\n")
    info = gitwatch.inspect(work)
    brief = gitsync.external_brief(info)
    assert brief["changed"] and brief["commits"] and brief["branch"] and brief["files"]
    ch = gitsync.external_changes(work)
    assert ch["changed"] and ch["new_commits"] == 1 and ch["sources"] == ["Claude"] and ch["branch_from"] == "main" and ch["branch_to"] == "other-line" and ch["files_changed"]
    gitsync.mark_seen(work)
    assert gitsync.external_changes(work)["changed"] is False
    sh(work, "add", "-A"); sh(work, "commit", "-q", "--amend", "-m", "rewritten")
    again = gitsync.external_changes(work)
    assert again["history_rewritten"] and again["changed"]                                                  # 이미 본 커밋이 다시 쓰여졌다


def test_history_rewrite_is_flagged(tmp_path):
    work = repo(tmp_path / "w")
    (work / "b.txt").write_text("b\n"); sh(work, "add", "-A"); sh(work, "commit", "-qm", "second")
    gitsync.mark_seen(work)
    sh(work, "reset", "-q", "--hard", "HEAD~1")
    (work / "z.txt").write_text("z\n"); sh(work, "add", "-A"); sh(work, "commit", "-qm", "different second")
    ch = gitsync.external_changes(work)
    assert ch["history_rewritten"] and ch["changed"]


def test_overview_bundles_everything_and_non_repo_is_a_clean_error(tmp_path):
    work, bare = with_remote(tmp_path)
    push_from_other(tmp_path, bare, {"b.txt": "1\n"})
    fetch(work)
    ov = gitsync.overview(work)
    assert ov["status"]["state"] == "behind" and len(ov["incoming"]) == 1 and ov["branches"]["current"] == "main" and ov["points"] == [] and ov["external"]["known"] is False
    plain = tmp_path / "plain"; plain.mkdir()
    with pytest.raises(gitsync.SyncError) as e:
        gitsync.overview(plain)
    assert e.value.status == 400
    assert gitsync.valid_branch_name("gpt/fix-1") and not gitsync.valid_branch_name("a b")


# ------------------------------------------------------------------ dashboard API
from urllib.parse import quote

from test_gitwatch import env  # noqa: E402,F401  (fixture)


def test_api_sync_branch_restore_flow_and_guards(env, tmp_path):
    proj = env.project
    assert env.call("GET", "/api/git/sync?project=" + quote("/not/registered"))[0] == 400
    assert env.call("GET", "/api/git/sync?project=" + quote(proj), token="bad")[0] == 401
    st, ov, _ = env.call("GET", "/api/git/sync?project=" + quote(proj))
    assert st == 200 and ov["status"]["state"] == "no_remote" and ov["branches"]["current"] and ov["external"]["known"] is False
    cur = ov["branches"]["current"]
    for path, body in (("/api/git/update", {"path": proj, "mode": "ff"}), ("/api/git/branch-switch", {"path": proj, "name": cur}),
                       ("/api/git/restore-to", {"path": proj, "point": "1700000000-x"})):
        assert env.call("POST", path, body)[0] == 400, path                                   # confirm 없이는 거절
        assert env.call("POST", path, {**body, "confirm": True}, token="bad")[0] == 401
    st, r, _ = env.call("POST", "/api/git/restore-create", {"path": proj, "label": "api 시험"})
    assert st == 200 and r["point"]["label"] == "api 시험"
    st, ov, _ = env.call("GET", "/api/git/sync?project=" + quote(proj))
    assert [p["label"] for p in ov["points"]] == ["api 시험"]
    assert env.call("POST", "/api/git/branch-create", {"path": proj, "name": "gpt/work"})[0] == 200
    assert env.call("POST", "/api/git/branch-create", {"path": proj, "name": "bad name"})[0] == 400
    st, r, _ = env.call("POST", "/api/git/branch-switch", {"path": proj, "name": "gpt/work", "confirm": True})
    assert st == 200 and r["branch"] == "gpt/work"
    st, r, _ = env.call("POST", "/api/git/restore-to", {"path": proj, "point": ov["points"][0]["id"], "mode": "branch", "confirm": True})
    assert st == 200 and r["branch"].startswith("restore/")
    assert env.call("POST", "/api/git/seen", {"path": proj})[0] == 200
    st, b, _ = env.call("GET", "/api/git")
    assert b["projects"][0]["external"] == {"changed": False, "commits": False, "branch": False, "files": False, "since": b["projects"][0]["external"]["since"]}
    assert env.call("POST", "/api/git/update", {"path": "/x", "confirm": True})[0] == 400


def test_own_changes_do_not_hide_edits_made_outside(tmp_path):
    work, bare = with_remote(tmp_path)
    gitsync.mark_seen(work)
    push_from_other(tmp_path, bare, {"b.txt": "1\n"})
    (work / "a.txt").write_text("someone edited this outside\n")                 # 밖에서의 파일 수정(커밋 안 함)
    fetch(work)
    assert gitsync.external_changes(work)["files_changed"]
    gitsync.update(work, "ff", confirm=True)
    ch = gitsync.external_changes(work)
    assert ch["changed"] and ch["files_changed"]                                   # 내 받기가 밖의 수정을 '봤다'고 지우지 않는다
    sh(work, "checkout", "--", "a.txt")
    gitsync.mark_seen(work)
    push_from_other(tmp_path, bare, {"c.txt": "1\n"})
    fetch(work)
    gitsync.update(work, "ff", confirm=True)
    assert gitsync.external_changes(work)["changed"] is False                      # 깨끗했다면 내 받기는 기준을 갱신한다


def test_huge_untracked_work_is_not_snapshotted_and_reset_then_refuses(tmp_path, monkeypatch):
    work = repo(tmp_path / "w")
    (work / "a.txt").write_text("v2\n"); sh(work, "commit", "-qam", "v2")
    pid = gitsync.restore_create(work, "v2")["point"]["id"]
    monkeypatch.setattr(gitsync, "SNAP_MAX_FILES", 3)
    for k in range(5):
        (work / f"big{k}.bin").write_text("x")
    (work / "a.txt").write_text("my tracked edit\n")
    pt = gitsync.restore_create(work, "크다")["point"]
    assert pt["snap_skipped"] and not pt["snap"] and pt["dirty_files"] == 0
    with pytest.raises(gitsync.SyncError) as e:
        gitsync.restore_to(work, pid, "reset", confirm=True)
    assert e.value.status == 409 and (work / "a.txt").read_text() == "my tracked edit\n"               # 수정은 그대로 남는다
