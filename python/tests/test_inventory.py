import copy
import hashlib
import json
from collections import Counter
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from iilabs3d_toolkit.download.integrity import load_manifest, parse_manifest, verify_file
from iilabs3d_toolkit.download.manifest_tool import generate
from iilabs3d_toolkit.download.planner import (
    ALIASES, DatasetError, expand_sensor, expand_sequence, inventory, resource, select_files,
)
from iilabs3d_toolkit.download.sources import Router, configured_sources


class InventoryTests(TestCase):
    def test_inventory_and_selection(self):
        specs = inventory()
        self.assertEqual(Counter(Path(s.remote_path).suffix for s in specs),
                         {".bag": 51, ".tum": 44, ".yaml": 4})
        self.assertEqual(len({s.local_path for s in specs}), 99)
        self.assertEqual(len({s.remote_path for s in specs}), 99)
        self.assertEqual([s.remote_path for s in specs], sorted(s.remote_path for s in specs))
        counts = {name: len(select_files(specs, expand_sensor("all"), expand_sequence(name)))
                  for name in ALIASES}
        self.assertEqual(counts, {"all": 99, "bench": 52, "calib": 47, "calib_imu": 3,
                                  "calib_wheel_odom": 32, "calib_extrinsic": 12})
        selected = select_files(specs, ("livox_mid_360",), ("loop", "loop"))
        self.assertEqual(len(selected), 3)
        self.assertEqual(len(select_files(specs, ("velodyne_vlp_16",), ALIASES["calib_imu"])), 3)
        self.assertEqual(len(select_files(specs, ("livox_mid_360",), ALIASES["calib_wheel_odom"])), 8)

    def test_legacy_mappings(self):
        paths = {spec.remote_path: spec.local_path for spec in inventory()}
        sensor = "livox_mid-360"
        bench = f"benchmark/{sensor}"
        gt = f"{bench}/loop/ground_truth.tum"
        yaml = f"calib_{sensor}.yaml"
        wheel = "calibration/intrinsic/wheel-odometry"
        extrinsic = f"calibration/extrinsic/{sensor}"
        loop = "livox_loop_2025-02-06-18-24-40.bag"
        wheel_stem = "livox_calib_square_ccw_no_rot_2025-02-05-16-14-32"
        extrinsic_stem = "livox_calib_infinity_2025-02-05-16-19-13"
        full = "livox_calib_full_excite_2025-02-05-16-04-48.bag"
        examples = {
            f"{bench}/{loop}": f"{bench}/loop/{loop}",
            f"ground-truth/{gt}": gt,
            f"calibration/{yaml}": f"{bench}/{yaml}",
            f"{wheel}/{sensor}/{wheel_stem}.bag": f"{wheel}/{wheel_stem}.bag",
            f"ground-truth/{wheel}/{sensor}/calib_square_ccw_no_rot/ground_truth.tum":
                f"{wheel}/gt_{wheel_stem}.tum",
            f"{extrinsic}/{extrinsic_stem}.bag": f"{extrinsic}/calib_infinity/{extrinsic_stem}.bag",
            f"ground-truth/{extrinsic}/calib_infinity/ground_truth.tum":
                f"{extrinsic}/gt_{extrinsic_stem}.tum",
            f"{extrinsic}/{full}": f"{extrinsic}/calib_full_excite/{full}",
        }
        self.assertNotIn(f"ground-truth/{extrinsic}/calib_full_excite/ground_truth.tum", paths)
        for remote, local in examples.items():
            self.assertEqual(paths[remote], local)

    def test_invalid_inputs(self):
        for expand in (expand_sensor, expand_sequence):
            with self.assertRaises(DatasetError):
                expand("invalid")
        with resource("dataset_files.json").open() as stream:
            registry = json.load(stream)
        for replacement in (None, "../loop.bag", "livox_ramp_2025-02-06-08-08-21.bag"):
            invalid = copy.deepcopy(registry)
            if replacement is None:
                del invalid["benchmark"]["livox_mid-360"]["loop"]
            else:
                invalid["benchmark"]["livox_mid-360"]["loop"] = replacement
            with self.assertRaises(DatasetError):
                inventory(invalid)


class ManifestTests(TestCase):
    def test_generate_and_verify_both_layouts(self):
        specs = select_files(inventory(), ("livox_mid_360",), ("loop",))
        with TemporaryDirectory() as temp:
            top = Path(temp)
            local, remote = top / "local", top / "remote"
            for spec in specs:
                payload = spec.remote_path.encode()
                for path in (local / spec.local_path, remote / spec.remote_path):
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_bytes(payload)
            unexpected = local / "notes"
            unexpected.write_text("untouched")
            canonical_sums = "".join(
                f"{hashlib.sha256(spec.remote_path.encode()).hexdigest()}  {spec.remote_path}\n"
                for spec in specs
            )
            trusted = top / "trusted"
            trusted.write_text(canonical_sums)
            report = []
            measured = generate(local, top / "out1", specs, "fixture", report=report.append)
            self.assertIn("Unexpected file: notes", report)
            self.assertEqual(unexpected.read_text(), "untouched")
            self.assertFalse((top / "out1" / "dataset_manifest.json").exists())
            with self.assertRaises(DatasetError):
                parse_manifest(measured, specs)
            with self.assertRaises(DatasetError):
                generate(local, top / "out2", specs, "fixture", require_verified=True)
            verified = generate(local, top / "out2", tuple(reversed(specs)), "fixture",
                                trusted_sums=trusted, require_verified=True, report=report.append)
            generate(remote, top / "out3", specs, "fixture", layout="remote",
                     trusted_sums=trusted, report=report.append)
            self.assertEqual((top / "out2" / "dataset_manifest.json").read_bytes(),
                             (top / "out3" / "dataset_manifest.json").read_bytes())
            self.assertEqual((top / "out2" / "SHA256SUMS").read_text(), canonical_sums)
            self.assertEqual(json.loads((top / "out2" / "upload_inventory.json").read_text()),
                             [dict(input_path=s.local_path, remote_path=s.remote_path) for s in specs])
            manifest = parse_manifest(verified, specs)
            trusted_sizes = top / "sizes.json"
            trusted_sizes.write_text(json.dumps({specs[0].remote_path: 1}))
            with self.assertRaisesRegex(DatasetError, "wrong size"):
                generate(local, top / "out4", specs, "fixture", trusted_sizes=trusted_sizes, report=report.append)
            for spec in specs:
                self.assertEqual(verify_file(local / spec.local_path, manifest.files[spec.remote_path]), "valid")
            path = local / specs[0].local_path
            path.write_bytes(b"x" * path.stat().st_size)
            with self.assertRaisesRegex(DatasetError, "Trusted metadata mismatch"):
                generate(local, top / "out4", specs, "fixture", trusted_sums=trusted, report=report.append)
            path.unlink()
            with self.assertRaisesRegex(DatasetError, "Incomplete"):
                generate(local, top / "out4", specs, "fixture", report=report.append)
            path.symlink_to(remote / specs[0].remote_path)
            with self.assertRaisesRegex(DatasetError, "regular file"):
                generate(local, top / "out4", specs, "fixture", report=report.append)

    def test_invalid_manifest(self):
        spec = inventory()[0]
        record = dict(remote_path=spec.remote_path, local_path=spec.local_path,
                      size_bytes=1, sha256="a" * 64)
        document = dict(schema_version=1, dataset_doi="10.25747/VHNJ-WM80",
                        release="fixture", status="verified", files=[record])
        parse_manifest(document, (spec,))
        for key, value in (("local_path", "../escape"), ("size_bytes", None),
                           ("size_bytes", True), ("sha256", None), ("remote_path", "unknown")):
            invalid = dict(document, files=[dict(record, **{key: value})])
            with self.assertRaises(DatasetError):
                parse_manifest(invalid, (spec,))
        for changes in (dict(schema_version=2), dict(files=[]), dict(files=[record, record])):
            with self.assertRaises(DatasetError):
                parse_manifest(dict(document, **changes), (spec,))

    def test_packaged_manifest_enables_both_sources(self):
        specs = inventory()
        manifest = load_manifest(specs)
        self.assertEqual(set(manifest.files), {spec.remote_path for spec in specs})
        sources = configured_sources(manifest)
        primary = sources["inesctec"]
        mirror = sources["huggingface"]
        self.assertEqual(primary.prefix, "https://open-datasets.inesctec.pt/Aja94l1j")
        self.assertTrue(mirror.prefix.startswith("https://huggingface.co/datasets/JorgeDFR/IILABS3D/resolve/"))
        self.assertEqual(Router("auto", sources).order(), (primary, mirror))
        self.assertEqual(Router("inesctec", sources).order(), (primary,))
        self.assertEqual(Router("huggingface", sources).order(), (mirror,))
