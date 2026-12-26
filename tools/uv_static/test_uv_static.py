import base64
import copy
import csv
import hashlib
import io
import json
import stat
import unittest
import warnings
import zipfile
from unittest.mock import patch

from uv_static import Target, Unsupported, build_plan, verify_pair, verify_wheelhouse

TARGET = Target("3.14.4", "6.18.67", "frozen-linux", ("cp314-cp314-manylinux_2_28_x86_64", "py3-none-any"))
SOURCE = {"registry": "https://pypi.org/simple"}


def toml_value(value):
    if isinstance(value, str):
        return json.dumps(value)
    if type(value) is bool:
        return "true" if value else "false"
    if type(value) is int:
        return str(value)
    if isinstance(value, list):
        return "[" + ", ".join(toml_value(x) for x in value) + "]"
    if isinstance(value, dict):
        return "{" + ", ".join(json.dumps(k) + " = " + toml_value(v) for k, v in value.items()) + "}"
    raise TypeError(value)


def lock_bytes(packages, **fields):
    head = {"version": 1, "revision": 5, "requires-python": ">=3.11"} | fields
    text = "\n".join(f"{k}={toml_value(v)}" for k, v in head.items()) + "\n"
    for package in packages:
        text += "\n[[package]]\n" + "\n".join(f"{k}={toml_value(v)}" for k, v in package.items()) + "\n"
    return text.encode()


def project_bytes(deps, *, extras=None, groups=None, extra_text=""):
    return (
        "[project]\nname='app'\nversion='1.0'\nrequires-python='>=3.11'\ndependencies="
        + toml_value(deps)
        + "\noptional-dependencies="
        + toml_value(extras or {})
        + "\n[dependency-groups]\n"
        + "\n".join(f"{k}={toml_value(v)}" for k, v in (groups or {}).items())
        + "\n"
        + extra_text
    ).encode()


def wheel(
    name,
    ver="1.0",
    *,
    deps=(),
    extra=(),
    requires_python=">=3.11",
    tag="py3-none-any",
    filename_tag=None,
    additional=None,
    edit_record=None,
    duplicate=None,
    symlink=None,
    metadata_name=None,
    metadata_version=None,
    core_metadata_version="2.4",
    metadata_headers="",
):
    module = name.replace("-", "_")
    di = f"{module}-{ver}.dist-info"
    filename = f"{module}-{ver}-{filename_tag or tag}.whl"
    metadata = (
        "Metadata-Version: "
        + core_metadata_version
        + "\nName: "
        + (metadata_name or name)
        + "\nVersion: "
        + (metadata_version or ver)
        + "\nRequires-Python: "
        + requires_python
        + "\n"
        + "".join(f"Provides-Extra: {e}\n" for e in extra)
        + "".join(f"Requires-Dist: {r}\n" for r in deps)
        + metadata_headers
        + "\n"
    )
    files = {
        module + "/__init__.py": b"# synthetic test wheel, not executed\n",
        di + "/METADATA": metadata.encode(),
        di
        + "/WHEEL": f"Wheel-Version: 1.0\nRoot-Is-Purelib: {str(tag.endswith('-any')).lower()}\nTag: {tag}\n".encode(),
    }
    files.update(additional or {})
    record = io.StringIO(newline="")
    writer = csv.writer(record)
    rows = [
        [f, "sha256=" + base64.urlsafe_b64encode(hashlib.sha256(b).digest()).decode().rstrip("="), str(len(b))]
        for f, b in files.items()
    ]
    rows.append([di + "/RECORD", "", ""])
    if edit_record:
        rows = edit_record(rows)
    writer.writerows(rows)
    files[di + "/RECORD"] = record.getvalue().encode()
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as z:
        for f, b in files.items():
            if f == symlink:
                info = zipfile.ZipInfo(f)
                info.create_system = 3
                info.external_attr = (stat.S_IFLNK | 0o777) << 16
                z.writestr(info, b)
            else:
                z.writestr(f, b)
        if duplicate:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                z.writestr(duplicate, b"duplicate")
    data = buffer.getvalue()
    spec = {
        "url": "https://files.pythonhosted.org/packages/a/b/" + filename,
        "hash": "sha256:" + hashlib.sha256(data).hexdigest(),
        "size": len(data),
    }
    return spec, filename, data


def package(name, ver="1.0", *, dependencies=None, optional=None, resolution=None, payload=None, **kwargs):
    artifact, fn, blob = payload or wheel(name, ver, **kwargs)
    p = {"name": name, "version": ver, "source": dict(SOURCE), "wheels": [artifact], "dependencies": dependencies or []}
    if optional is not None:
        p["optional-dependencies"] = optional
    if resolution is not None:
        p["resolution-markers"] = resolution
    return p, {fn: blob}


def root(deps, *, optional=None, dev=None):
    p = {"name": "app", "version": "1.0", "source": {"editable": "."}, "dependencies": deps}
    if optional is not None:
        p["optional-dependencies"] = optional
    if dev is not None:
        p["dev-dependencies"] = dev
    return p


class StaticTests(unittest.TestCase):
    def one(self, payload=None):
        p, w = package("dep", payload=payload)
        plan = build_plan(lock_bytes([root([{"name": "dep"}]), p]), project_bytes(["dep>=1"]), TARGET, root="app")
        return plan, w

    def verify_invalid_wheel(self, **kw):
        plan, w = self.one(wheel("dep", **kw))
        with self.assertRaises(Unsupported):
            verify_wheelhouse(plan, w)

    def test_exact_graph_groups_extras_markers_and_receipt(self):
        a, aw = package("alpha", dependencies=[{"name": "beta", "extra": ["speed"]}], deps=["beta[speed]>=1"])
        b, bw = package(
            "beta",
            optional={"speed": [{"name": "fast", "marker": "python_version >= '3.14'"}]},
            deps=["fast==1.0; extra == 'speed' and python_version >= '3.14'"],
            extra=["speed"],
        )
        f, fw = package("fast")
        x, xw = package("more")
        g, gw = package("group")
        inactive, _ = package("inactive")
        r = root(
            [{"name": "alpha"}, {"name": "inactive", "marker": "python_version < '3.14'"}],
            optional={"extra": [{"name": "more"}]},
            dev={"tests": [{"name": "group"}]},
        )
        project = project_bytes(
            ["alpha>=1", "inactive; python_version < '3.14'"],
            extras={"extra": ["more"]},
            groups={"inner": ["group"], "tests": [{"include-group": "inner"}]},
        )
        lock = lock_bytes(
            [r, a, b, f, x, g, inactive],
            **{"resolution-markers": ["python_version >= '3.14'", "python_version < '3.14'"]},
        )
        p = build_plan(lock, project, TARGET, root="app", root_extras=("extra",), groups=("tests",))
        self.assertEqual([x.name for x in p.packages], ["alpha", "beta", "fast", "group", "more"])
        self.assertEqual(p.packages[1].extras, ("speed",))
        receipt = verify_wheelhouse(p, aw | bw | fw | xw | gw)
        self.assertEqual(receipt["wheel_count"], 5)
        self.assertEqual(receipt["closure_sha256"], p.closure_digest())

    def test_wheelhouse_positive_and_input_tamper(self):
        p, w = self.one()
        self.assertEqual(verify_wheelhouse(p, w)["wheel_count"], 1)
        with self.assertRaises(Unsupported):
            verify_wheelhouse(p, {k: v + b"x" for k, v in w.items()})
        with self.assertRaises(Unsupported):
            verify_wheelhouse(p, {})

    def test_schema_lock_rejects_unknown_version_revision_fields(self):
        p, _ = package("dep")
        for kwargs in ({"version": 2}, {"revision": 4}, {"unknown": "x"}, {"version": True}):
            with self.subTest(kwargs=kwargs), self.assertRaises(Unsupported):
                build_plan(
                    lock_bytes([root([{"name": "dep"}]), p], **kwargs), project_bytes(["dep"]), TARGET, root="app"
                )

    def test_noneditable_or_external_root_and_wrong_version(self):
        p, _ = package("dep")
        for updates in ({"source": SOURCE}, {"source": {"editable": "../app"}}, {"version": "2.0"}):
            with self.subTest(updates=updates), self.assertRaises(Unsupported):
                build_plan(
                    lock_bytes([root([{"name": "dep"}]) | updates, p]), project_bytes(["dep"]), TARGET, root="app"
                )

    def test_dynamic_project_unsupported(self):
        p, _ = package("dep")
        project = project_bytes(["dep"]).replace(b"version='1.0'", b"dynamic=['version']")
        with self.assertRaises(Unsupported):
            build_plan(lock_bytes([root([{"name": "dep"}]), p]), project, TARGET, root="app")

    def test_unknown_sources_even_inactive(self):
        p, _ = package("dep")
        for source in (
            {"path": "../dep"},
            {"git": "https://github.com/example/repo"},
            {"registry": "https://example.net"},
            {"editable": "."},
            {"url": "https://files.pythonhosted.org/file.whl"},
        ):
            with self.subTest(source=source), self.assertRaises(Unsupported):
                build_plan(
                    lock_bytes([root([{"name": "dep"}]), p | {"source": source}]),
                    project_bytes(["dep"]),
                    TARGET,
                    root="app",
                )

    def test_direct_dependency_url_and_uv_override(self):
        p, _ = package("dep")
        for project in (
            project_bytes(["dep @ https://files.pythonhosted.org/x.whl"]),
            project_bytes(["dep"], extra_text="[tool.uv.sources]\ndep={path='x'}"),
        ):
            with self.subTest(project=project), self.assertRaises(Unsupported):
                build_plan(lock_bytes([root([{"name": "dep"}]), p]), project, TARGET, root="app")

    def test_wrong_pin_and_missing_dependency_and_unknown_extra(self):
        p, _ = package("dep")
        for r, req in (
            (root([{"name": "dep"}]), ["dep>=2"]),
            (root([{"name": "missing"}]), ["missing"]),
            (root([{"name": "dep", "extra": ["bad"]}]), ["dep[bad]"]),
        ):
            with self.subTest(r=r), self.assertRaises(Unsupported):
                build_plan(lock_bytes([r, p]), project_bytes(req), TARGET, root="app")

    def test_ambiguous_active_branch_and_duplicate_identity(self):
        a, _ = package("dep", "1.0")
        b, _ = package("dep", "2.0")
        for packages in ([a, b], [a, a]):
            with self.assertRaises(Unsupported):
                build_plan(lock_bytes([root([{"name": "dep"}]), *packages]), project_bytes(["dep"]), TARGET, root="app")

    def test_disjoint_branch_and_host_independent_target(self):
        a, _ = package("dep", "1.0", resolution=["python_version >= '3.14'"])
        b, _ = package("dep", "2.0", resolution=["python_version < '3.14'"])
        p = build_plan(lock_bytes([root([{"name": "dep"}]), a, b]), project_bytes(["dep"]), TARGET, root="app")
        self.assertEqual(p.packages[0].version, "1.0")
        with self.assertRaises(Unsupported):
            build_plan(
                lock_bytes([root([{"name": "dep"}]), a]),
                project_bytes(["dep"]),
                Target("3.12.16", "x", "y", ("py3-none-any",)),
                root="app",
            )

    def test_ambiguous_top_level_resolution(self):
        a, _ = package("dep")
        with self.assertRaises(Unsupported):
            build_plan(
                lock_bytes(
                    [root([{"name": "dep"}]), a],
                    **{"resolution-markers": ["python_version >= '3'", "sys_platform == 'linux'"]},
                ),
                project_bytes(["dep"]),
                TARGET,
                root="app",
            )

    def test_unknown_lock_marker_and_field(self):
        a, _ = package("dep")
        for edge in ({"name": "dep", "marker": "unknown_var == 'x'"}, {"name": "dep", "url": "https://example.net"}):
            with self.assertRaises(Unsupported):
                build_plan(lock_bytes([root([edge]), a]), project_bytes(["dep"]), TARGET, root="app")

    def test_extra_edge_mismatch_and_group_cycle(self):
        a, _ = package("dep")
        with self.assertRaises(Unsupported):
            build_plan(lock_bytes([root([{"name": "dep"}]), a]), project_bytes(["dep[x]"]), TARGET, root="app")
        with self.assertRaises(Unsupported):
            build_plan(
                lock_bytes([root([], dev={"g": []}), a]),
                project_bytes([], groups={"g": [{"include-group": "g"}]}),
                TARGET,
                root="app",
                groups=("g",),
            )

    def test_artifact_bad_url_hash_size(self):
        a, _ = package("dep")
        for change in (
            {"url": "https://example.com/dep.whl"},
            {"url": "https://files.pythonhosted.org/packages/%2e%2e/dep.whl"},
            {"hash": "md5:abc"},
            {"hash": "sha256:" + "A" * 64},
            {"size": 0},
            {"size": True},
        ):
            z = copy.deepcopy(a)
            z["wheels"][0].update(change)
            with self.subTest(change=change), self.assertRaises(Unsupported):
                build_plan(lock_bytes([root([{"name": "dep"}]), z]), project_bytes(["dep"]), TARGET, root="app")

    def test_wrong_wheel_identity_or_platform_and_sdist_only(self):
        for a in (
            package("dep", payload=wheel("fake"))[0],
            package("dep", tag="cp312-cp312-manylinux_2_28_x86_64")[0],
            package("dep", tag="cp314-cp314t-manylinux_2_28_x86_64")[0],
        ):
            with self.assertRaises(Unsupported):
                build_plan(lock_bytes([root([{"name": "dep"}]), a]), project_bytes(["dep"]), TARGET, root="app")
        a, _ = package("dep")
        a.pop("wheels")
        with self.assertRaises(Unsupported):
            build_plan(lock_bytes([root([{"name": "dep"}]), a]), project_bytes(["dep"]), TARGET, root="app")

    def test_bad_target_tags(self):
        p, _ = package("dep")
        for tags in (
            ("cp314-cp314-win_amd64",),
            ("cp314-cp314-manylinux_2_28_aarch64",),
            ("py3-none-any", "py3-none-any"),
        ):
            with self.assertRaises(Unsupported):
                build_plan(
                    lock_bytes([root([{"name": "dep"}]), p]),
                    project_bytes(["dep"]),
                    Target("3.14.4", "x", "y", tags),
                    root="app",
                )

    def test_native_tag_preference(self):
        a, _w = package("dep")
        native, fn, data = wheel("dep", tag="cp314-cp314-manylinux_2_28_x86_64")
        a["wheels"].append(native)
        p = build_plan(lock_bytes([root([{"name": "dep"}]), a]), project_bytes(["dep"]), TARGET, root="app")
        self.assertEqual(p.packages[0].wheel.filename, fn)
        verify_wheelhouse(p, {fn: data})

    def test_duplicate_wheel(self):
        a, _ = package("dep")
        a["wheels"].append(a["wheels"][0])
        with self.assertRaises(Unsupported):
            build_plan(lock_bytes([root([{"name": "dep"}]), a]), project_bytes(["dep"]), TARGET, root="app")

    def test_metadata_name_version_python(self):
        for k in ({"metadata_name": "other"}, {"metadata_version": "2.0"}, {"requires_python": "<3.14"}):
            with self.subTest(k=k):
                self.verify_invalid_wheel(**k)

    def test_missing_or_incompatible_wheel_requires_dist(self):
        self.verify_invalid_wheel(deps=["hidden>=1"])
        # Lock says dep->other, actual wheel omits the dependency.
        a, aw = package("dep", dependencies=[{"name": "other"}])
        b, bw = package("other")
        p = build_plan(lock_bytes([root([{"name": "dep"}]), a, b]), project_bytes(["dep"]), TARGET, root="app")
        with self.assertRaises(Unsupported):
            verify_wheelhouse(p, aw | bw)
        a, aw = package("dep", dependencies=[{"name": "other"}], deps=["other>=2"])
        p = build_plan(lock_bytes([root([{"name": "dep"}]), a, b]), project_bytes(["dep"]), TARGET, root="app")
        with self.assertRaises(Unsupported):
            verify_wheelhouse(p, aw | bw)

    def test_direct_url_in_inactive_wheel_metadata_rejected(self):
        self.verify_invalid_wheel(deps=["x @ https://files.pythonhosted.org/x.whl; python_version < '3'"])

    def test_tag_metadata_mismatch(self):
        self.verify_invalid_wheel(tag="py314-none-any", filename_tag="py3-none-any")

    def test_archive_path_escape_and_pth(self):
        for name in (
            "../escape.py",
            "/escape.py",
            "dep\\\\evil.py",
            "dep/x.pth",
            "dep/X.PTH",
            "C:evil.py",
            "dep//x.py",
            "dep-1.0.data/scripts/x",
        ):
            with self.subTest(name=name):
                self.verify_invalid_wheel(additional={name: b"bad"})

    def test_archive_duplicate_and_case_collision_and_symlink(self):
        self.verify_invalid_wheel(duplicate="dep/__init__.py")
        self.verify_invalid_wheel(additional={"DEP/__INIT__.PY": b"other"})
        self.verify_invalid_wheel(additional={"dep/link": b"/tmp/x"}, symlink="dep/link")

    def test_record_omission_duplicate_hash_size(self):
        for edit in (
            lambda rows: rows[:-2] + rows[-1:],
            lambda rows: [*rows[:-1], rows[0], rows[-1]],
            lambda rows: [[*rows[0][:1], "sha256=bad", rows[0][2]], *rows[1:]],
            lambda rows: [[*rows[0][:2], "999"], *rows[1:]],
        ):
            with self.subTest(edit=edit):
                self.verify_invalid_wheel(edit_record=edit)

    def test_forbidden_wheel_metadata_and_archive_structure(self):
        self.verify_invalid_wheel(additional={"dep-1.0.dist-info/RECORD.jws": b"x"})
        self.verify_invalid_wheel(additional={"dep": b"file shadows directory"})
        self.verify_invalid_wheel(additional={"other-1.0.dist-info/METADATA": b"x"})

    def test_paired_raw_lock_digests_same_closure(self):
        p, _w = self.one()
        a, _ = package("dep")
        lock = lock_bytes([root([{"name": "dep"}]), a]) + b"\n# immutable other revision bytes\n"
        q = build_plan(lock, project_bytes(["dep>=1"]), TARGET, root="app")
        result = verify_pair(p, q)
        self.assertNotEqual(result["base_lock_sha256"], result["head_lock_sha256"])
        self.assertEqual(result["closure_sha256"], p.closure_digest())
        other, _ = package("dep", "2.0")
        r = build_plan(lock_bytes([root([{"name": "dep"}]), other]), project_bytes(["dep"]), TARGET, root="app")
        with self.assertRaises(Unsupported):
            verify_pair(p, r)

    def test_marker_full_frozen_environment(self):
        p, _ = package("dep")
        marker = "python_full_version == '3.14.4' and platform_machine == 'x86_64' and sys_platform == 'linux'"
        # packaging's own default environment may be host-dependent, but every
        # marker field must be explicitly supplied and override those values.
        with patch(
            "packaging.markers.default_environment",
            return_value={
                "python_full_version": "1.0.0",
                "python_version": "1.0",
                "platform_machine": "wrong",
                "sys_platform": "win32",
            },
        ):
            result = build_plan(
                lock_bytes([root([{"name": "dep", "marker": marker}]), p]),
                project_bytes(["dep; " + marker]),
                TARGET,
                root="app",
            )
        self.assertEqual(len(result.packages), 1)

    def test_reject_data_relocation_and_nested_distinfo(self):
        for name in ("dep-1.0.data/purelib/x.py", "dep-1.0.data/data/a", "dep/nested.dist-info/METADATA"):
            with self.subTest(name=name):
                self.verify_invalid_wheel(additional={name: b"bad"})

    def test_metadata_duplicated_provides_extra(self):
        self.verify_invalid_wheel(extra=["same", "same"])

    def test_archive_forged_size_guard(self):
        p, w = self.one()
        a = next(iter(w.values()))
        with self.assertRaises(Unsupported):
            verify_wheelhouse(p, {p.packages[0].wheel.filename: a[:-1]})

    def test_empty_group_dag_and_repeated_group_selection_rejected(self):
        groups = {"g0": []}
        for i in range(1, 13):
            groups[f"g{i}"] = [{"include-group": f"g{i - 1}"}, {"include-group": f"g{i - 1}"}]
        with self.assertRaisesRegex(Unsupported, "repeated include"):
            build_plan(
                lock_bytes([root([], dev={"g12": []})]),
                project_bytes([], groups=groups),
                TARGET,
                root="app",
                groups=("g12",),
            )
        groups = {"left": [{"include-group": "common"}], "right": [{"include-group": "common"}], "common": []}
        with self.assertRaisesRegex(Unsupported, "repeated include"):
            build_plan(
                lock_bytes([root([], dev={"left": [], "right": []})]),
                project_bytes([], groups=groups),
                TARGET,
                root="app",
                groups=("left", "right"),
            )

    def test_group_global_input_work_bound(self):
        groups = {"g0": [{"include-group": "g1"}, {"include-group": "g2"}], "g1": [], "g2": []}
        with patch("uv_static.MAX_GROUP_ITEMS", 1), self.assertRaisesRegex(Unsupported, "input-work bound"):
            build_plan(
                lock_bytes([root([], dev={"g0": []})]),
                project_bytes([], groups=groups),
                TARGET,
                root="app",
                groups=("g0",),
            )

    def test_wheelhouse_cross_archive_collision_shadow_and_directory_sharing(self):
        cases = [
            ({"shared/file.py": b"a"}, {"shared/file.py": b"b"}),
            ({"shared/file.py": b"a"}, {"SHARED/FILE.PY": b"b"}),
            ({"shared": b"a"}, {"shared/file.py": b"b"}),
            ({"shared/file.py": b"a"}, {"shared": b"b"}),
            ({"shared/a.py": b"a"}, {"SHARED/b.py": b"b"}),
        ]
        for left, right in cases:
            a, aw = package("alpha", additional=left)
            b, bw = package("beta", additional=right)
            p = build_plan(
                lock_bytes([root([{"name": "alpha"}, {"name": "beta"}]), a, b]),
                project_bytes(["alpha", "beta"]),
                TARGET,
                root="app",
            )
            with self.subTest(left=left, right=right), self.assertRaisesRegex(Unsupported, "cross-wheel"):
                verify_wheelhouse(p, aw | bw)
        a, aw = package("alpha", additional={"shared/a.py": b"a"})
        b, bw = package("beta", additional={"shared/b.py": b"b"})
        p = build_plan(
            lock_bytes([root([{"name": "alpha"}, {"name": "beta"}]), a, b]),
            project_bytes(["alpha", "beta"]),
            TARGET,
            root="app",
        )
        receipt = verify_wheelhouse(p, aw | bw)
        self.assertEqual(receipt["wheel_count"], 2)
        self.assertGreater(receipt["expanded_bytes"], 0)
        self.assertEqual(receipt["archive_members"], 10)
        # Each individual wheel fits, the total does not, and enforcement is
        # before any decompression in the next wheel.
        for bound, value in (
            ("MAX_ALL_EXPANDED", receipt["expanded_bytes"] - 1),
            ("MAX_ALL_MEMBERS", receipt["archive_members"] - 1),
        ):
            with patch("uv_static." + bound, value), self.assertRaisesRegex(Unsupported, "aggregate wheel archive"):
                verify_wheelhouse(p, aw | bw)
        with (
            patch("uv_static.MAX_LOGICAL_PATHS", 9),
            self.assertRaisesRegex(Unsupported, "aggregate wheel logical path"),
        ):
            verify_wheelhouse(p, aw | bw)

    def test_startup_hooks_and_extra_distinfo_case_rejected(self):
        for path in (
            "sitecustomize.py",
            "usercustomize.pyc",
            "SITECUSTOMIZE.cpython-314-x86_64-linux-gnu.so",
            "usercustomize/__init__.py",
            "SiteCustomize/other.py",
            "usercustomize.abi3.so",
            "Other-1.0.DIST-INFO/METADATA",
            "other-1.0.Dist-Info/RECORD",
        ):
            with self.subTest(path=path):
                self.verify_invalid_wheel(additional={path: b"not executed"})

    def test_metadata_version_dynamic_and_malformed_headers(self):
        for kwargs in (
            {"core_metadata_version": "9.9"},
            {"core_metadata_version": "2.0"},
            {"metadata_headers": "Metadata-Version: 2.4\n"},
            {"metadata_headers": "Dynamic: Requires-Dist\n"},
            {"metadata_headers": "Requires-Python: >=3.14\n"},
            {"metadata_headers": "Requires-Dist: bad @\n"},
            {"metadata_headers": "Requires-Dist : dep\n"},
            {"metadata_headers": "Name: duplicate\n"},
        ):
            with self.subTest(kwargs=kwargs):
                self.verify_invalid_wheel(**kwargs)
        self.verify_invalid_wheel(core_metadata_version="")
        self.verify_invalid_wheel(additional={"a/" * 32 + "b.py": b"deep"})

    def test_equal_pair_root_version_required(self):
        p, _ = self.one()
        d, _ = package("dep")
        q = build_plan(
            lock_bytes([root([{"name": "dep"}]) | {"version": "2.0"}, d]),
            project_bytes(["dep>=1"]).replace(b"version='1.0'", b"version='2.0'"),
            TARGET,
            root="app",
        )
        self.assertEqual(p.closure_digest(), q.closure_digest())
        with self.assertRaisesRegex(Unsupported, "paired profile mismatch"):
            verify_pair(p, q)

    def test_root_and_context_markers_fail_closed(self):
        p, _ = package("dep")
        marker = "extra == 'right'"
        r = root([], optional={"left": [{"name": "dep", "marker": marker}], "right": []})
        with self.assertRaisesRegex(Unsupported, "marker context"):
            build_plan(
                lock_bytes([r, p]),
                project_bytes([], extras={"left": ["dep; " + marker], "right": []}),
                TARGET,
                root="app",
                root_extras=("left", "right"),
            )
        for marker in ("extra == 'right'", "'right' in extras", "'tests' in dependency_groups"):
            with self.subTest(marker=marker):
                with self.assertRaisesRegex(Unsupported, "marker context"):
                    build_plan(
                        lock_bytes([root([], dev={"tests": []})]),
                        project_bytes([], groups={"tests": ["dep; " + marker]}),
                        TARGET,
                        root="app",
                        groups=("tests",),
                    )
                with self.assertRaisesRegex(Unsupported, "marker context"):
                    build_plan(
                        lock_bytes([root([])], **{"resolution-markers": [marker]}),
                        project_bytes([]),
                        TARGET,
                        root="app",
                    )
                with self.assertRaisesRegex(Unsupported, "marker context"):
                    build_plan(
                        lock_bytes([root([]), p | {"resolution-markers": [marker]}]),
                        project_bytes([]),
                        TARGET,
                        root="app",
                    )
        for marker in ("'right' in extras", "'tests' in dependency_groups"):
            self.verify_invalid_wheel(deps=["bad; " + marker])

    def test_malformed_tool_table_and_informational_lock_metadata(self):
        p, _ = package("dep")
        with self.assertRaisesRegex(Unsupported, "tool table"):
            build_plan(
                lock_bytes([root([{"name": "dep"}]), p]), b"tool = 7\n" + project_bytes(["dep"]), TARGET, root="app"
            )
        for metadata in (
            {"requires-dist": "dep"},
            {"requires-dist": [{"name": "dep", "url": "https://bad.test"}]},
            {"provides-extras": ["x", "x"]},
            {"requires-dev": {"g": [{"name": "dep", "marker": "extra == 'x'"}]}},
            {"requires-dist": [{"name": "dep", "specifier": "nonsense"}]},
        ):
            with self.subTest(metadata=metadata), self.assertRaises(Unsupported):
                build_plan(
                    lock_bytes([root([{"name": "dep"}]) | {"metadata": metadata}, p]),
                    project_bytes(["dep"]),
                    TARGET,
                    root="app",
                )
        p = build_plan(
            lock_bytes(
                [root([{"name": "dep"}]) | {"metadata": {"requires-dist": [{"name": "other", "specifier": ">=1"}]}}, p]
            ),
            project_bytes(["dep"]),
            TARGET,
            root="app",
        )
        self.assertEqual([pkg.name for pkg in p.packages], ["dep"])

    def test_extra_predicate_subset_rejects_negative_empty_and_other_operators(self):
        # Reject malformed or disallowed marker on BOTH lock and wheel sides,
        # including when package extra is selected or marker branch is inactive.
        for marker in (
            "extra != 'feature'",
            "extra == ''",
            "extra not in 'feature'",
            "extra in 'feature'",
            "'feature' == extra",
            "extra >= 'feature'",
            "extra == 'feature' or extra != 'other'",
            "extra == 'not a name'",
        ):
            with self.subTest(marker=marker):
                a, aw = package("alpha", optional={"feature": []}, extra=["feature"], deps=["beta; " + marker])
                b, _bw = package("beta")
                r = root([{"name": "alpha", "extra": ["feature"]}])
                p = build_plan(lock_bytes([r, a, b]), project_bytes(["alpha[feature]"]), TARGET, root="app")
                with self.assertRaisesRegex(Unsupported, "extra marker"):
                    verify_wheelhouse(p, aw)
                a, aw = package("alpha", optional={"feature": [{"name": "beta", "marker": marker}]}, extra=["feature"])
                with self.assertRaisesRegex(Unsupported, "extra marker"):
                    build_plan(lock_bytes([r, a, b]), project_bytes(["alpha[feature]"]), TARGET, root="app")

    def test_positive_extra_atoms_fixed_point_union_and_empty_context(self):
        # Separate inbound paths accumulate alpha extras; both positive
        # predicates must eventually select their distinct requirements.
        a, aw = package(
            "alpha",
            optional={
                "fast": [{"name": "beta", "marker": "extra == 'fast'"}],
                "slow": [{"name": "gamma", "marker": "extra == 'slow' and python_version >= '3.14'"}],
            },
            extra=["fast", "slow"],
            deps=["beta; extra == 'fast'", "gamma; extra == 'slow' and python_version >= '3.14'"],
        )
        b, bw = package("beta")
        g, gw = package("gamma")
        z, zw = package("zeta", dependencies=[{"name": "alpha", "extra": ["slow"]}], deps=["alpha[slow]"])
        r = root([{"name": "alpha", "extra": ["fast"]}, {"name": "zeta"}])
        p = build_plan(lock_bytes([r, a, b, g, z]), project_bytes(["alpha[fast]", "zeta"]), TARGET, root="app")
        self.assertEqual(
            {q.name: q.extras for q in p.packages}, {"alpha": ("fast", "slow"), "beta": (), "gamma": (), "zeta": ()}
        )
        self.assertEqual(verify_wheelhouse(p, aw | bw | gw | zw)["wheel_count"], 4)
        # No selected alpha extras: only the empty context is evaluated and
        # neither positive predicate selects a dependency.
        p = build_plan(lock_bytes([root([{"name": "alpha"}]), a, b, g]), project_bytes(["alpha"]), TARGET, root="app")
        self.assertEqual([q.name for q in p.packages], ["alpha"])
        self.assertEqual(verify_wheelhouse(p, aw)["wheel_count"], 1)


if __name__ == "__main__":
    unittest.main()
