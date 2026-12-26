"""Archive-format and repeatability tests. These are not hosted Docker execution evidence."""
import gzip
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path

from services.runner.fixture_image import CONFIG_TYPES, INDEX_TYPES, MANIFEST_TYPES, assemble_image, fixture_base_pins

TAG = "proofmerge-runner:" + "a" * 20
PACK = Path(__file__).resolve().parents[1] / "services/runner/image/pack-owned-overlay.sh"


def checksum(data):
    return "sha256:" + hashlib.sha256(data).hexdigest()


def member(archive, name, value):
    info = tarfile.TarInfo(name)
    info.size = len(value)
    archive.addfile(info, io.BytesIO(value))


def sample_base(path, layer_name="old/layer.tar", *, env="PATH=/bin", engine="classic", manifest_config=None):
    layer = b"unchanged upstream blob"
    config = json.dumps({"architecture": "amd64", "os": "linux", "config": {"Env": [env]},
                         "history": [{}], "rootfs": {"type": "layers", "diff_ids": [checksum(layer)]}}).encode()
    with tarfile.open(path, "w") as tar:
        member(tar, layer_name, gzip.compress(layer, mtime=17) if "2" in layer_name else layer)
        name = hashlib.sha256(config).hexdigest() + ".json"
        member(tar, name, config)
        member(tar, "manifest.json", json.dumps([{"Config": name, "Layers": [layer_name]}]).encode())
        base_id = checksum(config)
        if engine == "containerd":
            config_digest, config_size = manifest_config or (base_id, len(config))
            doc = json.dumps({"schemaVersion": 2, "mediaType": "application/vnd.oci.image.manifest.v1+json",
                              "config": {"mediaType": "application/vnd.oci.image.config.v1+json",
                                         "digest": config_digest, "size": config_size}, "layers": []}).encode()
            base_id = checksum(doc)
            member(tar, "blobs/sha256/" + base_id.split(":")[1], doc)
    return base_id, [checksum(layer)]


class FixtureImageTests(unittest.TestCase):
    def test_registry_resolution_verifies_exact_bytes_and_unique_platform(self):
        pin = "sha256:" + "a" * 64
        child = json.dumps({"schemaVersion": 2, "mediaType": MANIFEST_TYPES[0], "config": {
            "mediaType": CONFIG_TYPES[0], "digest": pin, "size": 13}}) + "\n"
        desc = {"mediaType": MANIFEST_TYPES[0], "size": len(child), "digest": checksum(child.encode()),
                "platform": {"os": "linux", "architecture": "amd64"}}
        arm = {**desc, "platform": {"os": "linux", "architecture": "arm64"}}

        def docs(entries):
            raw = json.dumps({"schemaVersion": 2, "mediaType": INDEX_TYPES[0], "manifests": entries})
            base = "python@" + checksum(raw.encode())
            return base, {base: raw + "\n", "python@" + desc["digest"]: child + "\n"}

        base, records = docs([arm, desc])
        child_ref = "python@" + desc["digest"]
        self.assertEqual(fixture_base_pins(base, records.__getitem__), (child_ref, pin))
        for modified in ({**records, base: records[base].replace("arm64", "arm32")},
                         {**records, child_ref: records[child_ref].replace(pin, "sha256:" + "e" * 64)}):
            with self.assertRaisesRegex(ValueError, "pinned descriptor"):
                fixture_base_pins(base, modified.__getitem__)
        for entries in ([arm], [desc, desc]):
            base, records = docs(entries)
            with self.assertRaisesRegex(ValueError, "one exact"):
                fixture_base_pins(base, records.__getitem__)
        base, records = docs([{**desc, "size": len(child) + 5}])
        with self.assertRaisesRegex(ValueError, "pinned descriptor"):
            fixture_base_pins(base, records.__getitem__)

    def test_image_identity_and_content_survive_independent_base_exports(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            overlay = root / "overlay"
            overlay.write_bytes(b"fixture deployment layer")
            ids = []
            for n in (1, 2):
                base = root / "base"
                base_id = sample_base(base, f"blob-{n}/layer.tar")
                archive = root / f"saved-{n}.tar"
                identity = assemble_image(base, overlay, TAG, *base_id, archive)
                image, diff = identity.config, identity.layer
                ids.append(identity)
                self.assertEqual(diff, checksum(overlay.read_bytes()))
                with tarfile.open(archive) as tar:
                    index = tar.extractfile("index.json").read()
                    self.assertEqual(checksum(index), identity.index_digest)
                    descriptor = json.loads(index)["manifests"][0]["digest"]
                    oci_manifest = tar.extractfile("blobs/sha256/" + descriptor.split(":")[1]).read()
                    self.assertEqual(checksum(oci_manifest), identity.manifest)
                    self.assertEqual(descriptor, identity.manifest)
                    self.assertTrue(all(identity.owns(d) for d in (identity.config, identity.manifest, identity.index_digest)))
                    self.assertFalse(identity.owns(identity.layer))
                    manifest = json.loads(tar.extractfile("manifest.json").read())[0]
                    config = tar.extractfile(manifest["Config"]).read()
                    self.assertEqual(checksum(config), image)
                    self.assertEqual(manifest["RepoTags"], [TAG])
                    decoded = json.loads(config)
                    self.assertEqual(decoded["config"]["User"], "10001:10001")
                    self.assertEqual(decoded["rootfs"]["diff_ids"],
                                     [checksum(tar.extractfile(k).read()) for k in manifest["Layers"]])
            self.assertEqual(ids[0], ids[1])
            self.assertEqual((root / "saved-1.tar").read_bytes(), (root / "saved-2.tar").read_bytes())
            overlay.write_bytes(b"different deployment layer")
            changed = assemble_image(base, overlay, TAG, *base_id, root / "changed.tar")
            self.assertNotEqual(changed.config, ids[0].config)
            with self.assertRaisesRegex(ValueError, "differs"):
                assemble_image(base, overlay, TAG, base_id[0], ["sha256:" + "f" * 64], root / "rejected.tar")

    def test_modified_base_layer_is_rejected_even_when_the_metadata_matches(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            base = root / "base.tar"
            expected = sample_base(base)
            data = base.read_bytes()
            self.assertIn(b"unchanged upstream blob", data)
            base.write_bytes(data.replace(b"unchanged upstream blob", b"corrupted upstream blob", 1))
            overlay = root / "overlay"
            overlay.write_bytes(b"sample")
            with self.assertRaisesRegex(ValueError, "Saved layer differs"):
                assemble_image(base, overlay, TAG, *expected, root / "bad.tar")

    def test_classic_base_rejects_config_with_same_layers_and_valid_self_hash(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            expected = sample_base(root / "base.tar")
            altered = root / "altered.tar"
            tampered = sample_base(altered, env="PATH=/other")
            self.assertEqual(expected[1], tampered[1])
            overlay = root / "overlay"
            overlay.write_bytes(b"sample")
            with self.assertRaisesRegex(ValueError, "inspected platform identity"):
                assemble_image(altered, overlay, TAG, *expected, root / "bad.tar")

    def test_containerd_platform_manifest_binds_config_even_when_layers_match(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            overlay = root / "overlay"
            overlay.write_bytes(b"sample")
            base = root / "base.tar"
            expected = sample_base(base, engine="containerd")
            assembled = assemble_image(base, overlay, TAG, *expected, root / "good.tar")
            classic = sample_base(root / "classic.tar")
            self.assertEqual(assembled, assemble_image(root / "classic.tar", overlay, TAG, *classic, root / "same.tar"))

            # Keep the genuine manifest's bytes and digest but replace the classic manifest's
            # config with another entirely self-consistent config containing the identical layers.
            with tarfile.open(base) as src:
                manifest_blob = src.extractfile("blobs/sha256/" + expected[0].split(":")[1]).read()
            saved = json.loads(manifest_blob)["config"]
            altered = root / "altered.tar"
            tampered = sample_base(altered, env="PATH=/other", engine="containerd",
                                   manifest_config=(saved["digest"], saved["size"]))
            self.assertEqual(expected, tampered)
            with self.assertRaisesRegex(ValueError, "inspected platform manifest"):
                assemble_image(altered, overlay, TAG, *expected, root / "bad.tar")

            # A new, self-consistent manifest cannot replace the previously inspected one either.
            sample_base(altered, env="PATH=/other", engine="containerd")
            with self.assertRaisesRegex(ValueError, "inspected platform identity"):
                assemble_image(altered, overlay, TAG, *expected, root / "bad.tar")

    @unittest.skipUnless(sys.platform.startswith("linux") and shutil.which("tar"), "GNU tar hosted fixture recipe")
    def test_layer_survives_changing_clock_checkout_path_file_order_and_umask(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            outputs = []
            for i, order in enumerate([("foo.py", "file"), ("file", "foo.py")]):
                build = root / f"checkout-{i}"
                build.mkdir()
                for name in order:
                    f = build / name
                    f.write_text("A = frozenset({'a','b'})\n")
                    f.chmod(0o600 if i else 0o644)
                    os.utime(f, (10 + i, 10 + i))
                archive = root / f"{i}.tar"
                subprocess.run(["sh", str(PACK), str(build), str(archive)], check=True,
                               env={**os.environ, "PYTHONHASHSEED": str(i + 77)})
                outputs.append(archive.read_bytes())
            self.assertEqual(outputs[0], outputs[1])
