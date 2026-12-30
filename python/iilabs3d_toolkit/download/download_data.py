"""Orchestrate dataset downloads and verification through the shared file plan."""

import os
import shutil
import stat
from collections import Counter, deque
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from threading import Event, Lock
from time import monotonic

import requests
from rich.console import Group
from rich.live import Live
from rich.progress_bar import ProgressBar
from rich.table import Table
from rich.text import Text

from iilabs3d_toolkit.tools.console import console

from .integrity import Cancelled, dataset_path, load_manifest, verify_file
from .planner import DATASET_FOLDER, DatasetError, inventory, safe_path, select_files
from .sources import Router, configured_sources
from .transfer import RemoteError, TransferOptions, download_one, inspect_local

MIB = 1024 ** 2


@dataclass(frozen=True)
class Result:
    outcome: str
    detail: str = ""


class ProgressState:
    def __init__(self, selection, manifest):
        self.lock = Lock()
        self.start = monotonic()
        self.active = {}
        self.results = {}
        self.sizes = {spec.local_path: manifest.files[spec.remote_path].size_bytes for spec in selection}
        self.total = sum(self.sizes.values())
        self.network_bytes = 0
        self.samples = deque([(self.start, 0)])

    def update(self, path, phase, present=None, received=0):
        with self.lock:
            if present is None:
                present = self.active.get(path, ("", 0))[1]
            self.active[path] = (phase, present)
            self.network_bytes += received

    def finish(self, path, result):
        with self.lock:
            self.active.pop(path, None)
            self.results[path] = result

    def snapshot(self):
        with self.lock:
            return dict(self.active), dict(self.results), self.network_bytes

    def render(self):
        active, results, network = self.snapshot()
        valid = [path for path, result in results.items() if result.outcome != "failed"]
        counts = Counter(result.outcome for result in results.values())
        complete_bytes = sum(self.sizes[path] for path in valid)
        accounted = complete_bytes + sum(present for _, present in active.values())
        now = monotonic()
        self.samples.append((now, network))
        while len(self.samples) > 2 and self.samples[1][0] <= now - 5:
            self.samples.popleft()
        before, previous_bytes = self.samples[0]
        speed = (network - previous_bytes) / max(now - before, 0.001)
        eta = ""
        if speed > 0 and accounted < self.total and active and all(
            phase.startswith("Downloading") for phase, _ in active.values()
        ):
            eta = f"  ETA ~{timedelta(seconds=int((self.total - accounted) / speed))}"
        details = Text(
            f"{len(valid)}/{len(self.sizes)} verified  •  "
            f"{complete_bytes / MIB:,.1f}/{self.total / MIB:,.1f} MiB verified  •  "
            f"{(accounted - complete_bytes) / MIB:,.1f} MiB staged  •  "
            f"{speed / MIB:,.2f} MiB/s{eta}\n"
            f"{counts['existing']} existing  •  {counts['resumed']} resumed  •  "
            f"{counts['recovered']} recovered  •  {counts['downloaded']} downloaded  •  {counts['failed']} failed"
        )
        table = Table.grid(padding=(0, 1))
        table.add_column(overflow="fold")
        table.add_column()
        table.add_column(width=12)
        for path, (phase, present) in sorted(active.items()):
            table.add_row(Text(path), Text(phase), ProgressBar(total=self.sizes[path], completed=present))
        return Group(details, ProgressBar(total=self.total, completed=accounted), table)


@contextmanager
def dataset_lock(root):
    try:
        import fcntl
    except ImportError:
        raise DatasetError("Downloads require POSIX advisory file locking") from None
    dataset_path(root, ".iilabs3d-download.lock")
    root.mkdir(parents=True, exist_ok=True)
    path = root / ".iilabs3d-download.lock"
    descriptor = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o666)
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise OSError(f"Invalid dataset lock file: {path}")
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise DatasetError(f"Another download is using {root}") from None
        yield
    finally:
        os.close(descriptor)


def prepare_downloads(selection, root, manifest, state, cancel, terminal):
    """Verify local candidates and budget additional file bytes on each filesystem."""
    pending = []
    required = Counter()
    directories = {}
    terminal.print(f"Checking disk space for {len(selection)} selected files.")
    for spec in selection:
        def report(phase, present):
            terminal.print(f"{phase} • {spec.local_path}", markup=False, highlight=False)

        try:
            local = inspect_local(root, spec, manifest, cancel, report)
            additional = local.additional_bytes(manifest.files[spec.remote_path])
            if additional:
                # The nearest existing parent also handles mount points inside the dataset root.
                directory = next(parent for parent in local.final.parents if parent.is_dir())
                device = directory.stat().st_dev
                directories.setdefault(device, directory)
                required[device] += additional
        except OSError as exc:
            state.finish(spec.local_path, Result("failed", str(exc)))
            continue
        if local.outcome == "existing":
            state.finish(spec.local_path, Result("existing"))
        else:
            pending.append((spec, local))

    for device, needed in required.items():
        directory = directories[device]
        free = shutil.disk_usage(directory).free
        if free < needed:
            raise DatasetError(
                f"Insufficient free disk space at {directory}. "
                f"The selected files need an estimated {needed:,} additional bytes. "
                f"{free:,} bytes are available."
            )
        terminal.print(f"Disk space at {directory} • {needed:,} additional bytes estimated • "
                       f"{free:,} bytes available", markup=False, highlight=False)
    return pending


def run_download(selection, root, manifest, router, workers, options, terminal=console):
    # The planner validates the complete inventory. Check the execution boundary too,
    # before scheduling writes for callers that supply their own selection.
    destinations = {safe_path(spec.local_path).casefold() for spec in selection}
    if len(destinations) != len(selection):
        raise DatasetError("Download selection contains duplicate destinations")
    if not 1 <= workers <= 8:
        raise DatasetError("Expected between 1 and 8 download workers")
    state = ProgressState(selection, manifest)
    cancel = Event()
    queue_lock = Lock()

    def worker():
        with requests.Session() as session:
            while not cancel.is_set():
                with queue_lock:
                    if cancel.is_set():
                        return
                    work = next(pending, None)
                if work is None:
                    return
                spec, local = work
                last_origin = None

                def update(phase, present=None, received=0):
                    nonlocal last_origin
                    state.update(spec.local_path, phase, present, received)
                    if not terminal.is_terminal and phase.startswith("Connecting") and phase != last_origin:
                        last_origin = phase
                        notify(phase)

                def notify(message):
                    terminal.print(f"{spec.local_path}: {message}", markup=False, highlight=False)

                try:
                    outcome = download_one(
                        session, root, spec, manifest, router, options, cancel, update, notify, local=local
                    )
                except Cancelled:
                    return
                except (RemoteError, OSError) as exc:
                    state.finish(spec.local_path, Result("failed", str(exc)))
                else:
                    state.finish(spec.local_path, Result(outcome))
                    if not terminal.is_terminal:
                        notify(outcome)

    live = Live(console=terminal, auto_refresh=False, transient=True) if terminal.is_terminal else None
    interrupted = False
    display = live if live is not None else nullcontext()
    with dataset_lock(root):
        work_items = prepare_downloads(selection, root, manifest, state, cancel, terminal)
        pending = iter(work_items)
        with display, ThreadPoolExecutor(max_workers=workers) as pool:
            try:
                futures = {pool.submit(worker) for _ in range(min(workers, len(work_items)))}
                while futures:
                    done, futures = wait(futures, timeout=0.2, return_when=FIRST_COMPLETED)
                    for future in done:
                        future.result()
                    if live is not None:
                        live.update(state.render(), refresh=True)
            except KeyboardInterrupt:
                cancel.set()
                interrupted = True
                terminal.print("Interrupted. Waiting for active transfers to stop.")
            except BaseException:
                cancel.set()
                raise
    _, results, network = state.snapshot()
    return results, network, monotonic() - state.start, interrupted


def download_files(sensors, sequences, output_dir: Path, *, source="auto", workers=2,
                   dry_run=False, resume=True):
    specs = inventory()
    selection = select_files(specs, sensors, sequences)
    root = output_dir.resolve() / DATASET_FOLDER
    manifest = load_manifest(specs, required=not dry_run)
    sources = configured_sources(manifest)
    router = Router(source, sources)
    origins = " → ".join(origin.name for origin in router.candidates)
    if dry_run:
        console.print(f"Destination: {root}", markup=False)
        console.print(f"Sources: {origins}", markup=False)
        if "huggingface" not in sources:
            console.print("Hugging Face data revision is pending verification.")
        for spec in selection:
            size = f" ({manifest.files[spec.remote_path].size_bytes:,} bytes)" if manifest else ""
            console.print(f"{spec.remote_path} → {spec.local_path}{size}", markup=False)
        total = sum(manifest.files[spec.remote_path].size_bytes for spec in selection) if manifest else None
        volume = f"{total:,} bytes, release {manifest.release}" if manifest else "trusted byte counts unavailable"
        console.print(f"{len(selection)} files, {volume}")
        return 0
    console.rule(f"{len(selection)} files • {manifest.release} • {origins} • {workers} workers")
    console.print(f"Destination: {root}", markup=False)
    if source == "auto" and "huggingface" not in sources:
        console.print("Hugging Face data revision is pending verification.")
    results, network_bytes, elapsed, interrupted = run_download(
        selection, root, manifest, router, workers, TransferOptions(resume=resume)
    )
    sizes = {spec.local_path: manifest.files[spec.remote_path].size_bytes for spec in selection}
    for outcome in ("existing", "resumed", "recovered", "downloaded", "failed"):
        paths = [path for path, result in results.items() if result.outcome == outcome]
        volume = sum(sizes[path] for path in paths)
        console.print(f"{len(paths):>3} {outcome:<10} {volume / MIB:>10,.1f} MiB selected")
        if outcome == "failed":
            for path in sorted(paths):
                console.print(f"  {path}: {results[path].detail}", markup=False, highlight=False)
    failure_count = sum(result.outcome == "failed" for result in results.values())
    console.print(f"{len(results) - failure_count}/{len(selection)} verified • "
                  f"{len(selection) - len(results)} unfinished • {network_bytes / MIB:,.2f} MiB received "
                  f"over {elapsed:.1f}s")
    return 130 if interrupted else int(failure_count > 0)


def verify_files(sensors, sequences, output_dir: Path):
    specs = inventory()
    selection = select_files(specs, sensors, sequences)
    manifest = load_manifest(specs)
    root = output_dir.resolve() / DATASET_FOLDER
    valid = 0
    console.rule(f"Verifying {len(selection)} files • {manifest.release}")
    for i, spec in enumerate(selection, 1):
        try:
            path = dataset_path(root, spec.local_path)
            console.print(f"[{i}/{len(selection)}] Checking {spec.local_path}", markup=False, highlight=False)
            result = verify_file(path, manifest.files[spec.remote_path])
        except OSError as exc:
            result = str(exc)
        if result == "valid":
            valid += 1
        else:
            console.print(f"  {spec.local_path}: {result}", markup=False, highlight=False)
    console.print(f"{valid}/{len(selection)} valid • {len(selection) - valid} invalid")
    return int(valid != len(selection))
