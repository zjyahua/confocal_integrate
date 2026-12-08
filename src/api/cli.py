"""Command line entry point for the experiment API.

    python -m src.api.cli scan  --mode intensity --dwell-ms 0.05 ...
    python -m src.api.cli point --mode freq --start 2800 --end 2940 ...
    python -m src.api.cli status | result --job ID | stop --job ID
    python -m src.api.cli serve  [--port 8765]
    python -m src.api.cli demo   [--out DIR]

When the Qt application is running it hosts the control service; the CLI
then forwards the command to it, so the GUI shows the same scan and the
parameters appear in its widgets.  When no service is running the CLI
executes the job itself (headless).
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time

from src.api import execute, render
from src.api.client import find_service
from src.api.jobs import JobRunner
from src.api.paths import DATA_KINDS, default_out_dir, day_dir, is_data_kind

# fallback only: every point experiment should name its sequence explicitly
DEFAULT_SEQUENCE = "rabi/Rabi_130ns.txt"
from src.api.server import REPO_ROOT, start_service, stop_service


# --------------------------------------------------------------------- utils
def _default_out_dir(kind):
    return default_out_dir(kind) if is_data_kind(kind) else ""


def _print_json(payload):
    print(json.dumps(payload, indent=2, ensure_ascii=False, default=str))


def _summarise(job):
    print("job       : %s" % job.get("job_id"))
    print("kind      : %s" % job.get("kind"))
    print("state     : %s" % job.get("state"))
    if job.get("error"):
        print("error     : %s" % job["error"])
    plan = (job.get("progress") or {}).get("plan") or job.get("summary") or {}
    if isinstance(plan, dict):
        if plan.get("estimate_s") is not None:
            print("estimate  : %.1f s" % float(plan["estimate_s"]))
        if plan.get("channels"):
            print("segments  : %s" % plan["channels"])
        for warning in plan.get("warnings", []):
            print("warning   : %s" % warning)
        for error in plan.get("errors", []):
            print("error     : %s" % error)
    progress = job.get("progress") or {}
    if progress.get("phase") == "running":
        if progress.get("point_num"):
            print(
                "progress  : loop %s/%s point %s/%s"
                % (progress.get("loop"), progress.get("loop_num"),
                   progress.get("point"), progress.get("point_num"))
            )
        elif progress.get("line_num"):
            print(
                "progress  : line %s/%s"
                % (progress.get("line"), progress.get("line_num"))
            )
        print(
            "timing    : %.1f s elapsed, eta %s"
            % (progress.get("elapsed_s", 0.0),
               "-" if progress.get("eta_s") is None
               else "%.1f s" % progress["eta_s"])
        )
    summary = job.get("summary") or {}
    if isinstance(summary, dict) and summary and job.get("state") not in ("dry-run", None):
        print("summary   :")
        for key, value in summary.items():
            if isinstance(value, (int, float, str, bool)):
                print("   %-18s %s" % (key, value))

    files = job.get("files") or []
    if files:
        print("files     :")
        for name in files:
            print("   %s" % name)

    if job.get("out_dir"):
        print("out_dir   : %s" % job["out_dir"])


def _wait_service(client, job_id, timeout_s):
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        job = client.job(job_id)
        if job["state"] in ("done", "failed", "stopped", "dry-run"):
            return job
        time.sleep(0.3)
    return client.job(job_id)


def _wait_local(runner, job_id, timeout_s):
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        job = runner.get(job_id)
        if job.state in ("done", "failed", "stopped", "dry-run"):
            return job.to_dict()
        time.sleep(0.1)
    return runner.get(job_id).to_dict()


def _run(kind, params, args):
    """Send the job to the service when it exists, otherwise run locally."""
    client = find_service()
    dry_run = bool(args.dry_run)
    out_dir = args.out or _default_out_dir(kind)

    if client is not None:
        health = client.health()
        where = "GUI is running" if health.get("gui") else "control service is running"
        print("[service] %s, forwarding the job to it" % where)
        job = client.submit(kind, params, out_dir=out_dir, dry_run=dry_run)
        job = _wait_service(client, job["job_id"], args.timeout)
    else:
        print("[local] no service running, executing head-less")
        runner = JobRunner(executor=execute.execute)
        job = runner.submit(kind, params, out_dir=out_dir, dry_run=dry_run).to_dict()

        if out_dir and not dry_run:
            print(
                "[stop] create %s to stop gracefully"
                % os.path.join(out_dir, execute.STOP_FILENAME)
            )

        job = _wait_local(runner, job["job_id"], args.timeout)

    if args.json:
        _print_json(job)
    else:
        _summarise(job)

    # a run stopped through its STOP file is a completed request, not a failure
    return 0 if job["state"] in ("done", "dry-run", "stopped") else 1


# ------------------------------------------------------------------ commands
def cmd_scan(args):
    params = {
        "mode": args.mode,
        "dwell_ms": args.dwell_ms,
        "resolution": args.resolution,
        "x_start": args.x_start,
        "x_end": args.x_end,
        "y_start": args.y_start,
        "y_end": args.y_end,
        "first_line": not args.normal_line,
        "z": args.z,
        "live_interval_s": args.live_interval,
    }
    if args.sequence:
        params["sequence"] = args.sequence
    return _run("confocal_scan", params, args)


def cmd_point(args):
    params = {
        "mode": args.mode,
        "count_mode": args.count_mode,
        "start": args.start,
        "end": args.end,
        "loops": args.loops,
        "average_num": args.average,
        "live_interval_s": args.live_interval,
    }
    if args.mode == "freq":
        params["step"] = args.step
    else:
        params["points"] = args.points
        params["time_scale"] = args.time_scale

    if args.count_mode == "Histogram":
        params["bin_width"] = args.bin_width
        params["bin_num"] = args.bin_num

        if args.histogram_raw and args.histogram_raw != "full":
            params["histogram_raw"] = args.histogram_raw

    if args.frequency is not None:
        params["frequency"] = args.frequency

    if args.auto_track:
        params["auto_track"] = True
        params["track_threshold"] = args.track_threshold
        params["track_integral_ms"] = args.track_integral_ms

        if args.track_step is not None:
            params["track_step"] = args.track_step

        if args.track_z_step is not None:
            params["track_z_step"] = args.track_z_step

        if args.track_threshold_from_first_loop:
            params["track_threshold_from_first_loop"] = True

        if args.track_threshold_factor is not None:
            params["track_threshold_factor"] = args.track_threshold_factor

        if args.track_continue_on_failure:
            params["track_stop_on_failure"] = False

    sequence = args.sequence or DEFAULT_SEQUENCE
    params["sequence"] = sequence

    if args.sequence is None:
        params["sequence_is_default"] = True

    if args.fit and args.fit != "none":
        params["fit"] = args.fit
        params["fit_column"] = args.fit_column

        if args.fit_peaks:
            params["fit_peaks"] = args.fit_peaks

    if args.save_raw:
        params["save_raw"] = args.save_raw

    return _run("point_scan", params, args)


def cmd_track(args):
    params = {
        "integral_ms": args.integral_ms,
        "laser_on": args.laser_on,
    }

    if args.step is not None:
        params["step"] = args.step

    if args.z_step is not None:
        params["z_step"] = args.z_step

    return _run("track", params, args)


def cmd_goto(args):
    params = {}

    for key in ("x", "y", "z", "dx", "dy", "dz"):
        value = getattr(args, key)

        if value is not None:
            params[key] = value

    if args.scan:
        params["scan_dir"] = args.scan
        params["row"] = args.row
        params["col"] = args.col

    return _run("goto", params, args)


def cmd_where(args):
    return _run("where", {}, args)


def cmd_status(args):
    client = find_service()
    if client is not None:
        if args.job:
            job = client.job(args.job)
            _print_json(job) if args.json else _summarise(job)
        else:
            jobs = client.jobs(args.limit)
            for job in jobs["jobs"]:
                print("%-28s %-8s %-14s %s" % (
                    job["job_id"], job["state"], job["kind"], job.get("out_dir", "")))
        return 0

    from src.api import history

    if args.job:
        job = history.get(args.job)

        if job is None:
            print("no job %s in the local history" % args.job)
            return 1

        _print_json(job) if args.json else _summarise(job)
        return 0

    jobs = history.recent(args.limit)

    if not jobs:
        print("no local jobs yet (and no control service is running)")
        return 1

    for job in jobs:
        print("%-28s %-8s %-14s %s" % (
            job.get("job_id"), job.get("state"), job.get("kind"),
            job.get("out_dir", "")))

    return 0


def cmd_result(args):
    client = find_service()

    if client is not None:
        result = client.result(args.job)
    else:
        from src.api import history

        job = history.get(args.job)

        if job is None:
            print("no job %s in the local history" % args.job)
            return 1

        result = dict(job)
        out_dir = result.get("out_dir") or ""
        files = []

        if out_dir and os.path.isdir(out_dir):
            files = [
                os.path.join(out_dir, name)
                for name in sorted(os.listdir(out_dir))
            ]

        result["files"] = files

    _print_json(result) if args.json else _summarise(result)
    return 0


def cmd_stop(args):
    client = find_service()

    if client is not None and args.job:
        client.stop(args.job)
        print("stop requested for %s" % args.job)
        return 0

    from src.api import execute, history

    # local runs are stopped by dropping a STOP file next to their output
    if args.out:
        if execute.request_stop_via_file(args.out):
            print("STOP file created in %s" % args.out)
            return 0
        print("cannot create a STOP file in %s" % args.out)
        return 1

    if not args.job:
        print("give --job <id> or --out <run folder>")
        return 1

    job = history.get(args.job)

    if job is None:
        print("no job %s in the local history" % args.job)
        return 1

    if job.get("state") not in ("running", "queued"):
        print("job %s is already %s" % (args.job, job.get("state")))
        return 1

    out_dir = job.get("out_dir") or ""

    if execute.request_stop_via_file(out_dir):
        print(
            "STOP file created in %s (the scan stops after the current point)"
            % out_dir
        )
        return 0

    print("cannot create a STOP file in %s" % (out_dir or "<no output folder>"))
    return 1


def cmd_serve(args):
    runner = JobRunner(executor=execute.execute)
    server, _thread, port = start_service(runner, port=args.port)
    print("control service on http://127.0.0.1:%d" % port)
    print("token file: %s" % os.path.join(REPO_ROOT, ".api_token"))
    try:
        while True:
            time.sleep(0.5)
    except KeyboardInterrupt:
        print("\nstopping...")
    finally:
        stop_service(server)
    return 0


def cmd_demo(args):
    out_dir = args.out or os.path.join(day_dir(), "logs", "demo")
    files = render.demo(out_dir)
    print(json.dumps({"out_dir": out_dir, "files": files}, indent=2))
    return 0


# --------------------------------------------------------------------- parser
def build_parser():
    parser = argparse.ArgumentParser(
        prog="python -m src.api.cli",
        description="Head-less control for the confocal experiment suite.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    def common(p):
        p.add_argument("--out", help="output directory for this job")
        p.add_argument("--dry-run", action="store_true",
                       help="plan only: validate parameters, do not touch hardware")
        p.add_argument("--json", action="store_true", help="print the job as JSON")
        p.add_argument("--timeout", type=float, default=900.0,
                       help="seconds to wait for the job (default 900)")
        p.add_argument("--live-interval", type=float, default=2.0,
                       help="seconds between live.png snapshots (0 disables)")

    scan = sub.add_parser("scan", help="galvo confocal scan")
    scan.add_argument("--mode", choices=("intensity", "time"), default="intensity")
    scan.add_argument("--dwell-ms", type=float, default=0.05)
    scan.add_argument("--resolution", type=int, default=100)
    scan.add_argument("--x-start", type=float, default=-1.0)
    scan.add_argument("--x-end", type=float, default=1.0)
    scan.add_argument("--y-start", type=float, default=-1.0)
    scan.add_argument("--y-end", type=float, default=1.0)
    scan.add_argument("--normal-line", action="store_true",
                      help="use the shorter delay (not the first line)")
    scan.add_argument("--z", type=float, default=None,
                      help="fixed Z position; omit to keep the current one")
    scan.add_argument("--sequence", help="pulse sequence, e.g. rabi/Rabi_130ns.txt")
    common(scan)
    scan.set_defaults(func=cmd_scan)

    point = sub.add_parser("point", help="single point sweep (ODMR / Rabi / T1)")
    point.add_argument("--mode", choices=("freq", "time"), default="freq")
    point.add_argument("--count-mode", choices=("Gate", "Histogram"), default="Gate")
    point.add_argument("--start", type=float, default=2800.0)
    point.add_argument("--end", type=float, default=2940.0)
    point.add_argument("--step", type=float, default=1.0)
    point.add_argument("--points", type=int, default=100)
    point.add_argument("--loops", type=int, default=10)
    point.add_argument("--average", type=int, default=10000)
    point.add_argument("--time-scale", choices=("Linear", "Exponential"),
                       default="Linear",
                       help="time sweep spacing (only for --mode time)")
    point.add_argument("--bin-width", type=int, default=100,
                       help="histogram bin width in ps (only for --count-mode Histogram)")
    point.add_argument("--bin-num", type=int, default=1000,
                       help="histogram bin number (only for --count-mode Histogram)")
    point.add_argument("--histogram-raw", choices=("full", "none"), default="full",
                       help="raw.txt detail for Histogram mode: full loop/bin "
                            "table (default) or none (average.txt only)")
    point.add_argument("--frequency", type=float, default=None,
                       help="MW frequency in MHz to set before a time scan")
    point.add_argument("--auto-track", action="store_true",
                       help="run a tracking search when ref drops below the threshold")
    point.add_argument("--track-threshold", type=int, default=None,
                       help="ref counts that trigger tracking (required with --auto-track)")
    point.add_argument("--track-threshold-from-first-loop", action="store_true",
                       help="derive the threshold as factor x min(ref) of the first loop")
    point.add_argument("--track-threshold-factor", type=float, default=None,
                       help="factor for --track-threshold-from-first-loop "
                            "(default 0.9) e.g. 0.92")
    point.add_argument("--track-step", type=float, default=None,
                       help="galvo step for the tracking search in V (default 0.0025)")
    point.add_argument("--track-z-step", type=float, default=None,
                       help="piezo step for the tracking search in um (default 0.1)")
    point.add_argument("--track-integral-ms", type=int, default=200,
                       help="count integration time of one tracking point")
    point.add_argument("--track-continue-on-failure", action="store_true",
                       help="keep scanning when a tracking run fails")
    point.add_argument("--fit", choices=("none", "lorentz", "rabi", "t1", "t2", "fid"),
                       default="none",
                       help="fit the finished sweep and write fit.png")
    point.add_argument("--fit-column", choices=("ratio", "sig", "ref"),
                       default="ratio", help="which curve to fit")
    point.add_argument("--fit-peaks", type=int, default=None,
                       help="Lorentzian: keep only the N strongest peaks")
    point.add_argument("--save-raw", default=None, metavar="PATH",
                       help="also write the raw gate data in the interface's "
                            "'Save Scan data' format to PATH")
    point.add_argument("--sequence", default=None,
                       help="pulse sequence file; ask the user which one, the "
                            "default rabi/Rabi_130ns.txt is only a fallback")
    common(point)
    point.set_defaults(func=cmd_point)

    track = sub.add_parser(
        "track", help="find the brightest spot and move the sample there"
    )
    track.add_argument("--step", type=float, default=None,
                       help="galvo step for X/Y in V (default 0.0025)")
    track.add_argument("--z-step", type=float, default=None,
                       help="piezo step for Z in um (default 0.1)")
    track.add_argument("--integral-ms", type=int, default=200,
                       help="count integration time per point in ms")
    track.add_argument("--laser-on", action="store_true",
                       help="switch the laser on for the run (restored afterwards)")
    common(track)
    track.set_defaults(func=cmd_track)

    goto = sub.add_parser("goto", help="move the sample to a point")
    goto.add_argument("--x", type=float, default=None, help="absolute X (galvo V)")
    goto.add_argument("--y", type=float, default=None, help="absolute Y")
    goto.add_argument("--z", type=float, default=None, help="absolute Z (piezo, um)")
    goto.add_argument("--dx", type=float, default=None, help="relative X")
    goto.add_argument("--dy", type=float, default=None, help="relative Y")
    goto.add_argument("--dz", type=float, default=None, help="relative Z")
    goto.add_argument("--scan", default=None,
                      help="scan output dir, to address a pixel of its image")
    goto.add_argument("--row", type=int, default=None)
    goto.add_argument("--col", type=int, default=None)
    common(goto)
    goto.set_defaults(func=cmd_goto)

    where = sub.add_parser("where", help="print the current position")
    common(where)
    where.set_defaults(func=cmd_where)

    status = sub.add_parser("status", help="list jobs or show one job")
    status.add_argument("--job")
    status.add_argument("--limit", type=int, default=10)
    status.add_argument("--json", action="store_true")
    status.set_defaults(func=cmd_status)

    result = sub.add_parser("result", help="files and summary of a finished job")
    result.add_argument("--job", required=True)
    result.add_argument("--json", action="store_true")
    result.set_defaults(func=cmd_result)

    stop = sub.add_parser("stop", help="ask a running job to stop")
    stop.add_argument("--job", default=None,
                      help="job id from status / history")
    stop.add_argument("--out", default=None,
                      help="run output folder; a STOP file is created there")
    stop.set_defaults(func=cmd_stop)

    serve = sub.add_parser("serve", help="run the control service without a GUI")
    serve.add_argument("--port", type=int, default=8765)
    serve.set_defaults(func=cmd_serve)

    demo = sub.add_parser("demo", help="render demo figures")
    demo.add_argument("--out")
    demo.set_defaults(func=cmd_demo)

    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
