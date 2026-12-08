"""Raw data writers shared by the Qt interface and the head-less API.

The Qt single-point window saves gate scan data through
``single_point_exp._write_gate_scan_data``.  The head-less CLI must write
exactly the same file (the lab analysis scripts parse this format), so the
writer lives here and both callers use it - one implementation, one format.
"""

from __future__ import annotations

import os
import time

import numpy as np

DATA_VERSION = "2.1"


def _default_mw_power():
    """MW power shown in the interface, read from its config (best effort)."""
    try:
        import yaml

        repo = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        path = os.path.join(repo, "config", "config_single_point_exp.yaml")

        with open(path, "r", encoding="utf-8") as handle:
            cfg = yaml.safe_load(handle) or {}

        return str((cfg.get("MW") or {}).get("power", ""))
    except Exception:  # noqa: BLE001 - header metadata only, never fatal
        return ""


def write_gate_scan_data(
    path,
    *,
    raw,
    valid,
    pulse_seq,
    scanning_mode,
    data_mode,
    x_title,
    x_format,
    mw_power=None,
    average_num="",
    experiment_time=None,
):
    """Write one gate scan in the interface's "Save Scan data" format.

    raw:   shape (loop_num, point_num, 4) - Signal, Reference, X, Loop index
    valid: shape (loop_num, point_num) - which (loop, point) were measured
    """
    raw = np.asarray(raw, dtype=float)
    valid = np.asarray(valid, dtype=bool)

    if raw.ndim != 3 or raw.shape[2] != 4:
        raise ValueError("gate raw data must have shape (loop, point, 4)")

    loop_num, point_num = int(raw.shape[0]), int(raw.shape[1])

    if valid.shape != (loop_num, point_num):
        raise ValueError("valid mask shape does not match the raw data")

    if not np.any(valid):
        raise RuntimeError("no valid gate scan data to save")

    if mw_power is None:
        mw_power = _default_mw_power()

    if experiment_time is None:
        experiment_time = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())

    header = [
        ["DATA_VERSION:", DATA_VERSION],
        ["Pulse_sequence:", pulse_seq],
        [
            "Experiment time:",
            experiment_time,
            "Scanning Mode:",
            scanning_mode,
        ],
        [
            "Count Mode:",
            "Gate",
            "Total Loop:",
            loop_num,
            "Point per loop:",
            point_num,
        ],
        ["MW Power:", mw_power, "Unit:", "dBm"],
        ["Average Number:", average_num],
        ["Data Mode:", data_mode],
        ["Signal", "Reference", x_title, "Loop Num"],
    ]

    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)

    saved_count = 0

    with open(path, "w", encoding="utf-8") as handle:
        for row in header:
            handle.write("\t".join(map(str, row)) + "\n")

        for loop_idx in range(loop_num):
            for point_idx in range(point_num):
                if not valid[loop_idx, point_idx]:
                    continue

                sig = raw[loop_idx, point_idx, 0]
                ref = raw[loop_idx, point_idx, 1]
                x_value = raw[loop_idx, point_idx, 2]
                loop_value = raw[loop_idx, point_idx, 3]

                if not np.all(np.isfinite([sig, ref, x_value, loop_value])):
                    continue

                handle.write(
                    f"{sig:.0f}\t"
                    f"{ref:.0f}\t"
                    f"{x_value:{x_format}}\t"
                    f"{loop_value:.0f}\n"
                )

                saved_count += 1

    if saved_count == 0:
        raise RuntimeError("no finite gate scan rows to save")

    return path



def write_histogram_data(
    path,
    *,
    raw,
    valid,
    pulse_seq,
    bin_width,
    experiment_time=None,
):
    """Write one histogram scan in the interface's "Save histogram data" format.

    raw:   shape (loop_num, bin_num, 3) - Signal, Time (ns), Loop index
    valid: shape (loop_num,) - which loops hold data
    """
    raw = np.asarray(raw, dtype=float)
    valid = np.asarray(valid, dtype=bool)

    if raw.ndim != 3 or raw.shape[2] != 3:
        raise ValueError("histogram raw data must have shape (loop, bin, 3)")

    loop_num, bin_num = int(raw.shape[0]), int(raw.shape[1])

    if valid.shape != (loop_num,):
        raise ValueError("valid loop mask shape does not match the raw data")

    if not np.any(valid):
        raise RuntimeError("no valid histogram loop data to save")

    if experiment_time is None:
        experiment_time = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())

    header = [
        ["DATA_VERSION:", DATA_VERSION],
        ["Pulse_sequence:", pulse_seq],
        [
            "Experiment time:",
            experiment_time,
            "Scanning Mode:",
            "Time Sweep",
        ],
        [
            "Count Mode:",
            "Histogram",
            "Total Loop:",
            loop_num,
            "Point per loop:",
            bin_num,
        ],
        [
            "Bin width:",
            bin_width,
            "Unit:",
            "ps",
        ],
        ["Data Mode:", "Linear"],
        ["Signal", "Time (ns)", "Loop Num"],
    ]

    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)

    with open(path, "w", encoding="utf-8") as handle:
        for row in header:
            handle.write("\t".join(map(str, row)) + "\n")

        for loop_idx in range(loop_num):
            if not valid[loop_idx]:
                continue

            # one loop per call keeps the memory flat for 200k-bin sweeps
            np.savetxt(
                handle,
                raw[loop_idx],
                fmt="%.0f\t%.9g\t%.0f",
                comments="",
            )

    return path
