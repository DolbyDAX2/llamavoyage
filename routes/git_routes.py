"""Git source-control API (Feature 1) — additive, admin-only.

Follows the factory convention of ``routes/project_routes.py``:
``setup_git_routes()`` builds and returns an ``APIRouter``; nothing is
registered at import time (wiring into ``app.py`` is done elsewhere).

Endpoints (all admin-only, all paths validated):

    GET  /api/git/repos                         → discovered repos
    GET  /api/git/status?repo=…                 → branch / ahead / behind / file lists
    GET  /api/git/diff?repo=…&path=…&staged=…   → unified diff text (capped 200KB)
    GET  /api/git/log?repo=…&limit=20           → recent commits (limit clamped 1–50)
    POST /api/git/stage                         → {repo, paths}
    POST /api/git/unstage                       → {repo, paths}
    POST /api/git/commit                        → {repo, message}
    POST /api/git/pull                          → {repo}  (--ff-only, 30s)
    POST /api/git/push                          → {repo}       (30s)

Security model:
- Every endpoint calls ``require_admin(request)`` (core.middleware) first.
- ``repo``/path inputs are rejected when they contain null bytes or ``..``
  segments, are resolved with ``os.path.realpath`` (collapsing symlinks), and
  must live under an allowed root: ``/app``, ``/DATA/AppData``, the process
  cwd, or any ``project_profiles.cwd`` linked to a project.
- All git invocations go through ``subprocess.run([...], shell=False,
  capture_output=True, text=True, timeout=…)`` — never ``shell=True``.
"""
import logging
import os
import re
import subprocess
from typing import List, Tuple

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel

from core.middleware import require_admin

logger = logging.getLogger(__name__)

_GIT_TIMEOUT = 15          # seconds for local git operations
_NET_TIMEOUT = 30          # seconds for pull/push
_DIFF_MAX_BYTES = 200 * 1024
_MAX_DISCOVERED_REPOS = 50
_MAX_DEPTH = 2             # repo discovery depth below each allowed root
_MAX_MESSAGE_LEN = 4000

# Directories never descended into during repo discovery.
_SKIP_DIRS = {
    "node_modules", "venv", ".venv", "__pycache__", ".pytest_cache",
    ".mypy_cache", ".tox", ".git",
}


# ── git plumbing ──

def _run_git(repo: str, args: List[str], timeout: int = _GIT_TIMEOUT) -> subprocess.CompletedProcess:
    """Run git inside ``repo`` with no shell and a hard timeout."""
    env = dict(os.environ)
    env.setdefault("GIT_TERMINAL_PROMPT", "0")  # never block on credential prompts
    try:
        return subprocess.run(
            ["git", "-C", repo, *args],
            shell=False,
            capture_output=True,
            text=True,
            timeout=timeout,
            env=env,
            cwd=repo,
        )
    except subprocess.TimeoutExpired:
        raise HTTPException(504, f"git {args[0]} timed out after {timeout}s")
    except FileNotFoundError:
        raise HTTPException(500, "git executable not found on the server")
    except OSError as exc:
        raise HTTPException(500, f"could not run git: {exc}")


def _short_error(proc: subprocess.CompletedProcess, fallback: str = "git command failed") -> str:
    text = (proc.stderr or proc.stdout or "").strip()
    if not text:
        return fallback
    first = text.splitlines()[0].strip()
    return first[:300]


def _parse_branch_line(line: str) -> Tuple[str, int, int]:
    """Parse a ``## …`` porcelain header into (branch, ahead, behind)."""
    s = line[3:].strip() if line.startswith("## ") else line.strip()
    ahead = behind = 0
    m = re.search(r"\[ahead (?P<a>\d+)(?:, behind (?P<b>\d+))?\]", s)
    if m:
        ahead = int(m.group("a"))
        behind = int(m.group("b") or 0)
        s = (s[:m.start()] + s[m.end():]).strip()
    s = s.split("...")[0].strip()
    if s == "HEAD (no branch)":
        return "", ahead, behind
    if s.startswith("No commits yet on "):
        return s[len("No commits yet on "):].strip(), ahead, behind
    return s, ahead, behind


def _parse_porcelain(stdout: str) -> Tuple[List[str], List[str], List[str]]:
    """Split ``git status --porcelain`` entries into (staged, unstaged, untracked)."""
    staged: List[str] = []
    unstaged: List[str] = []
    untracked: List[str] = []
    for line in stdout.splitlines():
        if not line or line.startswith("## ") or line.startswith("#"):
            continue
        if len(line) < 4:  # "XY " minimum; tolerate short lines defensively
            continue
        x, y = line[0], line[1]
        path = line[3:]
        if x in "RC" and " -> " in path:  # rename/copy: keep the new path
            path = path.split(" -> ", 1)[1]
        if x == "?" and y == "?":
            untracked.append(path)
            continue
        if x != " ":
            staged.append(path)
        if y != " ":
            unstaged.append(path)
    return staged, unstaged, untracked


def _status_payload(repo: str) -> dict:
    """Full status snapshot for one repository."""
    proc = _run_git(repo, ["status", "--porcelain=v1", "-b"])
    if proc.returncode != 0:
        raise HTTPException(400, _short_error(proc, "not a git repository"))
    branch, ahead, behind = "", 0, 0
    staged: List[str] = []
    unstaged: List[str] = []
    untracked: List[str] = []
    for line in proc.stdout.splitlines():
        if line.startswith("## "):
            branch, ahead, behind = _parse_branch_line(line)
            continue
        s, u, un = _parse_porcelain(line)
        staged.extend(s)
        unstaged.extend(u)
        untracked.extend(un)
    return {
        "repo": repo,
        "branch": branch,
        "ahead": ahead,
        "behind": behind,
        "staged": staged,
        "unstaged": unstaged,
        "untracked": untracked,
    }


# ── path safety ──

def _reject_unsafe(raw, what: str = "path") -> str:
    """Reject null bytes / empty strings / '..' segments; return cleaned text."""
    if not isinstance(raw, str) or "\0" in raw:
        raise HTTPException(400, f"Invalid {what}")
    cleaned = raw.strip()
    if not cleaned:
        raise HTTPException(400, f"{what.capitalize()} must not be empty")
    if ".." in re.split(r"[\\/]+", cleaned):
        raise HTTPException(400, f"{what.capitalize()} must not contain '..' segments")
    return cleaned


def _project_cwds() -> List[str]:
    """cwd values linked to projects via ``project_profiles`` (best effort).

    Imported lazily and guarded: a missing table/DB must never break the git
    API, and this module stays importable without the full application stack.
    """
    try:
        from sqlalchemy import text

        from core.database import SessionLocal
        db = SessionLocal()
        try:
            rows = db.execute(text(
                "SELECT DISTINCT cwd FROM project_profiles "
                "WHERE cwd IS NOT NULL AND cwd <> ''"
            )).fetchall()
            return [str(r[0]) for r in rows]
        finally:
            db.close()
    except Exception:
        return []


def _allowed_roots() -> List[str]:
    roots: List[str] = []
    for base in ("/app", "/DATA/AppData"):
        rp = os.path.realpath(base)
        if os.path.isdir(rp) and rp not in roots:
            roots.append(rp)
    cwd = os.path.realpath(os.getcwd())
    if cwd not in roots:
        roots.append(cwd)
    for extra in _project_cwds():
        if not extra.startswith("/"):
            continue
        rp = os.path.realpath(extra)
        if os.path.isdir(rp) and rp not in roots:
            roots.append(rp)
    return roots


def _resolve_repo(raw: str) -> str:
    """Validate + resolve a repo path; must sit under an allowed root."""
    cleaned = _reject_unsafe(raw, "repo path")
    real = os.path.realpath(cleaned)
    if not os.path.isdir(real):
        raise HTTPException(400, "Repository path is not a directory")
    for root in _allowed_roots():
        if real == root or real.startswith(root + os.sep):
            return real
    raise HTTPException(403, "Repository path is outside the allowed roots")


def _resolve_rel_paths(paths) -> List[str]:
    """Validate repo-relative paths; default to the whole tree ('.')."""
    out: List[str] = []
    for raw in paths or []:
        cleaned = _reject_unsafe(str(raw), "path")
        if os.path.isabs(cleaned):
            raise HTTPException(400, "Paths must be relative to the repository")
        out.append(cleaned)
    return out or ["."]


# ── repo discovery ──

def _has_git_dir(path: str) -> bool:
    dotgit = os.path.join(path, ".git")
    return os.path.isdir(dotgit) or os.path.isfile(dotgit)  # file = worktree/submodule


def _repo_entry(real: str) -> dict:
    name = os.path.basename(real.rstrip(os.sep)) or real
    branch = ""
    dirty = False
    try:
        payload = _status_payload(real)
        branch = payload["branch"]
        dirty = bool(payload["staged"] or payload["unstaged"] or payload["untracked"])
    except HTTPException:
        pass  # broken/partial repo — still list it, quietly
    except Exception:
        logger.debug("git status failed for %s", real, exc_info=True)
    return {"path": real, "name": name, "branch": branch, "dirty": dirty}


def _scan_root(root: str, seen: set, limit: int) -> List[dict]:
    """BFS for repos under ``root`` (max depth ``_MAX_DEPTH``), never inside repos."""
    repos: List[dict] = []
    queue = [(root, 0)]
    while queue and len(repos) < limit:
        path, depth = queue.pop(0)
        try:
            if _has_git_dir(path):
                real = os.path.realpath(path)
                if real not in seen:
                    seen.add(real)
                    repos.append(_repo_entry(real))
                continue  # do not descend into a repository
            if depth >= _MAX_DEPTH:
                continue
            with os.scandir(path) as it:
                for entry in it:
                    if len(repos) >= limit:
                        break
                    try:
                        if not entry.is_dir(follow_symlinks=False):
                            continue
                        name = entry.name
                        if name in _SKIP_DIRS or name.startswith("."):
                            continue
                        queue.append((entry.path, depth + 1))
                    except OSError:
                        continue
        except OSError:
            continue  # unreadable directory — skip silently
    return repos


# ── request bodies ──

class RepoBody(BaseModel):
    repo: str


class PathsBody(BaseModel):
    repo: str
    paths: List[str] = []


class CommitBody(BaseModel):
    repo: str
    message: str


# ── router factory ──

def setup_git_routes() -> APIRouter:
    router = APIRouter(prefix="/api/git", tags=["git"])

    @router.get("/repos")
    def list_repos(request: Request):
        require_admin(request)
        seen: set = set()
        repos: List[dict] = []
        for root in _allowed_roots():
            if len(repos) >= _MAX_DISCOVERED_REPOS:
                break
            repos.extend(_scan_root(root, seen, _MAX_DISCOVERED_REPOS - len(repos)))
        return {"repos": repos}

    @router.get("/status")
    def repo_status(request: Request, repo: str = Query(...)):
        require_admin(request)
        real = _resolve_repo(repo)
        return _status_payload(real)

    @router.get("/diff")
    def repo_diff(
        request: Request,
        repo: str = Query(...),
        path: str = Query(default=""),
        staged: bool = Query(default=False),
    ):
        require_admin(request)
        real = _resolve_repo(repo)
        args = ["diff", "--no-color", "--no-ext-diff"]
        if staged:
            args.append("--cached")
        if path:
            cleaned = _reject_unsafe(path, "diff path")
            if os.path.isabs(cleaned):
                raise HTTPException(400, "Diff path must be relative to the repository")
            args.extend(["--", cleaned])
        proc = _run_git(real, args)
        if proc.returncode != 0:
            raise HTTPException(400, _short_error(proc, "git diff failed"))
        data = (proc.stdout or "").encode("utf-8", "replace")
        if len(data) > _DIFF_MAX_BYTES:
            data = data[:_DIFF_MAX_BYTES]
            return {"diff": data.decode("utf-8", "ignore") + "\n… (diff truncated at 200KB)"}
        return {"diff": data.decode("utf-8", "ignore")}

    @router.get("/log")
    def repo_log(
        request: Request,
        repo: str = Query(...),
        limit: int = Query(default=20),
    ):
        require_admin(request)
        real = _resolve_repo(repo)
        limit = max(1, min(50, limit))
        proc = _run_git(real, [
            "log", f"--max-count={limit}",
            "--pretty=format:%H%x1f%h%x1f%an%x1f%aI%x1f%s",
        ])
        if proc.returncode != 0:
            # A repo with no commits yet is a valid (empty) state, not an error.
            if "does not have any commits" in (proc.stderr or ""):
                return {"commits": []}
            raise HTTPException(400, _short_error(proc, "git log failed"))
        commits: List[dict] = []
        for line in (proc.stdout or "").splitlines():
            if not line.strip():
                continue
            parts = line.split("\x1f")
            if len(parts) < 5:
                continue
            commits.append({
                "hash": parts[0],
                "short": parts[1],
                "author": parts[2],
                "date": parts[3],
                "subject": parts[4],
            })
        return {"commits": commits}

    @router.post("/stage")
    def stage_files(request: Request, body: PathsBody):
        require_admin(request)
        real = _resolve_repo(body.repo)
        paths = _resolve_rel_paths(body.paths)
        proc = _run_git(real, ["add", "--", *paths])
        if proc.returncode != 0:
            raise HTTPException(400, _short_error(proc, "git add failed"))
        return {"ok": True}

    @router.post("/unstage")
    def unstage_files(request: Request, body: PathsBody):
        require_admin(request)
        real = _resolve_repo(body.repo)
        paths = _resolve_rel_paths(body.paths)
        proc = _run_git(real, ["reset", "HEAD", "--", *paths])
        if proc.returncode != 0:
            raise HTTPException(400, _short_error(proc, "git reset failed"))
        return {"ok": True}

    @router.post("/commit")
    def commit_files(request: Request, body: CommitBody):
        require_admin(request)
        real = _resolve_repo(body.repo)
        message = (body.message or "").strip()
        if not message:
            raise HTTPException(400, "Commit message must not be empty")
        if len(message) > _MAX_MESSAGE_LEN:
            raise HTTPException(400, f"Commit message must be at most {_MAX_MESSAGE_LEN} characters")
        proc = _run_git(real, ["commit", "-m", message])
        if proc.returncode != 0:
            raise HTTPException(400, _short_error(proc, "git commit failed"))
        return {"ok": True, "output": (proc.stdout or "").strip()[:500]}

    @router.post("/pull")
    def pull_repo(request: Request, body: RepoBody):
        require_admin(request)
        real = _resolve_repo(body.repo)
        proc = _run_git(real, ["pull", "--ff-only"], timeout=_NET_TIMEOUT)
        if proc.returncode != 0:
            raise HTTPException(400, _short_error(proc, "git pull failed"))
        return {"ok": True, "output": ((proc.stdout or "").strip() or (proc.stderr or "").strip())[:500]}

    @router.post("/push")
    def push_repo(request: Request, body: RepoBody):
        require_admin(request)
        real = _resolve_repo(body.repo)
        proc = _run_git(real, ["push"], timeout=_NET_TIMEOUT)
        if proc.returncode != 0:
            raise HTTPException(400, _short_error(proc, "git push failed"))
        return {"ok": True, "output": ((proc.stdout or "").strip() or (proc.stderr or "").strip())[:500]}

    return router