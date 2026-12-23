"""Run cleanup only in isolated local fixtures. Never contact a provider."""

import contextlib
import io
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from worktree_gc import core


class TestCleanup(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.git("init", "-b", "main")
        self.git("config", "core.hooksPath", "")
        self.git("config", "commit.gpgsign", "false")
        self.git("config", "user.email", "test@example.com")
        self.git("config", "user.name", "test")
        (self.repo / ".gitignore").write_text("ignored\n")
        self.git("add", ".gitignore")
        self.git("commit", "-m", "fixture")
        self.git("update-ref", "refs/remotes/origin/main", "HEAD")
        self.wt = self.link("first")
        self.api = patch.object(core, "_open_pr", return_value=False)
        self.pr = self.api.start()
        self.addCleanup(self.api.stop)

    def git(self, *args):
        subprocess.run(["git", *args], cwd=self.repo, check=True, capture_output=True)

    def link(self, name):
        path = self.root / name
        self.git("worktree", "add", "-b", name, str(path))
        return path

    def invoke(self, *args):
        output = io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
            status = core.main(["--roots", str(self.root), *args])
        return status, output.getvalue()

    def test_report_offline_and_overlapping_roots(self):
        code, report = self.invoke(str(self.wt))
        self.assertEqual(code, 0)
        self.assertIn("reclaimable=1", report)
        self.pr.assert_not_called()
        self.assertTrue(self.wt.exists())

    def test_fix_only_removes_eligible_fixture(self):
        other = self.link("second")
        self.pr.side_effect = lambda w: w.path == other
        code, report = self.invoke("--fix")
        self.assertEqual(code, 0, report)
        self.assertIn("removed=1", report)
        self.assertFalse(self.wt.exists())
        self.assertTrue(other.exists())

    def test_protect_lock_and_ignored_and_untracked_files(self):
        other = self.link("second")
        third = self.link("third")
        self.git("worktree", "lock", str(other))
        self.git("config", "status.showUntrackedFiles", "no")
        (self.wt / "ignored").write_text("keep")
        (third / "local").write_text("keep")
        code, report = self.invoke("--fix")
        self.assertEqual(code, 0)
        self.assertIn("protected=1 dirty=2", report)
        self.pr.assert_not_called()
        self.assertTrue(all(p.exists() for p in [self.wt, other, third]))

    def test_incomplete_pr_check_blocks_entire_batch(self):
        other = self.link("second")
        self.pr.side_effect = [False, None]
        self.assertEqual(self.invoke("--fix")[0], 2)
        self.assertTrue(other.exists() and self.wt.exists())

    def test_initialized_submodule_is_protected_without_blocking_sibling(self):
        bare = self.root / "origin.git"
        self.git("clone", "--bare", str(self.repo), str(bare))
        self.git(
            "-c", "protocol.file.allow=always", "submodule", "add", str(bare), "sub"
        )
        sub = self.repo / "sub"
        self.assertTrue((sub / ".git").is_file())
        code, report = self.invoke("--fix")
        self.assertEqual(code, 0, report)
        self.assertIn("protected=1", report)
        self.assertTrue((sub / ".git").is_file())
        self.assertFalse(self.wt.exists())

    def test_missing_root_and_invalid_marker_block_batch(self):
        bad = self.root / "missing"
        self.assertEqual(self.invoke(str(bad), "--fix")[0], 2)
        bad.mkdir()
        (bad / ".git").write_text("invalid")
        self.assertEqual(self.invoke("--fix")[0], 2)
        self.assertTrue(self.wt.exists())

    def test_does_not_follow_directory_symlinks(self):
        sub = self.root / "sub"
        sub.mkdir()
        (sub / "alias").symlink_to(self.wt, target_is_directory=True)
        self.assertEqual(core.find_worktrees([sub]), [])
        self.assertEqual(self.invoke(str(sub / "alias"), "--fix")[0], 2)

    def test_failed_inspections_block_batch(self):
        git = core._git
        other = self.link("second")
        for command in ("status", "worktree", "merge-base", "for-each-ref"):

            def fail(args, cwd, command=command, **kwargs):
                if args[0] == command and cwd == other:
                    return -1, ""
                return git(args, cwd, **kwargs)

            with self.subTest(command=command), patch.object(core, "_git", fail):
                self.assertEqual(self.invoke("--fix")[0], 2)
                self.assertTrue(other.exists() and self.wt.exists())

    def test_late_change_stops_removal(self):
        other = self.link("second")

        def check(wt):
            if self.pr.call_count == 3:
                (wt.path / "ignored").write_text("keep")
            return False

        self.pr.side_effect = check
        self.assertEqual(self.invoke("--fix")[0], 1)
        self.assertTrue(other.exists() and self.wt.exists())

    def test_late_pr_stops_removal(self):
        self.pr.side_effect = [False, True]
        self.assertEqual(self.invoke("--fix")[0], 1)
        self.assertTrue(self.wt.exists())

    def test_protect_custom_default_branch(self):
        self.git("update-ref", "refs/remotes/origin/first", "HEAD")
        self.git(
            "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/first"
        )
        self.assertIn("protected=1", self.invoke("--fix")[1])
        self.pr.assert_not_called()

    def test_unmerged_work_is_preserved(self):
        self.git("update-ref", "refs/remotes/origin/main", "HEAD")
        self.git("symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
        self.git("-C", str(self.wt), "commit", "--allow-empty", "-m", "pending")
        self.assertIn("unmerged=1", self.invoke("--fix")[1])
        self.pr.assert_not_called()

    def test_gh_query_is_scoped_and_errors_are_unknown(self):
        self.api.stop()
        wt = core.inspect(self.wt)
        with (
            patch.object(
                core, "_git", return_value=(0, "https://github.com/example/repo.git")
            ),
            patch.object(core.subprocess, "run") as run,
        ):
            for code, body, expected in [
                (0, b"[]", False),
                (0, b'[{"headRefName":"first"}]', True),
                (1, b"[]", None),
                (0, b"{}", None),
                (0, b"[{}]", None),
                (0, b"bad", None),
            ]:
                run.return_value = subprocess.CompletedProcess([], code, body)
                self.assertIs(core._open_pr(wt), expected)
                args = run.call_args.args[0]
                self.assertEqual(args[args.index("--head") + 1], wt.branch)
                self.assertEqual(
                    args[args.index("--repo") + 1], "github.com/example/repo"
                )

    def test_remove_refuses_when_cwd_inside_worktree(self):
        wt = core.inspect(self.wt)
        self.assertIsNotNone(wt)
        sub = self.wt / "sub"
        sub.mkdir()
        self.git("-C", str(self.wt), "status")
        sub.rmdir()
        prev_cwd = Path.cwd()
        try:
            os.chdir(self.wt)
            ok, msg = core.remove(wt)
            self.assertFalse(ok)
            self.assertIn("current working directory", msg)
            sub.mkdir()
            os.chdir(sub)
            ok_sub, msg_sub = core.remove(wt)
            self.assertFalse(ok_sub)
            self.assertIn("current working directory", msg_sub)
        finally:
            os.chdir(prev_cwd)
        self.assertTrue(self.wt.exists())

    def test_remove_refuses_when_path_resolution_fails(self):
        wt = core.inspect(self.wt)
        self.assertIsNotNone(wt)
        with patch.object(core, "_open_pr", return_value=False):
            with patch.object(core.Path, "cwd", side_effect=FileNotFoundError("deleted cwd")):
                ok, msg = core.remove(wt)
            self.assertFalse(ok)
            self.assertIn("could not resolve", msg)
            with patch.object(core, "inspect", return_value=wt), patch.object(
                core.Path, "resolve", side_effect=RuntimeError("symlink loop")
            ):
                ok_loop, msg_loop = core.remove(wt)
            self.assertFalse(ok_loop)
            self.assertIn("could not resolve", msg_loop)
        self.assertTrue(self.wt.exists())

    def test_git_ignores_inherited_git_env_overrides(self):
        bogus = self.root / "not-a-repo"
        bogus.mkdir()
        env_patch = {
            "GIT_DIR": str(bogus),
            "GIT_WORK_TREE": str(bogus),
            "GIT_COMMON_DIR": str(bogus),
            "GIT_INDEX_FILE": str(bogus / "index"),
            "GIT_OBJECT_DIRECTORY": str(bogus / "objects"),
            "GIT_ALTERNATE_OBJECT_DIRECTORIES": str(bogus / "alt"),
        }
        with patch.dict(os.environ, env_patch):
            wt = core.inspect(self.wt)
        self.assertIsNotNone(wt)
        self.assertEqual(wt.path, self.wt)
        self.assertEqual(wt.branch, "first")

    def test_inspect_submodule_path_compare_and_empty_header_guard(self):
        real_git = core._git
        wt_path = self.wt
        git_dir = str(self.repo / ".git").replace("/", os.sep)
        git_dir_fwd = git_dir.replace("\\", "/")

        def fake_git(args, cwd, **kwargs):
            if args[:2] == ["worktree", "list"]:
                return 0, f"worktree {git_dir_fwd}\0HEAD abcdef1\0branch refs/heads/main\0"
            if args[:1] == ["rev-parse"]:
                return 0, f"{wt_path}\n{git_dir}\n{git_dir}"
            return real_git(args, cwd, **kwargs)

        with patch.object(core, "_git", side_effect=fake_git):
            wt = core.inspect(self.wt)
        self.assertIsNotNone(wt)
        self.assertTrue(wt.primary)

        def fake_empty_header(args, cwd, **kwargs):
            if args[:2] == ["worktree", "list"]:
                return 0, "worktree \0HEAD abcdef1\0branch refs/heads/main\0"
            return real_git(args, cwd, **kwargs)

        with patch.object(core, "_git", side_effect=fake_empty_header):
            self.assertIsNone(core.inspect(self.wt))
