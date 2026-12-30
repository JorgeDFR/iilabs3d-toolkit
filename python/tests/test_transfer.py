import hashlib
import json
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest import TestCase
from unittest.mock import patch

import requests

from http_fixture import http_fixture, response
from iilabs3d_toolkit.download.integrity import CHUNK_SIZE, Cancelled, Integrity, Manifest
from iilabs3d_toolkit.download.planner import DATASET_DOI, DatasetError, inventory, resource
from iilabs3d_toolkit.download.sources import Router, Source, configured_sources, huggingface_source
from iilabs3d_toolkit.download.transfer import RemoteError, TransferOptions, download_one, retry_after

ETAG = '"fixture-v1"'
BODY = b"a" * CHUNK_SIZE + b"b" * CHUNK_SIZE + b"tail"


def manifest_for(specs, body=BODY):
    return Manifest("fixture", {
        spec.remote_path: Integrity(len(body), hashlib.sha256(body).hexdigest()) for spec in specs
    }, hashlib.sha256((DATASET_DOI + "fixture").encode()).hexdigest())


class TransferTests(TestCase):
    def setUp(self):
        temp = self.enter_temp()
        self.root = Path(temp)
        self.spec = inventory()[0]
        self.final = self.root / self.spec.local_path
        self.part = self.final.with_name(self.final.name + ".part")
        self.final.parent.mkdir(parents=True)
        self.manifest = manifest_for((self.spec,))
        self.notices = []
        self.progress = []
        self.cancel = Event()

    def enter_temp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        return temp.name

    def download(self, primary, mirror=None, mode="auto", attempts=1, timeout=(1, 1),
                 router=None, update=None):
        sources = {"inesctec": Source("inesctec", primary)}
        if mirror:
            sources["huggingface"] = huggingface_source("JorgeDFR/IILABS3D", "a" * 40, mirror)
        router = router or Router(mode, sources)
        with requests.Session() as session:
            return download_one(session, self.root, self.spec, self.manifest, router,
                                TransferOptions(timeout, attempts, 0), self.cancel,
                                update or (lambda *values: self.progress.append(values)), self.notices.append)

    def interrupted(self, handler):
        response(handler, BODY[:CHUNK_SIZE], headers={"ETag": ETAG, "Content-Length": str(len(BODY))},
                 disconnect=True)

    def good(self, handler):
        response(handler, BODY, headers={"ETag": ETAG})

    def test_existing_empty_truncated_and_corrupt(self):
        with http_fixture(lambda h, n: self.good(h)) as (url, calls):
            for contents in (b"", BODY[:100], b"x" * len(BODY)):
                self.final.write_bytes(contents)
                self.assertEqual(self.download(url), "downloaded")
                self.assertEqual(self.final.read_bytes(), BODY)
                self.assertFalse(self.part.exists())
            self.assertEqual(len(calls), 3)
            self.assertEqual(self.download(url), "existing")
            self.assertEqual(len(calls), 3)
        backups = {path.read_bytes() for path in self.final.parent.glob("*.invalid-*")}
        self.assertEqual(backups, {b"", BODY[:100], b"x" * len(BODY)})

    def test_resume_and_atomic_promotion(self):
        def reply(handler, number):
            self.assertFalse(self.final.exists())
            if number == 1:
                self.interrupted(handler)
            else:
                response(handler, BODY[CHUNK_SIZE:], status=206,
                         headers={"ETag": ETAG,
                                  "Content-Range": f"bytes {CHUNK_SIZE}-{len(BODY)-1}/{len(BODY)}"})
        with http_fixture(reply) as (url, calls):
            with self.assertRaises(RemoteError):
                self.download(url)
            self.assertFalse(self.final.exists())
            self.assertEqual(self.part.read_bytes(), BODY[:CHUNK_SIZE])
            self.assertEqual(self.download(url), "resumed")
            self.assertEqual(calls[1][1]["Range"], f"bytes={CHUNK_SIZE}-")
            self.assertEqual(calls[1][1]["If-Range"], ETAG)
            self.assertEqual(calls[1][1]["Accept-Encoding"], "identity")
        self.assertEqual(self.final.read_bytes(), BODY)
        self.assertFalse(self.part.exists())

    def test_ignored_invalid_and_unsatisfiable_range(self):
        for result in ("ignored", "wrong-start", "wrong-end", "wrong-total", "different-etag",
                       "unsatisfiable", "encoded"):
            with self.subTest(result=result):
                def reply(handler, number):
                    if number == 1:
                        self.interrupted(handler)
                    elif number == 2 and result != "ignored":
                        if result == "unsatisfiable":
                            response(handler, status=416)
                            return
                        start = CHUNK_SIZE + (result == "wrong-start")
                        end = len(BODY) - (2 if result == "wrong-end" else 1)
                        total = len(BODY) + (result == "wrong-total")
                        response(handler, BODY[CHUNK_SIZE:], status=206, headers={
                            "ETag": '"changed"' if result == "different-etag" else ETAG,
                            "Content-Range": f"bytes {start}-{end}/{total}",
                            "Content-Encoding": "gzip" if result == "encoded" else "identity",
                        })
                    else:
                        self.good(handler)
                with http_fixture(reply) as (url, calls):
                    with self.assertRaises(RemoteError):
                        self.download(url)
                    self.assertEqual(self.download(url), "downloaded")
                    self.assertIn("Range", calls[1][1])
                    if result != "ignored":
                        self.assertEqual(len(calls), 3)
                        self.assertNotIn("Range", calls[2][1])
                    self.assertEqual(self.final.read_bytes(), BODY)
                    self.final.unlink()

    def test_unknown_partial_preserved_and_complete_candidate_verified(self):
        self.part.write_bytes(BODY[:35])
        with http_fixture(lambda h, n: self.good(h)) as (url, calls):
            self.assertEqual(self.download(url), "downloaded")
            self.assertNotIn("Range", calls[0][1])
            saved, = self.final.parent.glob("*.unrecognized-*")
            self.assertEqual(saved.read_bytes(), BODY[:35])
            self.final.unlink()
            self.part.write_bytes(BODY)
            self.assertEqual(self.download(url), "recovered")
            self.assertEqual(len(calls), 1)
            self.assertEqual(self.final.read_bytes(), BODY)

    def test_bad_body_preserves_legacy_final(self):
        self.final.write_bytes(b"old")
        for payload in (b"x" * len(BODY), BODY[:-1]):
            with http_fixture(lambda h, n: response(h, payload)) as (url, calls):
                with self.assertRaises(RemoteError):
                    self.download(url)
                self.assertEqual(len(calls), 1)
            self.assertEqual(self.final.read_bytes(), b"old")

    def test_timeouts_and_transient_permanent_status(self):
        self.assertEqual(retry_after("120", 30.0), 30.0)
        self.assertEqual(retry_after("invalid", 30.0), 0.0)
        for status, attempts in ((408, 3), (429, 3), (503, 3), (404, 1), (403, 1)):
            with http_fixture(lambda h, n: response(h, status=status, headers={"Retry-After": "100"})) as (url, calls):
                with self.assertRaisesRegex(RemoteError, str(status)):
                    self.download(url, attempts=3)
                self.assertEqual(len(calls), attempts)
        with http_fixture(lambda h, n: (time.sleep(0.13), self.good(h))) as (url, calls):
            with self.assertRaisesRegex(RemoteError, "Timeout"):
                self.download(url, attempts=2, timeout=(1, 0.05))
            self.assertEqual(len(calls), 2)
        self.assertFalse(self.final.exists())

    def test_fallback_cooldown_and_forced_modes(self):
        with http_fixture(lambda h, n: response(h, status=503)) as (primary, primary_calls):
            with http_fixture(lambda h, n: self.good(h)) as (mirror, mirror_calls):
                router = Router("auto", {"inesctec": Source("inesctec", primary),
                                         "huggingface": huggingface_source("JorgeDFR/IILABS3D", "a" * 40, mirror)})
                self.assertEqual(self.download(primary, router=router), "downloaded")
                self.assertEqual(len(primary_calls), 1)
                self.assertIn("falling back", self.notices[0])
                self.final.unlink()
                self.assertEqual(self.download(primary, router=router), "downloaded")
                self.assertEqual(len(primary_calls), 1)
                self.assertEqual(len(mirror_calls), 2)
                self.final.unlink()
                with self.assertRaises(RemoteError):
                    self.download(primary, mirror, mode="inesctec")
                self.assertEqual(len(mirror_calls), 2)
                self.assertEqual(self.download(primary, mirror, mode="huggingface"), "downloaded")
                self.assertEqual(len(primary_calls), 2)

    def test_integrity_fallback_both_fail_and_no_cross_source_resume(self):
        with http_fixture(lambda h, n: self.interrupted(h) if n == 1 else response(h, b"x" * len(BODY))) as (primary, p):
            with http_fixture(lambda h, n: self.good(h) if n <= 2 else response(h, status=404)) as (mirror, m):
                self.assertEqual(self.download(primary, mirror), "downloaded")
                self.assertNotIn("Range", m[0][1])
                self.final.unlink()
                self.assertEqual(self.download(primary, mirror), "downloaded")
                self.final.unlink()
                with self.assertRaisesRegex(RemoteError, "inesctec: SHA-256 mismatch; huggingface: HTTP 404"):
                    self.download(primary, mirror)
                self.assertEqual(len(p), 3)
                self.assertFalse(self.final.exists())

    def test_local_error_stops_before_fallback(self):
        with http_fixture(lambda h, n: self.good(h)) as (primary, p):
            with http_fixture(lambda h, n: self.good(h)) as (mirror, m):
                with patch("iilabs3d_toolkit.download.transfer.os.fsync", side_effect=OSError("disk full")):
                    with self.assertRaisesRegex(OSError, "disk full"):
                        self.download(primary, mirror)
                self.assertEqual(len(p), 1)
                self.assertEqual(m, [])
                self.assertFalse(self.final.exists())

    def test_cancellation_keeps_partial(self):
        def update(phase, present=None, received=0):
            if received:
                self.cancel.set()
        with http_fixture(lambda h, n: self.good(h)) as (primary, calls):
            with self.assertRaises(Cancelled):
                self.download(primary, update=update)
            self.assertEqual(len(calls), 1)
        self.assertEqual(self.part.read_bytes(), BODY[:CHUNK_SIZE])
        self.assertFalse(self.final.exists())

    def test_signed_redirect_changes_restart_without_logging_secrets(self):
        def reply(handler, number):
            if number % 2:
                response(handler, status=302, headers={"Location": f"/object?token=secret{number}"})
            elif number == 2:
                self.interrupted(handler)
            elif number == 4:
                response(handler, BODY[CHUNK_SIZE:], status=206,
                         headers={"ETag": ETAG,
                                  "Content-Range": f"bytes {CHUNK_SIZE}-{len(BODY)-1}/{len(BODY)}"})
            else:
                self.good(handler)
        with http_fixture(reply) as (url, calls):
            with self.assertRaises(RemoteError):
                self.download(url)
            self.assertEqual(self.download(url), "downloaded")
        self.assertIn("Range", calls[3][1])
        self.assertNotIn("Range", calls[5][1])
        self.assertNotIn("secret", " ".join(self.notices))
        self.assertEqual(self.final.read_bytes(), BODY)

    def test_pinned_huggingface_resumes_across_rotating_cdn_signatures(self):
        def reply(handler, number):
            if number % 2:
                stable = ("versionId=v1&filename=raw%20data.bag" if number == 1
                          else "filename=raw+data.bag&versionId=v1")
                location = f"/object?{stable}&Policy=example&Signature=secret{number}&Expires={number}"
                response(handler, status=302, headers={"Location": location})
            elif number == 2:
                self.interrupted(handler)
            elif number == 4:
                response(handler, BODY[CHUNK_SIZE:], status=206,
                         headers={"ETag": ETAG,
                                  "Content-Range": f"bytes {CHUNK_SIZE}-{len(BODY)-1}/{len(BODY)}"})
            else:
                self.good(handler)

        get = requests.Session.get
        with http_fixture(reply) as (url, calls):
            def use_cdn_response_url(session, *args, **kwargs):
                result = get(session, *args, **kwargs)
                self.assertTrue(result.url.startswith(url + "/object?"))
                result.url = "https://us.aws.cdn.hf.co" + result.url[len(url):]
                return result

            with patch.object(requests.Session, "get", new=use_cdn_response_url):
                with self.assertRaises(RemoteError):
                    self.download(url, url, mode="huggingface")
                sidecar = self.part.with_name(self.part.name + ".json")
                self.assertNotIn("secret", sidecar.read_text())
                self.assertEqual(self.part.read_bytes(), BODY[:CHUNK_SIZE])
                self.assertEqual(self.download(url, url, mode="huggingface"), "resumed")

        self.assertEqual(len(calls), 4)
        self.assertEqual(calls[-1][1]["Range"], f"bytes={CHUNK_SIZE}-")
        self.assertEqual(calls[-1][1]["If-Range"], ETAG)
        self.assertEqual(self.final.read_bytes(), BODY)

    def test_huggingface_resume_keeps_the_cdn_object_and_non_signature_query(self):
        mirror = huggingface_source("JorgeDFR/IILABS3D", "a" * 40)
        url = "https://us.aws.cdn.hf.co/object?versionId=v1&Policy=one&Signature=signed"
        target = mirror.resume_target(url)
        self.assertEqual(target, "https://us.aws.cdn.hf.co/object?versionId=v1")
        self.assertNotEqual(target, mirror.resume_target(url.replace("versionId=v1", "versionId=v2")))
        self.assertNotEqual(target, mirror.resume_target(url.replace("/object?", "/another?")))
        other = url.replace("us.aws.cdn.hf.co", "us.aws.cdn.hf.co.example.org")
        self.assertEqual(mirror.resume_target(other), other)
        unsigned = "https://us.aws.cdn.hf.co/object?Policy=ordinary"
        self.assertEqual(mirror.resume_target(unsigned), unsigned)
        self.assertEqual(Source("inesctec", "https://example.org").resume_target(url), url)

    def test_all_adapter_paths_use_same_canonical_inventory(self):
        sources = configured_sources()  # No trust metadata, so dry-run sources exclude HF.
        self.assertEqual(tuple(sources), ("inesctec",))
        primary = sources["inesctec"]
        mirror = huggingface_source("JorgeDFR/IILABS3D", "a" * 40)
        for spec in inventory():
            self.assertEqual(primary.url(spec)[len(primary.prefix)+1:], spec.remote_path)
            self.assertEqual(mirror.url(spec)[len(mirror.prefix)+1:], spec.remote_path)

    def test_pinned_source_requires_matching_verified_manifest(self):
        with resource("dataset_sources.json").open() as stream:
            config = json.load(stream)
        config.update(huggingface_revision="a" * 40, huggingface_manifest_fingerprint="b" * 64)
        path = self.root / "fixture_sources.json"
        path.write_text(json.dumps(config))
        with patch("iilabs3d_toolkit.download.sources.resource", return_value=path):
            with self.assertRaisesRegex(DatasetError, "does not match"):
                configured_sources(self.manifest)
            matching = Manifest(self.manifest.release, self.manifest.files, "b" * 64)
            sources = configured_sources(matching)
            self.assertEqual(tuple(sources), ("inesctec", "huggingface"))
            self.assertIn("/resolve/" + "a" * 40 + "/", sources["huggingface"].url(self.spec))
            self.assertEqual(tuple(configured_sources()), ("inesctec",))
