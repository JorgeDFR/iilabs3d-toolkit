import hashlib
import io
import json
import subprocess
import sys
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Lock
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from rich.console import Console
from typer.testing import CliRunner

from http_fixture import http_fixture, response
from test_transfer import BODY, manifest_for
from iilabs3d_toolkit.download import download_data
from iilabs3d_toolkit.download.integrity import CHUNK_SIZE, parse_manifest
from iilabs3d_toolkit.download.planner import DATASET_DOI, DATASET_FOLDER, DatasetError, inventory
from iilabs3d_toolkit.download.sources import Router, Source, huggingface_source
from iilabs3d_toolkit.download.transfer import TransferOptions
from iilabs3d_toolkit.tools.run import app, complete_dataset_sensor, complete_sensor


def fixture_manifest(specs, contents):
    return dict(schema_version=1, dataset_doi=DATASET_DOI, release="fixture", status="verified", files=[
        dict(remote_path=spec.remote_path, local_path=spec.local_path,
             size_bytes=len(contents(spec)), sha256=hashlib.sha256(contents(spec)).hexdigest())
        for spec in specs
    ])


class CommandTests(TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name)
        self.root = self.directory / DATASET_FOLDER
        self.cli = CliRunner()

    def invoke(self, *args, **kwargs):
        return self.cli.invoke(app, list(args), **kwargs)

    def test_existing_noninteractive_and_prompt_behavior(self):
        with patch("iilabs3d_toolkit.tools.run.download_files", return_value=0) as call:
            result = self.invoke("download", "/work/data", "all", "all")
            self.assertEqual(result.exit_code, 0, result.output)
            sensors, sequences, directory = call.call_args.args
            self.assertEqual(len(sensors), 4)
            self.assertEqual(len(sequences), 15)
            self.assertEqual(directory, Path("/work/data"))
            self.assertNotIn("No sensor specified", result.output)
            result = self.invoke("download", "/work/data", "bench", input="y\n")
            self.assertEqual(result.exit_code, 0, result.output)
            self.assertIn("No sensor specified", result.output)
            self.assertEqual(len(call.call_args.args[0]), 4)
            result = self.invoke("download", "/work/data", "bench", input="n\n")
            self.assertEqual(result.exit_code, 1)
            self.assertEqual(call.call_count, 2)
            result = self.invoke("download", "/work/data", "calib_wheel_odom")
            self.assertEqual(result.exit_code, 0, result.output)
            self.assertNotIn("No sensor specified", result.output)
            self.assertEqual(len(call.call_args.args[0]), 4)
        self.assertEqual(complete_dataset_sensor("al"), ["all"])
        self.assertEqual(complete_sensor("al"), [])

    def test_dry_run_no_disk_or_network_and_pending_release_errors(self):
        with patch("requests.Session", side_effect=AssertionError("network must stay offline")):
            with patch("iilabs3d_toolkit.download.integrity.resource", return_value=self.directory / "absent"):
                dry_run = self.invoke("download", "/work/data", "all", "all", "--dry-run")
                self.assertEqual(dry_run.exit_code, 0, dry_run.output)
                self.assertIn("99 files", dry_run.output)
                self.assertIn("iilabs3d_dataset", dry_run.output)
                for command in ("download", "verify"):
                    result = self.invoke(command, str(self.directory), "all", "all")
                    self.assertEqual(result.exit_code, 1, result.output)
                    self.assertIn("manifest is unavailable", result.output)
        self.assertFalse(self.root.exists())
        for args in (("bad", "all"), ("all", "bad"), ("all", "all", "--workers", "0")):
            self.assertEqual(self.invoke("download", str(self.directory), *args).exit_code, 2)

    def test_offline_verify_reports_all_invalid_kinds_and_leaves_files_alone(self):
        specs = inventory()
        data = self.directory / "fixture.json"
        data.write_text(json.dumps(fixture_manifest(specs, lambda spec: b"content")))
        chosen = [spec for spec in specs if spec.sensor == "livox_mid_360" and "loop" in spec.sequences]
        paths = [self.root / spec.local_path for spec in chosen]
        paths[0].parent.mkdir(parents=True)
        paths[1].parent.mkdir(parents=True, exist_ok=True)
        paths[0].write_bytes(b"")
        paths[1].write_bytes(b"corrupt")
        with patch("iilabs3d_toolkit.download.integrity.resource", return_value=data):
            with patch("requests.Session", side_effect=AssertionError("verify must remain offline")):
                args = ("verify", str(self.directory), "loop", "livox_mid_360")
                result = self.invoke(*args)
                self.assertEqual(result.exit_code, 1, result.output)
                for text in ("missing", "wrong size", "SHA-256 mismatch", "0/3 valid"):
                    self.assertIn(text, result.output)
                self.assertEqual(paths[0].read_bytes(), b"")
                self.assertEqual(paths[1].read_bytes(), b"corrupt")
                self.assertFalse(paths[2].exists())
                for path in paths:
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_bytes(b"content")
                result = self.invoke(*args)
                self.assertEqual(result.exit_code, 0, result.output)
                self.assertIn("3/3 valid", result.output)

    def test_transfer_failure_exit_from_real_entry_point(self):
        specs = inventory()
        data = self.directory / "fixture.json"
        data.write_text(json.dumps(fixture_manifest(specs, lambda spec: b"content")))
        with http_fixture(lambda h, n: response(h, b"content") if n == 1 else response(h, status=404)) as (url, calls):
            with patch("iilabs3d_toolkit.download.integrity.resource", return_value=data):
                with patch.object(download_data, "configured_sources", return_value={"inesctec": Source("inesctec", url)}):
                    result = self.invoke("download", str(self.directory), "loop", "livox_mid_360", "--workers", "1")
        self.assertEqual(result.exit_code, 1, result.output)
        self.assertIn("1/3 verified", result.output)
        self.assertIn("HTTP 404", result.output)
        self.assertEqual(len(calls), 3)
        self.assertNotIn("\x1b", result.output)

    def test_selected_disk_space_shortage_fails_without_requests(self):
        specs = inventory()
        data = self.directory / "fixture.json"
        data.write_text(json.dumps(fixture_manifest(specs, lambda spec: b"content")))
        chosen = [spec for spec in specs if spec.sensor == "livox_mid_360" and "loop" in spec.sequences]
        paths = [self.root / spec.local_path for spec in chosen]
        for path in paths:
            path.parent.mkdir(parents=True, exist_ok=True)
        paths[0].write_bytes(b"content")
        paths[1].write_bytes(b"corrupt")
        unknown = paths[2].with_name(paths[2].name + ".part")
        unknown.write_bytes(b"cont")

        sources = {"inesctec": Source("inesctec", "https://fixture.invalid")}
        with patch("iilabs3d_toolkit.download.integrity.resource", return_value=data), \
                patch.object(download_data, "configured_sources", return_value=sources), \
                patch.object(download_data.shutil, "disk_usage", return_value=SimpleNamespace(free=13)), \
                patch("requests.Session", side_effect=AssertionError("download should stop before HTTP")):
            result = self.invoke("download", str(self.directory), "loop", "livox_mid_360")

        self.assertEqual(result.exit_code, 1, result.output)
        self.assertIn("Insufficient free disk space", result.output)
        self.assertIn("14 additional bytes", result.output)
        self.assertIn("13 bytes are available", result.output)
        self.assertEqual(paths[1].read_bytes(), b"corrupt")
        self.assertEqual(unknown.read_bytes(), b"cont")

    def test_unrelated_commands_smoke(self):
        for command in ("list-sequences", "list-sensors"):
            result = self.invoke(command)
            self.assertEqual(result.exit_code, 0, result.output)
        for command in ("convert", "eval", "correct-frame", "download", "verify"):
            result = self.invoke(command, "--help")
            self.assertEqual(result.exit_code, 0, result.output)
        with patch("iilabs3d_toolkit.tools.run.convert_bags") as convert:
            result = self.invoke("convert", "fixture.bag", "--threads")
            self.assertEqual(result.exit_code, 0, result.output)
            convert.assert_called_once_with(Path("fixture.bag"), use_threads=True)
        with patch("iilabs3d_toolkit.tools.run.compute_metrics") as evaluate:
            self.assertEqual(self.invoke("eval", "gt.tum", "odom.tum").exit_code, 0)
            evaluate.assert_called_once_with(Path("gt.tum"), Path("odom.tum"))
        with patch("iilabs3d_toolkit.tools.run.correct_ref_frame") as correct:
            self.assertEqual(self.invoke("correct-frame", "odom.tum", "imu").exit_code, 0)
            correct.assert_called_once_with(Path("odom.tum"), "imu", None)


class RunnerTests(TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.terminal = Console(file=io.StringIO(), force_terminal=False)

    def run_files(self, specs, source, manifest, workers=2, timeout=(1, 1)):
        return download_data.run_download(
            specs, self.root, manifest, Router(source.name, {source.name: source}),
            workers, TransferOptions(timeout, 1, 0), self.terminal,
        )

    def test_workers_bounded_and_results_accounted(self):
        specs = inventory()[:6]
        active = maximum = 0
        gate = Event()
        lock = Lock()

        def reply(handler, number):
            nonlocal active, maximum
            with lock:
                active += 1
                maximum = max(maximum, active)
                if active == 2:
                    gate.set()
            gate.wait(1)
            with lock:
                active -= 1
            response(handler, BODY)

        manifest = manifest_for(specs)
        with http_fixture(reply) as (url, calls):
            results, received, _, interrupted = self.run_files(specs, Source("inesctec", url), manifest)
            self.assertEqual(len(results), 6)
            self.assertEqual({value.outcome for value in results.values()}, {"downloaded"})
            self.assertEqual(received, 6 * len(BODY))
            self.assertFalse(interrupted)
            self.assertEqual(maximum, 2)
            self.assertEqual(len({path for path, _ in calls}), 6)
            with patch.object(download_data.shutil, "disk_usage", return_value=SimpleNamespace(free=0)):
                results, received, _, _ = self.run_files(specs, Source("inesctec", url), manifest)
            self.assertEqual(received, 0)
            self.assertEqual({value.outcome for value in results.values()}, {"existing"})
            self.assertEqual(len(calls), 6)
            with self.assertRaisesRegex(DatasetError, "duplicate destinations"):
                self.run_files((specs[0], specs[0]), Source("inesctec", url), manifest)

    def test_disk_space_accounts_for_managed_and_complete_partials(self):
        specs = inventory()[:2]
        manifest = manifest_for(specs)
        for spec in specs:
            (self.root / spec.local_path).parent.mkdir(parents=True, exist_ok=True)
        first, second = [self.root / (spec.local_path + ".part") for spec in specs]
        first.write_bytes(BODY[:CHUNK_SIZE])
        first.with_name(first.name + ".json").write_text(json.dumps({"format": "iilabs3d-part-v1"}))
        second.write_bytes(BODY)
        allocated = min(CHUNK_SIZE, first.stat().st_blocks * 512)
        self.assertGreater(allocated, 0)
        needed = len(BODY) - allocated
        with http_fixture(lambda h, n: response(h, BODY)) as (url, calls):
            with patch.object(download_data.shutil, "disk_usage", return_value=SimpleNamespace(free=needed)):
                results, received, _, _ = self.run_files(specs, Source("inesctec", url), manifest)
        self.assertEqual(results[specs[0].local_path].outcome, "downloaded")
        self.assertEqual(results[specs[1].local_path].outcome, "recovered")
        self.assertEqual(len(calls), 1)
        self.assertEqual(received, len(BODY))

    def test_both_sources_materialize_all_99_identical_destinations(self):
        specs = inventory()
        content = {"/" + spec.remote_path: spec.remote_path.encode() for spec in specs}
        manifest = parse_manifest(fixture_manifest(specs, lambda spec: spec.remote_path.encode()), specs)
        base = self.root
        for name in ("inesctec", "huggingface"):
            self.root = base / name
            with http_fixture(lambda h, n: response(h, content["/" + h.path.split("/", 6)[6]]
                                                    if name == "huggingface" else content[h.path])) as (url, calls):
                source = Source(name, url) if name == "inesctec" else huggingface_source("JorgeDFR/IILABS3D", "a" * 40, url)
                results, _, _, _ = self.run_files(specs, source, manifest, workers=4)
                self.assertEqual(len(calls), 99)
                self.assertEqual({result.outcome for result in results.values()}, {"downloaded"}, results)
            self.assertEqual({path.relative_to(self.root).as_posix() for path in self.root.rglob("*")
                              if path.is_file() and not path.name.startswith(".")},
                             {spec.local_path for spec in specs})
            for spec in specs:
                self.assertEqual((self.root / spec.local_path).read_bytes(), spec.remote_path.encode())

    def test_process_lock_released_after_owner_exits_context(self):
        command = [
            sys.executable, "-c",
            "from pathlib import Path\nfrom iilabs3d_toolkit.download.download_data import dataset_lock\n"
            "import sys\nwith dataset_lock(Path(sys.argv[1])): pass",
            str(self.root),
        ]
        with download_data.dataset_lock(self.root):
            result = subprocess.run(command, capture_output=True, text=True, timeout=5)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("Another download", result.stderr)
        result = subprocess.run(command, capture_output=True, text=True, timeout=5)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_interrupt_stops_queuing_and_preserves_partial(self):
        specs = inventory()[:4]
        partial = self.root / (specs[0].local_path + ".part")
        release_server = Event()

        def reply(handler, number):
            response(handler, BODY[:CHUNK_SIZE], headers={"Content-Length": str(len(BODY)),
                                                          "ETag": '"cancel-fixture"'})
            release_server.wait(3)

        def interrupt_when_partial_is_written(*args, **kwargs):
            deadline = time.monotonic() + 1
            while time.monotonic() < deadline:
                if partial.exists() and partial.stat().st_size == CHUNK_SIZE:
                    raise KeyboardInterrupt
                time.sleep(0.005)
            self.fail("worker did not write the first chunk")

        with http_fixture(reply) as (url, calls):
            try:
                with patch.object(download_data, "wait", side_effect=interrupt_when_partial_is_written):
                    results, received, _, interrupted = self.run_files(
                        specs, Source("inesctec", url), manifest_for(specs), workers=1, timeout=(1, 1.5)
                    )
            finally:
                release_server.set()
        self.assertTrue(interrupted)
        self.assertEqual(results, {})
        self.assertEqual(len(calls), 1)
        self.assertEqual(received, CHUNK_SIZE)
        self.assertEqual(partial.read_bytes(), BODY[:CHUNK_SIZE])
        self.assertFalse((self.root / specs[0].local_path).exists())

    def test_progress_snapshot_resets_staged_bytes_without_resetting_network(self):
        specs = inventory()[:2]
        state = download_data.ProgressState(specs, manifest_for(specs))
        path = specs[0].local_path
        state.update(path, "Downloading from inesctec", CHUNK_SIZE, CHUNK_SIZE)
        state.update(path, "Retrying inesctec")
        state.update(path, "Downloading from huggingface", 0)
        state.update(path, "Downloading from huggingface", len(BODY), len(BODY))
        state.update(path, "Hashing partial", len(BODY))
        state.finish(path, download_data.Result("downloaded"))
        active, results, received = state.snapshot()
        self.assertEqual(active, {})
        self.assertEqual(len(results), 1)
        self.assertEqual(received, CHUNK_SIZE + len(BODY))
