"""Source URL construction and per-run routing for one verified dataset release."""

import re
import time
from dataclasses import dataclass
from threading import Lock
from urllib.parse import parse_qsl, quote, urlencode, urlsplit

from .planner import DatasetError, FileSpec, read_json, resource

HF_CDN_SIGNATURE_FIELDS = {"Expires", "Key-Pair-Id", "Policy", "Signature"}


@dataclass(frozen=True)
class Source:
    name: str
    prefix: str

    def url(self, spec: FileSpec):
        return f"{self.prefix.rstrip('/')}/{quote(spec.remote_path, safe='/')}"

    def resume_target(self, url):
        return url


class HuggingFaceSource(Source):
    def resume_target(self, url):
        """Ignore rotating access signatures on the Hub's HTTPS CDN."""
        target = urlsplit(url)
        if target.scheme != "https" or not (target.hostname or "").endswith(".cdn.hf.co"):
            return url
        query = parse_qsl(target.query, keep_blank_values=True)
        if not any(name == "Signature" and value for name, value in query):
            return url
        stable_query = [(name, value) for name, value in query if name not in HF_CDN_SIGNATURE_FIELDS]
        # The CDN can reorder parameters. Preserve the order of repeated keys.
        stable_query.sort(key=lambda pair: pair[0])
        return target._replace(query=urlencode(stable_query)).geturl()


def huggingface_source(repo_id, revision, base_url="https://huggingface.co"):
    if not isinstance(repo_id, str) or not re.fullmatch(r"[\w.-]+/[\w.-]+", repo_id):
        raise DatasetError("Invalid Hugging Face dataset repository ID")
    if not isinstance(revision, str) or not re.fullmatch(r"[0-9a-f]{40}", revision):
        raise DatasetError("Hugging Face requires a pinned full data commit hash")
    return HuggingFaceSource("huggingface", f"{base_url.rstrip('/')}/datasets/{repo_id}/resolve/{revision}")


def configured_sources(manifest=None):
    with resource("dataset_sources.json").open(encoding="utf-8") as stream:
        config = read_json(stream)
    if not isinstance(config, dict) or set(config) != {
        "inesctec_base_url", "huggingface_repo_id", "huggingface_revision",
        "huggingface_manifest_fingerprint",
    } or not isinstance(config["inesctec_base_url"], str):
        raise DatasetError("Invalid packaged dataset source configuration")
    sources = {"inesctec": Source("inesctec", config["inesctec_base_url"])}
    revision = config["huggingface_revision"]
    fingerprint = config["huggingface_manifest_fingerprint"]
    if revision is not None or fingerprint is not None:
        mirror = huggingface_source(config["huggingface_repo_id"], revision)
        if not isinstance(fingerprint, str) or not re.fullmatch(r"[0-9a-f]{64}", fingerprint):
            raise DatasetError("Hugging Face requires a verified manifest fingerprint")
        if manifest is not None:
            if manifest.fingerprint != fingerprint:
                raise DatasetError("Pinned Hugging Face data revision does not match the dataset manifest")
            sources[mirror.name] = mirror
    return sources


class Router:
    def __init__(self, mode, sources, cooldown=60.0):
        self.primary = sources.get("inesctec")
        self.mirror = sources.get("huggingface")
        self.lock = Lock()
        self.cooldown = cooldown
        self.primary_unavailable_until = 0.0
        if mode == "auto":
            self.candidates = tuple(source for source in (self.primary, self.mirror) if source)
        elif mode in sources:
            self.candidates = (sources[mode],)
        elif mode == "huggingface":
            raise DatasetError("Hugging Face mirror unavailable: verified data revision pending")
        else:
            raise DatasetError(f"Unknown or unavailable source {mode!r}")
        if not self.candidates:
            raise DatasetError("No dataset source configured")

    def order(self):
        with self.lock:
            if len(self.candidates) == 2 and time.monotonic() < self.primary_unavailable_until:
                return self.candidates[::-1]
            return self.candidates

    def unavailable(self, source):
        if len(self.candidates) == 2 and source == self.primary:
            with self.lock:
                self.primary_unavailable_until = time.monotonic() + self.cooldown

    def available(self, source):
        if source == self.primary:
            with self.lock:
                self.primary_unavailable_until = 0.0
