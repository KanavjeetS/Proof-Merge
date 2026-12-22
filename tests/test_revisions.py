import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from services.runner.revisions import Commit, RevisionError, pin_revisions

_GIT = shutil.which("git")


@unittest.skipUnless(_GIT, "Git is required for local revision tests")
class RevisionTests(unittest.TestCase):
    def setUp(self):
        workspace = tempfile.TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        self.root = Path(workspace.name) / "fixture with spaces"
        self.root.mkdir()
        self.git("init", "--template=", "--object-format=sha1", "-b", "main")
        self.file = self.root / "app.py"
        self.file.write_text("print(1)\n", encoding="utf-8")
        self.git("add", "app.py")
        self.git("commit", "-m", "base")
        self.base = self.git("rev-parse", "HEAD")
        self.base_tree = self.git("rev-parse", "HEAD^{tree}")
        self.file.write_text("print(2)\n", encoding="utf-8")
        self.git("commit", "-am", "head")
        self.head = self.git("rev-parse", "HEAD")
        self.head_tree = self.git("rev-parse", "HEAD^{tree}")

    def git(self, *args):
        env = {
            key: value
            for key, value in os.environ.items()
            if not key.startswith("GIT_")
        }
        env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
        result = subprocess.run(
            [
                _GIT,
                "-c",
                "user.name=Fixture",
                "-c",
                "user.email=fixture@example.test",
                "-c",
                "commit.gpgSign=false",
                *args,
            ],
            cwd=self.root,
            env=env,
            capture_output=True,
            check=True,
            text=True,
            timeout=10,
        )
        return result.stdout.strip()

    def test_pins_metadata_and_preserves_dirty_checkout(self):
        self.file.write_text("print('uncommitted fixture')\n", encoding="utf-8")
        status = self.git("status", "--porcelain")
        with patch.dict(
            os.environ, {"GIT_DIR": "missing", "GIT_OBJECT_DIRECTORY": "missing"}
        ):
            revisions = pin_revisions(self.root, self.base.upper(), self.head)
        self.assertEqual(revisions.base, Commit(self.base, self.base_tree))
        self.assertEqual(revisions.head, Commit(self.head, self.head_tree))
        self.assertEqual(revisions.merge_base, revisions.base)
        self.assertEqual(revisions.object_format, "sha1")
        self.assertEqual(self.git("rev-parse", "HEAD"), self.head)
        self.assertEqual(self.git("status", "--porcelain"), status)

    def test_selects_common_ancestor_of_diverged_histories(self):
        branch = self.git("commit-tree", self.base_tree, "-p", self.base, "-m", "side")
        revisions = pin_revisions(self.root, branch, self.head)
        self.assertEqual(revisions.merge_base, Commit(self.base, self.base_tree))

    def test_rejects_ambiguous_merge_base(self):
        side = self.git("commit-tree", self.base_tree, "-p", self.base, "-m", "side")
        merge = self.git(
            "commit-tree", self.head_tree, "-p", self.head, "-p", side, "-m", "merge"
        )
        other = self.git(
            "commit-tree", self.head_tree, "-p", side, "-p", self.head, "-m", "other"
        )
        with self.assertRaisesRegex(RevisionError, "unique merge base"):
            pin_revisions(self.root, merge, other)

    def test_rejects_disconnected_history(self):
        disconnected = self.git("commit-tree", self.base_tree, "-m", "orphan")
        with self.assertRaisesRegex(RevisionError, "No common ancestor"):
            pin_revisions(self.root, self.head, disconnected)

    def test_rejects_inherited_repository(self):
        child = self.root / "child"
        child.mkdir()
        with self.assertRaisesRegex(RevisionError, "own .git"):
            pin_revisions(child, self.base, self.head)

    def test_rejects_symbolic_ref_and_invalid_format(self):
        for invalid in ("HEAD", "-C", "0" * 64, self.base[:12], f"{self.base}^"):
            with self.subTest(invalid=invalid):
                with self.assertRaisesRegex(RevisionError, "full commit IDs"):
                    pin_revisions(self.root, invalid, self.head)

    def test_rejects_missing_non_commit_and_tag_objects(self):
        self.git("tag", "-a", "fixture", "-m", "annotated tag")
        tag = self.git("rev-parse", "fixture")
        for invalid in ("f" * 40, self.base_tree, tag):
            with self.subTest(invalid=invalid), self.assertRaises(RevisionError):
                pin_revisions(self.root, invalid, self.head)

    def test_rejects_shallow_and_grafted_histories(self):
        shallow = self.root / ".git" / "shallow"
        shallow.write_text(f"{self.head}\n", encoding="ascii")
        with self.assertRaisesRegex(RevisionError, "Shallow histories"):
            pin_revisions(self.root, self.base, self.head)
        shallow.unlink()
        grafts = self.root / ".git" / "info" / "grafts"
        grafts.parent.mkdir(exist_ok=True)
        grafts.write_text(f"{self.head}\n", encoding="ascii")
        with self.assertRaisesRegex(RevisionError, "grafted histories"):
            pin_revisions(self.root, self.base, self.head)

    def test_ignores_replace_refs(self):
        replace = self.git("commit-tree", self.base_tree, "-m", "unrelated")
        self.git("replace", self.head, replace)
        revisions = pin_revisions(self.root, self.base, self.head)
        self.assertEqual(revisions.head, Commit(self.head, self.head_tree))
        self.assertEqual(revisions.merge_base, revisions.base)

    def test_reports_timeout(self):
        with (
            patch(
                "services.runner.revisions.subprocess.run",
                side_effect=subprocess.TimeoutExpired("git", 10),
            ),
            self.assertRaisesRegex(RevisionError, "timed out"),
        ):
            pin_revisions(self.root, self.base, self.head)
