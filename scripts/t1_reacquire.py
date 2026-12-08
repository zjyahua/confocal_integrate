#!/usr/bin/env python
"""Re-acquire the 13 spots after a big sample disturbance (e.g. adding water).

Runs one wide confocal scan, matches the stored spot coordinates against the
new image, writes the corrected coordinates back into the driver state file and
renders a labelled check image.

Usage:
    python scripts/t1_reacquire.py
    python scripts/t1_reacquire.py --window-v 0.22 --max-shift-v 0.12
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO_ROOT)

from src.api import spots as spot_tools  # noqa: E402

PYTHON = sys.executable


def run_cli(cli_args, timeout_s):
    command = [PYTHON, "-u", "-m", "src.api.cli"] + list(cli_args)
    command += ["--json", "--live-interval", "0", "--timeout", "%.0f" % timeout_s]

    completed = subprocess.run(
        command, cwd=REPO_ROOT, capture_output=True, text=True, timeout=timeout_s + 300.0
    )
    text = (completed.stdout or "") + (completed.stderr or "")

    decoder = json.JSONDecoder()
    start = text.find("{")

    while start != -1:
        try:
            job, _end = decoder.raw_decode(text[start:])
        except json.JSONDecodeError:
            job = None
        if isinstance(job, dict):
            return job
        start = text.find("{", start + 1)

    raise RuntimeError("no job dictionary in CLI output:\n" + text[-2000:])


def main(argv=None):
    parser = argparse.ArgumentParser(description="re-acquire the T1 spots")
    parser.add_argument("--state", default=None, help="driver state JSON")
    parser.add_argument("--config", default=os.path.join(
        REPO_ROOT, "config", "t1_statistics_20261126.json"))
    parser.add_argument("--window-v", type=float, default=0.22,
                        help="side length of the wide scan in volts")
    parser.add_argument("--margin-v", type=float, default=0.03,
                        help="margin around the spot bounding box")
    parser.add_argument("--max-shift-v", type=float, default=0.12,
                        help="largest drift the matcher is allowed to consider")
    parser.add_argument("--match-tol-v", type=float, default=0.008,
                        help="residual distance accepted for a match")
    parser.add_argument("--reset-z", action="store_true",
                        help="do not touch z (kept for compatibility)")
    args = parser.parse_args(argv)

    with open(args.config, "r", encoding="utf-8") as handle:
        cfg = json.load(handle)

    logs_dir = cfg.get("logs_dir") or os.path.join(
        os.path.dirname(os.path.dirname(cfg["raw_dir"])), "logs"
    )
    state_path = args.state or os.path.join(logs_dir, "t1stat_state.json")

    with open(state_path, "r", encoding="utf-8") as handle:
        state = json.load(handle)

    scan = cfg["scan"]

    xs = [float(s["x_v"]) for s in state["spots"]]
    ys = [float(s["y_v"]) for s in state["spots"]]
    centre_x = 0.5 * (min(xs) + max(xs))
    centre_y = 0.5 * (min(ys) + max(ys))
    size = max(
        float(args.window_v),
        (max(xs) - min(xs)) + 2.0 * float(args.margin_v),
        (max(ys) - min(ys)) + 2.0 * float(args.margin_v),
    )

    window = {
        "x_start": round(centre_x - 0.5 * size, 6),
        "x_end": round(centre_x + 0.5 * size, 6),
        "y_start": round(centre_y - 0.5 * size, 6),
        "y_end": round(centre_y + 0.5 * size, 6),
    }

    print("wide scan window: x=[%+.4f, %+.4f] y=[%+.4f, %+.4f] V (%.3f V)"
          % (window["x_start"], window["x_end"], window["y_start"], window["y_end"], size))

    job = run_cli(
        [
            "scan",
            "--mode", "intensity",
            "--resolution", str(int(scan["resolution"])),
            "--dwell-ms", "%.6g" % float(scan["dwell_ms"]),
            "--x-start", "%.6f" % window["x_start"],
            "--x-end", "%.6f" % window["x_end"],
            "--y-start", "%.6f" % window["y_start"],
            "--y-end", "%.6f" % window["y_end"],
        ],
        timeout_s=900.0,
    )

    if job.get("state") != "done":
        raise RuntimeError("wide scan failed: %s" % (job.get("error") or job.get("state")))

    scan_dir = job.get("out_dir")
    print("scan:", scan_dir)

    result = spot_tools.relocate(
        state["spots"],
        scan_dir,
        max_shift_v=float(args.max_shift_v),
        match_tol_v=float(args.match_tol_v),
    )

    print("drift (%+.4f, %+.4f) V, matched %d/%d, residual %s V, detected %d"
          % (result["drift_x_v"], result["drift_y_v"], result["matched"],
             result["n_reference"], result["mean_residual_v"], result["n_detected"]))

    for warning in result.get("warnings") or []:
        print("WARNING:", warning)

    for spot in result["spots"]:
        print("  #%-2s (%+.4f, %+.4f) -> (%+.4f, %+.4f)  peak %s  matched=%s"
              % (spot.get("n"), spot.get("ref_x_v", 0), spot.get("ref_y_v", 0),
                 spot["x_v"], spot["y_v"], spot.get("peak_counts"), spot["matched"]))

    minimum = int((cfg.get("reposition") or {}).get("min_matched", 9))

    if result["matched"] < minimum:
        print("NOT ENOUGH SPOTS MATCHED (%d < %d) - state not updated" % (result["matched"], minimum))
        return 1

    state["spots"] = result["spots"]
    state.setdefault("rescans", []).append({
        "at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "scan_dir": scan_dir,
        "window": window,
        "drift_x_v": result["drift_x_v"],
        "drift_y_v": result["drift_y_v"],
        "matched": result["matched"],
        "n_reference": result["n_reference"],
        "mean_residual_v": result["mean_residual_v"],
        "warnings": result.get("warnings") or [],
        "reacquire": True,
    })
    state["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")

    temporary = state_path + ".tmp"
    with open(temporary, "w", encoding="utf-8") as handle:
        json.dump(state, handle, indent=2, ensure_ascii=False, default=str)
    os.replace(temporary, state_path)

    print("state updated:", state_path)

    # labelled check image
    try:
        from PIL import Image, ImageDraw, ImageFont

        image_path = os.path.join(scan_dir, "image.png")
        left, right, top, bottom = 105, 810, 52, 617
        x0, x1 = window["x_start"], window["x_end"]
        y0, y1 = window["y_start"], window["y_end"]

        try:
            font = ImageFont.truetype(r"C:\Windows\Fonts\arialbd.ttf", 17)
            if font.size != 17:
                font = ImageFont.load_default()
        except Exception:  # noqa: BLE001
            font = ImageFont.load_default()

        image = Image.open(image_path).convert("RGB")
        draw = ImageDraw.Draw(image)

        for spot in state["spots"]:
            px = left + (float(spot["x_v"]) - x0) / (x1 - x0) * (right - left)
            py = top + (y1 - float(spot["y_v"])) / (y1 - y0) * (bottom - top)
            draw.ellipse([px - 9, py - 9, px + 9, py + 9], outline=(0, 255, 255), width=2)
            draw.text((px + 10, py - 22), str(spot.get("n")), font=font, fill=(0, 255, 255))

        check_path = os.path.join(scan_dir, "spots_check.png")
        image.save(check_path)
        print("check image:", check_path)
    except Exception as exc:  # noqa: BLE001
        print("check image failed:", exc)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
