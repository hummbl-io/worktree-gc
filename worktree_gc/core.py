"""Inspect linked Git worktrees. Only --fix may remove eligible worktrees."""

from __future__ import annotations

import argparse
import json
import os
import re
import stat
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

RESERVED_BRANCHES = {"", "?", "HEAD", "main", "master"}
SKIP_DIRS = {".git", "node_modules", ".venv", "venv", "__pycache__"}
_GIT_ENV_OVERRIDES = frozenset(
    {
        "GIT_DIR",
        "GIT_WORK_TREE",
        "GIT_COMMON_DIR",
        "GIT_INDEX_FILE",
        "GIT_OBJECT_DIRECTORY",
        "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    }
)


@dataclass
class Worktree:
    path: Path
    branch: str
    clean: bool
    merged: bool
    open_pr: bool
    head: str = ""
    locked: bool = False
    default_branch: bool = False
    primary: bool = False

    @property
    def classification(self) -> str:
        if self.primary or self.locked or self.default_branch:
            return "protected"
        return decide(self.branch, self.clean, self.merged, self.open_pr)


def decide(branch: str, clean: bool, merged: bool, open_pr: bool) -> str:
    if not clean:
        return "dirty"
    if branch in RESERVED_BRANCHES:
        return "protected"
    if not merged:
        return "unmerged"
    if open_pr:
        return "protected"
    return "reclaimable"


def _git(args: list[str], cwd: Path, timeout: int = 30) -> tuple[int, str]:
    env = {k: v for k, v in os.environ.items() if k not in _GIT_ENV_OVERRIDES}
    try:
        p = subprocess.run(
            ["git", *args],
            cwd=cwd,
            env=env,
            capture_output=True,
            check=False,
            timeout=timeout,
        )
        return p.returncode, p.stdout.decode("utf-8").rstrip("\n")
    except (OSError, UnicodeError, subprocess.SubprocessError):
        return -1, ""


def _merge_status(path: Path, head: str, branch: str) -> tuple[bool, bool] | None:
    """Use the local origin default, falling back to origin/main only if absent."""
    rc, refs = _git(
        [
            "for-each-ref",
            "--format=%(refname) %(objectname) %(symref)",
            "refs/remotes/origin/HEAD",
            "refs/remotes/origin/main",
        ],
        path,
    )
    if rc != 0:
        return None
    tips = {}
    for line in refs.splitlines():
        parts = line.split(" ", 2)
        if len(parts) != 3:
            return None
        name, target, symbolic = parts
        tips[name] = (target, symbolic)
    upstream = tips.get("refs/remotes/origin/HEAD") or tips.get(
        "refs/remotes/origin/main"
    )
    if not upstream:
        return False, False
    target, symbolic = upstream
    rc, _ = _git(["merge-base", "--is-ancestor", head, target], path)
    if rc not in (0, 1):
        return None
    return rc == 0, symbolic == f"refs/remotes/origin/{branch}"


def inspect(path: Path) -> Worktree | None:
    """Require Git's linked-worktree registration to agree with the directory."""
    try:
        if path.is_symlink() or not stat.S_ISREG((path / ".git").lstat().st_mode):
            return None
        path = path.resolve(strict=True)
    except (OSError, RuntimeError):
        return None
    rc, listing = _git(["worktree", "list", "--porcelain", "-z"], path)
    if rc != 0:
        return None
    # The first record is the primary worktree, never a removal candidate.
    for index, record in enumerate(listing.split("\0\0")):
        fields = record.split("\0")
        # Git prints worktree paths with forward slashes; str(path) uses the
        # platform separator. Compare as Paths so Windows resolves equal.
        if fields[0].startswith("worktree ") and len(fields[0]) > 9 and Path(fields[0][9:]) == path:
            break
    else:
        # In a submodule Git can list the primary gitdir instead of the
        # checkout path. Confirm both the worktree root and primary gitdir.
        rc, info = _git(
            [
                "rev-parse",
                "--path-format=absolute",
                "--show-toplevel",
                "--git-dir",
                "--git-common-dir",
            ],
            path,
        )
        parts = info.splitlines()
        fields = listing.split("\0\0", 1)[0].split("\0")
        if (
            rc
            or len(parts) != 3
            or Path(parts[0]) != path
            or parts[1] != parts[2]
            or not (
                fields[0].startswith("worktree ")
                and len(fields[0]) > 9
                and Path(fields[0][9:]) == Path(parts[1])
            )
        ):
            return None
        index = 0
    head = next((s[5:] for s in fields if s.startswith("HEAD ")), "")
    branch = next(
        (
            s.removeprefix("branch refs/heads/")
            for s in fields
            if s.startswith("branch refs/heads/")
        ),
        "",
    )
    if "detached" in fields:
        branch = "HEAD"
    if not head or not branch:
        return None
    locked = any(s.split(" ", 1)[0] in ("locked", "prunable") for s in fields)
    rc, status = _git(
        [
            "status",
            "--porcelain=v1",
            "-z",
            "--untracked-files=all",
            "--ignored=matching",
            "--ignore-submodules=none",
        ],
        path,
    )
    if rc != 0:
        return None
    # Initialized submodules can have a .git file and a primary registration.
    if index == 0:
        return Worktree(path, branch, not status, False, False, head, primary=True)
    merge_status = _merge_status(path, head, branch)
    if merge_status is None:
        return None
    merged, default_branch = merge_status
    return Worktree(
        path, branch, not status, merged, False, head, locked, default_branch
    )


def find_worktrees(roots: list[Path], max_depth: int = 6) -> list[Path]:
    """Stay inside physical directories. Propagate incomplete traversal to the caller."""
    found: set[Path] = set()
    for root in roots:
        if root.is_symlink() or not root.is_dir():
            raise OSError("invalid root")
        stack = [(root.resolve(strict=True), 0)]
        while stack:
            d, depth = stack.pop()
            try:
                marker = (d / ".git").lstat()
            except FileNotFoundError:
                pass
            else:
                if not stat.S_ISDIR(marker.st_mode):
                    found.add(d)
                    continue
            if depth >= max_depth:
                continue
            with os.scandir(d) as entries:
                for entry in entries:
                    if entry.name in SKIP_DIRS or entry.name.startswith(".git"):
                        continue
                    if entry.is_dir(follow_symlinks=False):
                        stack.append((Path(entry.path), depth + 1))
    return sorted(found)


def _open_pr(worktree: Worktree) -> bool | None:
    """Only query a known GitHub origin, one branch at a time. Unknown blocks --fix."""
    rc, url = _git(["remote", "get-url", "origin"], worktree.path)
    match = re.fullmatch(
        r"(?:https://github\.com/|git@github\.com:|ssh://git@github\.com/)"
        r"([A-Za-z0-9-]+/[A-Za-z0-9._-]+)",
        url,
    )
    if rc != 0 or not match:
        return None
    repo = match[1].removesuffix(".git")
    try:
        p = subprocess.run(
            [
                "gh",
                "pr",
                "list",
                "--repo",
                "github.com/" + repo,
                "--state",
                "open",
                "--head",
                worktree.branch,
                "--limit",
                "1",
                "--json",
                "headRefName",
            ],
            cwd=worktree.path,
            capture_output=True,
            check=False,
            timeout=30,
        )
        if p.returncode != 0:
            return None
        rows = json.loads(p.stdout)
    except (OSError, ValueError, RecursionError, subprocess.SubprocessError):
        return None
    if rows == []:
        return False
    if rows == [{"headRefName": worktree.branch}]:
        return True
    return None


def remove(worktree: Worktree) -> tuple[bool, str]:
    """Recheck the exact snapshot before a non-forced removal."""
    if worktree.classification != "reclaimable" or not worktree.head:
        return False, "not reclaimable"
    if _open_pr(worktree) is not False:
        return False, "open PR or PR status unknown"
    if inspect(worktree.path) != worktree:
        return False, "worktree changed or could not be inspected"
    try:
        cwd = Path.cwd().resolve()
        target = worktree.path.resolve()
    except (OSError, RuntimeError):
        return False, "could not resolve current working directory or worktree path"
    if cwd.is_relative_to(target):
        return False, "cannot remove worktree containing the current working directory"
    # Run from the primary worktree: a cwd inside the target makes Windows
    # refuse the directory delete and leaves an unregistered orphan.
    rc, listing = _git(["worktree", "list", "--porcelain", "-z"], worktree.path)
    first = listing.split("\0\0", 1)[0].split("\0", 1)[0]
    if rc != 0 or not first.startswith("worktree "):
        return False, "could not locate the primary worktree"
    rc, _ = _git(
        ["worktree", "remove", "--", str(worktree.path)],
        Path(first[len("worktree "):]),
        timeout=120,
    )
    return rc == 0, "" if rc == 0 else "Git could not remove worktree"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    ap.add_argument("--roots", nargs="+", type=Path, default=[Path.cwd()])
    ap.add_argument(
        "--fix",
        action="store_true",
        help="check open PRs and remove eligible worktrees",
    )
    args = ap.parse_args(argv)
    try:
        paths = find_worktrees(args.roots)
    except (OSError, RuntimeError):
        print("REFUSED: could not inspect all roots, no removals", file=sys.stderr)
        return 2

    worktrees = []
    unknown = 0
    for path in paths:
        wt = inspect(path)
        if wt is None:
            unknown += 1
            continue
        if args.fix and wt.classification == "reclaimable":
            open_pr = _open_pr(wt)
            if open_pr is None:
                unknown += 1
                continue
            wt.open_pr = open_pr
        worktrees.append(wt)

    counts = {"reclaimable": 0, "protected": 0, "dirty": 0, "unmerged": 0}
    for wt in worktrees:
        counts[wt.classification] += 1

    removed = 0
    result = 2 if unknown else 0
    if args.fix and unknown:
        print(
            f"REFUSED: {unknown} incomplete inspection(s), no removals", file=sys.stderr
        )
    elif args.fix:
        for wt in worktrees:
            if wt.classification != "reclaimable":
                continue
            ok, err = remove(wt)
            if not ok:
                print(f"remove FAILED {wt.path}: {err}", file=sys.stderr)
                result = 1
                break
            removed += 1

    print(
        f"worktrees={len(worktrees)} reclaimable={counts['reclaimable']} protected={counts['protected']} "
        f"dirty={counts['dirty']} unmerged={counts['unmerged']} unknown={unknown} removed={removed}"
    )
    return result


if __name__ == "__main__":
    sys.exit(main())
