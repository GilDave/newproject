"""Keeping a project in step with its remote when more than one tool edits it (Solomon, GPT, Antigravity, Claude, you).

What this module adds on top of `gitwatch` (read-only) and `githost` (push):

* a plain-language *sync state* (synced / behind / ahead / diverged / ...) with the incoming commits and a guess of
  which tool made each of them,
* a *guarded update*: fast-forward when only the remote moved, or a merge that is first proven conflict-free,
* *branches* (list, create, switch) so each tool or experiment can have its own line of work,
* *restore points*: a named marker of "the project exactly as it was" (including uncommitted work), made automatically
  before anything here changes the project, and usable to go back without losing the state you left,
* *external changes*: what happened to the project since Solomon last looked (new commits, branch switch, edited files).

Safety rules, all enforced in code:
- nothing changes the project without `confirm=True`;
- every write first records a restore point (a ref under refs/solomon/restore/ that keeps the old commits alive; a
  snapshot of uncommitted files is stored too, with secret-looking files left out);
- an update never overwrites uncommitted work (it refuses instead), never rewrites history, never force-pushes;
- a conflicting merge is refused before it starts (`git merge-tree`), and aborted if it still fails.
"""

from __future__ import annotations

import json
import re
import time
from pathlib import Path
from typing import Optional

from . import gitops, gitwatch

REF_PREFIX = "refs/solomon/restore/"
SNAP_MAX_FILES, SNAP_MAX_BYTES = 2000, 60_000_000    # 커밋하지 않은 새 파일이 이보다 크면 보관본을 만들지 않는다(저장소가 부풀지 않게)
KEEP_AUTO = 40                      # automatic restore points kept (oldest are dropped); named ones are never dropped
LOG_LIMIT = 30
UPDATE_TIMEOUT = 90.0
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,79}$")
ID_RE = re.compile(r"^[0-9]{9,12}-[a-z0-9-]{1,40}$")
SOURCE_RULES = (
    ("Claude", ("claude", "anthropic")),
    ("GPT/Codex", ("codex", "openai", "chatgpt", "gpt-")),
    ("Antigravity/Gemini", ("antigravity", "gemini")),
    ("Cursor/Copilot", ("cursor", "copilot")),
    ("Solomon", ("solomon",)),
    ("자동화", ("github-actions", "dependabot", "[bot]")),
)


class SyncError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status, self.message = status, message


# ----------------------------------------------------------------------------------------------- helpers
def _run(args: list, p: Path, timeout: float = gitwatch.CMD_TIMEOUT):
    try:
        return gitops.git(args, p, check=False, timeout=timeout, env=gitwatch._env())
    except Exception as exc:  # noqa: BLE001
        raise SyncError(504, f"git 명령이 시간 안에 끝나지 않았거나 실행되지 않았습니다: {type(exc).__name__}") from exc


def _out(args: list, p: Path, timeout: float = gitwatch.CMD_TIMEOUT) -> Optional[str]:
    return gitwatch._git(args, p, timeout)


def _fail(proc, what: str) -> SyncError:
    text = (proc.stderr or proc.stdout or "").strip().splitlines()
    return SyncError(409, f"{what}: " + (gitwatch.mask_url(text[-1])[:200] if text else "알 수 없는 오류"))


def guess_source(author: str, email: str, body: str = "") -> str:
    """Which tool probably made a commit, from the author and `Co-Authored-By` trailers. An estimate, not proof."""
    text = f"{author} {email} {body}".lower()
    for label, words in SOURCE_RULES:
        if any(w in text for w in words):
            return label
    return "사람/기타"


def _ready(path) -> tuple[Path, dict]:
    p = Path(path)
    info = gitwatch.inspect(p)
    if info.get("state") != "ready":
        raise SyncError(400, "커밋이 있는 git 저장소가 아닙니다. 먼저 'git 시작하기'를 하세요.")
    return p, info


def _changed_files(p: Path) -> list[str]:
    files = []
    for line in (_out(["status", "--porcelain=v1"], p) or "").splitlines():
        if len(line) < 4:
            continue
        name = line[3:]
        if " -> " in name:
            name = name.split(" -> ", 1)[1]
        files.append(name.strip('"'))
    return files


def _state_dir(p: Path) -> Path:
    raw = (_out(["rev-parse", "--absolute-git-dir"], p) or "").strip()
    if not raw:
        raise SyncError(400, "git 폴더를 찾지 못했습니다.")
    d = Path(raw) / "solomon"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _read_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def _write_json(path: Path, data) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(path)


def valid_branch_name(name: str) -> bool:
    if not NAME_RE.match(name or "") or ".." in name or "//" in name or name.endswith(("/", ".lock", ".")) or "@{" in name:
        return False
    return not any(part.startswith(".") for part in name.split("/"))


# ----------------------------------------------------------------------------------------------- sync state
ADVICE = {
    "synced": "원격과 같은 상태입니다. 할 일이 없습니다.",
    "behind": "원격에 내가 받지 않은 커밋이 있습니다(다른 도구나 다른 컴퓨터에서 올린 것). 아래 목록을 확인한 뒤 '최신으로 맞추기'를 누르세요.",
    "ahead": "내 쪽에만 있는 커밋이 있습니다. 백업과 공유를 위해 '올리기'로 원격에 올리세요(Git 탭의 GitHub 올리기).",
    "diverged": "나도 원격도 서로 모르는 커밋을 가지고 있습니다(갈라짐). 충돌 없이 합쳐지는지 먼저 확인했습니다. 합치기 전에 복원 지점이 자동으로 만들어집니다.",
    "no_remote": "원격 저장소가 없습니다. 이 컴퓨터가 고장 나면 코드가 사라집니다. Git 탭에서 GitHub 저장소를 만들거나 주소를 연결하세요.",
    "no_upstream": "이 브랜치는 원격 브랜치와 연결돼 있지 않습니다. 올리면 연결됩니다(Git 탭의 GitHub 올리기).",
    "detached": "특정 커밋을 보고 있는 상태(detached HEAD)입니다. 브랜치로 돌아간 뒤에 동기화하세요.",
    "conflict": "충돌 중인 파일이 있습니다. 먼저 충돌을 해결하세요.",
}


def _merge_check(p: Path) -> dict:
    """Would merging the upstream into HEAD conflict? Uses `git merge-tree` (git 2.38+); nothing is written to the project."""
    proc = _run(["merge-tree", "--write-tree", "--name-only", "--no-messages", "HEAD", "@{u}"], p, 30.0)
    if proc.returncode == 0:
        return {"clean": True, "files": []}
    if proc.returncode == 1:
        names = [x for x in (proc.stdout or "").splitlines()[1:] if x.strip()]
        return {"clean": False, "files": names[:20]}
    return {"clean": None, "files": []}                      # git too old to tell


def status(path, info: Optional[dict] = None) -> dict:
    """Sync state of one project. Uses the remote info from the last fetch (see `fetched_at`)."""
    p, info = (Path(path), info) if info is not None else _ready(path)
    local = _changed_files(p)
    tracked_dirty = info.get("changed", 0) > 0
    if info.get("conflicts"):
        state = "conflict"
    elif info.get("detached"):
        state = "detached"
    elif not info.get("remotes"):
        state = "no_remote"
    elif not info.get("upstream") or info.get("ahead") is None:
        state = "no_upstream"
    elif info["ahead"] and info["behind"]:
        state = "diverged"
    elif info["behind"]:
        state = "behind"
    elif info["ahead"]:
        state = "ahead"
    else:
        state = "synced"
    out = {"state": state, "advice": ADVICE[state], "branch": info.get("branch"), "upstream": info.get("upstream"), "ahead": info.get("ahead"),
           "behind": info.get("behind"), "dirty_files": len(local), "tracked_dirty": tracked_dirty, "fetched_at": info.get("fetched_at"),
           "head": info.get("head"), "blockers": [], "overlap": [], "merge": None, "can_update": False, "update_mode": ""}
    if state in ("behind", "diverged"):
        remote_files = set((_out(["diff", "--name-only", "HEAD", "@{u}"], p) or "").splitlines())
        out["overlap"] = sorted(set(local) & remote_files)[:20]
        if out["overlap"]:
            out["blockers"].append("내가 아직 커밋하지 않은 파일을 원격도 바꿨습니다: " + ", ".join(out["overlap"][:5]) + ". 먼저 내 변경을 커밋하거나 복원 지점을 만든 뒤 정리하세요.")
        if state == "behind":
            out["can_update"], out["update_mode"] = not out["blockers"], "ff"
        else:
            if tracked_dirty:
                out["blockers"].append("커밋하지 않은 수정이 있어 합칠 수 없습니다. 먼저 커밋하거나 되돌리세요.")
            mc = _merge_check(p)
            out["merge"] = mc
            if mc["clean"] is False:
                out["blockers"].append("합치면 충돌이 납니다: " + ", ".join(mc["files"][:5]) + ". 이 도구로는 합치지 않습니다(브랜치를 나눠 따로 두거나 터미널에서 해결).")
            elif mc["clean"] is None:
                out["blockers"].append("이 컴퓨터의 git 이 오래되어 충돌 여부를 미리 확인할 수 없습니다(2.38 이상 필요). 합치지 않습니다.")
            out["can_update"], out["update_mode"] = not out["blockers"], "merge"
    return out


def incoming(path, limit: int = LOG_LIMIT) -> list[dict]:
    """Commits on the upstream that this checkout does not have, with a guess of which tool made them."""
    p, info = _ready(path)
    if not info.get("upstream"):
        return []
    return _log(p, "HEAD..@{u}", limit)


def _log(p: Path, rng: str, limit: int) -> list[dict]:
    raw = _out(["log", f"-{int(limit)}", "--format=%h%x1f%an%x1f%ae%x1f%at%x1f%s%x1f%b%x1e", rng], p, 15.0) or ""
    rows = []
    for rec in raw.split("\x1e"):
        parts = rec.strip("\n").split("\x1f")
        if len(parts) < 6 or not parts[0].strip():
            continue
        h, an, ae, at, subj, body = parts[0].strip(), *parts[1:5], parts[5]
        rows.append({"hash": h, "author": an, "time": int(at) if at.isdigit() else 0, "subject": subj[:120], "source": guess_source(an, ae, body)})
    return rows


# ----------------------------------------------------------------------------------------------- restore points
def _points_file(p: Path) -> Path:
    return _state_dir(p) / "restore.json"


def _slug(label: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", (label or "").lower()).strip("-")[:30]
    return s or "point"


def _too_big(p: Path, info: dict) -> str:
    """Reason string when the uncommitted new files are too many or too large to snapshot, else ''."""
    if not info.get("untracked"):
        return ""
    files = [f for f in (_out(["ls-files", "--others", "--exclude-standard"], p, 15.0) or "").splitlines() if f]
    if len(files) > SNAP_MAX_FILES:
        return f"커밋하지 않은 새 파일이 {len(files)}개로 너무 많아 보관본을 만들지 않았습니다"
    total = 0
    for f in files:
        try:
            total += (p / f).stat().st_size
        except OSError:
            continue
        if total > SNAP_MAX_BYTES:
            return "커밋하지 않은 새 파일이 너무 커서(60MB 초과) 보관본을 만들지 않았습니다"
    return ""


def make_point(p: Path, label: str, auto: bool, info: Optional[dict] = None) -> dict:
    """Record the project as it is now: HEAD (kept alive by a ref) and, when there is uncommitted work, a snapshot of it."""
    info = info or gitwatch.inspect(p)
    head = (_out(["rev-parse", "HEAD"], p) or "").strip()
    if not head:
        raise SyncError(400, "복원 지점을 만들 커밋이 없습니다.")
    meta = _read_json(_points_file(p), {})
    now = int(time.time())
    pid = f"{now}-{_slug(label)}"
    n = 1
    while pid in meta:
        n += 1
        pid = f"{now}-{_slug(label)}-{n}"[:52]
    snap, dirty, skipped = "", 0, ""
    if info.get("changed", 0) + info.get("untracked", 0):
        skipped = _too_big(p, info)
        if not skipped:
            try:
                snap, files = gitops.snapshot_worktree(p)
                dirty = len(files)
            except gitops.GitError:
                snap, skipped = "", "보관본을 만들지 못했습니다"
    if _run(["update-ref", REF_PREFIX + pid, head], p).returncode != 0:
        raise SyncError(500, "복원 지점을 기록하지 못했습니다.")
    if snap:
        _run(["update-ref", REF_PREFIX + pid + "-wt", snap], p)
    meta[pid] = {"id": pid, "label": (label or "")[:80], "at": now, "branch": info.get("branch") or "", "head": head, "snap": snap, "dirty_files": dirty, "auto": bool(auto), "snap_skipped": skipped}
    autos = sorted((m for m in meta.values() if m.get("auto")), key=lambda m: m["at"])
    for old in autos[:-KEEP_AUTO]:
        _run(["update-ref", "-d", REF_PREFIX + old["id"]], p)
        _run(["update-ref", "-d", REF_PREFIX + old["id"] + "-wt"], p)
        meta.pop(old["id"], None)
    _write_json(_points_file(p), meta)
    return meta[pid]


def restore_points(path, checked: bool = False) -> list[dict]:
    p = Path(path) if checked else _ready(path)[0]
    meta = _read_json(_points_file(p), {})
    rows = []
    for m in sorted(meta.values(), key=lambda x: -x["at"]):
        if _run(["rev-parse", "--verify", "-q", REF_PREFIX + m["id"]], p).returncode != 0:
            continue
        subj = (_out(["log", "-1", "--format=%s", m["head"]], p) or "").strip()[:100]
        rows.append({**m, "short": m["head"][:7], "subject": subj, "has_snapshot": bool(m.get("snap"))})
    return rows


def restore_create(path, label: str) -> dict:
    p, info = _ready(path)
    label = (label or "").strip()
    if len(label) > 80 or re.search(r"[\x00-\x1f]", label):
        raise SyncError(400, "이름은 80자 이하의 한 줄로 입력하세요.")
    pt = make_point(p, label or "수동 복원 지점", auto=False, info=info)
    extra = f" 커밋하지 않은 파일 {pt['dirty_files']}개도 함께 보관했습니다." if pt["dirty_files"] else ""
    return {"ok": True, "point": pt, "message": f"복원 지점 '{pt['label']}'을 만들었습니다(커밋 {pt['head'][:7]}).{extra}"}


def restore_to(path, point_id: str, mode: str = "branch", target: str = "commit", confirm: bool = False) -> dict:
    """Go back to a restore point.
    mode=branch: a new branch at that point, then switch to it (nothing is lost; your current branch stays where it is).
    mode=reset:  move the current branch back to that commit. A new restore point of 'now' is made first, so this can be undone.
    target=working (branch mode only): the snapshot of the uncommitted work that was stored with the point."""
    if confirm is not True:
        raise SyncError(400, "확인 없이는 되돌리지 않습니다.")
    p, info = _ready(path)
    if not ID_RE.match(point_id or ""):
        raise SyncError(400, "복원 지점 번호가 올바르지 않습니다.")
    meta = _read_json(_points_file(p), {})
    pt = meta.get(point_id)
    if not pt:
        raise SyncError(404, "그 복원 지점을 찾을 수 없습니다.")
    if mode not in ("branch", "reset") or target not in ("commit", "working"):
        raise SyncError(400, "되돌리는 방식이 올바르지 않습니다.")
    commit = pt["snap"] if target == "working" else pt["head"]
    if target == "working" and (not pt.get("snap") or mode != "branch"):
        raise SyncError(400, "커밋하지 않은 작업의 보관본은 '새 브랜치로 보기'로만 되살릴 수 있고, 이 지점에는 보관본이 있어야 합니다.")
    if _run(["cat-file", "-e", commit + "^{commit}"], p).returncode != 0:
        raise SyncError(410, "그 커밋이 저장소에서 사라졌습니다(정리됨).")
    if info.get("conflicts"):
        raise SyncError(409, "충돌 중인 파일이 있어 되돌릴 수 없습니다.")
    if info.get("detached"):
        raise SyncError(409, "특정 커밋을 보고 있는 상태(detached HEAD)입니다. 브랜치로 돌아간 뒤 하세요.")
    if mode == "branch":
        if info.get("changed", 0):
            raise SyncError(409, "커밋하지 않은 수정이 있어 브랜치를 바꿀 수 없습니다. 먼저 복원 지점을 만들고 커밋하거나 되돌리세요.")
        name = f"restore/{point_id}" + ("-wt" if target == "working" else "")
        quiet = _quiet(p, info)
        before = make_point(p, "되돌리기 전", auto=True, info=info)
        if _run(["checkout", "-b", name, commit], p, 30.0).returncode != 0:
            raise SyncError(409, f"새 브랜치 {name} 로 이동하지 못했습니다(같은 이름이 있거나 파일이 겹칩니다).")
        _own_done(p, quiet)
        return {"ok": True, "branch": name, "before": before["id"], "message": f"'{pt['label'] or point_id}' 시점의 새 브랜치 {name} 로 이동했습니다. 원래 브랜치 {info.get('branch')} 는 그대로입니다(되돌리기 전 상태도 복원 지점으로 보관)."}
    quiet = _quiet(p, info)
    before = make_point(p, "되돌리기 전", auto=True, info=info)
    if info.get("changed", 0) and not before.get("snap"):
        raise SyncError(409, "커밋하지 않은 수정이 있는데 보관본을 만들 수 없어 되돌리지 않습니다(" + (before.get("snap_skipped") or "이유 불명") + "). 먼저 커밋하세요.")
    proc = _run(["reset", "--hard", commit], p, 30.0)
    if proc.returncode != 0:
        raise _fail(proc, "되돌리지 못했습니다")
    _own_done(p, quiet)
    return {"ok": True, "before": before["id"], "message": f"브랜치 {info.get('branch')} 를 {commit[:7]} 시점으로 되돌렸습니다. 방금 전 상태는 복원 지점 '되돌리기 전'에 보관돼 있어 다시 돌아올 수 있습니다."}


# ----------------------------------------------------------------------------------------------- update (sync)
def update(path, mode: str = "", confirm: bool = False) -> dict:
    """Bring the checkout up to date with its upstream: fast-forward, or a proven conflict-free merge."""
    if confirm is not True:
        raise SyncError(400, "확인 없이는 합치지 않습니다. 미리보기를 확인한 뒤 누르세요.")
    p, info = _ready(path)
    st = status(p)
    if st["blockers"]:
        raise SyncError(409, st["blockers"][0])
    if st["state"] not in ("behind", "diverged") or not st["can_update"]:
        raise SyncError(409, "지금은 받아서 합칠 것이 없습니다." if st["state"] in ("synced", "ahead") else "지금 상태에서는 자동으로 맞출 수 없습니다: " + st["advice"])
    if mode and mode != st["update_mode"]:
        raise SyncError(409, "상태가 그 사이에 바뀌었습니다. 화면을 새로 고쳐서 다시 확인하세요.")
    old = st["head"]
    quiet = _quiet(p, info)
    before = make_point(p, "받기 전", auto=True, info=info)
    if st["update_mode"] == "ff":
        proc = _run(["merge", "--ff-only", "@{u}"], p, UPDATE_TIMEOUT)
        if proc.returncode != 0:
            raise _fail(proc, "빨리감기로 맞추지 못했습니다")
        how = "빨리감기(내 커밋은 그대로)"
    else:
        proc = _run(["-c", "user.name=Solomon", "-c", "user.email=solomon@localhost", "merge", "--no-edit", "-m", f"Solomon: {st['upstream']} 합치기", "@{u}"], p, UPDATE_TIMEOUT)
        if proc.returncode != 0:
            _run(["merge", "--abort"], p, 15.0)
            raise _fail(proc, "합치지 못해 원래대로 되돌렸습니다")
        how = "합치기(합침 커밋 1개 생성)"
    new = (_out(["rev-parse", "HEAD"], p) or "").strip()
    _own_done(p, quiet)
    n = (_out(["rev-list", "--count", f"{old}..{new}"], p) or "").strip()
    return {"ok": True, "old": old[:7], "new": new[:7], "before": before["id"], "mode": st["update_mode"],
            "message": f"{how}로 {old[:7]} → {new[:7]} 맞췄습니다({n or '?'}개 커밋 반영). 문제가 있으면 복원 지점 '받기 전'으로 돌아갈 수 있습니다."}


# ----------------------------------------------------------------------------------------------- branches
def _track(text: str) -> tuple[int, int, bool]:
    gone = "gone" in text
    a = re.search(r"ahead (\d+)", text)
    b = re.search(r"behind (\d+)", text)
    return (int(a.group(1)) if a else 0, int(b.group(1)) if b else 0, gone)


def branches(path, info: Optional[dict] = None) -> dict:
    p, info = (Path(path), info) if info is not None else _ready(path)
    fmt = "%(refname)%1f%(refname:short)%1f%(objectname:short)%1f%(upstream:short)%1f%(upstream:track)%1f%(committerdate:unix)%1f%(authorname)%1f%(subject)%1f%(HEAD)"
    raw = _out(["for-each-ref", f"--format={fmt}", "refs/heads", "refs/remotes"], p, 15.0) or ""
    local, remote = [], []
    for line in raw.splitlines():
        f = line.split("\x1f")
        if len(f) < 9:
            continue
        ref, short, head, up, track, ts, au, subj, cur = f[:9]
        if ref.startswith("refs/remotes/"):
            if short.endswith("/HEAD") or "/" not in short:
                continue
            remote.append({"name": short, "kind": "remote", "head": head, "time": int(ts) if ts.isdigit() else 0, "author": au, "subject": subj[:100]})
        else:
            a, b, gone = _track(track)
            local.append({"name": short, "kind": "local", "auto": short.startswith("solomon/"), "current": cur.strip() == "*", "head": head, "upstream": up, "ahead": a, "behind": b, "gone": gone,
                          "time": int(ts) if ts.isdigit() else 0, "author": au, "subject": subj[:100]})
    have = {b["name"] for b in local}
    remote_only = [r for r in remote if r["name"].split("/", 1)[1] not in have]
    local.sort(key=lambda b: (not b["current"], -b["time"]))
    remote_only.sort(key=lambda b: -b["time"])
    return {"current": info.get("branch") if not info.get("detached") else "", "detached": bool(info.get("detached")), "local": local, "remote_only": remote_only[:30]}


def branch_create(path, name: str, from_ref: str = "", switch: bool = False) -> dict:
    p, info = _ready(path)
    name, from_ref = (name or "").strip(), (from_ref or "").strip()
    if not valid_branch_name(name):
        raise SyncError(400, "브랜치 이름은 영문·숫자로 시작하고 영문·숫자·점·밑줄·하이픈·슬래시만, 80자 이하로 쓰세요(예: gpt/login-fix).")
    if from_ref and (from_ref.startswith("-") or not re.match(r"^[A-Za-z0-9._/@~^-]{1,100}$", from_ref)):
        raise SyncError(400, "기준 위치(브랜치나 커밋)가 올바르지 않습니다.")
    if _run(["rev-parse", "--verify", "-q", f"refs/heads/{name}"], p).returncode == 0:
        raise SyncError(409, "같은 이름의 브랜치가 이미 있습니다.")
    if switch and info.get("changed", 0):
        raise SyncError(409, "커밋하지 않은 수정이 있어 만든 뒤 이동할 수 없습니다. 이동 없이 만들거나, 먼저 커밋하세요.")
    base = from_ref or "HEAD"
    if _run(["rev-parse", "--verify", "-q", base + "^{commit}"], p).returncode != 0:
        raise SyncError(404, "기준 위치를 찾을 수 없습니다.")
    proc = _run(["branch", name, base], p)
    if proc.returncode != 0:
        raise _fail(proc, "브랜치를 만들지 못했습니다")
    msg = f"브랜치 {name} 를 만들었습니다({(from_ref or '지금 위치')} 에서 갈라짐)."
    if switch:
        res = branch_switch(p, name, True)
        msg += " " + res["message"]
    return {"ok": True, "branch": name, "message": msg}


def branch_switch(path, name: str, confirm: bool = False) -> dict:
    if confirm is not True:
        raise SyncError(400, "확인 없이는 브랜치를 바꾸지 않습니다.")
    p, info = _ready(path)
    name = (name or "").strip()
    if not valid_branch_name(name.split("/", 1)[1] if name.startswith("origin/") else name):
        raise SyncError(400, "브랜치 이름이 올바르지 않습니다.")
    if info.get("conflicts"):
        raise SyncError(409, "충돌 중인 파일이 있어 브랜치를 바꿀 수 없습니다.")
    if info.get("changed", 0):
        raise SyncError(409, "커밋하지 않은 수정이 있어 브랜치를 바꿀 수 없습니다. 먼저 커밋하거나 복원 지점을 만든 뒤 되돌리세요.")
    local = _run(["rev-parse", "--verify", "-q", f"refs/heads/{name}"], p).returncode == 0
    remote_ref = ""
    if not local:
        for r in (branches(p)["remote_only"]):
            if r["name"] == name or r["name"].split("/", 1)[1] == name:
                remote_ref = r["name"]
        if not remote_ref:
            raise SyncError(404, "그런 브랜치가 없습니다.")
    quiet = _quiet(p, info)
    before = make_point(p, f"{info.get('branch') or 'HEAD'} 에서 이동 전", auto=True, info=info)
    if local:
        proc = _run(["checkout", name], p, 30.0)
        target = name
    else:
        target = remote_ref.split("/", 1)[1]
        proc = _run(["checkout", "--track", "-b", target, remote_ref], p, 30.0)
    if proc.returncode != 0:
        raise _fail(proc, "브랜치를 바꾸지 못했습니다")
    _own_done(p, quiet)
    return {"ok": True, "branch": target, "before": before["id"], "message": f"브랜치 {target} 로 이동했습니다(이동 전 상태는 복원 지점으로 보관)."}


# ----------------------------------------------------------------------------------------------- external changes
def _seen_file(p: Path) -> Path:
    return _state_dir(p) / "seen.json"


def mark_seen(path) -> dict:
    """Remember the project's present state as 'known to Solomon' (called after Solomon's own changes and by the user's '확인함')."""
    p = Path(path)
    info = gitwatch.inspect(p)
    if info.get("state") != "ready":
        raise SyncError(400, "커밋이 있는 git 저장소가 아닙니다.")
    rec = {"head": info.get("head"), "branch": info.get("branch"), "fingerprint": info.get("fingerprint"), "at": int(time.time()),
           "dirty": int(info.get("changed", 0)) + int(info.get("untracked", 0))}
    _write_json(_seen_file(p), rec)
    return rec


def external_changes(path, info: Optional[dict] = None, init: bool = True) -> dict:
    """What changed since Solomon last looked: new commits (with the tool that probably made them), branch switch, edited files."""
    p = Path(path)
    info = info or gitwatch.inspect(p)
    if info.get("state") != "ready":
        return {"known": False, "changed": False}
    seen = _read_json(_seen_file(p), None)
    if not seen:
        if init:
            mark_seen(p)
        return {"known": False, "changed": False, "message": "이 프로젝트의 기준 상태를 지금 기록했습니다. 이후 밖에서 바뀌면 여기에 알려 드립니다."}
    out = {"known": True, "since": seen.get("at"), "commits": [], "new_commits": 0, "branch_from": "", "branch_to": "", "history_rewritten": False, "files_changed": False}
    head = info.get("head")
    if head and seen.get("head") and head != seen["head"]:
        if _run(["merge-base", "--is-ancestor", seen["head"], head], p).returncode == 0:
            out["commits"] = _log(p, f"{seen['head']}..{head}", LOG_LIMIT)
            n = (_out(["rev-list", "--count", f"{seen['head']}..{head}"], p) or "").strip()
            out["new_commits"] = int(n) if n.isdigit() else len(out["commits"])
        else:
            out["history_rewritten"] = True
    if seen.get("branch") and info.get("branch") and seen["branch"] != info["branch"]:
        out["branch_from"], out["branch_to"] = seen["branch"], info["branch"]
    now_dirty = int(info.get("changed", 0)) + int(info.get("untracked", 0))
    out["files_changed"] = (info.get("fingerprint") or None) != (seen.get("fingerprint") or None) and (now_dirty or seen.get("dirty"))
    out["dirty_now"] = now_dirty
    out["sources"] = sorted({c["source"] for c in out["commits"]})
    out["changed"] = bool(out["new_commits"] or out["history_rewritten"] or out["branch_to"] or out["files_changed"])
    return out


def _quiet(p: Path, info: dict) -> bool:
    """True when nothing from outside is waiting to be noticed, so Solomon's own change may update the 'seen' baseline."""
    return not external_changes(p, info, init=False).get("changed")


def _own_done(p: Path, quiet: bool) -> None:
    """After Solomon's own change: refresh the baseline only if there was nothing unnoticed (never hide someone else's edits)."""
    if quiet:
        mark_seen(p)


def external_brief(info: dict) -> Optional[dict]:
    """Cheap, write-free version for the overview cards: only says *whether* something changed since last seen."""
    if info.get("state") != "ready" or not info.get("git_dir"):
        return None
    seen = _read_json(Path(info["git_dir"]) / "solomon" / "seen.json", None)
    if not seen:
        return None
    moved = bool(info.get("head") and seen.get("head") and info["head"] != seen["head"])
    branch = bool(seen.get("branch") and info.get("branch") and seen["branch"] != info["branch"])
    files = (info.get("fingerprint") or None) != (seen.get("fingerprint") or None)
    return {"changed": moved or branch or bool(files), "commits": moved, "branch": branch, "files": bool(files), "since": seen.get("at")}


# ----------------------------------------------------------------------------------------------- one call for the panel
def overview(path) -> dict:
    p, info = _ready(path)
    st = status(p, info)
    return {"status": st, "incoming": _log(p, "HEAD..@{u}", LOG_LIMIT) if st["state"] in ("behind", "diverged") else [], "external": external_changes(p, info),
            "points": restore_points(p, checked=True)[:15], "branches": branches(p, info)}
