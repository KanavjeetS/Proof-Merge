import io
import os
import subprocess
import tarfile
import tempfile
import unittest
from pathlib import Path

from packages.adapters.sql import is_read, normalize, operation_label
from services.runner.dependencies import check_dependencies, parse_lock
from services.runner.revisions import pin_revisions
from services.runner.source import SourceArchive, UnsupportedSource, _safe_path, export_tree
from tests.repositories import commit, create, git


class SourceTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(directory.cleanup)
        self.repo = create(Path(directory.name) / "repo")

    def export(self, sha):
        return export_tree(self.repo, pin_revisions(self.repo, sha, sha).head.tree)

    def test_exports_exact_objects_without_filters_or_attributes(self):
        files = {
            "app/main.py": b"value = '$Format:%H$'\r\n",
            "hidden.txt": b"kept",
            "empty.txt": b"",
            ".gitattributes": b"hidden.txt export-ignore\napp/main.py export-subst text eol=lf\n",
        }
        sha = commit(self.repo, {name: data for name, data in files.items() if name != ".gitattributes"})
        sha = commit(self.repo, {".gitattributes": files[".gitattributes"]})
        (self.repo / "app/main.py").write_bytes(b"uncommitted change")
        archive = self.export(sha)
        self.assertEqual(archive.files, files)
        with tarfile.open(fileobj=io.BytesIO(archive.data)) as bundle:
            self.assertEqual(sorted(bundle.getnames()), sorted(files))
            self.assertEqual({member.mtime for member in bundle}, {0})
        self.assertEqual(self.export(sha).sha256, archive.sha256)
        self.assertEqual((self.repo / "app/main.py").read_bytes(), b"uncommitted change")

    def test_refuses_links_and_submodules(self):
        sha = commit(self.repo, {"a.txt": "x"})
        blob = git(self.repo, "rev-parse", f"{sha}:a.txt")
        for mode, target in (("120000", blob), ("160000", sha)):
            with self.subTest(mode=mode):
                git(self.repo, "update-index", "--add", "--cacheinfo", f"{mode},{target},link")
                git(self.repo, "commit", "-q", "-m", "link")
                linked = git(self.repo, "rev-parse", "HEAD")
                with self.assertRaisesRegex(UnsupportedSource, "links and submodules"):
                    self.export(linked)
                git(self.repo, "reset", "-q", "--hard", sha)

    def test_refuses_unsafe_paths(self):
        unsafe_path = b"a\\..\\b"
        if os.name == "nt":
            # Git for Windows rejects this tree entry before it reaches the exporter.
            with self.assertRaisesRegex(UnsupportedSource, "unsafe path"):
                _safe_path(unsafe_path)
            return
        sha = commit(self.repo, {"a.txt": "x"})
        blob = git(self.repo, "rev-parse", f"{sha}:a.txt")
        entry = f"100644 blob {blob}\t".encode() + unsafe_path + b"\0"
        made = subprocess.run(["git", "mktree", "-z"], cwd=self.repo, input=entry, capture_output=True, check=True)
        with self.assertRaisesRegex(UnsupportedSource, "unsafe path"):
            export_tree(self.repo, made.stdout.decode().strip())


class DependencyTests(unittest.TestCase):
    def source(self, text, name="requirements.lock"):
        return SourceArchive(b"", "", {name: text.encode()})

    def test_accepts_exact_pins_that_the_image_provides(self):
        text = "# pinned\nFastAPI==0.115.6 \\\n    --hash=sha256:aa \\\n    --hash=sha256:bb\npsycopg[binary]==3.2.3 # driver\n"
        self.assertEqual(parse_lock(text), {"fastapi": "0.115.6", "psycopg": "3.2.3"})
        installed = {"fastapi": "0.115.6", "psycopg": "3.2.3"}
        self.assertEqual(check_dependencies(self.source(text), installed), "requirements.lock")

    def test_refuses_anything_that_would_need_an_install(self):
        for text in ("fastapi>=0.1", "fastapi", "-r other.txt", "git+https://example.com/x", "--index-url http://x",
                     "x @ file:///etc/passwd", "fastapi==0.1", "left-pad==1.0"):
            with self.subTest(text=text), self.assertRaises(UnsupportedSource):
                check_dependencies(self.source(text), {"fastapi": "0.115.6"})
        with self.assertRaisesRegex(UnsupportedSource, "no requirements"):
            check_dependencies(self.source("", "setup.py"), {})


class NormalizationTests(unittest.TestCase):
    def test_drivers_and_literals_share_a_fingerprint(self):
        expected = "select a from t where id in (?) and b = ?"
        for statement in (
            "SELECT a FROM t WHERE id IN ($1, $2, $3) AND b = $4",
            'select "a" from t where id in (1, 2) and b = \'secret\'',
            "SELECT a FROM t /* route='/users/7' */ WHERE id IN ($1) AND b = $2 -- note",
        ):
            with self.subTest(statement=statement):
                self.assertEqual(normalize(statement), expected)
        self.assertEqual(operation_label(expected), "SELECT t")

    def test_common_table_expressions_count_as_reads_and_writes_do_not(self):
        self.assertTrue(is_read(normalize("WITH x AS (SELECT 1) SELECT * FROM x")))
        self.assertTrue(is_read(normalize("(SELECT 1) UNION (SELECT 2)")))
        for statement in ("INSERT INTO t VALUES (1)", "UPDATE t SET a = 1", "BEGIN", ""):
            self.assertFalse(is_read(normalize(statement)))
