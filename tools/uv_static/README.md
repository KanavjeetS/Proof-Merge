# Optional static uv.lock intake checker (Wave A)

**Status: synthetic tests only. Source-tree developer tool, not integrated with normal Proof-Merge admission/runner, not a working external project adapter, no eligible external case or benchmark credit.** A static plan is input validation, not proof of isolation, source license, candidate execution, installed package provenance or detector accuracy.

## Files and verified tool dependency

- `uv_static.py`: opt-in parser and wheel-byte validator; no calls to uv, pip, subprocess, package index, network, install, extract or import of candidate code/dependencies.
- `test_uv_static.py`: synthetic TOML + in-memory synthetic wheels. No external packages are imported by the tests except preinstalled trusted packaging tooling.
- `requirements-static-tool.txt`: separate optional verifier-only pin. Use `packaging==26.4`, wheel hash SHA256 `81383611a09c1bc0b08b76e0fd5829d7c6824c65b27a6aee339da133f4233ea2` from the [official PyPI distribution detail](https://pypi.org/project/packaging/26.4/#files). The official page reports the publishing repository pypa/packaging, GitHub publishing commit 8fb1b46edad14e6fa2f0af581d65d7567f70e3b0 and GitHub Actions PyPI Publish attestation verified by PyPI. We inspected the official metadata, did not independently verify the attestation or download this wheel. Local tests used already installed packaging 26.4 on Python 3.12.16. In a future authorized verifier environment install only the hash-pinned, reviewed tool wheel offline; never import from untrusted candidate paths. The candidate module checks this exact tool version at invocation.

## Run the standalone tool checks

From the repository root, create a separate verifier venv. The only installed tool dependency is the explicitly
hash-pinned wheel of `packaging`; no candidate package is installed. Select a trusted, already verified local wheelhouse
for offline setup (or CI fetches this single tool wheel from official PyPI with the same hash):

```bash
python -m venv /path/to/disposable-verifier
verifier=/path/to/disposable-verifier/bin/python
"$verifier" -m pip --isolated install --no-index --find-links /path/to/trusted-tool-wheels \
  --require-hashes --no-deps --only-binary=:all: --disable-pip-version-check \
  -r tools/uv_static/requirements-static-tool.txt
"$verifier" -B -m unittest discover -s tools/uv_static -v
```

This developer tool has no candidate runner or network downloader. The public Python API is
`Target`, `build_plan`, `verify_pair` and `verify_wheelhouse`, imported from `tools.uv_static.uv_static`
when launching trusted code from the repository root. Supply bounded, already held immutable bytes and an independently
approved exact target profile; do not guess the guest ABI/libc/tags from the verifier host. Usage shape (inputs are supplied
by an independent preparation process; no example external candidate has been admitted):

```python
from tools.uv_static.uv_static import build_plan, verify_pair, verify_wheelhouse

base = build_plan(base_lock_bytes, base_pyproject_bytes, approved_target, root=approved_root)
head = build_plan(head_lock_bytes, head_pyproject_bytes, approved_target, root=approved_root)
paired = verify_pair(base, head)
verified = verify_wheelhouse(base, immutable_wheel_bytes_by_filename)
```

The `Unsupported` exception means reject, not fall back to unrestricted tools; no output authorizes execution. For actual
admission independently regenerate both plans and bind the receipts to immutable input trees, profile, image and custody.
Default application runtime, CLI commands, legacy requirements admission and `tests/` suite do not import the tool or require
its dependency. The quality workflow runs these synthetic checks in a separate verifier venv.

## Supported subset

- uv.lock version 1/revision 5, bounded UTF-8 TOML keys, one static-version matching editable root (`source={editable="."}`), no dynamic metadata, no other editable/path/Git/workspace/direct URL source. Registry source is exactly `https://pypi.org/simple`. Project name, version and requires-python must match the frozen profile. Optional root extras and groups are explicit; bounded group inclusion (single visit per selected group over entire closure, no repeated includes, even shared paths), global input-work and declaration bounds, reject cycles/unknown groups. Root declarations, root lock edges, dependency-group declarations, and lock resolution markers are environment-only: `extra`, `extras`, `dependency_groups` unsupported. Nonroot dependency markers may use singular `extra` only as positive normalized literal equality (`extra == "nonempty-canonical-name"`); reject other operators (including `!=`, `in`, `not in`), reversed operands, empty/non-name literals. The evaluation contexts are selected extras, OR empty when no extras are selected. This intentionally conservative monotone language supports bounded fixed-point union; a full pip resolver can use other semantics and may intentionally union base with selected extra predicates. This is narrowing supported syntax, not a claim of runtime exploit or a replacement for pip resolution. The exact pinned packaging tool private marker atom AST is inspected structurally (no generic unsupported marker interpretation); context set markers remain unsupported. Conservatively reject even quoted occurrences of forbidden context tokens in normalized marker syntax.
- Frozen target CPython 3.14.4, Linux x86_64, explicit platform release/version fields, and a supplied ordered set of approved singleton wheel tags. Pure Python py3/py314 none-any or CP314 CP314 approved manylinux2_17/24/28 and manylinux2014 x86_64 tags only; no host sys_tags. A complete marker environment overrides host marker values. PEP508 marker evaluation is handled by trusted packaging. No implicit target inference.
- Static graph traversal of active locked dependency branches (not solving versions); select one package identity per active edge, reject ambiguity/conflicting versions, repeated identities and malformed/unknown fields. Bounded fixed point unions extras contributed by multiple paths; cycles among package dependencies must converge. Root selected requirements and wheel METADATA active Requires-Dist are compared to exact dependency edges (name/version constraints/extras), including selected marker semantics. No arbitrary interpretation of uv resolution configuration; unsupported formats fail closed. Informational uv metadata admits only bounded `requires-dist`, `provides-extras`, and `requires-dev` fields with validated name/specifier/extras/marker shape; it is never authoritative compared with pyproject or actual wheel METADATA. Malformed `tool` or dynamic metadata fail closed.
- Exact selected wheel path URL, version/name parsed from filename, unique target-rank selection, SHA256 and size. Inactive registry artifact records are checked structurally too. sdist metadata may exist in the lock, but no sdist is selected, fetched, built or executed. No build tags, abi3, musllinux, macOS/Windows, free-threaded or nonapproved platform profiles. Wheel bytes are supplied by the caller; digest/size verified before ZIP inspection, bounded archive/member sizes and compression ratio; cumulative 256 MiB expanded, 40,000 explicit ZIP members and 100,000 logical paths across selected wheelhouse (32 path components maximum). Charge per archive before reading/decompressing any member; report aggregate byte/member counts. Block absolute/traversal/colon/backslash/NUL/duplicate/casefold-colliding member paths, symlinks/nonregular types, encryption, forbidden compression, .pth hooks, top-level `sitecustomize`/`usercustomize` modules/packages and all dotted suffixes, .data wheel relocation, nested dist-info, shadowed directory, extra signed RECORD extensions. Casefold paths and implied directories across every wheel; reject cross-wheel duplicate file, file-directory shadow and ambiguous casing, allow identical shared directory strings. Dist-info count is case-insensitive. Exactly one matching dist-info with bounded METADATA/WHEEL/RECORD. Require one supported core Metadata-Version (2.1–2.4 only), no `Dynamic` headers and no parsed header defects. Require every regular file listed exactly once in RECORD, correct sha256 and sizes, empty self hash/size; exact WHEEL tags vs filename, purity/platform consistency, Requires-Python, Name, Version, active Requires-Dist and selected extra metadata checks. No extraction and no package import.
- `verify_pair` refuses unequal paired dependency closure, profile, root identity/extras/groups. Return both raw lock/project SHA256, abstract closure SHA256 and wheel manifest SHA256. This checks byte identity and closure consistency, not comparable runtime or installed package state. `verify_wheelhouse` accepts only exact filenames in plan. In integration regenerate plans from actual raw Git bytes, validate profile provenance, verify all wheel bytes and pair; **do not accept a caller-constructed Plan as admission or treat its hash as a signature**.

## Tests / known gaps

Command: `python -B -m unittest discover -s tools/uv_static -v` passed **41/41** on this machine, including positive marker/groups/extras closure, native-tag preference, exact wheelhouse receipt and paired raw lock digests with same closure, negative branch ambiguity and duplicate identities, host marker independence, wrong versions/unknown extra/group cycle, bad target/source/URL/hash/size/tag, wheel metadata mismatch/missing or hidden dependency, malformed RECORD/membership/hash, symlink/duplicate/case collision/path escape/.pth/.data/nested dist-info, repeated empty group DAG, global group traversal limit, cross-wheel collisions and file-directory shadows, aggregate wheel bounds, startup customization hooks, case-insensitive extra dist-info, metadata version/Dynamic/header defects, equal root version, forbidden root and resolution contexts, malformed project tool table and lock informational metadata; negative/empty/nonliteral/reversed extra predicate rejection on both lock and wheel sides, positive extras union and empty-context behavior. Early fixture serializer failed to encode boolean TOML (test generation, not validator); corrected and reran full suite successfully. No actual uv-produced lock and external wheel closure was executed in these tests; package code never imported.

Local integration verification: the optional suite passed on Python 3.12.16; main `ruff check .` and `mypy` passed;
the main module harness passed all 40 modules (361 discovered tests, 215 executed, 146 skipped with PostgreSQL and
Docker disabled). The reviewed verifier module AST is identical after formatting and removing an unused import. The new
CI step targets Python 3.11 separately; remote CI and actual external wheel admission are not claimed by this local check.

This is deliberately narrower than the full uv.lock spec and generic wheel installation. In particular:

- Current SQLModel has dynamic version metadata and an editable package without a static locked version; this implementation **rejects it**. Do not invent a root version or normalize a candidate's source lock to make it pass. A later reviewed case-specific profile may statically pin literal source version and validate actual root dynamic metadata, or use a naturally static-compatible public development revision. No eligible external revision is accepted yet.
- Additional legitimate uv metadata/configuration, ambiguous environment marker resolution, alternatives of same version with distinct source, workspace packages, dynamic dependencies, source builds, platform families and valid wheel relocation/signed-record variants are unsupported. Unknown formats fail closed; this is not a general uv parser and does not claim support for all valid wheel schemas.
- Fixed-point extras union and group recursion are implemented with bounds and a positive multi-hop case; independent reviewer previously verified diamond extra union, cyclic package graph and explicit version/source branch cases outside this suite. Repeated include DAGs are intentionally unsupported even when acyclic. Marker branch checks rely on packaging 26.4 and a fully specified target; test on actual target interpreter and approved libc profile before enabling.
- No trusted downloader, verified provider VM, content/licence review, isolated offline installation or authoritative PostgreSQL/model observer is implemented in Wave A. RECORD verifies integrity of payload matching lock's wheel hash; it does not certify benign package behavior. An external package may execute arbitrary code if eventually installed/imported. Static package requirement matching is a selected-environment consistency check, not a full resolver.
- Tool pin metadata is public source evidence, not independently checked release attestation or proof that installed local tooling matches the exact wheel byte hash.

## Integration gates (future reviewed waves, not executed)

1. Place module under a **new explicit** compatibility verifier namespace; import packaging lazily only for a separately approved opt-in profile, leaving existing fixed requirements path intact and default. Add separately hash-pinned optional tool extra/config in reviewed repo change; no production requirement or implicit profile fallback. New registry/manifest version retaining old schemas, no rewriting prior evidence.
2. Build plans from immutable source trees, requiring real license hashes, approved target/profile signature or independent custody, exact pyproject/uv.lock digests and source identity. Verify wheel manifest and wheel bytes before any installation. Compare both plans via verify_pair, then bind to canonical admission/runner digest additionally including actual wheel/image/verifier and trusted wrapper digests. Freeze environment/fixture and registry before running. Recompute on preflight, preparation, replay and independent scoring. No caller-invented receipts or unchecked Plan instances.
3. Use separate disposable, independently approved guest boundary, bounded no-cost operation, no credentials/public routes/mounts. Trusted downloader can stage verified data to guest before deny-all only with approved hosts; retest deny-all via provider readback and negative probes before wheel install, root source import, or external code. Offline wheel-only install --no-index --require-hashes --no-deps --only-binary=:all:, pip check; no root package build. Verify actual interpreter/ABI/libc, immutable wheel hashes, imported exact root source and approved wrapper identity. Authoritative SQL measured from separate privileged PostgreSQL telemetry role, not in-process SQLite; no app access to reset telemetry. Exact HTTP oracle and linked replay on same pinned environment; terminal error/cancel/cleanup testing. First actual development case needs independent verification and no holdout credit.
4. Complete blinded external holdout only with genuinely independent curator and custody protocol and >=100 independent eligible clean groups; do not count tests or parser admission as project benchmark evidence.

The initial candidate was reviewed and tested in separate scratch; local source-tree integration changed only the optional tool subtree, README link, and isolated quality CI step. Application runtime, pyproject, normal admission, Vercel and other repositories remain untouched.
