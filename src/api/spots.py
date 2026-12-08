"""Find the bright spots of a confocal scan and follow them across rescans.

The T1 statistics experiment visits the same fluorescent spots many times.
The sample drifts slowly, so after every rescan the stored reference
coordinates are matched against the spots of the new image: the common
displacement of all spots is the mechanical drift, and the matched spot
centres are what the next goto uses.

Nothing here touches hardware: everything works on the raw.txt written by a
confocal intensity scan (x, y, counts) and on plain numpy/scipy.
"""

from __future__ import annotations

import json
import os

import numpy as np

# detection defaults, tuned on the 200x200 / 0.12 V scans of this setup
DEFAULTS = {
    "smooth_px": 1.5,          # gaussian smoothing before peak finding
    "min_peak_sep_px": 9.0,    # peaks closer than this are the same spot
    "peak_noise_ratio": 0.06,  # peak must exceed bg + ratio*(p99.9-bg)
    "centroid_radius_px": 9.0,  # window used to refine a spot centre
    "max_shift_v": 0.04,       # only displacements up to this are considered
    "match_tol_v": 0.005,      # a spot matches if it is this close after drift
}


def load_scan(scan_dir):
    """Read a confocal scan raw.txt -> (map2d, x_axis, y_axis).

    map2d[row, col] is the counts of the pixel at (x_axis[col], y_axis[row]).
    """
    path = os.path.join(scan_dir, "raw.txt")
    table = np.loadtxt(path, skiprows=1)
    data = np.asarray(table, dtype=float)

    if data.ndim != 2 or data.shape[1] != 3:
        raise ValueError("%s is not an x/y/counts table" % path)

    resolution = int(round(np.sqrt(data.shape[0])))

    if resolution * resolution != data.shape[0]:
        raise ValueError("raw.txt does not contain a square map")

    map2d = data[:, 2].reshape(resolution, resolution)
    x_axis = data[:, 0].reshape(resolution, resolution)[0]
    y_axis = data[:, 1].reshape(resolution, resolution)[:, 0]

    return map2d, x_axis, y_axis


def _smooth(map2d, sigma_px):
    from scipy import ndimage

    return ndimage.gaussian_filter(np.asarray(map2d, dtype=float), float(sigma_px))


def detect_spots(map2d, x_axis, y_axis, **options):
    """Return the fluorescent spots as a list of dicts.

    Each dict: row, col, x_v, y_v, peak_counts, sum_counts.
    """
    from scipy import ndimage

    opts = dict(DEFAULTS)
    opts.update({k: v for k, v in options.items() if v is not None})

    data = np.asarray(map2d, dtype=float)
    resolution = data.shape[0]
    scale = resolution / 200.0

    smooth = _smooth(data, opts["smooth_px"] * scale)
    background = float(np.median(smooth))
    dynamic = float(np.percentile(smooth, 99.9)) - background
    threshold = background + max(30.0, float(opts["peak_noise_ratio"]) * dynamic)

    window = 7 if resolution >= 150 else 5
    local_max = ndimage.maximum_filter(smooth, size=window)
    peak_rows, peak_cols = np.nonzero((smooth == local_max) & (smooth > threshold))

    if peak_rows.size == 0:
        return [], {"background": background, "threshold": threshold}

    # drop peaks that sit on the same spot, keep the brightest one
    order = np.argsort(-smooth[peak_rows, peak_cols])
    min_sep = float(opts["min_peak_sep_px"]) * scale
    kept = []

    for index in order:
        row, col = int(peak_rows[index]), int(peak_cols[index])

        if all(
            (row - other[0]) ** 2 + (col - other[1]) ** 2 > min_sep ** 2
            for other in kept
        ):
            kept.append((row, col))

    radius = max(3, int(round(float(opts["centroid_radius_px"]) * scale)))
    spots = []

    for row, col in kept:
        r0, r1 = max(0, row - radius), min(resolution, row + radius + 1)
        c0, c1 = max(0, col - radius), min(resolution, col + radius + 1)
        patch = data[r0:r1, c0:c1]

        weights = patch - np.median(patch)
        weights[weights < 0] = 0.0

        if weights.sum() > 0:
            row_c = r0 + float(
                (weights * np.arange(patch.shape[0])[:, None]).sum() / weights.sum()
            )
            col_c = c0 + float(
                (weights * np.arange(patch.shape[1])[None, :]).sum() / weights.sum()
            )
        else:
            row_c, col_c = float(row), float(col)

        peak = float(np.max(patch))
        spots.append(
            {
                "row": round(row_c, 3),
                "col": round(col_c, 3),
                "x_v": round(float(np.interp(col_c, np.arange(resolution), x_axis)), 6),
                "y_v": round(float(np.interp(row_c, np.arange(resolution), y_axis)), 6),
                "peak_counts": peak,
                "sum_counts": float(patch[weights > 0].sum()),
            }
        )

    spots.sort(key=lambda s: -s["peak_counts"])
    return spots, {"background": background, "threshold": threshold}


def _pairwise_shifts(reference, detected, max_shift_v):
    """All (detected - reference) displacement candidates inside the window."""
    ref = np.asarray(reference, dtype=float)   # (R, 2)
    det = np.asarray(detected, dtype=float)    # (D, 2)

    dx = det[None, :, 0] - ref[:, None, 0]
    dy = det[None, :, 1] - ref[:, None, 1]

    inside = (np.abs(dx) <= float(max_shift_v)) & (np.abs(dy) <= float(max_shift_v))

    return dx[inside], dy[inside]


def estimate_drift(reference, detected, *, max_shift_v=None, bin_v=0.0015):
    """Common translation that best maps the reference onto the detected spots.

    Mechanical drift moves the whole field of view, so the correct displacement
    is the one that many reference/detected pairs agree on.  A 2D vote picks
    that displacement and the median of the winning bin refines it.
    """
    opts = dict(DEFAULTS)

    if max_shift_v is None:
        max_shift_v = opts["max_shift_v"]

    dx, dy = _pairwise_shifts(reference, detected, max_shift_v)

    if dx.size == 0:
        return 0.0, 0.0, 0

    edges = np.arange(-max_shift_v, max_shift_v + bin_v, bin_v)
    hist, edges_x, edges_y = np.histogram2d(dx, dy, bins=[edges, edges])
    ix, iy = np.unravel_index(int(np.argmax(hist)), hist.shape)

    centre_x = 0.5 * (edges_x[ix] + edges_x[ix + 1])
    centre_y = 0.5 * (edges_y[iy] + edges_y[iy + 1])

    near = (np.abs(dx - centre_x) <= bin_v * 2.0) & (
        np.abs(dy - centre_y) <= bin_v * 2.0
    )
    votes = int(near.sum())

    if votes == 0:
        return 0.0, 0.0, 0

    return float(np.median(dx[near])), float(np.median(dy[near])), votes


def _assign(reference, detected, drift, tol_v):
    """Match reference spots to detected spots after removing the drift."""
    from scipy.optimize import linear_sum_assignment

    ref = np.asarray(reference, dtype=float) + np.asarray(drift, dtype=float)[None, :]
    det = np.asarray(detected, dtype=float)

    distances = np.hypot(
        det[None, :, 0] - ref[:, None, 0],
        det[None, :, 1] - ref[:, None, 1],
    )

    rows, cols = linear_sum_assignment(distances)

    pairs = {}
    for row, col in zip(rows, cols):
        if distances[row, col] <= float(tol_v):
            pairs[int(row)] = int(col)

    return pairs, distances


def relocate(reference_spots, scan_dir, *, max_shift_v=None, match_tol_v=None):
    """Match stored spot coordinates against one fresh scan.

    reference_spots: list of {"n": ..., "x_v": ..., "y_v": ...} (current guess)
    scan_dir:        confocal scan output folder that holds raw.txt

    Returns a dict with the updated spots, the measured drift and warnings.
    """
    opts = dict(DEFAULTS)

    if max_shift_v is None:
        max_shift_v = opts["max_shift_v"]

    if match_tol_v is None:
        match_tol_v = opts["match_tol_v"]

    reference = [(float(s["x_v"]), float(s["y_v"])) for s in reference_spots]

    map2d, x_axis, y_axis = load_scan(scan_dir)
    spots, diagnostics = detect_spots(map2d, x_axis, y_axis)

    if not spots:
        return {
            "ok": False,
            "drift_x_v": 0.0,
            "drift_y_v": 0.0,
            "votes": 0,
            "matched": 0,
            "n_reference": len(reference),
            "n_detected": 0,
            "mean_residual_v": None,
            "spots": [
                dict(
                    s,
                    matched=False,
                    x_v=reference[i][0],
                    y_v=reference[i][1],
                    ref_x_v=reference[i][0],
                    ref_y_v=reference[i][1],
                )
                for i, s in enumerate(reference_spots)
            ],
            "warnings": ["no spots found in %s" % scan_dir],
            "detection": diagnostics,
        }

    detected_xy = [(s["x_v"], s["y_v"]) for s in spots]

    drift_x, drift_y, votes = estimate_drift(
        reference, detected_xy, max_shift_v=max_shift_v
    )
    pairs, distances = _assign(reference, detected_xy, (drift_x, drift_y), match_tol_v)

    warnings = []

    # retry with a wider tolerance when the common drift was not convincing
    if len(pairs) < max(3, int(0.6 * len(reference))):
        pairs, distances = _assign(
            reference,
            detected_xy,
            (drift_x, drift_y),
            max(2.5 * match_tol_v, 0.012),
        )
        warnings.append(
            "only %d/%d spots matched at the first try; used a wider tolerance"
            % (len(pairs), len(reference))
        )

    updated = []

    for index, item in enumerate(reference_spots):
        previous_x, previous_y = reference[index]
        spot = dict(item)
        spot["ref_x_v"] = previous_x
        spot["ref_y_v"] = previous_y

        if index in pairs:
            match = spots[pairs[index]]
            spot.update(
                {
                    "x_v": match["x_v"],
                    "y_v": match["y_v"],
                    "peak_counts": match["peak_counts"],
                    "matched": True,
                    "shift_x_v": round(match["x_v"] - previous_x, 6),
                    "shift_y_v": round(match["y_v"] - previous_y, 6),
                }
            )
        else:
            spot.update(
                {
                    "x_v": previous_x,
                    "y_v": previous_y,
                    "peak_counts": None,
                    "matched": False,
                    "shift_x_v": 0.0,
                    "shift_y_v": 0.0,
                }
            )
            warnings.append(
                "spot %s at (%+.4f, %+.4f) was not found in the new scan; "
                "keeping the previous position"
                % (item.get("n", index + 1), previous_x, previous_y)
            )

        updated.append(spot)

    if np.hypot(drift_x, drift_y) > 0.01:
        warnings.append(
            "large drift %.4f V (%.1f px); check the sample"
            % (np.hypot(drift_x, drift_y), np.hypot(drift_x, drift_y) * 200 / 0.12)
        )

    residuals = [distances[row, col] for row, col in pairs.items()]

    return {
        "ok": len(pairs) > 0,
        "drift_x_v": round(drift_x, 6),
        "drift_y_v": round(drift_y, 6),
        "votes": votes,
        "matched": len(pairs),
        "n_reference": len(reference),
        "n_detected": len(spots),
        "mean_residual_v": round(float(np.mean(residuals)), 6) if residuals else None,
        "spots": updated,
        "warnings": warnings,
        "detection": diagnostics,
    }


def main(argv=None):
    """Small command line entry point: test spot tracking on finished scans."""
    import argparse

    parser = argparse.ArgumentParser(description="locate spots in a confocal scan")
    parser.add_argument("--scan", required=True, help="scan output folder")
    parser.add_argument(
        "--reference", default=None, help="JSON with a spots list (T1 config)"
    )
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    map2d, x_axis, y_axis = load_scan(args.scan)
    spots, diagnostics = detect_spots(map2d, x_axis, y_axis)

    if args.json:
        print(json.dumps({"spots": spots, "detection": diagnostics}, indent=2))
        return 0

    print(
        "detected %d spots (background %.1f, threshold %.1f)"
        % (len(spots), diagnostics["background"], diagnostics["threshold"])
    )
    for index, spot in enumerate(spots, start=1):
        print(
            "%2d  (%+.4f, %+.4f)  peak %6.0f"
            % (index, spot["x_v"], spot["y_v"], spot["peak_counts"])
        )

    if args.reference:
        with open(args.reference, "r", encoding="utf-8") as handle:
            reference = json.load(handle)["spots"]

        result = relocate(reference, args.scan)
        print()
        print(
            "drift (%+.4f, %+.4f) V, matched %d/%d, residual %.4f V"
            % (
                result["drift_x_v"],
                result["drift_y_v"],
                result["matched"],
                result["n_reference"],
                result["mean_residual_v"] or 0.0,
            )
        )
        for spot in result["spots"]:
            print(
                "  #%-2s (%+.4f, %+.4f) -> (%+.4f, %+.4f) matched=%s"
                % (
                    spot.get("n", "?"),
                    spot.get("ref_x_v", 0.0),
                    spot.get("ref_y_v", 0.0),
                    spot["x_v"],
                    spot["y_v"],
                    spot["matched"],
                )
            )

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
