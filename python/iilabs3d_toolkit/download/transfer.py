"""Verified streaming HTTP transfers. The caller owns an exclusive dataset lock."""

import hashlib
import json
import os
import random
import re
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Optional
from uuid import uuid4

import requests

from .integrity import CHUNK_SIZE, Cancelled, dataset_path, regular_size, regular_stat, verify_file

TRANSIENT_STATUS = {408, 429, 500, 502, 503, 504}
STRONG_ETAG = re.compile(r'"[\x21\x23-\x7e\x80-\xff]*"')
CONTENT_RANGE = re.compile(r"bytes ([0-9]{1,20})-([0-9]{1,20})/([0-9]{1,20})")


@dataclass(frozen=True)
class TransferOptions:
    timeout: tuple = (5, 30)
    attempts: int = 3
    max_retry_delay: float = 30.0
    resume: bool = True


class RemoteError(Exception):
    def __init__(self, message, transient=False, retry_after=0.0):
        super().__init__(message)
        self.transient = transient
        self.retry_after = retry_after


class RestartRange(Exception):
    """Retry once without an offset after an invalid ranged response."""


def check_cancel(cancel):
    if cancel.is_set():
        raise Cancelled


def retry_after(value, cap):
    if not value:
        return 0.0
    try:
        if value.isascii() and value.isdecimal():
            return min(cap, float(value))
        date = parsedate_to_datetime(value)
        if date.tzinfo is None:
            date = date.replace(tzinfo=timezone.utc)
        return min(cap, max(0.0, (date - datetime.now(timezone.utc)).total_seconds()))
    except (ValueError, TypeError, OverflowError):
        return 0.0


def url_key(url):
    # Signed redirect URLs and their query strings must stay out of logs and sidecars.
    return hashlib.sha256(url.encode()).hexdigest()


def strong_etag(value):
    return value if isinstance(value, str) and STRONG_ETAG.fullmatch(value) else None


def backup(path, label):
    saved = path.with_name(f"{path.name}.{label}-{uuid4().hex}")
    os.replace(path, saved)
    return saved


def write_metadata(path, metadata):
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, encoding="utf-8", delete=False) as stream:
        temporary = stream.name
        try:
            json.dump(metadata, stream)
            stream.close()
            os.replace(temporary, path)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)


class Partial:
    def __init__(self, final, fingerprint):
        self.path = final.with_name(final.name + ".part")
        self.sidecar = final.with_name(final.name + ".part.json")
        self.fingerprint = fingerprint

    def metadata(self):
        size = regular_size(self.sidecar)
        if size is not None and size <= 16384:
            try:
                with self.sidecar.open(encoding="utf-8") as stream:
                    data = json.load(stream)
                if isinstance(data, dict) and data.get("format") == "iilabs3d-part-v1":
                    return data
            except (ValueError, RecursionError):
                pass
        return None

    def open(self, offset, metadata):
        if not offset:
            if self.metadata() is None:
                for path in (self.path, self.sidecar):
                    if regular_size(path) is not None:
                        backup(path, "unrecognized")
            # Invalidate old bytes before assigning a new representation to the file.
            with self.path.open("wb"):
                pass
            write_metadata(self.sidecar, metadata)
        return self.path.open("ab")

    def remove_metadata(self):
        if self.metadata() is not None:
            self.sidecar.unlink()


def verify_candidate(partial, expected, cancel, update):
    update("Hashing partial", expected.size_bytes)
    return verify_file(partial.path, expected, cancel) == "valid"


def promote(partial, final, original_stat, cancel, notify):
    check_cancel(cancel)
    try:
        current_stat = final.lstat()
    except FileNotFoundError:
        current_stat = None
    if stat_identity(current_stat) != stat_identity(original_stat):
        raise OSError(f"Destination changed during the download: {final}")
    with partial.path.open("rb") as stream:
        os.fsync(stream.fileno())
    check_cancel(cancel)
    partial.remove_metadata()
    saved = backup(final, "invalid") if current_stat is not None else None
    try:
        os.replace(partial.path, final)
    except BaseException:
        if saved is not None and not final.exists():
            os.replace(saved, final)
        raise
    if saved is not None:
        notify(f"Saved invalid existing file as {saved.name}")


def stat_identity(metadata):
    if metadata is not None:
        return (metadata.st_dev, metadata.st_ino, metadata.st_mode, metadata.st_size,
                metadata.st_mtime_ns, metadata.st_ctime_ns)


def receive(session, source, spec, partial, expected, options, cancel, update, use_range):
    request_url = source.url(spec)
    request_key = url_key(request_url)
    headers = {"Accept-Encoding": "identity"}
    offset = 0
    previous = partial.metadata() if use_range else None
    if (previous and previous.get("manifest") == partial.fingerprint
            and previous.get("request") == request_key and strong_etag(previous.get("etag"))):
        size = regular_size(partial.path)
        if size is not None and 0 < size < expected.size_bytes:
            offset = size
            headers.update({"Range": f"bytes={offset}-", "If-Range": previous["etag"]})

    check_cancel(cancel)
    update(f"Connecting to {source.name}", offset)
    try:
        with session.get(request_url, headers=headers, stream=True, timeout=options.timeout) as response:
            status = response.status_code
            if status == 416 and offset:
                raise RestartRange("HTTP 416")
            if status not in (200, 206):
                raise RemoteError(f"HTTP {status}", status in TRANSIENT_STATUS,
                                  retry_after(response.headers.get("Retry-After"), options.max_retry_delay))
            if response.headers.get("Content-Encoding", "identity").lower().strip() != "identity":
                if offset:
                    raise RestartRange("encoded range response")
                raise RemoteError("Unexpected content encoding")
            etag = strong_etag(response.headers.get("ETag"))
            effective = url_key(source.resume_target(response.url))
            if status == 206:
                match = CONTENT_RANGE.fullmatch(response.headers.get("Content-Range", ""))
                expected_range = (offset, expected.size_bytes - 1, expected.size_bytes)
                if (not offset or not match or tuple(map(int, match.groups())) != expected_range
                        or etag != previous["etag"] or effective != previous.get("effective")):
                    if offset:
                        raise RestartRange("unexpected Content-Range or representation validator")
                    raise RemoteError("Unexpected HTTP 206 for a full request")
            else:
                offset = 0
            length = response.headers.get("Content-Length")
            remaining = expected.size_bytes - offset
            if length is not None and (not length.isascii() or not length.isdecimal()
                                       or len(length) > 20 or int(length) != remaining):
                if offset:
                    raise RestartRange("range Content-Length differs from expected size")
                raise RemoteError(f"Content-Length differs from expected size ({remaining} bytes)")
            metadata = dict(format="iilabs3d-part-v1", manifest=partial.fingerprint, request=request_key,
                            effective=effective, etag=etag)
            present = offset
            check_cancel(cancel)
            update(f"Downloading from {source.name}", present)
            with partial.open(offset, metadata) as stream:
                for chunk in response.iter_content(chunk_size=CHUNK_SIZE):
                    if not chunk:
                        continue
                    try:
                        check_cancel(cancel)
                        if present + len(chunk) > expected.size_bytes:
                            raise RemoteError("Response exceeds the expected file size")
                        stream.write(chunk)
                        present += len(chunk)
                    finally:
                        update(f"Downloading from {source.name}", present, len(chunk))
                if present != expected.size_bytes:
                    raise RemoteError(f"Short response ({present}/{expected.size_bytes} bytes)", transient=True)
            return offset
    except requests.RequestException as exc:
        check_cancel(cancel)
        # Requests exception strings may include signed CDN URLs.
        transient = isinstance(exc, (requests.Timeout, requests.ConnectionError,
                                     requests.exceptions.ChunkedEncodingError))
        if isinstance(exc, requests.exceptions.SSLError):
            transient = False
        raise RemoteError(type(exc).__name__, transient=transient) from None


def receive_with_retry(session, source, spec, partial, expected, options, cancel, update, notify):
    use_range = options.resume
    for attempt in range(1, options.attempts + 1):
        try:
            try:
                return receive(session, source, spec, partial, expected, options, cancel, update, use_range)
            except RestartRange as exc:
                notify(f"{source.name} rejected resume ({exc}); requesting the entire file")
                use_range = False
                return receive(session, source, spec, partial, expected, options, cancel, update, False)
        except RemoteError as exc:
            if not exc.transient or attempt == options.attempts:
                raise
            delay = min(options.max_retry_delay, max(exc.retry_after, 2 ** (attempt - 1) + random.random()))
            notify(f"{source.name} {exc}; retry {attempt + 1}/{options.attempts} in {delay:.1f}s")
            update(f"Retrying {source.name}")
            if cancel.wait(delay):
                raise Cancelled


@dataclass(frozen=True)
class LocalDownload:
    final: Path
    final_stat: Optional[os.stat_result]
    partial: Partial
    partial_stat: Optional[os.stat_result]
    outcome: str = "pending"

    def additional_bytes(self, expected):
        if self.outcome != "pending":
            return 0
        staged = self.partial_stat
        reusable = 0
        if staged is not None and staged.st_nlink == 1 and self.partial.metadata() is not None:
            # A managed partial occupies space we can reuse even if the server restarts the file.
            reusable = min(staged.st_size, getattr(staged, "st_blocks", 0) * 512)
        return max(0, expected.size_bytes - reusable)


def inspect_local(root, spec, manifest, cancel, update):
    check_cancel(cancel)
    expected = manifest.files[spec.remote_path]
    final = dataset_path(root, spec.local_path)
    original_stat = regular_stat(final)
    partial = Partial(final, manifest.fingerprint)
    update("Checking existing file", 0)
    if verify_file(final, expected, cancel) == "valid":
        return LocalDownload(final, original_stat, partial, None, "existing")
    staged = regular_stat(partial.path)
    if staged is not None and staged.st_size == expected.size_bytes:
        if verify_candidate(partial, expected, cancel, update):
            return LocalDownload(final, original_stat, partial, staged, "recovered")
    return LocalDownload(final, original_stat, partial, staged)


def download_one(session, root, spec, manifest, router, options, cancel, update, notify, *, local=None):
    check_cancel(cancel)
    expected = manifest.files[spec.remote_path]
    if local is None:
        local = inspect_local(root, spec, manifest, cancel, update)
    if local.outcome == "existing":
        return "existing"
    final, partial = local.final, local.partial
    if local.outcome == "recovered":
        if stat_identity(regular_stat(partial.path)) != stat_identity(local.partial_stat):
            raise OSError(f"Verified partial changed during preparation: {partial.path}")
        promote(partial, final, local.final_stat, cancel, notify)
        return "recovered"
    final.parent.mkdir(parents=True, exist_ok=True)
    errors = []
    order = router.order()
    if len(order) > 1 and order[0] != router.primary:
        notify(f"Trying {order[0].name} first during INESC TEC cooldown")
    for source in order:
        try:
            offset = receive_with_retry(session, source, spec, partial, expected, options, cancel, update, notify)
            if not verify_candidate(partial, expected, cancel, update):
                partial.path.unlink()
                partial.remove_metadata()
                update("Checksum failed", 0)
                raise RemoteError("SHA-256 mismatch")
        except RemoteError as exc:
            errors.append(f"{source.name}: {exc}")
            if exc.transient:
                router.unavailable(source)
            if len(errors) < len(order):
                notify(f"{errors[-1]}; falling back to {order[len(errors)].name}")
            continue
        promote(partial, final, local.final_stat, cancel, notify)
        router.available(source)
        return "resumed" if offset else "downloaded"
    raise RemoteError("; ".join(errors))
