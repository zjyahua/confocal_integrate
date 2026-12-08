#!/usr/bin/env python
"""Histogram test run: 4 laser powers + 9 frequencies on the 13 spots.

Per spot:

    goto -> track -> for every measurement:
        histogram point scan -> write the raw data in the interface format
        -> track again

Raw files (the only thing that goes into the make-your-own-analysis folder):

    <raw_root>/spot_XX/power/<sequence>.txt
    <raw_root>/spot_XX/frequency/<sequence>.txt

The standard outputs of each measurement (histogram.png, average.txt,
summary.json, params/plan) stay in the normal point/<stamp> folder, and the
normal point/track logs are written as usual.

Stop: create <logs_dir>/HIST_STOP - the running measurement finishes first.

Usage:
    python scripts/histogram_run.py --config config/histogram_20261127.json --only-spot 1
    python scripts/histogram_run.py --config config/histogram_20261127.json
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

from src.api import plan as plan_mod  # noqa: E402

PYTHON = sys.executable


class RunAbort(RuntimeError):
    """A failure that makes the rest of the run pointless."""


class Logger:
    def __init__(self, path):
        self.path = path
        directory = os.path.dirname(path)
        if directory:
            os.makedirs(directory, exist_ok=True)

    def __call__(self, message, payload=None):
        stamp = time.strftime("%Y-%m-%d %H:%M:%S")
        line = "[%s] %s" % (stamp, message)

        if payload is not None:
            try:
                text = json.dumps(payload, ensure_ascii=False, default=str)
            except (TypeError, ValueError):
                text = str(payload)
            if len(text) > 700:
                text = text[:697] + "..."
            line += "  " + text

        print(line, flush=True)
        with open(self.path, "a", encoding="utf-8") as handle:
            handle.write(line + "\n")


def now_text():
    return time.strftime("%Y-%m-%d %H:%M:%S")


def extract_json(text):
    decoder = json.JSONDecoder()
    start = text.find("{")
    while start != -1:
        try:
            obj, _end = decoder.raw_decode(text[start:])
        except json.JSONDecodeError:
            obj = None
        if isinstance(obj, dict):
            return obj
        start = text.find("{", start + 1)
    return None


def save_state(path, state):
    state["updated_at"] = now_text()
    temporary = path + ".tmp"
    with open(temporary, "w", encoding="utf-8") as handle:
        json.dump(state, handle, indent=2, ensure_ascii=False, default=str)
    os.replace(temporary, path)


def run_cli(log, console_path, cli_args, cli_timeout_s, process_timeout_s):
    command = [PYTHON, "-u", "-m", "src.api.cli"] + list(cli_args)
    command += [
        "--json",
        "--live-interval", "0",
        "--timeout", "%.0f" % cli_timeout_s,
    ]

    started = time.time()
    try:
        completed = subprocess.run(
            command, cwd=REPO_ROOT, capture_output=True, text=True,
            timeout=process_timeout_s,
        )
        returncode = completed.returncode
        output = (completed.stdout or "") + (completed.stderr or "")
    except subprocess.TimeoutExpired as exc:
        returncode = -1
        output = "SUBPROCESS TIMEOUT after %.0f s\n" % process_timeout_s
        output += str(exc.stdout or "") + str(exc.stderr or "")

    elapsed = time.time() - started

    with open(console_path, "a", encoding="utf-8") as handle:
        handle.write(
            "\n===== %s | rc=%s | %.1f s =====\n%s\n"
            % (" ".join(cli_args), returncode, elapsed, output)
        )

    job = extract_json(output)
    if job is None:
        log("cli output without a job dictionary", {"args": cli_args, "rc": returncode})
        return None

    job["_rc"] = returncode
    job["_elapsed"] = elapsed
    return job


def job_ok(job, states=("done",)):
    return bool(job) and job.get("state") in states


def track_args(cfg):
    pre = cfg["track"]
    return [
        "track",
        "--step", "%.6f" % float(pre["step_v"]),
        "--z-step", "%.6f" % float(pre["z_step_um"]),
        "--integral-ms", str(int(pre["integral_ms"])),
        "--laser-on",
    ]


def sequence_period_ns(sequence_file):
    sequence = plan_mod.load_pulse_seq(plan_mod.resolve_sequence(sequence_file))
    return float(sequence["Sum"][0])


def estimate_seconds(entry, period_ns):
    per_loop = float(entry["average"]) * period_ns / 1e9 + 0.15
    return float(entry["loops"]) * per_loop


def point_args(entry, raw_path):
    return [
        "point",
        "--mode", "time",
        "--count-mode", "Histogram",
        "--sequence", str(entry["file"]),
        "--bin-width", str(int(entry["bin_width_ps"])),
        "--bin-num", str(int(entry["bin_num"])),
        "--average", str(int(entry["average"])),
        "--loops", str(int(entry["loops"])),
        "--save-raw", raw_path,
        "--histogram-raw", "none",
    ]


def do_goto(log, console_path, x_v, y_v, attempts=2):
    for attempt in range(1, attempts + 1):
        job = run_cli(
            log, console_path,
            ["goto", "--x", "%.6f" % float(x_v), "--y", "%.6f" % float(y_v)],
            cli_timeout_s=120.0, process_timeout_s=300.0,
        )
        if job_ok(job):
            return job.get("summary") or {}
        log("GOTO failed (attempt %d/%d)" % (attempt, attempts))
        time.sleep(2.0)
    return None


def do_track(log, console_path, cfg, attempts=2):
    for attempt in range(1, attempts + 1):
        job = run_cli(
            log, console_path, track_args(cfg),
            cli_timeout_s=300.0, process_timeout_s=420.0,
        )
        if job_ok(job):
            return job
        log("TRACK failed (attempt %d/%d)" % (attempt, attempts))
        time.sleep(2.0)
    return None


def do_measure(log, console_path, entry, raw_path, period_ns, attempts=2):
    estimate = estimate_seconds(entry, period_ns)
    cli_timeout = max(900.0, estimate * 2.0 + 600.0)
    process_timeout = cli_timeout + 300.0

    for attempt in range(1, attempts + 1):
        if os.path.exists(raw_path):
            try:
                os.remove(raw_path)
            except OSError:
                pass

        job = run_cli(
            log, console_path, point_args(entry, raw_path),
            cli_timeout_s=cli_timeout, process_timeout_s=process_timeout,
        )

        if job_ok(job):
            raw_size = os.path.getsize(raw_path) if os.path.exists(raw_path) else 0
            if raw_size > 1024:
                return job, raw_size
            log("MEASURE finished but the raw file is missing/empty (%d B)" % raw_size)
        else:
            error = (job or {}).get("error") or "no job result"
            log("MEASURE failed (attempt %d/%d): %s" % (attempt, attempts, error))

        time.sleep(5.0)

    return None, 0


def main(argv=None):
    parser = argparse.ArgumentParser(description="histogram test run over the 13 spots")
    parser.add_argument("--config", default=os.path.join(
        REPO_ROOT, "config", "histogram_20261127.json"))
    parser.add_argument("--only-spot", type=int, default=None,
                        help="measure only this spot number (demo run)")
    parser.add_argument("--no-state", action="store_true",
                        help="ignore a previous state file")
    parser.add_argument("--force", action="store_true",
                        help="re-measure measurements that are already done")
    parser.add_argument("--dry-run", action="store_true",
                        help="only print the plan of every measurement")
    args = parser.parse_args(argv)

    with open(args.config, "r", encoding="utf-8") as handle:
        cfg = json.load(handle)

    spots_config_path = cfg["spots_config"]
    if not os.path.isabs(spots_config_path):
        spots_config_path = os.path.join(REPO_ROOT, spots_config_path)

    with open(spots_config_path, "r", encoding="utf-8") as handle:
        spots = json.load(handle)["spots"]

    raw_root = cfg["raw_root"]
    logs_dir = cfg.get("logs_dir") or os.path.join(
        os.path.dirname(raw_root), "logs")
    os.makedirs(raw_root, exist_ok=True)
    os.makedirs(logs_dir, exist_ok=True)

    log = Logger(os.path.join(logs_dir, "histogram_run.log"))
    console_path = os.path.join(logs_dir, "histogram_console.log")
    state_path = os.path.join(logs_dir, "histogram_state.json")
    stop_path = os.path.join(logs_dir, "HIST_STOP")

    classes = []
    for name in ("power", "frequency"):
        section = cfg.get(name)
        if section and section.get("sequences"):
            classes.append((name, section))

    # every measurement with its raw target path
    measurements = []
    for name, section in classes:
        for entry in section["sequences"]:
            measurements.append((name, section.get("subdir"), entry))

    if args.dry_run:
        log("DRY RUN: %d spots x %d measurements" % (len(spots), len(measurements)))
        for name, subdir, entry in measurements:
            period = sequence_period_ns(entry["file"])
            estimate = estimate_seconds(entry, period)
            log(
                "  %-9s %-28s bins=%d x %d ps  loop=%s x avg=%s  period=%.0f ns  estimate=%.0f s"
                % (name, os.path.basename(entry["file"]), int(entry["bin_num"]),
                   int(entry["bin_width_ps"]), int(entry["loops"]),
                   int(entry["average"]), period, estimate)
            )
        return 0

    if os.path.exists(state_path) and not args.no_state:
        with open(state_path, "r", encoding="utf-8") as handle:
            state = json.load(handle)
        log("STATE resumed from %s" % state_path)
    else:
        state = {"status": "running", "started_at": now_text(), "spots": {}, "measurements": {}}

    state["status"] = "running"
    save_state(state_path, state)

    started = time.time()

    log("=" * 70)
    log("START spots=%d measurements_per_spot=%d raw_root=%s"
        % (len(spots), len(measurements), raw_root))

    try:
        for spot in spots:
            number = int(spot["n"])

            if args.only_spot is not None and number != args.only_spot:
                continue

            spot_record = state["spots"].get(str(number)) or {}
            spot_dir = os.path.join(raw_root, "spot_%02d" % number)

            if spot_record.get("status") == "done" and not args.force:
                log("SPOT %02d already done, skipping" % number)
                continue

            if os.path.exists(stop_path):
                log("STOP file found before spot %02d" % number)
                state["status"] = "stopped"
                break

            log("SPOT %02d goto (%.4f, %.4f) V" % (number, spot["x_v"], spot["y_v"]))
            goto = do_goto(log, console_path, spot["x_v"], spot["y_v"])
            if goto is None:
                raise RunAbort("goto to spot %02d failed" % number)

            track = do_track(log, console_path, cfg)
            if track is None:
                raise RunAbort("track at spot %02d failed" % number)

            spot_record = {
                "n": number,
                "target_v": [spot["x_v"], spot["y_v"]],
                "status": "running",
                "started_at": now_text(),
                "measurements": spot_record.get("measurements") or {},
            }
            state["spots"][str(number)] = spot_record
            save_state(state_path, state)

            total = len(measurements)

            for index, (name, subdir, entry) in enumerate(measurements, start=1):
                key = "%s/%s" % (name, os.path.basename(entry["file"]))
                if subdir:
                    raw_path = os.path.join(spot_dir, subdir, os.path.basename(entry["file"]))
                else:
                    raw_path = os.path.join(spot_dir, os.path.basename(entry["file"]))
                previous = spot_record["measurements"].get(key) or {}

                if (previous.get("status") == "done"
                        and os.path.exists(raw_path) and not args.force):
                    log("SPOT %02d %s already done, skipping" % (number, key))
                    continue

                if os.path.exists(stop_path):
                    log("STOP file found before %s" % key)
                    state["status"] = "stopped"
                    break

                period = sequence_period_ns(entry["file"])
                log(
                    "SPOT %02d [%d/%d] %s (%d bins x %d ps, loop %d x avg %d)"
                    % (number, index, total, key, int(entry["bin_num"]),
                       int(entry["bin_width_ps"]), int(entry["loops"]),
                       int(entry["average"]))
                )

                job, raw_size = do_measure(
                    log, console_path, entry, raw_path, period)

                if job is None:
                    spot_record["measurements"][key] = {
                        "status": "failed", "at": now_text(), "raw": raw_path}
                    save_state(state_path, state)
                    raise RunAbort("measurement %s at spot %02d failed" % (key, number))

                summary = job.get("summary") or {}
                record = {
                    "status": "done",
                    "at": now_text(),
                    "raw": raw_path,
                    "raw_bytes": raw_size,
                    "point_out_dir": job.get("out_dir"),
                    "elapsed_s": round(float(job.get("_elapsed") or 0.0), 1),
                    "total_counts": summary.get("total_counts"),
                    "peak_time_ns": summary.get("peak_time_ns"),
                    "peak_counts": summary.get("peak_counts"),
                    "bins": summary.get("bins"),
                    "bin_width_ps": summary.get("bin_width_ps"),
                }
                spot_record["measurements"][key] = record
                save_state(state_path, state)

                log(
                    "SPOT %02d %s DONE counts=%s peak=%s ns raw=%.1f MB"
                    % (number, key, record["total_counts"],
                       record["peak_time_ns"], raw_size / 1e6)
                )

                # the laser power / frequency just changed: re-centre the spot
                track = do_track(log, console_path, cfg)
                if track is None:
                    raise RunAbort("track after %s at spot %02d failed" % (key, number))

            else:
                spot_record["status"] = "done"
                spot_record["finished_at"] = now_text()
                save_state(state_path, state)
                log("SPOT %02d DONE (%d measurements)" % (number, len(spot_record["measurements"])))
                continue

            break

        else:
            if state["status"] != "stopped":
                state["status"] = "done"

    except RunAbort as exc:
        state["status"] = "failed"
        state["error"] = str(exc)
        log("ABORT %s" % exc)
    except Exception as exc:  # noqa: BLE001
        state["status"] = "failed"
        state["error"] = "%s: %s" % (type(exc).__name__, exc)
        log("ABORT unexpected: %s" % state["error"])
    finally:
        elapsed = time.time() - started
        state["elapsed_s"] = round(elapsed, 1)
        save_state(state_path, state)
        done_spots = [k for k, v in state["spots"].items() if v.get("status") == "done"]
        log("END status=%s spots_done=%d/%d elapsed=%.2f h"
            % (state["status"], len(done_spots), len(spots), elapsed / 3600.0))

    return 0 if state["status"] in ("done", "stopped") else 1


if __name__ == "__main__":
    raise SystemExit(main())
