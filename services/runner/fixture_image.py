"""Create an ordinary Docker image archive without trusting builder-generated timestamps or config.

Only the locally saved, digest-pinned Python base and a normalized, owned fixture layer are accepted.
The Docker daemon must load the full archive and report the exact new image ID before the caller may run it.
"""
import gzip
import hashlib
import io
import json
import re
import tarfile
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import NamedTuple

SHA = re.compile(r"sha256:[0-9a-f]{64}")
MAX_OVERLAY = 300 * 1024 * 1024
MAX_ARCHIVE = 1024 * 1024 * 1024
EPOCH = "1970-01-01T00:00:00Z"


def _encoded(value: object) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def _add(output: tarfile.TarFile, name: str, value: bytes) -> None:
    member = tarfile.TarInfo(name)
    member.size = len(value)
    output.addfile(member, io.BytesIO(value))


def _read(archive: tarfile.TarFile, name: str, bound: int) -> bytes:
    member = archive.getmember(name)
    if not member.isfile() or not 0 < member.size <= bound:
        raise ValueError("Invalid bounded Docker metadata")
    content = archive.extractfile(member)
    if content is None:
        raise ValueError("Missing Docker metadata")
    return content.read()


class ImageIdentity(NamedTuple):
    config: str
    manifest: str
    index_digest: str
    layer: str

    def owns(self, value: str) -> bool:
        # Moby's classic store reports config IDs, its containerd store descriptor IDs.
        return value in (self.config, self.manifest, self.index_digest)


def _descriptor(kind: str, digest: str, size: int) -> dict:
    return {"mediaType": f"application/vnd.oci.image.{kind}.v1" + (".tar" if kind == "layer" else "+json"),
            "digest": digest, "size": size}


def _blob(digest: str) -> str:
    return "blobs/sha256/" + digest.split(":", 1)[1]


def _json_blob(dst: tarfile.TarFile, kind: str, data: dict) -> dict:
    raw = _encoded(data)
    hashed = "sha256:" + hashlib.sha256(raw).hexdigest()
    _add(dst, _blob(hashed), raw)
    return _descriptor(kind, hashed, len(raw))


def _base_layer(src: tarfile.TarFile, path: str, diff_id: str, dst: tarfile.TarFile, budget: int) -> dict:
    member = src.getmember(path)
    if not member.isfile() or member.size <= 0:
        raise ValueError("Invalid layer in saved base")
    blob = src.extractfile(member)
    if blob is None:
        raise ValueError("Missing base layer bytes")
    # Normalize gzip versus uncompressed exports. Never unpack layer paths on the host.
    prefix = blob.read(2)
    blob.seek(0)
    reader = gzip.GzipFile(fileobj=blob) if prefix == b"\x1f\x8b" else blob
    checksum = hashlib.sha256()
    with tempfile.TemporaryFile() as tmp:
        while block := reader.read(1024 * 1024):
            if tmp.tell() + len(block) > budget:
                raise ValueError("Uncompressed image exceeds fixture bounds")
            tmp.write(block)
            checksum.update(block)
        size = tmp.tell()
        if "sha256:" + checksum.hexdigest() != diff_id:
            raise ValueError("Saved layer differs from the pinned base's uncompressed layer identity")
        info = tarfile.TarInfo(_blob(diff_id))
        info.size = size
        tmp.seek(0)
        dst.addfile(info, tmp)
    return _descriptor("layer", diff_id, size)


INDEX_TYPES = ("application/vnd.oci.image.index.v1+json", "application/vnd.docker.distribution.manifest.list.v2+json")
MANIFEST_TYPES = ("application/vnd.oci.image.manifest.v1+json", "application/vnd.docker.distribution.manifest.v2+json")
CONFIG_TYPES = ("application/vnd.oci.image.config.v1+json", "application/vnd.docker.container.image.v1+json")


def _pinned_json(raw: str, digest: str, types: tuple[str, ...], size: int | None = None) -> dict:
    data = raw.encode("utf-8")
    if not 0 < len(data) <= 1024 * 1024 + 1 or not SHA.fullmatch(digest):
        raise ValueError("Invalid registry metadata bounds or digest")
    # Some CLI versions append one line feed. Never normalize or reserialize the actual OCI document.
    for candidate in (data, data.removesuffix(b"\n")):
        if (size is None or len(candidate) == size) and "sha256:" + hashlib.sha256(candidate).hexdigest() == digest:
            document = json.loads(candidate)
            if isinstance(document, dict) and document.get("schemaVersion") == 2 and document.get("mediaType") in types:
                return document
    raise ValueError("Registry metadata does not match its pinned descriptor")


def _descriptor_digest(descriptor: dict, types: tuple[str, ...]) -> str:
    value = descriptor.get("digest")
    if (descriptor.get("mediaType") not in types or not isinstance(value, str) or not SHA.fullmatch(value)
            or type(descriptor.get("size")) is not int or not 0 < descriptor["size"] <= 1024 * 1024):
        raise ValueError("Invalid pinned image descriptor")
    return value


def fixture_base_pins(base: str, read_raw: Callable[[str], str]) -> tuple[str, str]:
    """Identify the exact Linux/amd64 manifest and config from the pinned multi-platform index."""
    name, _, digest = base.partition("@")
    if not SHA.fullmatch(digest):
        raise ValueError("Fixture base must use a pinned registry digest")
    index = _pinned_json(read_raw(base), digest, INDEX_TYPES)
    matches = [entry for entry in index.get("manifests", []) if isinstance(entry, dict)
               and entry.get("platform") == {"architecture": "amd64", "os": "linux"}]
    if len(matches) != 1:
        raise ValueError("Pinned index must contain one exact linux/amd64 platform")
    selected = matches[0]
    child = _descriptor_digest(selected, MANIFEST_TYPES)
    reference = f"{name}@{child}"
    manifest = _pinned_json(read_raw(reference), child, (selected["mediaType"],), selected["size"])
    config = manifest.get("config")
    if not isinstance(config, dict):
        raise ValueError("Pinned manifest lacks a config descriptor")
    return reference, _descriptor_digest(config, CONFIG_TYPES)


def _verify_base_config(src: tarfile.TarFile, base_id: str, raw: bytes) -> None:
    """Prove the selected platform's config against its Docker-inspected immutable identity.

    Classic Docker exposes the config digest. Moby's containerd image store exposes the
    platform manifest digest, whose exact saved bytes must bind the same config digest.
    No comparison to names, metadata fields, or a self-declared archive hash is sufficient.
    """
    actual = "sha256:" + hashlib.sha256(raw).hexdigest()
    if actual == base_id:
        return
    try:
        document = _read(src, _blob(base_id), 1024 * 1024)
    except KeyError:
        raise ValueError("Saved base config cannot be bound to inspected platform identity") from None
    if "sha256:" + hashlib.sha256(document).hexdigest() != base_id:
        raise ValueError("Saved base manifest differs from inspected platform identity")
    manifest = json.loads(document)
    descriptor = manifest.get("config", {}) if isinstance(manifest, dict) else {}
    if (not isinstance(manifest, dict) or manifest.get("schemaVersion") != 2
            or manifest.get("mediaType") not in ("application/vnd.oci.image.manifest.v1+json",
                                                "application/vnd.docker.distribution.manifest.v2+json")
            or not isinstance(descriptor, dict)
            or descriptor.get("mediaType") not in ("application/vnd.oci.image.config.v1+json",
                                                  "application/vnd.docker.container.image.v1+json")
            or descriptor.get("digest") != actual or descriptor.get("size") != len(raw)):
        raise ValueError("Saved base config differs from inspected platform manifest")


def assemble_image(
    base: Path, overlay: Path, tag: str, base_id: str, base_layers: list[str], output: Path
) -> ImageIdentity:
    """Preserve every pinned base layer; create a canonical OCI layout with a classic Docker manifest as well."""
    if (not SHA.fullmatch(base_id) or not isinstance(base_layers, list) or not 0 < len(base_layers) <= 64
            or not all(isinstance(item, str) and SHA.fullmatch(item) for item in base_layers)
            or not re.fullmatch(r"proofmerge-runner:[0-9a-f]{20}", tag)):
        raise ValueError("Invalid base layer identities or fixture image tag")
    if not 0 < overlay.stat().st_size <= MAX_OVERLAY or not 0 < base.stat().st_size <= MAX_ARCHIVE:
        raise ValueError("Image input exceeds fixture bounds")
    with overlay.open("rb") as stream:
        diff_id = "sha256:" + hashlib.file_digest(stream, "sha256").hexdigest()
    with tarfile.open(base, "r:") as src, tarfile.open(output, "w", format=tarfile.GNU_FORMAT) as dst:
        manifest = json.loads(_read(src, "manifest.json", 64 * 1024))
        if not isinstance(manifest, list) or len(manifest) != 1:
            raise ValueError("Expected a single-platform Docker base")
        path = manifest[0]["Config"]
        raw = _read(src, path, 1024 * 1024)
        digest = hashlib.sha256(raw).hexdigest()
        if path not in (f"{digest}.json", f"blobs/sha256/{digest}"):
            raise ValueError("Saved base config differs from its content address")
        _verify_base_config(src, base_id, raw)
        config = json.loads(raw)
        layers = manifest[0]["Layers"]
        ids = config["rootfs"]["diff_ids"]
        if (config.get("architecture") != "amd64" or config.get("os") != "linux"
                or config["rootfs"].get("type") != "layers" or ids != base_layers or len(layers) != len(ids)):
            raise ValueError("Saved base differs from inspected pinned platform/layers")
        budget = MAX_ARCHIVE - overlay.stat().st_size
        descriptors = []
        for path, layer in zip(layers, ids, strict=True):
            descriptor = _base_layer(src, path, layer, dst, budget)
            budget -= descriptor["size"]
            descriptors.append(descriptor)
        settings = config["config"]
        owned_env = {"PYTHONDONTWRITEBYTECODE": "1", "PYTHONUNBUFFERED": "1", "PYTHONNOUSERSITE": "1",
                     "PIP_NO_CACHE_DIR": "1"}
        settings["Env"] = [e for e in settings.get("Env", []) if e.partition("=")[0] not in owned_env]
        settings["Env"].extend(f"{k}={v}" for k, v in sorted(owned_env.items()))
        settings.update(User="10001:10001", WorkingDir="/opt/proofmerge")
        config["created"] = EPOCH
        config["history"].append({"created": EPOCH, "created_by": "proofmerge owned fixture overlay v1"})
        ids.append(diff_id)
        stored = _json_blob(dst, "config", config)
        info = tarfile.TarInfo(_blob(diff_id))
        info.size = overlay.stat().st_size
        with overlay.open("rb") as stream:
            dst.addfile(info, stream)
        descriptors.append(_descriptor("layer", diff_id, info.size))
        image = _json_blob(dst, "manifest", {"schemaVersion": 2, "config": stored, "layers": descriptors,
                                             "mediaType": "application/vnd.oci.image.manifest.v1+json"})
        tagged = {**image, "platform": {"os": "linux", "architecture": "amd64"},
                  "annotations": {"io.containerd.image.name": "docker.io/library/" + tag,
                                  "org.opencontainers.image.ref.name": tag}}
        index = _encoded({"schemaVersion": 2, "mediaType": "application/vnd.oci.image.index.v1+json",
                          "manifests": [tagged]})
        _add(dst, "index.json", index)
        _add(dst, "oci-layout", _encoded({"imageLayoutVersion": "1.0.0"}))
        _add(dst, "manifest.json", _encoded([{"Config": _blob(stored["digest"]), "RepoTags": [tag],
                                             "Layers": [_blob(d["digest"]) for d in descriptors]}]))
    return ImageIdentity(stored["digest"], image["digest"], "sha256:" + hashlib.sha256(index).hexdigest(), diff_id)
