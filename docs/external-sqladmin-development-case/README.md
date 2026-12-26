# SQLAdmin external development evidence

**Scope:** one known, externally authored regression family, not a blind or statistically independent holdout. We reproduced [SQLAdmin PR #1173](https://github.com/smithyhq/sqladmin/pull/1173), which fixes repeated relationship reads on dotted list/export columns. The public source is BSD-3-Clause; see the included upstream license notice. This is a stand-alone development experiment. It did not run Proof-Merge's detector, does not measure detector accuracy, and was not incorporated into the production demo.

## Immutable provenance

- Buggy immediate parent: `f16ca8d78aa0f2cad8f577c3746ec3d8e4f2ac8d`; archive SHA-256 `2713f2b91c5c2e8f818f99a17051dc359e981426ae70f242c69792a57f89d534`.
- Merged fixed commit: `2d5dab7b5ffd0f98512093d14ecfb15402c76996`; archive SHA-256 `4e074ef1aef7ed1e18f1bd72021b065be241b7e17adde0e9f46677ae0ed4e9a6`.
- All 178 files per archive checked byte-for-byte against the corresponding public Git tree blob hashes before execution; identical license Git blob `95ba327cee6c9b9dc2c2c1138c4fff38e6e5d3a3`. Source files are fetched by exact public URL; not bundled here.
- Both revisions have the same dependency declaration Git blob `74e22bdcc88066711197de4c0f7b2d17019ad271` and uv.lock blob `25f03f2eafab3727881817c4706359f5fd7c7481`. The selected 24 compatible wheels' filenames, versions, exact size and SHA-256 come from this lock. Installation was offline, using exact hashes, `--no-index --require-hashes --no-deps --only-binary=:all:`; no dependency resolution, source distributions or package builds. The recovery-arm `pip check` returned no broken requirements.
- Original upstream test: fixed `tests/test_views/test_view_sync.py`, blob `a26c4008033f473b679f9bca9c5a69f604fca546`, SHA-256 `6f8b3dae1a528e4e22433222c14104ac16dd3d08f1996231b50e248c26d48b7a`; function `test_dotted_list_column_is_loaded_with_the_rows`. The test is taken directly from the fixed revision and used on both revisions unchanged.
- The unmodified original function checks a deterministic CSV response, then asserts a constant number of statements when going from 1 to 3 addresses. The additionally authored harness observes SQLite DBAPI trace counts on the same list/export paths and checks complete deterministic CSV bytes for both sizes.

## Outcome

| Rows | Endpoint | Buggy SELECTs | Fixed SELECTs |
|---:|---|---:|---:|
| 1 | List | 4 | 4 |
| 3 | List | 6 | 4 |
| 1 | CSV export | 3 | 3 |
| 3 | CSV export | 5 | 3 |

The buggy upstream oracle exited 3 at the **expected growth assertion**, line 1105: `assert len(_statements_during(list_page)) == list_statements`. Fixed oracle passed (exit 0). Both trace runs passed exact CSV checks; corresponding list and CSV response SHA-256 values match between revisions at both row sizes.

There is an independent measurement mechanism relative to the original SQLAlchemy event counter: `sqlite3.Connection.set_trace_callback`. **It is supplemental, same-process telemetry**, not an authoritative external or tamper-resistant observer. These are integer statement counts at two tested sizes, not latency, throughput, a large-sample scaling claim or a production benchmark. The TestClient exercised the application request path without exposing a public network route. A Starlette HTTPX/TestClient deprecation warning appeared but did not fail either run.

## Reproduce safely

Use a fresh disposable microVM per arm, **not** your laptop or an unrestricted runner. The measured runs used a Vercel managed image pinned to `vercel/sandbox/universal@sha256:839b03a57b75a364d69aa3c13f26a7f48205eac8c7d436f50c7296b11f87f622`, iad1, amd64, 2 vCPUs, 4096 MB, 480-second hard timeout, no public routes/mounts or injected credentials, nonpersistent. Actual Python 3.14.4, kernel 6.18.67, x86_64 and SQLite 3.46.1 matched across the complete receipt-recovery arms. The boot hashes differed.

1. Transfer `bootstrap-v2.tar.gz` into a fresh microVM. Independently verify its exact SHA-256 and the six known regular-file paths before extracting into a new empty directory. Do not use unrestricted tar extraction. The measured connector received the same hash-checked archive and extracted it; the downloader then verified the five pinned input-file hashes. The following explicit pre-extraction check is recommended for any new reproduction:

```bash
cd /vercel
python3 -I -B - <<'PYCODE'
from pathlib import Path
import hashlib, tarfile
archive = Path("bootstrap-v2.tar.gz")
assert hashlib.sha256(archive.read_bytes()).hexdigest() == "efa3c8c6d1c58f82df235649a78f021e36aced036e493f97188c646ca41f1845"
expected = {"source-trees.json", "wheel-manifest.json", "requirements-cp314.txt",
            "verify_and_stage.py", "run_arm.py", "download_pinned.py"}
with tarfile.open(archive, "r:gz") as t:
    members = t.getmembers()
    assert len(members) == len(expected) and {m.name for m in members} == expected
    assert all(m.isfile() and 0 < m.size <= 100_000 for m in members)
    destination = Path("sqladmin-development")
    destination.mkdir(exist_ok=False)
    for member in members:
        with (destination / member.name).open("xb") as out:
            out.write(t.extractfile(member).read())
PYCODE
cd /vercel/sqladmin-development
```

All scripts/manifest hashes are in `sqladmin-development-evidence.json`. The three exact executed Python scripts are contained in the immutable bootstrap archive; they are not importable Proof-Merge modules or included in its normal test/lint scope. The steps below assume that checked extraction directory; adjust paths if you use the connector's direct archive extraction instead.
2. Restrict initial network policy to the exact public download domains `codeload.github.com` and `files.pythonhosted.org`; verify policy via provider readback. Run only the trusted, standard-library downloader (not the downloaded code). It rejects redirects, restricts URL hosts, and checks exact archive/wheel SHA-256 and byte lengths before returning.
3. Change network policy to deny-all, independently read back the provider policy, and test that DNS/HTTPS to both previous hosts and example.com fails and metadata TCP cannot connect. Abort if any isolation gate fails. No external code or package installation is allowed before this gate.
4. Under a cleared environment, verify all Git blobs and wheel hashes, then stage verified files and install offline, using an isolated virtual environment. Example after extracting into `/vercel/sqladmin-development`:

```bash
env -i PATH=/usr/local/bin:/usr/bin:/bin HOME=/tmp LANG=C.UTF-8 python3 -I -B /vercel/sqladmin-development/download_pinned.py
# Provider policy change and independent negative egress check MUST occur here, before the commands below.
cd /vercel/sqladmin-development
env -i PATH=/usr/local/bin:/usr/bin:/bin HOME=/tmp LANG=C.UTF-8 python3 -I -B verify_and_stage.py --stage
env -i PATH=/usr/local/bin:/usr/bin:/bin HOME=/tmp LANG=C.UTF-8 python3 -I -B -m venv /vercel/sqladmin-development/sqlbench-venv
env -i PATH=/usr/local/bin:/usr/bin:/bin HOME=/tmp LANG=C.UTF-8 /vercel/sqladmin-development/sqlbench-venv/bin/python -I -B -m pip --isolated --disable-pip-version-check install -q --no-index --find-links /vercel/sqladmin-development/wheels --require-hashes --no-deps --only-binary=:all: --no-compile -r requirements-cp314.txt
env -i PATH=/usr/local/bin:/usr/bin:/bin HOME=/tmp LANG=C.UTF-8 /vercel/sqladmin-development/sqlbench-venv/bin/python -I -B -m pip --isolated --disable-pip-version-check check
# Use exactly one of base or fixed per VM; collect each command's output without pip logs.
ARM=base
env -i PATH=/usr/local/bin:/usr/bin:/bin HOME=/tmp LANG=C.UTF-8 /vercel/sqladmin-development/sqlbench-venv/bin/python -I -B run_arm.py "$ARM" --mode upstream --approved-isolated-sandbox
# Expected exit 3 for base at exact upstream query-growth failure; exit 0 for fixed.
env -i PATH=/usr/local/bin:/usr/bin:/bin HOME=/tmp LANG=C.UTF-8 /vercel/sqladmin-development/sqlbench-venv/bin/python -I -B run_arm.py "$ARM" --mode trace --approved-isolated-sandbox
# Expected exit 0. Compare both raw JSON results; any missing/mismatched receipt prevents a completed comparison.
```

5. Retrieve bounded output before shutdown and explicitly stop each session in a finally/cleanup path. Verify stopped state. The original provider receipts contain private account metadata; only their hashes, normalized status/usage, hashed session and command identifiers and measured outputs are public here. Full recovery-arm logs and command metadata were captured while the VMs were alive and are preserved in private raw receipts; later independent review retrieval returned HTTP 410 because the sessions were stopped. The canonical JSON records separate hashed upstream and trace command identifiers, duration and exit code. This is operational evidence of observed provider configuration, not cryptographic provider attestation or arbitrary-code containment proof.

## Attempt history and resource accounting

The initial two separate VMs both exited 0 at the expected acceptance gates. However, the provider connector truncated combined pip/test logs, so actual raw query metrics were unavailable from those attempts. We retained these receipts and recovered raw evidence only: one fixed-arm repeat returned complete stdout; the baseline repeat was blocked by approval controls until the owner explicitly authorized a single additional disposable baseline. The approved baseline recovered complete stdout and exact failure site. All four provisioned sessions (two initial, fixed receipt recovery, authorized baseline receipt recovery) were explicitly stopped and stopped status was verified; no further repeat was run. None of the attempts was dropped based on its measured result.

Aggregate provider-reported duration: 910,079 ms; active CPU: 45,475 ms; ingress: 81,429,961 bytes; egress: 621,927 bytes. These are provider usage figures, not a statement of invoice amounts. See canonical JSON for per-session accounting and receipt hashes.

`sqladmin-development-evidence.json` is canonical UTF-8 JSON (sorted keys, compact separators, trailing newline), SHA-256 `446df8c0a44d90c154699bd13346e39474a6f0fe4551e2ba745cfad4d7117ad7`. The remaining benchmark and research gates require independently curated and preregistered data, a verified authoritative observer, detector execution, and field evidence.
