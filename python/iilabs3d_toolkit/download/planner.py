"""Canonical dataset inventory and the legacy toolkit path mapping."""

import json
import re
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Optional, Tuple

try:
    from importlib.resources import files
except ImportError:  # Python 3.8
    from importlib_resources import files

from . import dataset_info as info

PACKAGE = "iilabs3d_toolkit.download"
DATASET_FOLDER = "iilabs3d_dataset"
DATASET_DOI = "10.25747/VHNJ-WM80"

SENSOR_NAME_MAP = info.SENSOR_NAME_MAP
BENCH = tuple(info.iilabs3d_bench_seq)
IMU = tuple(info.iilabs3d_calib_seq_imu_intrinsic)
WHEEL = tuple(info.iilabs3d_calib_seq_wheel_odom)
EXTRINSIC = tuple(info.iilabs3d_calib_seq_extrinsic)
CALIB = IMU + WHEEL + EXTRINSIC
SEQUENCES = BENCH + CALIB
ALIASES = {
    "all": SEQUENCES, "bench": BENCH, "calib": CALIB,
    "calib_imu": IMU, "calib_wheel_odom": WHEEL, "calib_extrinsic": EXTRINSIC,
}
SENSORS = ("all", *SENSOR_NAME_MAP)


class DatasetError(ValueError):
    """Invalid selection, dataset inventory or release metadata."""


@dataclass(frozen=True)
class FileSpec:
    remote_path: str
    local_path: str
    sensor: Optional[str]
    sequences: Tuple[str, ...]


def read_json(stream):
    def unique_object(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise DatasetError(f"Duplicate JSON key {key!r}")
            result[key] = value
        return result

    try:
        return json.load(stream, object_pairs_hook=unique_object)
    except (ValueError, RecursionError) as exc:
        raise DatasetError(f"Invalid JSON: {exc}") from exc


def resource(name):
    return files(PACKAGE).joinpath(name)


def safe_path(path):
    if not isinstance(path, str) or any(
        not re.fullmatch(r"[a-zA-Z0-9_-][a-zA-Z0-9_.-]*", part)
        or part.endswith(".") for part in path.split("/")
    ):
        raise DatasetError(f"Invalid dataset relative path {path!r}")
    return path


def expand_sequence(selector):
    if selector in ALIASES:
        return ALIASES[selector]
    if selector in SEQUENCES:
        return (selector,)
    raise DatasetError(f"Unknown sequence {selector!r}; see list-sequences")


def expand_sensor(selector):
    if selector in (None, "all"):
        return tuple(SENSOR_NAME_MAP)
    if selector in SENSOR_NAME_MAP:
        return (selector,)
    raise DatasetError(f"Unknown sensor {selector!r}; see list-sensors")


def inventory(registry=None):
    if registry is None:
        with resource("dataset_files.json").open(encoding="utf-8") as stream:
            registry = read_json(stream)

    entries = {}

    def collect(node, keys=()):
        if isinstance(node, dict) and node:
            for key, value in node.items():
                collect(value, (*keys, key))
        elif isinstance(node, str) and "/" not in safe_path(node) and node.endswith(".bag"):
            entries[keys] = node
        else:
            raise DatasetError(f"Invalid registry entry {keys!r}")

    collect(registry)

    def bag(*keys):
        try:
            return entries.pop(keys)
        except KeyError:
            raise DatasetError(f"Missing registry entry {'/'.join(keys)}") from None

    specs = []

    def add(remote, local, sensor, *sequences):
        specs.append(FileSpec(safe_path(remote), safe_path(local), sensor, sequences))

    for sensor, name in SENSOR_NAME_MAP.items():
        bench = f"benchmark/{name}"
        yaml = f"calib_{name}.yaml"
        add(f"calibration/{yaml}", f"{bench}/{yaml}", sensor, *BENCH)
        for seq in BENCH:
            filename = bag("benchmark", name, seq)
            add(f"{bench}/{filename}", f"{bench}/{seq}/{filename}", sensor, seq)
            gt = f"{bench}/{seq}/ground_truth.tum"
            add(f"ground-truth/{gt}", gt, sensor, seq)
        wheel = "calibration/intrinsic/wheel-odometry"
        for seq in WHEEL:
            filename = bag("calibration", "intrinsic", "wheel-odometry", name, seq)
            add(f"{wheel}/{name}/{filename}", f"{wheel}/{filename}", sensor, seq)
            add(f"ground-truth/{wheel}/{name}/{seq}/ground_truth.tum",
                f"{wheel}/gt_{filename[:-4]}.tum", sensor, seq)
        extrinsic = f"calibration/extrinsic/{name}"
        for seq in EXTRINSIC:
            filename = bag("calibration", "extrinsic", name, seq)
            add(f"{extrinsic}/{filename}", f"{extrinsic}/{seq}/{filename}", sensor, seq)
            if seq != "calib_full_excite":
                add(f"ground-truth/{extrinsic}/{seq}/ground_truth.tum",
                    f"{extrinsic}/gt_{filename[:-4]}.tum", sensor, seq)

    imu = "calibration/intrinsic/imu"
    for seq in IMU:
        path = f"{imu}/{bag('calibration', 'intrinsic', 'imu', seq)}"
        add(path, path, None, seq)

    if entries:
        raise DatasetError(f"Unexpected registry entries: {sorted(entries)}")
    for attribute in ("remote_path", "local_path"):
        paths = {getattr(spec, attribute).casefold() for spec in specs}
        if len(paths) != len(specs) or any(
            str(parent) in paths for path in paths for parent in PurePosixPath(path).parents
        ):
            raise DatasetError(f"Conflicting inventory {attribute} values")
    return tuple(sorted(specs, key=lambda spec: spec.remote_path))


def select_files(specs, sensors, sequences):
    if not sensors or set(sensors).difference(SENSOR_NAME_MAP):
        raise DatasetError("Expected one or more valid sensors")
    if not sequences or set(sequences).difference(SEQUENCES):
        raise DatasetError("Expected one or more valid sequences")
    selected = set(sequences)
    return tuple(spec for spec in specs if (
        spec.sensor in sensors or spec.sensor is None
    ) and selected.intersection(spec.sequences))
