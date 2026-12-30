"""Measure or verify a dataset tree and export metadata without copying data."""

import argparse
import json
import os
import re
from pathlib import Path

from .integrity import dataset_path, parse_manifest, regular_size, sha256_file
from .planner import DATASET_DOI, DatasetError, inventory, read_json, safe_path


def read_checksums(path):
    checksums = {}
    with path.open(encoding="utf-8") as stream:
        for i, line in enumerate(stream, 1):
            match = re.fullmatch(r"([0-9a-fA-F]{64}) [ *](.+)", line.rstrip("\n"))
            if not match:
                raise DatasetError(f"Malformed SHA256SUMS at line {i}")
            digest, relative = match.groups()
            safe_path(relative)
            if relative in checksums:
                raise DatasetError(f"Duplicate checksum for {relative}")
            checksums[relative] = digest.lower()
    return checksums


def generate(root, output, specs, release, *, layout="local", trusted_sums=None,
             trusted_sizes=None, require_verified=False, report=print):
    if layout not in ("local", "remote"):
        raise DatasetError("Expected local or remote input layout")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", release):
        raise DatasetError("Use a nonempty release ID with letters, digits, dots, underscores or hyphens")
    root = root.absolute()
    if not root.is_dir() or root.is_symlink():
        raise DatasetError(f"Expected a dataset directory at {root}")
    specs = sorted(specs, key=lambda spec: spec.remote_path)
    canonical = {spec.remote_path for spec in specs}
    sums = read_checksums(trusted_sums) if trusted_sums else {}
    sizes = {}
    if trusted_sizes:
        with trusted_sizes.open(encoding="utf-8") as stream:
            sizes = read_json(stream)
        if not isinstance(sizes, dict) or any(type(size) is not int or size <= 0 for size in sizes.values()):
            raise DatasetError("Trusted sizes must map canonical paths to positive byte counts")
    for values in (sums, sizes):
        unknown = values.keys() - canonical
        if unknown:
            raise DatasetError(f"Trusted metadata contains unknown paths: {sorted(unknown)}")
    verified = sums.keys() == canonical
    if require_verified and not verified:
        raise DatasetError("Authoritative SHA-256 input must cover every canonical file")

    measurements = []
    mapping = []
    problems = []
    expected_paths = set()
    for spec in specs:
        relative = spec.local_path if layout == "local" else spec.remote_path
        expected_paths.add(relative)
        try:
            path = dataset_path(root, relative)
            size = regular_size(path)
            if not size:
                raise DatasetError("missing or empty file")
            if spec.remote_path in sizes and size != sizes[spec.remote_path]:
                raise DatasetError(f"wrong size ({size} bytes, expected {sizes[spec.remote_path]})")
            measurements.append((spec, path, size))
        except (DatasetError, OSError) as exc:
            problems.append(f"{relative}: {exc}")

    def walk_error(exc):
        raise exc

    for directory, dirs, names in os.walk(root, onerror=walk_error):
        for name in sorted(names + [name for name in dirs if (Path(directory) / name).is_symlink()]):
            relative = (Path(directory) / name).relative_to(root).as_posix()
            if relative not in expected_paths:
                report(f"Unexpected file: {relative}")
        dirs.sort()
    if problems:
        raise DatasetError("Incomplete dataset tree:\n" + "\n".join(problems))

    records = []
    for i, (spec, path, size) in enumerate(measurements, 1):
        remote = spec.remote_path
        report(f"[{i}/{len(specs)}] SHA-256 {path.relative_to(root)} ({size:,} bytes)")
        digest = sha256_file(path)
        if regular_size(path) != size:
            raise DatasetError(f"File size changed while hashing: {path}")
        if remote in sums and digest != sums[remote]:
            raise DatasetError(f"Trusted metadata mismatch: {remote}")
        records.append(dict(remote_path=remote, local_path=spec.local_path, size_bytes=size, sha256=digest))
        mapping.append(dict(input_path=path.relative_to(root).as_posix(), remote_path=remote))

    document = dict(schema_version=1, dataset_doi=DATASET_DOI, release=release,
                    status="verified" if verified else "measured", files=records)
    if verified:
        fingerprint = parse_manifest(document, specs).fingerprint
        report(f"Verified manifest fingerprint: {fingerprint}")
    # Name measured outputs distinctly so they cannot be installed by accident.
    manifest_name, sums_name = (
        ("dataset_manifest.json", "SHA256SUMS") if verified
        else ("dataset_manifest.measured.json", "SHA256SUMS.measured")
    )
    outputs = {
        manifest_name: json.dumps(document, indent=2) + "\n",
        sums_name: "".join(f"{r['sha256']}  {r['remote_path']}\n" for r in records),
        "upload_inventory.json": json.dumps(mapping, indent=2) + "\n",
    }
    output.mkdir(parents=True, exist_ok=True)
    for name in outputs:
        path = output / name
        if path.exists() or path.is_symlink():
            raise DatasetError(f"Output already exists: {path}")
    for name, content in outputs.items():
        with (output / name).open("x", encoding="utf-8", newline="\n") as stream:
            stream.write(content)
    report(f"{document['status'].capitalize()} {len(records)} files, "
           f"{sum(r['size_bytes'] for r in records):,} bytes")
    if not verified:
        report("Measured output is for review only. Supply independent canonical checksums to verify the release.")
    return document


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("dataset_root", type=Path, help="Dataset root containing benchmark/ and calibration/")
    parser.add_argument("output", type=Path, help="Directory for generated metadata")
    parser.add_argument("--release", required=True, help="Dataset release identifier")
    parser.add_argument("--layout", choices=("local", "remote"), default="local")
    parser.add_argument("--trusted-sums", type=Path, help="Independent canonical SHA256SUMS")
    parser.add_argument("--trusted-sizes", type=Path, help="Independent JSON map of canonical paths to byte counts")
    parser.add_argument("--require-verified", action="store_true", help="Require a complete trusted checksum list")
    args = parser.parse_args()
    try:
        generate(args.dataset_root, args.output, inventory(), args.release, layout=args.layout,
                 trusted_sums=args.trusted_sums, trusted_sizes=args.trusted_sizes,
                 require_verified=args.require_verified)
    except (DatasetError, OSError) as exc:
        parser.exit(1, f"{exc}\n")
    except KeyboardInterrupt:
        parser.exit(130, "Interrupted\n")


if __name__ == "__main__":
    main()
