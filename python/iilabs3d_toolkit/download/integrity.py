"""Release manifest validation and bounded, offline file verification."""

import hashlib
import json
import re
import stat
from dataclasses import dataclass
from typing import Dict

from .planner import DATASET_DOI, DatasetError, read_json, resource, safe_path

MANIFEST_NAME = "dataset_manifest.json"
CHUNK_SIZE = 256 * 1024
DIGEST = re.compile(r"[0-9a-f]{64}")


@dataclass(frozen=True)
class Integrity:
    size_bytes: int
    sha256: str


@dataclass(frozen=True)
class Manifest:
    release: str
    files: Dict[str, Integrity]
    fingerprint: str


class Cancelled(Exception):
    """Cooperative cancellation of a download or hash."""


def parse_manifest(document, specs):
    if (not isinstance(document, dict) or type(document.get("schema_version")) is not int
            or document["schema_version"] != 1 or document.get("dataset_doi") != DATASET_DOI):
        raise DatasetError("Invalid manifest schema version or dataset identity")
    if document.get("status") != "verified":
        raise DatasetError("The manifest has no independently verified file metadata")
    release = document.get("release")
    if not isinstance(release, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", release):
        raise DatasetError("Invalid dataset release identity")
    expected = {spec.remote_path: spec.local_path for spec in specs}
    entries = document.get("files")
    if not isinstance(entries, list):
        raise DatasetError("Invalid manifest files list")
    result = {}
    for entry in entries:
        if not isinstance(entry, dict) or set(entry) != {
            "remote_path", "local_path", "size_bytes", "sha256"
        }:
            raise DatasetError("Invalid manifest file record")
        remote = safe_path(entry["remote_path"])
        local = safe_path(entry["local_path"])
        if remote in result or expected.get(remote) != local:
            raise DatasetError(f"Duplicate or mismatched manifest mapping for {remote}")
        size, digest = entry["size_bytes"], entry["sha256"]
        if type(size) is not int or size <= 0 or not isinstance(digest, str) or not DIGEST.fullmatch(digest):
            raise DatasetError(f"Invalid size or SHA-256 for {remote}")
        result[remote] = Integrity(size, digest)
    missing = expected.keys() - result.keys()
    if missing:
        raise DatasetError(f"Manifest is missing {len(missing)} files, including {min(missing)}")
    # Pin release content independently of JSON whitespace and record order.
    identity = [DATASET_DOI, release, [
        (path, expected[path], result[path].size_bytes, result[path].sha256)
        for path in sorted(result)
    ]]
    fingerprint = hashlib.sha256(json.dumps(identity, separators=(",", ":")).encode()).hexdigest()
    return Manifest(release, result, fingerprint)


def load_manifest(specs, *, required=True):
    try:
        with resource(MANIFEST_NAME).open(encoding="utf-8") as stream:
            return parse_manifest(read_json(stream), specs)
    except FileNotFoundError:
        if not required:
            return None
        raise DatasetError(
            "Verified dataset manifest is unavailable. Actual transfers and offline verification "
            "require authoritative sizes and SHA-256 values. Use download --dry-run to inspect the plan."
        ) from None


def regular_stat(path):
    try:
        metadata = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(metadata.st_mode):
        raise OSError(f"Expected a regular file at {path}")
    return metadata


def regular_size(path):
    metadata = regular_stat(path)
    return None if metadata is None else metadata.st_size


def dataset_path(root, relative):
    """Keep symlinked subdirectories and non-directory parents out of the dataset tree."""
    path = root / relative
    for parent in reversed(path.parents):
        if parent == root or root in parent.parents:
            try:
                metadata = parent.lstat()
            except FileNotFoundError:
                break
            if not stat.S_ISDIR(metadata.st_mode):
                raise OSError(f"Expected a dataset directory at {parent}")
    return path


def sha256_file(path, cancel=None):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while True:
            if cancel is not None and cancel.is_set():
                raise Cancelled
            chunk = stream.read(CHUNK_SIZE)
            if not chunk:
                return digest.hexdigest()
            digest.update(chunk)


def verify_file(path, expected, cancel=None):
    size = regular_size(path)
    if size is None:
        return "missing"
    if size != expected.size_bytes:
        return f"wrong size ({size} bytes, expected {expected.size_bytes})"
    if sha256_file(path, cancel) != expected.sha256:
        return "SHA-256 mismatch"
    return "valid"
