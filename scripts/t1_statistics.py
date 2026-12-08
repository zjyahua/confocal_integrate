#!/usr/bin/env python
"""Automated T1 statistics over the numbered spots of a confocal scan.

Flow for every spot, in the numbering of the T1 configuration:

    1. (after the first point) rescan the 200x200 image and relocate all
       spots in the new image -> compensation of the mechanical drift
    2. goto the spot centre
    3. track (one MaxThread hill climb) to align the spot
    4. T1 time sweep with auto tracking: the tracking threshold is learned
       from the first loop as factor x min(ref) of loop 1 (0.92)
    5. the raw sweep data is written in the interface's "Save Scan data"
       format into the T1 raw folder

Every scan / track / point run keeps the normal output folder and log
(scan/<stamp>, track/<stamp>, point/<stamp>, logs/*.log).  This driver only
adds its own progress log and state file next to those logs.

Stop: create <logs_dir>/T1STAT_STOP - the point that is running finishes
first, then the driver stops.

Usage:
    python scripts/t1_statistics.py --config config/t1_statistics_20261126.json
    python scripts/t1_statistics.py --config ... --dry-run
    python scripts/t1_statistics.py --config ... --only 1 --quick --raw-dir "<tmp>"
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


# ----------------------------------------------------------------- helpers
def now_text():
    return time.strftime("%Y-%m-%d %H:%M:%S")


def extract_json(text):
    """First JSON object in a block of console text (the CLI --json output)."""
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
    """Atomic state write, so a crash cannot leave a half written file."""
    state["updated_at"] = now_text()
    temporary = path + ".tmp"

    with open(temporary, "w", encoding="utf-8") as handle:
        json.dump(state, handle, indent=2, ensure_ascii=False, default=str)

    os.replace(temporary, path)


# ------------------------------------------------------------------- CLI
def run_cli(log, console_path, cli_args, cli_timeout_s, process_timeout_s,
            live_interval_s=0.0):
    """Run one src.api.cli command and return its job dictionary."""
    command = [PYTHON, "-u", "-m", "src.api.cli"] + list(cli_args)
    command += [
        "--json",
        "--live-interval", "%.6g" % float(live_interval_s),
        "--timeout", "%.0f" % cli_timeout_s,
    ]

    started = time.time()

    try:
        completed = subprocess.run(
            command,
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            timeout=process_timeout_s,
        )
        returncode = completed.returncode
        output = (completed.stdout or "") + (completed.stderr or "")
    except subprocess.TimeoutExpired as exc:
        returncode = -1
        output = "SUBPROCESS TIMEOUT after %.0f s\n" % process_timeout_s
        output += str(exc.stdout or "")
        output += str(exc.stderr or "")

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
    job["_text"] = output

    return job


def job_ok(job, states=("done", "dry-run")):
    return bool(job) and job.get("state") in states


def remaining_eta(state, cfg, current_spot, elapsed_total):
    """Rough ETA: measured average per finished point, else the dry-run estimate."""
    results = [r for r in state.get("results", {}).values() if r.get("status") == "done"]

    if results:
        average = sum(float(r.get("elapsed_s", 0.0)) for r in results) / len(results)
    else:
        average = float(cfg.get("_point_estimate_s") or 3300.0)

    left = [s for s in state["spots"] if s.get("n", 0) >= current_spot]
    remaining = len(left) * (average + 90.0)  # point + rescan/track overhead approximate
    return average, elapsed_total + remaining


# ------------------------------------------------------------ command args
def scan_window(cfg, spots):
    """Scan rectangle: follows the current spot positions, so the mechanical
    drift cannot push a spot out of the field of view."""
    scan = cfg["scan"]
    window = {
        "x_start": float(scan["x_start"]),
        "x_end": float(scan["x_end"]),
        "y_start": float(scan["y_start"]),
        "y_end": float(scan["y_end"]),
    }

    if not scan.get("adaptive", True) or not spots:
        return window

    margin = float(scan.get("margin_v", 0.015))
    min_range = float(scan.get("min_range_v", 0.12))

    xs = [float(spot["x_v"]) for spot in spots]
    ys = [float(spot["y_v"]) for spot in spots]

    centre_x = 0.5 * (min(xs) + max(xs))
    centre_y = 0.5 * (min(ys) + max(ys))

    size = max(
        min_range,
        (max(xs) - min(xs)) + 2.0 * margin,
        (max(ys) - min(ys)) + 2.0 * margin,
    )

    return {
        "x_start": centre_x - 0.5 * size,
        "x_end": centre_x + 0.5 * size,
        "y_start": centre_y - 0.5 * size,
        "y_end": centre_y + 0.5 * size,
    }


def scan_args(cfg, spots):
    scan = cfg["scan"]
    window = scan_window(cfg, spots)

    return [
        "scan",
        "--mode", "intensity",
        "--resolution", str(int(scan["resolution"])),
        "--dwell-ms", "%.6g" % float(scan["dwell_ms"]),
        "--x-start", "%.6f" % float(window["x_start"]),
        "--x-end", "%.6f" % float(window["x_end"]),
        "--y-start", "%.6f" % float(window["y_start"]),
        "--y-end", "%.6f" % float(window["y_end"]),
    ]


def goto_args(x_v, y_v):
    return ["goto", "--x", "%.6f" % float(x_v), "--y", "%.6f" % float(y_v)]


def track_args(cfg):
    pre = cfg["pretrack"]

    return [
        "track",
        "--step", "%.6f" % float(pre["step_v"]),
        "--z-step", "%.6f" % float(pre["z_step_um"]),
        "--integral-ms", str(int(pre["integral_ms"])),
        "--laser-on",
    ]


def point_args(cfg, raw_path, quick=False):
    settings = dict(cfg["t1"])

    if quick:
        settings.update(cfg.get("quick", {}))

    args = [
        "point",
        "--mode", "time",
        "--count-mode", "Gate",
        "--sequence", str(settings["sequence"]),
        "--start", "%.6g" % float(settings["start_ns"]),
        "--end", "%.6g" % float(settings["end_ns"]),
        "--points", str(int(settings["points"])),
        "--time-scale", str(settings["time_scale"]),
        "--loops", str(int(settings["loops"])),
        "--average", str(int(settings["average"])),
        "--fit", str(settings["fit"]),
    ]

    if settings.get("auto_track", True):
        args += [
            "--auto-track",
            "--track-threshold-from-first-loop",
            "--track-threshold-factor", "%.4g" % float(settings["track_threshold_factor"]),
            "--track-step", "%.6f" % float(settings.get("track_step_v", 0.0025)),
            "--track-z-step", "%.6f" % float(settings.get("track_z_step_um", 0.1)),
            "--track-integral-ms", str(int(settings.get("track_integral_ms", 200))),
        ]

    args += ["--save-raw", raw_path]

    return args


def point_timeout_s(cfg, quick):
    if quick:
        return 240.0

    # the dry-run estimate is a good baseline; keep a generous margin so a
    # slightly slower run is not mistaken for a failure
    estimate = float(cfg.get("_point_estimate_s") or 3300.0)
    return max(1800.0, estimate * 1.8 + 900.0)


# ---------------------------------------------------------------- steps
def do_scan(cfg, spots, log, console_path):
    window = scan_window(cfg, spots)

    log(
        "SCAN window x=[%+.4f, %+.4f] V y=[%+.4f, %+.4f] V (%d spots, adaptive=%s)"
        % (
            window["x_start"],
            window["x_end"],
            window["y_start"],
            window["y_end"],
            len(spots),
            bool(cfg["scan"].get("adaptive", True)),
        )
    )

    job = run_cli(
        log,
        console_path,
        scan_args(cfg, spots),
        cli_timeout_s=600.0,
        process_timeout_s=900.0,
        live_interval_s=float(cfg["scan"].get("live_interval_s", 10.0)),
    )

    if not job_ok(job):
        return None

    out_dir = job.get("out_dir")

    if not out_dir or not os.path.isdir(out_dir):
        return None

    return {
        "job": job,
        "out_dir": out_dir,
        "summary": job.get("summary") or {},
        "window": window,
    }


def do_relocate(cfg, state, scan_dir, log):
    reposition = cfg.get("reposition") or {}
    result = spot_tools.relocate(
        state["spots"],
        scan_dir,
        max_shift_v=float(reposition.get("max_shift_v", 0.04)),
        match_tol_v=float(reposition.get("match_tol_v", 0.005)),
    )

    log(
        "RELOCATE scan=%s drift=(%+.4f, %+.4f) V matched=%d/%d residual=%s n_detected=%d"
        % (
            os.path.basename(scan_dir),
            result["drift_x_v"],
            result["drift_y_v"],
            result["matched"],
            result["n_reference"],
            result["mean_residual_v"],
            result["n_detected"],
        )
    )

    for warning in result.get("warnings") or []:
        log("RELOCATE WARNING " + str(warning))

    return result


def scan_and_relocate(cfg, state, log, console_path, attempts=2):
    """Rescan + relocate; returns True on success."""
    for attempt in range(1, int(attempts) + 1):
        scan = do_scan(cfg, state["spots"], log, console_path)

        if scan is None:
            log("RESCAN failed (attempt %d/%d)" % (attempt, attempts))
            time.sleep(3.0)
            continue

        result = do_relocate(cfg, state, scan["out_dir"], log)
        minimum = int((cfg.get("reposition") or {}).get("min_matched", 9))

        record = {
            "at": now_text(),
            "scan_dir": scan["out_dir"],
            "window": scan.get("window"),
            "drift_x_v": result["drift_x_v"],
            "drift_y_v": result["drift_y_v"],
            "matched": result["matched"],
            "n_reference": result["n_reference"],
            "mean_residual_v": result["mean_residual_v"],
            "warnings": result.get("warnings") or [],
        }
        state.setdefault("rescans", []).append(record)

        if result["matched"] >= minimum:
            state["spots"] = result["spots"]
            return True

        log(
            "RESCAN only %d/%d spots matched (need %d), trying again"
            % (result["matched"], result["n_reference"], minimum)
        )
        state["spots"] = result["spots"]
        time.sleep(3.0)

    return False


def do_goto(cfg, log, console_path, x_v, y_v, attempts=2):
    for attempt in range(1, int(attempts) + 1):
        job = run_cli(
            log,
            console_path,
            goto_args(x_v, y_v),
            cli_timeout_s=120.0,
            process_timeout_s=300.0,
        )

        if job_ok(job):
            return job.get("summary") or {}

        log("GOTO failed (attempt %d/%d)" % (attempt, attempts))
        time.sleep(2.0)

    return None


def do_where(cfg, log, console_path):
    job = run_cli(
        log,
        console_path,
        ["where"],
        cli_timeout_s=60.0,
        process_timeout_s=180.0,
    )

    if not job_ok(job):
        return None

    return job.get("summary") or {}


def do_track(cfg, log, console_path, attempts=2):
    for attempt in range(1, int(attempts) + 1):
        job = run_cli(
            log,
            console_path,
            track_args(cfg),
            cli_timeout_s=300.0,
            process_timeout_s=420.0,
        )

        if job_ok(job):
            return job

        log("TRACK failed (attempt %d/%d)" % (attempt, attempts))
        time.sleep(2.0)

    return None


def track_centred(cfg, summary):
    """True when X, Y and Z ended inside the search window (not at its edge)."""
    step_v = float((cfg.get("pretrack") or {}).get("step_v", 0.0025))
    step_z = float((cfg.get("pretrack") or {}).get("z_step_um", 0.1))
    limits = (3.0 * step_v, 3.0 * step_v, 3.0 * step_z)

    for origin, final, limit in zip(
        summary.get("origin") or [],
        summary.get("final") or [],
        limits,
    ):
        if abs(float(final) - float(origin)) > limit * 0.99:
            return False

    return True


def do_point(cfg, log, console_path, raw_path, quick, attempts=2):
    timeout_s = point_timeout_s(cfg, quick)

    for attempt in range(1, int(attempts) + 1):
        job = run_cli(
            log,
            console_path,
            point_args(cfg, raw_path, quick=quick),
            cli_timeout_s=timeout_s,
            process_timeout_s=timeout_s + 300.0,
            live_interval_s=float(cfg["t1"].get("live_interval_s", 10.0)),
        )

        if job_ok(job, states=("done", "stopped")):
            return job

        error = (job or {}).get("error") or "no job result"
        log(
            "POINT failed (attempt %d/%d): %s" % (attempt, attempts, error)
        )
        time.sleep(5.0)

    return None


# ---------------------------------------------------------------- measure
def measure_spot(cfg, state, spot, log, console_path, raw_dir, quick):
    """goto -> verify -> track -> T1 with auto tracking -> raw file."""
    number = int(spot["n"])
    x_v = float(spot["x_v"])
    y_v = float(spot["y_v"])
    started = time.time()

    record = {
        "n": number,
        "target_v": [x_v, y_v],
        "status": "running",
        "started_at": now_text(),
    }

    log("POINT %02d START target=(%+.4f, %+.4f) V" % (number, x_v, y_v))

    # ---- 1. move to the spot centre
    goto_summary = do_goto(cfg, log, console_path, x_v, y_v)

    if goto_summary is None:
        record["status"] = "failed"
        record["error"] = "goto failed"
        return record

    record["goto"] = {
        "to_x_v": goto_summary.get("to_x_v"),
        "to_y_v": goto_summary.get("to_y_v"),
        "to_z_um": goto_summary.get("to_z_um"),
    }

    position = do_where(cfg, log, console_path)

    if position:
        record["position_v"] = [position.get("x_v"), position.get("y_v")]
        record["position_z_um"] = position.get("z_um")

    log(
        "POINT %02d at (%+.4f, %+.4f) V z=%.3f um"
        % (
            number,
            float(position.get("x_v", x_v)) if position else x_v,
            float(position.get("y_v", y_v)) if position else y_v,
            float(position.get("z_um", 0.0)) if position else 0.0,
        )
    )

    # ---- 2. align with one tracking hill climb
    track_job = do_track(cfg, log, console_path)

    if track_job is None:
        record["status"] = "failed"
        record["error"] = "track failed"
        return record

    track_summary = track_job.get("summary") or {}
    record["pretrack"] = {
        "origin": track_summary.get("origin"),
        "final": track_summary.get("final"),
        "max_counts": track_summary.get("max_counts"),
        "elapsed_s": track_summary.get("elapsed_s"),
    }

    log(
        "POINT %02d TRACK origin=%s final=%s max_counts=%s"
        % (
            number,
            track_summary.get("origin"),
            track_summary.get("final"),
            track_summary.get("max_counts"),
        )
    )

    if not track_centred(cfg, track_summary):
        log("POINT %02d TRACK ended at the search window edge, tracking once more" % number)
        again = do_track(cfg, log, console_path, attempts=1)

        if again is not None:
            track_summary = again.get("summary") or {}
            record["pretrack_retry"] = {
                "origin": track_summary.get("origin"),
                "final": track_summary.get("final"),
                "max_counts": track_summary.get("max_counts"),
            }

    # ---- 3. T1 sweep with auto tracking and the raw copy
    raw_path = os.path.join(raw_dir, "spot%02d_time_gate.txt" % number)

    if os.path.exists(raw_path):
        os.remove(raw_path)

    point_job = do_point(cfg, log, console_path, raw_path, quick)

    if point_job is None:
        record["status"] = "failed"
        record["error"] = "T1 point run failed"
        record["elapsed_s"] = round(time.time() - started, 1)
        return record

    summary = point_job.get("summary") or {}
    fit = summary.get("fit") or {}
    fit_params = fit.get("params") or {}
    out_dir = point_job.get("out_dir")

    raw_exists = os.path.exists(raw_path) and os.path.getsize(raw_path) > 0

    record.update(
        {
            "point_out_dir": out_dir,
            "point_job": point_job.get("job_id"),
            "raw_path": raw_path,
            "raw_saved": raw_exists,
            "learned_track_threshold": summary.get("learned_track_threshold"),
            "track_threshold_factor": summary.get("track_threshold_factor"),
            "auto_track_runs": len(summary.get("track_events") or []),
            "fit": {
                "kind": fit.get("kind"),
                "r2": fit.get("r2"),
                "t1_ns": fit_params.get("t1_ns"),
                "amplitude": fit_params.get("amplitude"),
                "constant": fit_params.get("constant"),
            },
            "sig_mean": summary.get("sig_mean"),
            "ref_mean": summary.get("ref_mean"),
            "contrast_pct": summary.get("contrast_pct"),
            "point_elapsed_s": summary.get("elapsed_s"),
            "stopped": bool(summary.get("stopped")),
            "elapsed_s": round(time.time() - started, 1),
        }
    )

    if not raw_exists:
        record["status"] = "failed"
        record["error"] = "raw data was not written"
        return record

    if record["stopped"]:
        record["status"] = "stopped"
        log("POINT %02d interrupted by STOP" % number)
        return record

    r2 = record["fit"].get("r2")
    threshold = 0.9 if not quick else None

    if threshold is not None and (r2 is None or float(r2) < threshold):
        record["status"] = "done"
        record["warning"] = "weak T1 fit (r2 %s < %.1f)" % (r2, threshold)
        log(
            "POINT %02d DONE but weak fit: T1=%s ns r2=%s threshold=%s"
            % (number, record["fit"].get("t1_ns"), r2, record["learned_track_threshold"])
        )
    else:
        record["status"] = "done"
        log(
            "POINT %02d DONE T1=%s ns r2=%s threshold=%s auto_track=%d elapsed=%.0f s"
            % (
                number,
                record["fit"].get("t1_ns"),
                r2,
                record["learned_track_threshold"],
                record["auto_track_runs"],
                record["elapsed_s"],
            )
        )

    return record


# ------------------------------------------------------------------ main
def build_parser():
    parser = argparse.ArgumentParser(description=__doc__)

    parser.add_argument(
        "--config",
        default=os.path.join(REPO_ROOT, "config", "t1_statistics_20261126.json"),
        help="T1 statistics configuration JSON",
    )
    parser.add_argument("--dry-run", action="store_true",
                        help="validate every parameter and print the plan, no hardware")
    parser.add_argument("--skip-scan", action="store_true",
                        help="do not rescan before the first point (use the stored coordinates)")
    parser.add_argument("--only", type=int, default=None,
                        help="measure only this spot number (for smoke tests)")
    parser.add_argument("--from", dest="from_spot", type=int, default=None,
                        help="start with this spot number")
    parser.add_argument("--quick", action="store_true",
                        help="use the short 'quick' T1 settings (smoke test)")
    parser.add_argument("--raw-dir", default=None,
                        help="override the T1 raw output folder")
    parser.add_argument("--no-state", action="store_true",
                        help="ignore a previous state file and start clean")
    parser.add_argument("--force", action="store_true",
                        help="re-measure spots that are already done")
    parser.add_argument("--state", default=None, help="state file path override")

    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)

    with open(args.config, "r", encoding="utf-8") as handle:
        cfg = json.load(handle)

    raw_dir = args.raw_dir or cfg["raw_dir"]
    logs_dir = cfg.get("logs_dir") or os.path.join(
        os.path.dirname(os.path.dirname(raw_dir)), "logs"
    )

    os.makedirs(raw_dir, exist_ok=True)
    os.makedirs(logs_dir, exist_ok=True)

    log = Logger(os.path.join(logs_dir, "t1stat.log"))
    console_path = os.path.join(logs_dir, "t1stat_console.log")
    state_path = args.state or os.path.join(logs_dir, "t1stat_state.json")
    stop_path = os.path.join(logs_dir, "T1STAT_STOP")

    # ---------------------------------------------------------- state
    if os.path.exists(state_path) and not args.no_state:
        with open(state_path, "r", encoding="utf-8") as handle:
            state = json.load(handle)
        log("STATE resumed from %s" % state_path)
    else:
        state = {
            "status": "running",
            "started_at": now_text(),
            "config": args.config,
            "raw_dir": raw_dir,
            "spots": [dict(spot) for spot in cfg["spots"]],
            "results": {},
            "rescans": [],
        }

    state["status"] = "running"
    state["config"] = args.config
    state["raw_dir"] = raw_dir
    save_state(state_path, state)

    started = time.time()
    quick = bool(args.quick)

    log("=" * 70)
    log(
        "START spots=%d raw_dir=%s quick=%s only=%s"
        % (len(state["spots"]), raw_dir, quick, args.only)
    )
    log(
        "T1 sequence=%s loops=%s average=%s points=%s scale=%s factor=%s"
        % (
            cfg["t1"]["sequence"],
            cfg["t1"]["loops"],
            cfg["t1"]["average"],
            cfg["t1"]["points"],
            cfg["t1"]["time_scale"],
            cfg["t1"]["track_threshold_factor"],
        )
    )

    # ------------------------------------------------------ preflight
    preflight_ok = True

    try:
        point_plan_args = point_args(
            cfg, os.path.join(raw_dir, "preflight_time_gate.txt"), quick=quick
        )
        plan_job = run_cli(
            log,
            console_path,
            point_plan_args + ["--dry-run"],
            cli_timeout_s=120.0,
            process_timeout_s=300.0,
        )

        if not job_ok(plan_job, states=("dry-run",)):
            errors = (plan_job or {}).get("error") or "unknown"
            log("PREFLIGHT point plan FAILED: %s" % errors)
            preflight_ok = False
        else:
            plan = (plan_job.get("progress") or {}).get("plan") or plan_job.get("summary") or {}
            estimate = float(plan.get("estimate_s") or 0.0)
            cfg["_point_estimate_s"] = estimate
            log(
                "PREFLIGHT point plan ok: estimate %.1f s per point (%s)"
                % (estimate, plan.get("track_threshold_rule"))
            )
            log("PREFLIGHT plan: %s" % json.dumps(plan, ensure_ascii=False, default=str))

        scan_plan = run_cli(
            log,
            console_path,
            scan_args(cfg, state["spots"]) + ["--dry-run"],
            cli_timeout_s=120.0,
            process_timeout_s=300.0,
        )

        if not job_ok(scan_plan, states=("dry-run",)):
            log("PREFLIGHT scan plan FAILED")
            preflight_ok = False

        track_plan = run_cli(
            log,
            console_path,
            track_args(cfg) + ["--dry-run"],
            cli_timeout_s=120.0,
            process_timeout_s=300.0,
        )

        if not job_ok(track_plan, states=("dry-run",)):
            log("PREFLIGHT track plan FAILED")
            preflight_ok = False

        where_job = run_cli(
            log,
            console_path,
            ["where"],
            cli_timeout_s=60.0,
            process_timeout_s=180.0,
        )

        if not job_ok(where_job):
            log("PREFLIGHT hardware check FAILED (where)")
            preflight_ok = False
        else:
            log("PREFLIGHT hardware position: %s" % json.dumps(where_job.get("summary")))
    except Exception as exc:  # noqa: BLE001
        log("PREFLIGHT exception: %s" % exc)
        preflight_ok = False

    if args.dry_run or not preflight_ok:
        state["status"] = "dry-run" if args.dry_run else "failed"
        save_state(state_path, state)
        log("STOP before the hardware run (dry-run=%s preflight_ok=%s)"
            % (args.dry_run, preflight_ok))
        return 0 if args.dry_run else 1

    # ------------------------------------------------------ the run
    failures_in_a_row = 0

    try:
        position = do_where(cfg, log, console_path)

        if position is None:
            raise RunAbort("hardware not reachable (where failed)")

        log(
            "hardware position: x=%s y=%s z=%s"
            % (position.get("x_v"), position.get("y_v"), position.get("z_um"))
        )

        if not args.skip_scan and not quick:
            log("initial rescan for drift compensation")
            ok = scan_and_relocate(cfg, state, log, console_path)
            save_state(state_path, state)

            if not ok:
                raise RunAbort("initial rescan / spot relocation failed")
        else:
            log("skipping the initial rescan")

        for index in range(len(state["spots"])):
            # always take the latest coordinates: the rescan before this spot
            # replaced state["spots"] with the drift-corrected positions
            spot = state["spots"][index]
            number = int(spot["n"])

            if args.only is not None and number != args.only:
                continue

            if args.from_spot is not None and number < args.from_spot:
                continue

            previous = state["results"].get(str(number)) or {}

            if previous.get("status") == "done" and not args.force:
                log("SPOT %02d already done, skipping" % number)
                continue

            if os.path.exists(stop_path):
                log("STOP file found before spot %02d" % number)
                state["status"] = "stopped"
                break

            record = measure_spot(cfg, state, spot, log, console_path, raw_dir, quick)
            state["results"][str(number)] = record
            state["current_spot"] = number
            save_state(state_path, state)

            if record.get("status") == "stopped":
                state["status"] = "stopped"
                break

            if record.get("status") == "failed":
                failures_in_a_row += 1

                if failures_in_a_row >= 3:
                    raise RunAbort("three spots in a row failed; check the setup")

                log(
                    "SPOT %02d FAILED (%s), continuing"
                    % (number, record.get("error"))
                )
            else:
                failures_in_a_row = 0

            if args.only is not None:
                break

            if index >= len(state["spots"]) - 1:
                continue

            if os.path.exists(stop_path):
                log("STOP file found after spot %02d" % number)
                state["status"] = "stopped"
                break

            if not quick:
                log("rescan for drift compensation before the next spot")
                ok = scan_and_relocate(cfg, state, log, console_path)
                save_state(state_path, state)

                if not ok:
                    raise RunAbort("rescan / spot relocation failed")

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
        done = [
            r for r in state["results"].values() if r.get("status") == "done"
        ]
        state["elapsed_s"] = round(elapsed, 1)
        save_state(state_path, state)

        log(
            "END status=%s done=%d/%d elapsed=%.1f h"
            % (state["status"], len(done), len(state["spots"]), elapsed / 3600.0)
        )

    return 0 if state["status"] in ("done", "stopped") else 1


if __name__ == "__main__":
    raise SystemExit(main())
