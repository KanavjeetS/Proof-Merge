"""Opt-in static uv.lock v1/rev5 candidate admission (not integrated).

No network, resolver, archive extraction, installation or external package
imports. Only trusted packaging==26.4 is imported. Reject unsupported syntax.
"""

from __future__ import annotations

import base64
import csv
import hashlib
import io
import json
import re
import stat
import tomllib
import zipfile
from dataclasses import asdict, dataclass
from email import policy
from email.parser import BytesParser
from pathlib import PurePosixPath
from urllib.parse import urlsplit

import packaging
from packaging._parser import Op, Value, Variable
from packaging.markers import Marker
from packaging.requirements import Requirement
from packaging.specifiers import SpecifierSet
from packaging.tags import parse_tag
from packaging.utils import canonicalize_name, parse_wheel_filename
from packaging.version import Version

MAX_LOCK = 2 * 1024 * 1024
MAX_PROJECT = 256 * 1024
MAX_PACKAGES = 512
MAX_EDGES = 8192
MAX_WHEEL = 32 * 1024 * 1024
MAX_ALL_WHEELS = 128 * 1024 * 1024
MAX_EXPANDED = 128 * 1024 * 1024
MAX_MEMBER = 32 * 1024 * 1024
MAX_MEMBERS = 10_000
MAX_ALL_EXPANDED = 256 * 1024 * 1024
MAX_ALL_MEMBERS = 40_000
MAX_LOGICAL_PATHS = 100_000
MAX_PATH_DEPTH = 32
MAX_GROUP_ITEMS = 8192
SUPPORTED_METADATA_VERSIONS = frozenset({"2.1", "2.2", "2.3", "2.4"})
MAX_METADATA = 1024 * 1024
REGISTRY = "https://pypi.org/simple"
HEX = re.compile(r"^[a-f0-9]{64}$")
NAME = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
PLATFORM = re.compile(r"^(manylinux_2_(?:17|24|28)_x86_64|manylinux2014_x86_64)$")


class Unsupported(ValueError):
    """A candidate violates the supported static subset."""


def require(condition: bool, reason: str) -> None:
    if not condition:
        raise Unsupported(reason)


def obj(value, keys, optional=()):
    require(isinstance(value, dict), "expected object")
    require(set(keys) <= set(value) <= set(keys) | set(optional), "unknown or missing fields")
    return value


def seq(value, limit=MAX_EDGES):
    require(isinstance(value, list) and len(value) <= limit, "invalid or oversized array")
    return value


def string(value, limit=1024):
    require(isinstance(value, str) and 0 < len(value) <= limit and value.isprintable(), "invalid text")
    return value


def normal(value):
    v = string(value, 128)
    result = str(canonicalize_name(v, validate=True))
    require(bool(NAME.fullmatch(result)), "invalid normalized name")
    return result


def exact_name(value):
    v = string(value, 128)
    require(v == normal(v), "lock name must be canonical")
    return v


def version(value):
    v = string(value, 128)
    p = Version(v)
    require(str(p) == v and p.local is None, "noncanonical or local version")
    return p


def sha(data):
    return hashlib.sha256(data).hexdigest()


def canonical(data):
    return json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


def toml(data, limit):
    require(isinstance(data, bytes) and 0 < len(data) <= limit, "oversized or invalid TOML")
    return tomllib.loads(data.decode("utf-8"))


@dataclass(frozen=True)
class Target:
    python_full_version: str
    platform_release: str
    platform_version: str
    tags: tuple[str, ...]

    def environment(self, extra=""):
        require(self.python_full_version == "3.14.4", "only approved CPython 3.14.4")
        string(self.platform_release)
        string(self.platform_version)
        # Supply every standard marker field, never infer from the validator host.
        return {
            "implementation_name": "cpython",
            "implementation_version": self.python_full_version,
            "os_name": "posix",
            "platform_machine": "x86_64",
            "platform_python_implementation": "CPython",
            "platform_release": self.platform_release,
            "platform_system": "Linux",
            "platform_version": self.platform_version,
            "python_full_version": self.python_full_version,
            "python_version": "3.14",
            "sys_platform": "linux",
            "extra": extra,
        }

    def ranks(self):
        self.environment()
        require(isinstance(self.tags, tuple) and 0 < len(self.tags) <= 20, "tag profile bounds")
        ranks = {}
        for i, text in enumerate(self.tags):
            v = parse_tag(string(text))
            require(len(v) == 1, "profile tags must be singular")
            t = next(iter(v))
            pure = t.interpreter in ("py3", "py314") and t.abi == "none" and t.platform == "any"
            native = t.interpreter == "cp314" and t.abi == "cp314" and bool(PLATFORM.fullmatch(t.platform))
            require(pure or native, "unsupported target wheel tag")
            require(t not in ranks, "duplicate target tag")
            ranks[t] = i
        return ranks


@dataclass(frozen=True)
class Wheel:
    name: str
    version: str
    filename: str
    url: str
    sha256: str
    size: int


@dataclass(frozen=True)
class Package:
    name: str
    version: str
    extras: tuple[str, ...]
    dependencies: tuple[tuple[str, tuple[str, ...]], ...]
    wheel: Wheel


@dataclass(frozen=True)
class Plan:
    root: str
    root_version: str
    lock_sha256: str
    project_sha256: str
    target: Target
    root_extras: tuple[str, ...]
    groups: tuple[str, ...]
    packages: tuple[Package, ...]

    def wheel_manifest(self):
        return [asdict(p.wheel) for p in self.packages]

    def closure_digest(self):
        return sha(canonical({"target": asdict(self.target), "packages": [asdict(p) for p in self.packages]}))


def _marker(value, *, environment_only=False):
    m = Marker(string(value, 4096))
    # Conservatively reject even quoted occurrences of forbidden context tokens.
    forbidden = r"\b(?:extra|extras|dependency_groups)\b" if environment_only else r"\b(?:extras|dependency_groups)\b"
    require(not re.search(forbidden, str(m)), "unsupported marker context")

    # packaging exposes no public atom visitor. Inspect the fixed-version parser
    # nodes for exact positive extra atoms, rejecting any unknown shape. String
    # matching alone cannot distinguish quoted text from variable operands.
    def walk(nodes):
        require(isinstance(nodes, list) and bool(nodes), "unsupported marker shape")
        for node in nodes:
            if isinstance(node, list):
                walk(node)
            elif isinstance(node, str):
                require(node in ("and", "or"), "unsupported marker logical operator")
            else:
                require(isinstance(node, tuple) and len(node) == 3, "unsupported marker atom")
                left, op, right = node
                require(
                    isinstance(left, (Variable, Value)) and isinstance(op, Op) and isinstance(right, (Variable, Value)),
                    "unsupported marker operands",
                )
                has_extra = any(isinstance(x, Variable) and x.value == "extra" for x in (left, right))
                if has_extra:
                    require(
                        not environment_only
                        and isinstance(left, Variable)
                        and left.value == "extra"
                        and op.value == "=="
                        and isinstance(right, Value)
                        and bool(NAME.fullmatch(right.value)),
                        "unsupported extra marker atom",
                    )

    walk(m._markers)
    return m


def _matches(marker, target, extras=(), *, environment_only=False):
    if marker is None:
        return True
    m = _marker(marker, environment_only=environment_only)
    # Positive nonempty extra atoms are false in the empty context. Evaluate
    # only selected extras, or the empty context if none are selected. This
    # restricted predicate language is monotone as extras are accumulated.
    contexts = tuple(sorted(extras)) or ("",)
    return any(m.evaluate(environment=target.environment(e), context="metadata") for e in contexts)


def _spec(value, target):
    require(
        SpecifierSet(string(value, 512)).contains(target.python_full_version, prereleases=True),
        "target Python version incompatible",
    )


def _branch(markers, target):
    items = seq(markers, 128)
    require(len(items) > 0, "empty resolution markers")
    return sum(_matches(m, target, environment_only=True) for m in items)


def _artifact_url(url, wheel):
    u = urlsplit(string(url, 4096))
    require(
        u.scheme == "https"
        and u.netloc == "files.pythonhosted.org"
        and not u.query
        and not u.fragment
        and u.path.startswith("/packages/")
        and "%" not in u.path
        and "\\" not in u.path,
        "unapproved artifact URL",
    )
    parts = u.path.split("/")
    require(all(part not in ("", ".", "..") for part in parts[1:]), "unsafe artifact path")
    filename = parts[-1]
    require(
        filename.endswith(".whl" if wheel else ".tar.gz") or (not wheel and filename.endswith(".zip")),
        "unexpected artifact suffix",
    )
    return filename


def _artifact(entry, wheel=True):
    a = obj(entry, ("url", "hash", "size"), ("upload-time",))
    filename = _artifact_url(a["url"], wheel)
    digest = string(a["hash"])
    require(digest.startswith("sha256:") and bool(HEX.fullmatch(digest[7:])), "missing SHA256")
    size = a["size"]
    require(type(size) is int and 0 < size <= MAX_WHEEL, "invalid artifact size")
    if "upload-time" in a:
        string(a["upload-time"])
    return filename, digest[7:], size


def _extra_list(value):
    items = [exact_name(x) for x in seq(value, 64)]
    require(len(set(items)) == len(items), "duplicate extras")
    return tuple(sorted(items))


def _groups(value):
    return _extra_list(value)


def _table(value):
    require(isinstance(value, dict) and len(value) <= 128, "invalid dependency table")
    for name, deps in value.items():
        exact_name(name)
        seq(deps)
    return value


def _source(s, root):
    require(s == ({"editable": "."} if root else {"registry": REGISTRY}), "unapproved source")


def _edge(value, *, environment_only=False):
    d = obj(value, ("name",), ("version", "source", "marker", "extra"))
    exact_name(d["name"])
    if "version" in d:
        version(d["version"])
    if "source" in d:
        _source(d["source"], False)
    if "marker" in d:
        _marker(d["marker"], environment_only=environment_only)
    if "extra" in d:
        _extra_list(d["extra"])
    return d


def _requirement(value, *, environment_only=False):
    r = Requirement(string(value, 4096))
    require(r.url is None, "direct URL requirements unsupported")
    normal(r.name)
    for x in r.extras:
        normal(x)
    if r.marker:
        _marker(str(r.marker), environment_only=environment_only)
    return r


def _lock_metadata(value):
    m = obj(value, (), ("requires-dist", "provides-extras", "requires-dev"))
    if "provides-extras" in m:
        _extra_list(m["provides-extras"])
    dev = _table(m.get("requires-dev", {}))
    count = 0
    for ls, environment_only in [(seq(m.get("requires-dist", [])), False), *((ls, True) for ls in dev.values())]:
        count += len(ls)
        require(count <= MAX_EDGES, "lock metadata bounds")
        for value in ls:
            e = obj(value, ("name",), ("specifier", "extras", "marker"))
            exact_name(e["name"])
            if "specifier" in e:
                SpecifierSet(string(e["specifier"], 512))
            if "extras" in e:
                _extra_list(e["extras"])
            if "marker" in e:
                _marker(e["marker"], environment_only=environment_only)
    return count


def _active_requirements(requirements, target, extras):
    result = {}
    for r in requirements:
        if _matches(str(r.marker) if r.marker else None, target, extras):
            result.setdefault(normal(r.name), []).append(r)
    return result


def _group_requirements(groups, keys):
    # This intentionally narrow profile rejects a group reached twice, even
    # through different paths or explicit root selections. A single global
    # seen set and input-work counter cover empty DAGs as well as requirements.
    visited = set()
    result = []
    work = 0

    def visit(key, depth):
        nonlocal work
        require(depth < 128 and key not in visited, "dependency group cycle, repeated include or nesting bound")
        require(key in groups, "unknown dependency group")
        visited.add(key)
        for item in seq(groups[key]):
            work += 1
            require(work <= MAX_GROUP_ITEMS, "dependency group input-work bound")
            if isinstance(item, str):
                result.append(_requirement(item, environment_only=True))
            else:
                d = obj(item, ("include-group",))
                visit(exact_name(d["include-group"]), depth + 1)
            require(len(result) <= MAX_EDGES, "dependency group expansion exceeds bounds")

    for key in keys:
        visit(key, 0)
    return result


def _assert_requirement_edges(requirements, edges, selected):
    require(set(requirements) == set(edges), "lock edges differ from active requirements")
    for name, rs in requirements.items():
        expected = set()
        for r in rs:
            require(r.specifier.contains(selected[name], prereleases=True), "locked version violates requirement")
            expected.update(normal(x) for x in r.extras)
        require(expected == edges[name], "locked extras differ from active requirements")


def _select_wheel(entry, ranks):
    candidates = []
    seen = set()
    for a in seq(entry["wheels"], 200):
        filename, h, size = _artifact(a)
        require(filename not in seen, "duplicate wheel filename")
        seen.add(filename)
        n, v, build, tags = parse_wheel_filename(filename)
        require(str(n) == entry["name"] and str(v) == entry["version"], "wheel identity mismatch")
        require(not build, "wheel build tags unsupported")
        compatible = [ranks[t] for t in tags if t in ranks]
        if compatible:
            candidates.append((min(compatible), filename, h, size, a["url"]))
    require(bool(candidates), "no approved compatible wheel")
    rank, f, h, size, url = sorted(candidates)[0]
    require(sum(c[0] == rank for c in candidates) == 1, "ambiguous equally ranked wheels")
    return Wheel(entry["name"], entry["version"], f, url, h, size)


def build_plan(lock_bytes, project_bytes, target, *, root, root_extras=(), groups=()):
    """Return an immutable closure or fail closed. No files read beyond supplied bytes."""
    try:
        return _build_plan(lock_bytes, project_bytes, target, root=root, root_extras=root_extras, groups=groups)
    except Unsupported:
        raise
    except (ValueError, TypeError, KeyError, UnicodeError, OverflowError, RecursionError) as e:
        raise Unsupported("unsupported or invalid lock/project input") from e


def _build_plan(lock_bytes, project_bytes, target, *, root, root_extras, groups):
    require(packaging.__version__ == "26.4", "trusted packaging tool version mismatch")
    require(isinstance(target, Target), "explicit frozen target required")
    require(isinstance(root_extras, tuple) and isinstance(groups, tuple), "explicit tuple of extras/groups required")
    ranks = target.ranks()
    root = exact_name(root)
    root_extras = tuple(_extra_list(list(root_extras)))
    groups = tuple(_groups(list(groups)))
    lock = obj(
        toml(lock_bytes, MAX_LOCK), ("version", "revision", "requires-python", "package"), ("resolution-markers",)
    )
    require(
        type(lock["version"]) is int
        and lock["version"] == 1
        and type(lock["revision"]) is int
        and lock["revision"] == 5,
        "unsupported uv.lock schema",
    )
    _spec(lock["requires-python"], target)
    if "resolution-markers" in lock:
        require(_branch(lock["resolution-markers"], target) == 1, "ambiguous lock resolution")
    doc = toml(project_bytes, MAX_PROJECT)
    project = doc.get("project")
    require(isinstance(project, dict) and normal(project["name"]) == root, "root project identity mismatch")
    require("dynamic" not in project or project["dynamic"] == [], "dynamic project metadata unsupported")
    expected_root_version = version(project["version"])
    _spec(project["requires-python"], target)
    require(not (set(project) & {"dependency-groups", "sources"}), "unsupported project fields")
    # Any overrides can change how the lock was generated. This subset accepts
    # no project-specific uv source/index/override/constraint/workspace config.
    tool = doc.get("tool", {})
    require(isinstance(tool, dict), "malformed project tool table")
    require("uv" not in tool or tool["uv"] == {}, "uv project source or resolution config unsupported")
    root_reqs = [_requirement(x, environment_only=True) for x in seq(project.get("dependencies", []))]
    options = _table(project.get("optional-dependencies", {}))
    pgroups = _table(doc.get("dependency-groups", {}))
    require(
        len(root_reqs) + sum(map(len, options.values())) + sum(map(len, pgroups.values())) <= MAX_EDGES,
        "project dependency declaration bounds",
    )
    # Validate even unselected root declarations; they cannot introduce
    # context-sensitive extra/group markers into this narrow profile.
    checked_options = {k: [_requirement(x, environment_only=True) for x in ls] for k, ls in options.items()}
    for extra in root_extras:
        require(extra in checked_options, "unknown root extra")
        root_reqs.extend(checked_options[extra])
    for ls in pgroups.values():
        for item in ls:
            if isinstance(item, str):
                _requirement(item, environment_only=True)
            else:
                d = obj(item, ("include-group",))
                require(exact_name(d["include-group"]) in pgroups, "unknown dependency group")
    root_reqs.extend(_group_requirements(pgroups, groups))
    require(len(root_reqs) <= MAX_EDGES, "root dependency count exceeds bounds")

    entries = {}
    root_entry = None
    identities = set()
    edge_count = 0
    for e in seq(lock["package"], MAX_PACKAGES):
        p = obj(
            e,
            ("name", "version", "source"),
            (
                "dependencies",
                "optional-dependencies",
                "dev-dependencies",
                "metadata",
                "wheels",
                "sdist",
                "resolution-markers",
            ),
        )
        name = exact_name(p["name"])
        ver = version(p["version"])
        is_root = name == root
        _source(p["source"], is_root)
        identity = (name, str(ver))
        require(identity not in identities, "duplicate package identity")
        identities.add(identity)
        if is_root:
            require(root_entry is None and ver == expected_root_version, "root version or uniqueness mismatch")
            require(
                "wheels" not in p and "sdist" not in p and "resolution-markers" not in p,
                "unexpected root distribution or branch",
            )
            root_entry = p
        else:
            require("wheels" in p, "missing package wheels")
            require("dev-dependencies" not in p, "nonroot dev groups unsupported")
            # Validate even inactive artifact URLs/hash fields; never download an sdist.
            if "sdist" in p:
                _artifact(p["sdist"], False)
            wheel_names = set()
            for f in seq(p["wheels"], 200):
                filename, _, _ = _artifact(f)
                require(filename not in wheel_names, "duplicate wheel filename")
                wheel_names.add(filename)
                n, v, build, _ = parse_wheel_filename(filename)
                require(str(n) == name and v == ver and not build, "wheel identity/build mismatch")
        lists = [seq(p.get("dependencies", []))]
        for field in ("optional-dependencies", "dev-dependencies"):
            lists.extend(_table(p.get(field, {})).values())
        for ls in lists:
            edge_count += len(ls)
            require(edge_count <= MAX_EDGES, "lock edge count exceeds bounds")
            for dep in ls:
                _edge(dep, environment_only=is_root)
        if "metadata" in p:
            # Informational only: validate a narrow shape but never use these
            # claims in place of authoritative pyproject/wheel requirements.
            edge_count += _lock_metadata(p["metadata"])
            require(edge_count <= MAX_EDGES, "lock metadata/dependency bounds")
        branch = _branch(p["resolution-markers"], target) if "resolution-markers" in p else 1
        require(branch <= 1, "ambiguous package resolution")
        if not is_root and branch == 1:
            entries.setdefault(name, []).append(p)
    require(root_entry is not None, "missing editable root")

    for key in root_extras:
        require(key in root_entry.get("optional-dependencies", {}), "missing locked root extra")
    for key in groups:
        require(key in root_entry.get("dev-dependencies", {}), "missing locked root group")

    selected = {}
    active_extras = {}
    dep_maps = {}

    def active(p, extras, group_keys=()):
        ls = list(p.get("dependencies", []))
        for x in extras:
            require(x in p.get("optional-dependencies", {}), "unknown locked package extra")
            ls.extend(p["optional-dependencies"][x])
        for g in group_keys:
            ls.extend(p["dev-dependencies"][g])
        result = {}
        for d in ls:
            if not _matches(d.get("marker"), target, extras):
                continue
            n = d["name"]
            require(n != root, "dependency edge to editable root unsupported")
            candidates = entries.get(n, [])
            if "version" in d:
                candidates = [e for e in candidates if e["version"] == d["version"]]
            require(len(candidates) == 1, "absent or ambiguous active dependency")
            chosen = candidates[0]
            if n in selected:
                require(selected[n] is chosen, "conflicting active package versions")
            selected[n] = chosen
            result.setdefault(n, set()).update(d.get("extra", []))
            active_extras.setdefault(n, set()).update(d.get("extra", []))
        return result

    roots = active(root_entry, root_extras, groups)
    _assert_requirement_edges(
        _active_requirements(root_reqs, target, root_extras), roots, {n: selected[n]["version"] for n in roots}
    )
    # Fixed point: extras may be unioned via multiple inbound edges; a
    # dependency cycle terminates when the required extra set stops changing.
    processed = {}
    iterations = 0
    while True:
        pending = sorted(n for n in selected if processed.get(n) != frozenset(active_extras[n]))
        if not pending:
            break
        require(len(processed) <= MAX_PACKAGES, "closure bounds")
        for n in pending:
            iterations += 1
            require(iterations <= MAX_EDGES, "closure convergence bound")
            current = frozenset(active_extras[n])
            dep_maps[n] = active(selected[n], tuple(sorted(current)))
            processed[n] = current
    packages = tuple(
        Package(
            n,
            selected[n]["version"],
            tuple(sorted(active_extras[n])),
            tuple((d, tuple(sorted(extras))) for d, extras in sorted(dep_maps[n].items())),
            _select_wheel(selected[n], ranks),
        )
        for n in sorted(selected)
    )
    require(sum(p.wheel.size for p in packages) <= MAX_ALL_WHEELS, "wheel closure too large")
    return Plan(
        root, str(expected_root_version), sha(lock_bytes), sha(project_bytes), target, root_extras, groups, packages
    )


def _file_path(path):
    require(
        isinstance(path, str)
        and path
        and len(path) <= 512
        and path.isprintable()
        and "\\" not in path
        and ":" not in path
        and not path.startswith("/")
        and all(x not in ("", ".", "..") for x in path.split("/")),
        "unsafe wheel member path",
    )
    require(not path.lower().endswith(".pth"), "wheel .pth files unsupported")
    parts = PurePosixPath(path).parts
    require(len(parts) <= MAX_PATH_DEPTH, "wheel member path depth bound")
    # site.py can automatically import these top-level modules/packages at
    # interpreter startup. Reject all dotted suffixes, including py/pyc/native.
    stem = parts[0].casefold().split(".", 1)[0]
    require(stem not in ("sitecustomize", "usercustomize"), "wheel startup customization unsupported")
    require(not any(x.lower().endswith(".data") for x in parts), "wheel relocation data unsupported")
    require(not any(x.lower().endswith(".dist-info") for x in parts[1:]), "nested dist-info unsupported")


def _headers(data):
    require(len(data) <= MAX_METADATA, "metadata exceeds bound")
    text = data.decode("utf-8", errors="strict")
    require("\x00" not in text, "metadata contains NUL")
    message = BytesParser(policy=policy.default).parsebytes(data)
    require(
        not message.defects and not any(getattr(v, "defects", ()) for _, v in message.items()), "malformed metadata"
    )
    return message


def _single(message, key):
    values = message.get_all(key, [])
    require(len(values) == 1, "missing or duplicate metadata header")
    return string(str(values[0]), 4096)


class _ArchiveBudget:
    def __init__(self):
        self.expanded = 0
        self.members = 0
        self.paths = {}

    def charge(self, expanded, members, paths):
        self.expanded += expanded
        self.members += members
        require(self.expanded <= MAX_ALL_EXPANDED and self.members <= MAX_ALL_MEMBERS, "aggregate wheel archive bounds")
        for folded, entry in paths.items():
            existing = self.paths.get(folded)
            # Identically spelled shared directories are permitted. A file
            # may have only one owner and may not shadow an implicit directory.
            require(
                existing is None or (existing == entry and entry[1]),
                "cross-wheel member collision or file-directory shadow",
            )
            self.paths[folded] = entry
            require(len(self.paths) <= MAX_LOGICAL_PATHS, "aggregate wheel logical path bound")


def _register_path(paths, path, directory):
    parts = path.split("/")
    for i in range(1, len(parts) + 1):
        name = "/".join(parts[:i])
        entry = (name, i < len(parts) or directory)
        key = name.casefold()
        old = paths.get(key)
        require(old is None or (old == entry and entry[1]), "wheel case collision or file-directory shadow")
        paths[key] = entry
        require(len(paths) <= MAX_LOGICAL_PATHS, "wheel logical path bound")


def _read_wheel(archive, pkg, target, selected, budget):
    w = pkg.wheel
    require(
        isinstance(archive, bytes) and len(archive) == w.size and sha(archive) == w.sha256, "wheel size/hash mismatch"
    )
    with zipfile.ZipFile(io.BytesIO(archive)) as z:
        members = z.infolist()
        require(0 < len(members) <= MAX_MEMBERS, "wheel member bounds")
        file_map = {}
        folded = set()
        paths = {}
        expanded = 0
        for f in members:
            require(f.orig_filename == f.filename, "wheel member NUL or normalization")
            path = f.filename.removesuffix("/") if f.is_dir() else f.filename
            _file_path(path)
            require(path.casefold() not in folded, "duplicate or case-colliding member")
            folded.add(path.casefold())
            _register_path(paths, path, f.is_dir())
            mode = stat.S_IFMT(f.external_attr >> 16)
            require(mode in (0, stat.S_IFDIR if f.is_dir() else stat.S_IFREG), "nonregular wheel member")
            require(not f.flag_bits & 1, "encrypted wheel member")
            require(f.compress_type in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED), "unsupported compression")
            require(
                0 <= f.file_size <= MAX_MEMBER and f.file_size <= max(1, f.compress_size) * 1000,
                "wheel member expansion limit",
            )
            expanded += f.file_size
            require(expanded <= MAX_EXPANDED, "wheel expansion limit")
            if f.is_dir():
                require(f.file_size == 0, "nonempty directory entry")
                continue
            file_map[path] = f
        # Charge before reading/decompressing any member in the current wheel.
        budget.charge(expanded, len(members), paths)
        prefixes = {
            name for name, directory in paths.values() if "/" not in name and name.casefold().endswith(".dist-info")
        }
        require(len(prefixes) == 1, "wheel must contain exactly one dist-info directory")
        dist = prefixes.pop()
        # Distribution and version must match filename/plan. No normalization
        # ambiguity is admitted in this initial subset.
        require(dist == f"{pkg.name.replace('-', '_')}-{pkg.version}.dist-info", "dist-info identity mismatch")
        metadata_path, wheel_path, record_path = (f"{dist}/{x}" for x in ("METADATA", "WHEEL", "RECORD"))
        require({metadata_path, wheel_path, record_path} <= file_map.keys(), "missing wheel metadata")
        require(
            all(file_map[p].file_size <= MAX_METADATA for p in (metadata_path, wheel_path, record_path)),
            "wheel metadata bounds",
        )
        require(
            not ({f"{dist}/RECORD.jws", f"{dist}/RECORD.p7s"} & file_map.keys()), "signed-wheel extensions unsupported"
        )

        m = _headers(z.read(metadata_path))
        require(_single(m, "Metadata-Version") in SUPPORTED_METADATA_VERSIONS, "unsupported METADATA version")
        require(not m.get_all("Dynamic", []), "dynamic wheel metadata unsupported")
        require(
            normal(_single(m, "Name")) == pkg.name and str(version(_single(m, "Version"))) == pkg.version,
            "wheel METADATA identity mismatch",
        )
        _spec(_single(m, "Requires-Python"), target)
        provided = [normal(str(x)) for x in m.get_all("Provides-Extra", [])]
        extras = set(provided)
        require(len(extras) == len(provided) and set(pkg.extras) <= extras, "duplicate or missing wheel extra")
        requirements = [_requirement(str(x)) for x in m.get_all("Requires-Dist", [])]
        _assert_requirement_edges(
            _active_requirements(requirements, target, pkg.extras), {n: set(v) for n, v in pkg.dependencies}, selected
        )

        wm = _headers(z.read(wheel_path))
        pure = _single(wm, "Root-Is-Purelib").lower()
        require(_single(wm, "Wheel-Version") == "1.0" and pure in ("true", "false"), "unsupported WHEEL metadata")
        tags = set()
        for tag in wm.get_all("Tag", []):
            tags.update(parse_tag(string(str(tag))))
        _, _, _, filename_tags = parse_wheel_filename(w.filename)
        require(tags == filename_tags and bool(tags & target.ranks().keys()), "wheel tag metadata mismatch")
        require(
            (pure == "true") == all(t.abi == "none" and t.platform == "any" for t in tags),
            "wheel purity and platform tags mismatch",
        )

        record_bytes = z.read(record_path)
        rows = list(csv.reader(io.StringIO(record_bytes.decode("utf-8"), newline=""), strict=True))
        require(len(rows) == len(file_map), "RECORD membership mismatch")
        seen = set()
        for row in rows:
            require(len(row) == 3, "invalid RECORD row")
            path, digest, size = row
            _file_path(path)
            require(path in file_map and path not in seen, "RECORD path mismatch")
            seen.add(path)
            if path == record_path:
                require(digest == size == "", "RECORD self row must be empty")
                continue
            require(size == str(file_map[path].file_size), "RECORD size mismatch")
            expected = "sha256=" + base64.urlsafe_b64encode(hashlib.sha256(z.read(path)).digest()).decode().rstrip("=")
            require(digest == expected, "RECORD digest mismatch")
        require(seen == set(file_map), "RECORD coverage mismatch")


def verify_wheelhouse(plan, wheels):
    """Validate provided wheel bytes and exact dependency metadata; never extract."""
    try:
        require(packaging.__version__ == "26.4", "trusted packaging tool version mismatch")
        require(isinstance(plan, Plan) and isinstance(wheels, dict), "invalid verification input")
        require(set(wheels) == {p.wheel.filename for p in plan.packages}, "wheelhouse membership mismatch")
        selected = {p.name: p.version for p in plan.packages}
        budget = _ArchiveBudget()
        for p in plan.packages:
            _read_wheel(wheels[p.wheel.filename], p, plan.target, selected, budget)
        return {
            "wheel_count": len(plan.packages),
            "expanded_bytes": budget.expanded,
            "archive_members": budget.members,
            "closure_sha256": plan.closure_digest(),
            "wheel_manifest_sha256": sha(canonical(plan.wheel_manifest())),
        }
    except Unsupported:
        raise
    except (
        ValueError,
        TypeError,
        KeyError,
        UnicodeError,
        OverflowError,
        RuntimeError,
        NotImplementedError,
        zipfile.BadZipFile,
        csv.Error,
        RecursionError,
    ) as e:
        raise Unsupported("unsupported or malformed wheel") from e


def verify_pair(base, head):
    """Require same frozen closure; retain each arm's source lock/pyproject digests."""
    require(isinstance(base, Plan) and isinstance(head, Plan), "paired plans required")
    require(
        (base.root, base.root_version, base.target, base.root_extras, base.groups)
        == (head.root, head.root_version, head.target, head.root_extras, head.groups),
        "paired profile mismatch",
    )
    require(base.closure_digest() == head.closure_digest(), "unequal arm dependency closures")
    return {
        "closure_sha256": base.closure_digest(),
        "base_lock_sha256": base.lock_sha256,
        "head_lock_sha256": head.lock_sha256,
        "base_project_sha256": base.project_sha256,
        "head_project_sha256": head.project_sha256,
        "wheel_manifest_sha256": sha(canonical(base.wheel_manifest())),
    }
