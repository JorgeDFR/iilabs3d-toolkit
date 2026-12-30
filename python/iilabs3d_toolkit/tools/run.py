import typer
from enum import Enum
from pathlib import Path
from typing import Sequence
from typing_extensions import Annotated, Optional
from rich.console import Group
from rich.panel import Panel

from iilabs3d_toolkit.tools.console import console
from iilabs3d_toolkit.download.dataset_info import (
    iilabs3d_bench_seq, iilabs3d_calib_seq_extrinsic, iilabs3d_calib_seq_imu_intrinsic,
    iilabs3d_calib_seq_wheel_odom, iilabs3d_lidar_sensors,
)
from iilabs3d_toolkit.download.download_data import download_files, verify_files
from iilabs3d_toolkit.download.planner import (
    ALIASES, BENCH, EXTRINSIC, SEQUENCES, SENSORS, DatasetError, expand_sensor, expand_sequence,
)
from iilabs3d_toolkit.tools.convert_bag_ros2 import convert_bags
from iilabs3d_toolkit.tools.eval import compute_metrics
from iilabs3d_toolkit.tools.frame_correction import correct_ref_frame, iilabs3d_ref_frames

app = typer.Typer()

@app.command("list-sequences", 
             help="List all available IILABS 3D Dataset sequences and categories.")
def list_sequences() -> None:
    panel_group = Group(
        Panel("\n".join(ALIASES), title="Meta"),
        Panel("\n".join(iilabs3d_bench_seq), title="Benchmark Sequences"),
        Panel("\n".join(iilabs3d_calib_seq_imu_intrinsic), title="IMU Calibration Sequences"),
        Panel("\n".join(iilabs3d_calib_seq_wheel_odom), title="Wheel Odometry Calibration Sequences"),
        Panel("\n".join(iilabs3d_calib_seq_extrinsic), title="Extrinsic Calibration Sequences")
    )
    console.print(panel_group)

def complete_sequence(incomplete: str) -> Sequence[str]:
    return [seq for seq in (*ALIASES, *SEQUENCES) if seq.startswith(incomplete)]


@app.command("list-sensors", 
             help="List all available 3D LiDAR sensors in the IILABS 3D Dataset.")
def list_sensors() -> None:
    panel_group = Group(
        Panel("\n".join(iilabs3d_lidar_sensors), title="3D LiDAR Sensors")
    )
    console.print(panel_group)

def complete_sensor(incomplete: str) -> Sequence[str]:
    return [sensor for sensor in iilabs3d_lidar_sensors if sensor.startswith(incomplete)]

def complete_dataset_sensor(incomplete: str) -> Sequence[str]:
    return [sensor for sensor in SENSORS if sensor.startswith(incomplete)]


class DownloadSource(str, Enum):
    auto = "auto"
    inesctec = "inesctec"
    huggingface = "huggingface"


DatasetDirectory = Annotated[Path, typer.Argument(
    help="Parent directory of iilabs3d_dataset.", show_default=False,
)]
SequenceSelector = Annotated[str, typer.Argument(
    help="Sequence or category (see list-sequences).", autocompletion=complete_sequence,
)]
SensorSelector = Annotated[Optional[str], typer.Argument(
    help="LiDAR sensor or all (see list-sensors).", autocompletion=complete_dataset_sensor,
    show_default=False,
)]


def dataset_selection(sequence, sensor, action):
    try:
        sequences = expand_sequence(sequence)
        if sensor is None and set(sequences).intersection((*BENCH, *EXTRINSIC)):
            if not typer.confirm(f"No sensor specified. {action} data for all sensors?"):
                raise typer.Abort()
        return expand_sensor(sensor), sequences
    except DatasetError as exc:
        raise typer.BadParameter(str(exc)) from None


@app.command("download", help="Check disk space, then download and verify selected files. Use --dry-run to inspect the plan.")
def download(
    dataset_dir: DatasetDirectory,
    sequence: SequenceSelector,
    sensor: SensorSelector = None,
    source: Annotated[DownloadSource, typer.Option(help="Dataset source. Hugging Face requires a verified data revision.")] = DownloadSource.auto,
    workers: Annotated[int, typer.Option(min=1, max=8, help="Number of simultaneous file transfers.")] = 2,
    resume: Annotated[bool, typer.Option("--resume/--no-resume", help="Resume compatible staged transfers.")] = True,
    dry_run: Annotated[bool, typer.Option(help="Display the plan without writing files or using the network.")] = False,
) -> None:
    sensors, sequences = dataset_selection(sequence, sensor, "Download")
    try:
        status = download_files(sensors, sequences, dataset_dir, source=source.value, workers=workers,
                                dry_run=dry_run, resume=resume)
    except (DatasetError, OSError) as exc:
        console.print(f"Download failed: {exc}", markup=False, highlight=False)
        status = 1
    except KeyboardInterrupt:
        console.print("Download interrupted.")
        status = 130
    if status:
        raise typer.Exit(status)


@app.command("verify", help="Verify selected local dataset files offline using the bundled SHA-256 manifest.")
def verify(dataset_dir: DatasetDirectory, sequence: SequenceSelector, sensor: SensorSelector = None) -> None:
    sensors, sequences = dataset_selection(sequence, sensor, "Verify")
    try:
        status = verify_files(sensors, sequences, dataset_dir)
    except (DatasetError, OSError) as exc:
        console.print(f"Verification failed: {exc}", markup=False, highlight=False)
        status = 1
    except KeyboardInterrupt:
        console.print("Verification interrupted.")
        status = 130
    if status:
        raise typer.Exit(status)


@app.command("convert",
             help="Convert ROS 1 bag file(s) from to ROS 2 format")
def convert(
    input_dir: Annotated[Path, typer.Argument(
        help="Input bag or directory containing multiple bags", 
        show_default=False
    )],
    threads: bool = typer.Option(
        False, "--threads",
        help="Use multiple threads for concurrent conversion of multiple bag files"
    )
) -> None:
    console.print(f"Converting all ROS 1 bag files from '{input_dir}' to ROS 2 bag format") 
    convert_bags(input_dir, use_threads=threads)

@app.command("eval",
             help="Evaluate trajectory accuracy by comparing ground truth and odometry data. Calculates Absolute Trajectory Error (ATE), Relative Translational Error (RTE), and Relative Rotational Error (RRE). Both trajectories must be in the same reference frame (robot frame: base_link). If they are not, use the 'correct-frame' command to transform the odometry data. ")
def eval(
    ground_truth: Annotated[Path, typer.Argument(
        help="Path to the ground truth TUM file.", 
        show_default=False
    )],
    odometry: Annotated[Path, typer.Argument(
        help="Path to the odometry TUM file.", 
        show_default=False
    )],
) -> None:
    compute_metrics(ground_truth, odometry)

def complete_ref_frame(incomplete: str) -> Sequence[str]:
    return [frame for frame in iilabs3d_ref_frames if frame.startswith(incomplete)]

@app.command("correct-frame", 
             help="Correct trajectory reference frame to base_link")
def correct_frame(
    trajectory: Annotated[Path, typer.Argument(
        help="Path to TUM trajectory file", 
        show_default=False
    )],
    ref_frame: Annotated[str, typer.Argument(
        help="Original reference frame", 
        show_default=False, 
        autocompletion=complete_ref_frame
    )],
    sensor: Annotated[Optional[str], typer.Option(
        help="LiDAR sensor name", 
        show_default=False, 
        autocompletion=complete_sensor
    )] = None,
) -> None:
    if ref_frame not in iilabs3d_ref_frames:
        console.log(f"[red]Error: Invalid reference frame '{ref_frame}'")
        raise typer.Abort()
     
    if ref_frame == "lidar":
        if not sensor:
            console.log("[red]Error: Sensor name required for lidar frame correction")
            raise typer.Abort()
        elif sensor not in iilabs3d_lidar_sensors:
            console.log(f"[red]Error: Unknown sensor '{sensor}'")
            raise typer.Abort()

    correct_ref_frame(trajectory, ref_frame, sensor)
  
if __name__ == "__main__":
    app()
