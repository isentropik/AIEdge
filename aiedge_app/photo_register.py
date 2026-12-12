"""Read the coarse gas register from the saved dial faces when an adjacent pair conflicts."""

from functools import lru_cache
from io import BytesIO
from math import isfinite
import hashlib
import numpy as np
from PIL import Image
from observation_support import observed_rows
from reading_bounds import feasible_ranges
from reading_format import validate


def gray(blob):
    with Image.open(BytesIO(blob)) as im:
        if im.size != (640, 480):
            raise ValueError("unexpected capture dimensions")
        return np.asarray(im.convert("L"), dtype=np.float32)


def translation(reference, current, markers):
    """Only accept a common translation supported by distinct printed marks."""
    shifts = []
    boxes = []
    for m in markers:
        x, y, w, h = m["box"]
        if min(w, h) < 12 or max(w, h) > 128 or x < 9 or y < 9 or x + w + 9 > 640 or y + h + 9 > 480:
            return None
        if any(
            x < right and left < x + w and y < bottom and top < y + h
            for left, top, right, bottom in boxes
        ):
            return None
        boxes.append((x, y, x + w, y + h))
        base = reference[y : y + h : 3, x : x + w : 3]
        base = base - base.mean()
        crop = current[y - 9 : y + h + 9, x - 9 : x + w + 9]
        grid = np.lib.stride_tricks.sliding_window_view(crop, (h, w))[:, :, ::3, ::3]
        grid = grid - grid.mean(axis=(2, 3), keepdims=True)
        scores = (grid * base).sum(axis=(2, 3)) / np.maximum(
            1, np.sqrt((grid * grid).sum(axis=(2, 3)) * (base * base).sum())
        )
        j, i = np.unravel_index(np.argmax(scores), scores.shape)
        removed = scores.copy()
        removed[max(0, j - 2) : j + 3, max(0, i - 2) : i + 3] = -1
        if scores[j, i] < 0.90 or scores[j, i] - removed.max() < 0.04 or i in (0, 18) or j in (0, 18):
            return None
        shifts.append([i - 9, j - 9])
    if len(shifts) < 2 or np.max(np.ptp(shifts, axis=0)) > 2:
        return None
    return np.rint(np.median(shifts, axis=0)).astype(int)


_ANGLES = np.deg2rad(np.arange(0, 360, 0.5))


def shaft(diff, center, vertical, horizontal, radii):
    ray = vertical[:, None] * np.cos(_ANGLES) + horizontal[:, None] * np.sin(_ANGLES)
    samples = radial_samples(diff, center, ray, np.linspace(*radii, 11))
    if samples is None:
        return None
    score = np.quantile(samples, 0.2, axis=0)
    score = np.maximum(0, score - np.quantile(score, 0.2))
    k = int(np.argmax(score))
    offset = (np.arange(len(score)) - k + 360) % 720 - 360
    if score[k] < 30 or score[np.abs(offset) > 24].max() > 0.65 * score[k]:
        return None
    mask = np.abs(offset) <= 14
    weights = np.maximum(0, score[mask] - 0.45 * score[k])
    return float((k + np.average(offset[mask], weights=weights)) % 720 / 72)


def displacement(a, b):
    return (a - b + 5) % 10 - 5


def radial_samples(image, center, rays, radii):
    x, y = center[:, None, None] + np.asarray(radii)[None, :, None] * rays[:, None, :]
    if x.min() < 0 or y.min() < 0 or x.max() >= image.shape[1]-1 or y.max() >= image.shape[0]-1:
        return None
    ix, iy = x.astype(int), y.astype(int)
    dx, dy = x-ix, y-iy
    return ((1-dx)*(1-dy)*image[iy, ix] + dx*(1-dy)*image[iy, ix+1]
            + (1-dx)*dy*image[iy+1, ix] + dx*dy*image[iy+1, ix+1])


def dark_stroke(angles, intensity, widths, change=None, *, local_contrast=False, edges=False):
    """Require one isolated ink stroke of the expected angular width."""
    threshold = 75
    if local_contrast:
        ink, paper = np.quantile(intensity, (.06, .80))
        if paper - ink < 45:
            return None
        threshold = (ink + paper) / 2
    dark = np.flatnonzero(intensity < threshold)
    strokes = []
    for run in np.split(dark, np.flatnonzero(np.diff(dark) > 1) + 1):
        if not len(run) or run[0] == 0 or run[-1] == len(angles)-1:
            continue
        width = angles[run[-1]] - angles[run[0]]
        if widths[0] <= width <= widths[1] and (change is None or change[run].mean() >= 40):
            strokes.append((float(angles[run[0]]), float(angles[run[-1]]))
                           if edges else float(angles[run].mean()))
    return strokes[0] if len(strokes) == 1 else None


def indexed_tip(image, diff, item, error):
    """Measure the tip relative to a printed division visible beyond the pointer."""
    mark = item["landmarks"]
    rim = np.asarray(mark["rim_points"], dtype=float)
    if rim.shape != (4, 2) or not np.isfinite(rim).all():
        return None
    top, right, bottom, left = rim
    vertical, horizontal = (top-bottom)/2, (right-left)/2
    sign = 1 if item["direction"] == "cw" else -1

    def rays(angles):
        radians = angles * sign * np.pi / 5
        return vertical[:, None]*np.cos(radians) + horizontal[:, None]*np.sin(radians)

    results = []
    for center in (rim.mean(axis=0), np.asarray(mark["needle_pivot"])):
        seed = shaft(diff, center, vertical, horizontal, (.82, .94))
        if seed is None:
            return None
        angles = sign*seed + np.arange(-.50, .501, .005)
        radii = (.88, .90, .92, .94)
        ink = radial_samples(image, center, rays(angles), radii)
        change = radial_samples(diff, center, rays(angles), radii)
        if ink is None or change is None:
            return None
        tips = [dark_stroke(angles, row, (.10, .36), changed) for row, changed in zip(ink, change)]
        if None in tips or np.ptp(tips) > error:
            return None
        division = round(float(np.mean(tips)))
        ticks = division + np.arange(-.23, .231, .005)
        outer = radial_samples(image, center, rays(ticks), (1.06, 1.07, 1.08))
        if outer is None:
            return None
        marks = [dark_stroke(ticks, row, (.02, .16)) for row in outer]
        if None in marks or np.ptp(marks) > error:
            return None
        results.extend(division + tip - tick for tip in tips for tick in marks)
    values = [results[0]+displacement(v, results[0]) for v in results]
    if np.ptp(values) > error:
        return None
    return ((max(values)+min(values))/2) % 10, float(np.ptp(values))/2


def read_face(diff, item, error):
    mark = item["landmarks"]
    rim = np.asarray(mark["rim_points"], dtype=float)
    if rim.shape != (4, 2) or not np.isfinite(rim).all():
        return None
    top, right, bottom, left = rim
    vals = []
    for center in (rim.mean(axis=0), np.asarray(mark["needle_pivot"], dtype=float)):
        for radii in ((0.75, 0.88), (0.82, 0.94)):
            pos = shaft(diff, center, (top - bottom) / 2, (right - left) / 2, radii)
            if pos is None:
                return None
            vals.append(pos if item["direction"] == "cw" else -pos % 10)
    unwrapped = [vals[0] + displacement(v, vals[0]) for v in vals]
    lo, hi = min(unwrapped), max(unwrapped)
    if hi - lo > error:
        return None
    return ((lo + hi) / 2) % 10, (hi - lo) / 2


def bracketed_tip(image, diff, item, guess, error, *, covered_division=False, outer_tip=False,
                  footprint=False, fixed_print=False, through_rim=False):
    """Read the moving tip against the two printed divisions on either side."""
    mark = item["landmarks"]
    rim = np.asarray(mark["rim_points"], dtype=float)
    if rim.shape != (4, 2) or not np.isfinite(rim).all():
        return None
    top, right, bottom, left = rim
    sign = 1 if item["direction"] == "cw" else -1

    def rays(angles):
        radians = angles * sign * np.pi / 5
        return ((top-bottom)[:, None]*np.cos(radians) + (right-left)[:, None]*np.sin(radians))/2

    def strokes(center, angles, radii, widths, moving):
        ray = rays(angles)
        ink = radial_samples(image, center, ray, radii)
        check_print = outer_tip or footprint or fixed_print
        change = radial_samples(diff, center, ray, radii) if moving or check_print else None
        if ink is None or (moving or check_print) and change is None:
            return []
        readings = []
        for i, row in enumerate(ink):
            local_contrast = outer_tip or (footprint and not moving)
            value = dark_stroke(angles, row, widths, change[i] if moving else None,
                                local_contrast=local_contrast, edges=footprint and moving)
            if value is None:
                continue
            if check_print and not moving:
                # A moving tip protruding past the rim cannot serve as a printed tick.
                reference = dark_stroke(angles, row+change[i], widths, local_contrast=local_contrast)
                if reference is None or abs(reference-value) > error:
                    continue
            readings.append(value)
        return readings

    # The digits can overlap the inner shaft. Independently measure the outer
    # tip and the exposed print beyond the rim when the inner scan is unusable.
    tip_radii = (.90, .915, .93, .945, .96) if outer_tip else (.84, .86, .88, .90, .92)
    if through_rim:
        # Sample the visible end of the pointer. The independent graduation scan
        # starts at 1.04 radii, beyond even the outermost moving-ink sample.
        tip_radii += (.975, .99, 1.005, 1.02)
    mark_radii = (1.04, 1.06, 1.08, 1.10, 1.12) if outer_tip else (1.02, 1.04, 1.06, 1.08)
    values = []
    edges = []
    sector = None
    for center in (rim.mean(axis=0), np.asarray(mark["needle_pivot"], dtype=float)):
        observed_tip = strokes(center, guess+np.arange(-.50, .501, .005),
                               tip_radii, (.10, .36), True)
        tips = [sum(pair)/2 for pair in observed_tip] if footprint else observed_tip
        if len(tips) < 3 or np.ptp(tips) > error:
            return None
        middle = round(float(np.mean(tips)))
        if covered_division and max(abs(tip-middle) for tip in tips) > .25:
            return None
        left_tick = middle-1 if covered_division else int(np.floor(np.mean(tips)))
        if footprint and not covered_division:
            if sector is not None and left_tick != sector:
                return None
            sector = left_tick
        span = 2 if covered_division else 1
        marks = []
        for tick in (left_tick, left_tick+span):
            observed = strokes(center, tick+np.arange(-.20, .201, .005),
                               mark_radii, (.02, .16), False)
            if len(observed) < 2 or np.ptp(observed) > error:
                return None
            marks.append((min(observed), max(observed)))
        for lo in marks[0]:
            for hi in marks[1]:
                if abs((hi-lo)-span) > error or not lo <= min(tips) <= max(tips) <= hi:
                    return None
                values.extend(left_tick+span*(tip-lo)/(hi-lo) for tip in tips)
                if footprint:
                    if covered_division and not any(left <= (lo+hi)/2 <= right for left, right in observed_tip):
                        return None
                    if not covered_division and not all(lo < left < right < hi for left, right in observed_tip):
                        return None
                    edges.extend(left_tick+span*(edge-lo)/(hi-lo) for pair in observed_tip for edge in pair)
    if np.ptp(values) > error:
        return None
    if footprint:
        # Project both visible ink edges between the two exposed indices.
        # Two centers can put the axis on opposite sides of a graduation
        # even while agreeing on which graduation the ink covers.
        side_resolved = max(values) < guess or min(values) > guess
        return ((min(edges)+max(edges))/2) % 10, float(np.ptp(edges))/2, side_resolved
    return ((min(values)+max(values))/2) % 10, float(np.ptp(values))/2


def covered_upper_tip(image, diff, item, error):
    """Accept exactly one moving tip bracketed by the same print in both photos."""
    found = None
    for division in range(10):
        fit = bracketed_tip(image, diff, item, division, error, covered_division=True,
                            outer_tip=True, footprint=True)
        if fit is not None:
            if found is not None:
                return None
            found = fit
    return found[:2] if found is not None and found[2] else None


def indexed_upper_footprint(image, diff, item, error):
    """Read a covered index where only the inner part of the tip is isolated."""
    direct = indexed_tip(image, diff, item, error)
    if direct is None:
        return None
    angle, spread = direct
    tick = round(angle)
    footprint = bracketed_tip(image, diff, item, tick, error, covered_division=True, footprint=True)
    if footprint is None:
        return None
    middle, half_width, side_resolved = footprint
    offset = displacement(angle, tick)
    if (not side_resolved or abs(offset) <= spread or offset * displacement(middle, tick) <= 0
            or abs(displacement(angle, middle)) + spread > half_width):
        return None
    return middle, half_width


def hundreds(profile, ref, img, doc, positions, indices):
    """Intersect the envelope of both photo fits with every unaffected dial."""
    dials = doc["dials"]
    scales = [row["value_per_revolution"] for row in dials]
    pair = [d["index"] for d in dials[-3:-1]]
    fine_in_conflict = len(dials) >= 3 and indices == pair + [dials[-1]["index"]]
    if (
        len(dials) < 4
        or scales[-3:-1] != [10000, 1000]
        or not 0 < scales[-1] < 100
        or (indices != pair and not fine_in_conflict)
    ):
        return None
    shift = translation(ref, img, profile["markers"])
    if shift is None:
        return None
    aligned = np.roll(img, (-shift[1], -shift[0]), axis=(0, 1))
    diff = ref - aligned
    shafts = []
    for dial in dials[-3:-1]:
        item = profile["dials"][dial["index"]]
        if (item.get("model") != "main" or item.get("direction") not in ("cw","ccw")
                or not 0 < dial["position_error"] <= .1):
            return None
        shafts.append(read_face(diff, item, dial["position_error"]))
    original = center_fit(profile, aligned, diff, dials, scales, positions, fine_in_conflict, shafts)
    if original is not None:
        return original
    footprint = footprint_fit(profile, aligned, diff, dials, scales, positions, shafts)
    if footprint is not None:
        return footprint
    overlap = overlapping_index_fit(profile, aligned, diff, dials, scales, positions, shafts)
    if overlap is not None:
        return overlap
    return rim_tip_fit(profile, aligned, diff, dials, scales, positions, shafts)


def rim_tip_fit(profile, image, diff, dials, scales, positions, shafts):
    """Use the lower pointer up to the rim when its inner ink is obscured."""
    upper = shafts[0]
    if upper is None:
        return None
    lower_dial = dials[-2]
    lower = bracketed_tip(image, diff, profile["dials"][lower_dial["index"]], positions[-2],
                          lower_dial["position_error"], outer_tip=True, through_rim=True)
    if lower is None:
        return None
    fitted = list(positions)
    errors = [d["position_error"] for d in dials]
    details = []
    for j, (angle, spread), method in ((-3, upper, "shaft"), (-2, lower, "tip_at_rim_between_indices")):
        if abs(displacement(angle, positions[j])) > errors[j] + spread:
            return None
        fitted[j] = angle
        errors[j] += spread
        details.append(dict(index=dials[j]["index"], model=positions[j], photo=angle,
                            half_spread=spread, method=method))
    # A corroborated register range may contain multiple fine-dial turns.
    # Keep the reachable alternatives, without selecting a turn by proximity to their center.
    return register_proof(feasible_ranges(scales, fitted, errors), details, scales, fitted,
                          indexed=True, prefer_center=False)


def overlapping_index_fit(profile, image, diff, dials, scales, positions, shafts):
    """Read a broad upper pointer over a division and the lower pointer against exposed print."""
    upper, lower = (profile["dials"][dial["index"]] for dial in dials[-3:-1])
    errors = [dial["position_error"] for dial in dials]
    upper_error, lower_error = errors[-3:-1]
    tick = round(positions[-3])
    edges = bracketed_tip(image, diff, upper, tick, upper_error, covered_division=True,
                          outer_tip=True, footprint=True)
    if edges is None or shafts[0] is None:
        return None
    upper_pos, width = edges[:2]
    if (abs(displacement(tick, upper_pos)) > width
            or abs(displacement(positions[-3], upper_pos)) > width + upper_error
            or abs(displacement(shafts[0][0], upper_pos)) > width + shafts[0][1]):
        return None

    # The fast pointer is read at two depths and against stationary print. Preserve
    # the configured position error on every independent constraint.
    center = bracketed_tip(image, diff, lower, positions[-2], lower_error, outer_tip=True, fixed_print=True)
    inner = bracketed_tip(image, diff, lower, positions[-2], lower_error, footprint=True)
    if center is None or inner is None:
        return None
    angle, spread = center
    if abs(displacement(inner[0], angle)) + spread > inner[1]:
        return None
    limits = [(angle - lower_error - spread, angle + lower_error + spread)]
    for estimate, error in [(positions[-2], lower_error)] + (
            [(shafts[1][0], lower_error + shafts[1][1])] if shafts[1] is not None else []):
        local = angle + displacement(estimate, angle)
        limits.append((local-error, local+error))
    lo = max(pair[0] for pair in limits)
    hi = min(pair[1] for pair in limits)
    if lo >= hi:
        return None
    fitted = list(positions)
    fitted[-3:-1] = [upper_pos, ((lo + hi)/2) % 10]
    errors[-3:-1] = [upper_error + width, (hi-lo)/2]
    details = [dict(index=dials[-3]["index"], model=positions[-3], photo=upper_pos,
                    half_spread=width, method="pointer_over_fixed_division"),
               dict(index=dials[-2]["index"], model=positions[-2], photo=angle,
                    half_spread=spread, method="pointer_between_fixed_divisions")]
    return register_proof(feasible_ranges(scales, fitted, errors), details, scales, fitted,
                          indexed=True, prefer_center=False)


def footprint_fit(profile, aligned, diff, dials, scales, positions, shafts):
    """Resolve a shaft-center conflict using the visible pointer width and fixed graduations."""
    fitted = list(positions)
    errors = [float(d["position_error"]) for d in dials]
    details = []
    for j, shaft_fit in zip((-3, -2), shafts):
        index = dials[j]["index"]
        item = profile["dials"][index]
        tolerance = errors[j]
        if shaft_fit is None:
            return None
        # The center of the thick upper pointer can disagree at the carry even
        # when the visible ink spans a feasible position. Both centers and both
        # stationary graduations must support the ink edges.
        if j == -3:
            fit = bracketed_tip(aligned, diff, item, positions[j], tolerance, footprint=True)
        else:
            fit = bracketed_tip(aligned, diff, item, positions[j], tolerance, fixed_print=True)
        if fit is None:
            return None
        angle, spread = fit[:2]
        if (abs(displacement(angle, positions[j])) > tolerance + spread
                or abs(displacement(angle, shaft_fit[0])) > shaft_fit[1] + spread + tolerance):
            return None
        fitted[j] = angle
        errors[j] += spread
        details.append(dict(index=index, model=positions[j], photo=angle, half_spread=spread,
                            method="bracketed_ink_edges" if j == -3 else "bracketed_center"))
    result = feasible_ranges(scales, fitted, errors)
    # Visible ink can bound a register without selecting one fine-dial turn.
    # After a gap, preserve the existing smallest-reachable reading rule.
    return register_proof(result, details, scales, fitted, indexed=True, prefer_center=False)


def center_fit(profile, aligned, diff, dials, scales, positions, fine_in_conflict, shafts):
    fitted = list(positions)
    errors = [float(d["position_error"]) for d in dials]
    confirmed = []
    details = []
    indexed = False
    covered = False
    inner_footprint = False
    between_marks = False
    paired_inner_tips = False
    for j, fit in zip((len(dials) - 3, len(dials) - 2), shafts):
        index = dials[j]["index"]
        item = profile["dials"][index]
        if j == len(dials)-3:
            upper_shaft = fit
            if fit is None:
                fit = covered_upper_tip(aligned, diff, item, errors[j])
            if fit is None:
                fit = indexed_upper_footprint(aligned, diff, item, errors[j])
                inner_footprint = fit is not None
            if fit is None:
                # Read the visible ink edges where the shaft merges into the dial face.
                # Both calibrated centers must see the whole tip between the same two marks.
                edges = bracketed_tip(aligned, diff, item, positions[j], errors[j], outer_tip=True, footprint=True)
                if edges is not None:
                    fit = edges[:2]
                    between_marks = True
                else:
                    # If the outer tip blends into the print, use the inner ink
                    # only when both neighboring dials independently pass this test.
                    edges = bracketed_tip(aligned, diff, item, positions[j], errors[j], footprint=True)
                    if edges is not None:
                        fit = edges[:2]
                        paired_inner_tips = True
        if j == len(dials)-2:
            if paired_inner_tips:
                edges = bracketed_tip(aligned, diff, item, positions[j], errors[j], footprint=True)
                if edges is None:
                    return None
                indexed_fit = edges[:2]
            else:
                indexed_fit = indexed_tip(aligned, diff, item, errors[j])
            if indexed_fit is None:
                indexed_fit = bracketed_tip(aligned, diff, item, positions[j], errors[j])
            if indexed_fit is None:
                # A pointer covering a printed mark leaves its two neighbors visible.
                indexed_fit = bracketed_tip(aligned, diff, item, positions[j], errors[j], covered_division=True)
                covered = indexed_fit is not None
            if indexed_fit is None:
                indexed_fit = bracketed_tip(aligned, diff, item, positions[j], errors[j], outer_tip=True)
            if indexed_fit is not None:
                fit = indexed_fit
                indexed = True
        if fit is None:
            return None
        angle, spread = fit
        if paired_inner_tips and abs(displacement(angle, positions[j])) > spread:
            return None
        confirmed.append(abs(displacement(angle, positions[j])) <= 2 * errors[j] + spread)
        fitted[j] = angle
        errors[j] += spread
        details.append(dict(index=index, model=positions[j], photo=angle, half_spread=spread))
        if paired_inner_tips:
            details[-1]["method"] = "inner_tip_edges_between_printed_indices"
    if inner_footprint:
        if not indexed or not all(confirmed):
            return None
        details[0]["method"] = "indexed_tip_within_visible_ink"
    # The lower dial must corroborate its model. A same-side upper-dial
    # correction also requires an independently visible printed index.
    wrapped = confirmed == [False, True] and positions[-3] - fitted[-3] >= 9
    correction = abs(displacement(fitted[-3], positions[-3]))
    # Small offsets can make adjacent model bands disjoint at a carry. A
    # visible index and two corroborated face measurements still establish a
    # register range. Keep each fit's measured spread in that intersection.
    corroborated = all(abs(displacement(f["photo"], f["model"])) <=
                       dials[j]["position_error"] + f["half_spread"]
                       for j, f in zip((-3, -2), details))
    # A conflict can implicate the fine dial through its adjacent pointer.
    # Keep the fine reading and its calibrated error exactly as measured.
    # Only the two independently fitted, corroborated pointers can change.
    if fine_in_conflict and not (indexed and corroborated):
        return None
    if between_marks:
        if not indexed or not corroborated:
            return None
        details[0]["method"] = "tip_ink_between_printed_indices"
    accepted = wrapped or (indexed and confirmed[-1] and correction <= 1
                           and (covered or corroborated or correction >= dials[-3]["position_error"]))
    result = feasible_ranges(scales, fitted, errors) if accepted else {"state": "inconsistent"}
    if result["state"] == "inconsistent" and indexed and upper_shaft is not None and all(confirmed):
        # A shaft angle is relative to the calibration ellipse. If it conflicts
        # at this gear ratio, measure the upper tip against its own printed
        # graduations, as we already did for the lower pointer.
        j = len(dials) - 3
        item = profile["dials"][dials[j]["index"]]
        tolerance = dials[j]["position_error"]
        shaft_fit = details[0]
        tip = bracketed_tip(aligned, diff, item, positions[j], tolerance, outer_tip=True)
        if (tip is not None
                and abs(displacement(tip[0], positions[j])) <= tolerance + tip[1]
                and abs(displacement(tip[0], fitted[j])) <= errors[j] + tip[1]):
            fitted[j], spread = tip
            errors[j] = tolerance + spread
            details[0] = dict(shaft_fit, shaft=shaft_fit["photo"], shaft_half_spread=shaft_fit["half_spread"],
                              photo=fitted[j], half_spread=spread, method="tip_between_printed_indices")
            result = feasible_ranges(scales, fitted, errors)
    return register_proof(result, details, scales, fitted, indexed)


def register_proof(result, details, scales, fitted, indexed, prefer_center=True):
    if result["state"] != "bounded" or result.get("wraps_register"):
        return None
    values = {int(edge // 100) * 100 for band in result["intervals"] for edge in band}
    if len(values) != 1 and not indexed:
        return None
    bands = result["intervals"]
    proof = dict(fits=details, bands_ft3=[[str(lo), str(hi)] for lo, hi in bands])
    if indexed:
        if bands[-1][1] - bands[0][0] >= 100:
            return None
    if indexed and (prefer_center or len(bands)==1):
        middle = float((bands[0][0]+bands[-1][1])/2)
        phase = fitted[-2]*scales[-2]/10
        proof["photo_center_ft3"] = phase + round((middle-phase)/scales[-2])*scales[-2]
    if len(values) == 1:
        proof.update(register_ft3=values.pop(), resolution_ft3=100)
    return proof


class PhotoRegister:
    def __init__(self, store, setup):
        self.store = store
        self.setup = setup
        self.reference = lru_cache(maxsize=1)(lambda digest: gray(setup.reference(digest)))

    def fit_original(self, doc, inf, blob, indices):
        """Measure both conflicting pointers on the same calibrated original."""
        profile_state = self.setup.status()
        profile = profile_state["calibration"]
        if (doc.get("unit") != "ft3" or profile_state["revision"] != inf.get("profile")
                or len(profile["dials"]) != len(doc["dials"])
                or hashlib.sha256(blob).hexdigest() != inf["source_sha256"]):
            return None
        positions = [inf["dial_positions"][d["index"]]["position"] for d in doc["dials"]]
        if not all(type(v) in (int, float) and isfinite(v) and 0 <= v < 10 for v in positions):
            return None
        reference = profile["reference_sha256"]
        found = hundreds(profile, self.reference(reference), gray(blob), doc, positions, indices)
        if found:
            return dict(found, reference_sha256=reference)

    def check(self, snap, inf, *, image=None):
        raw = snap.get("_raw_meter_reading") or {}
        c = snap.get("consumption") or {}
        doc = snap.get("format") or {}
        src = c.get("event_observation") or {}
        frame = snap.get("latest") or {}
        if (
            doc.get("unit") != "ft3"
            or raw.get("reason") != "dial_bounds_disagree"
            or raw.get("state") != "inconsistent"
            or c.get("reason") != "consumption_positions_contradict_bounds"
            or c.get("observation_accepted") is not False
            or not src
            or inf.get("event_observation") != src
            or inf.get("state") != "estimated"
            or c.get("segment_id") != snap.get("_publication_segment_id")
            or not c.get("segment_id")
        ):
            return None
        try:
            sha = src["source_sha256"]
            eid = src["event_id"]
            support = c["observation_support"]
            complete = [True] * len(doc["dials"])
            if (
                not isinstance(support, dict)
                or support.get("schema_version") != 1
                or support.get("document_observed") != complete
                or support.get("source_sha256") != sha
                or support.get("pipeline_id") != doc["pipeline_id"]
                or observed_rows(inf) != complete
                or any(
                    row.get("state") != "estimated" or row.get("source_sha256", sha) != sha
                    for row in inf["dial_positions"]
                )
                or type(src.get("event_id")) is not int
                or type(src.get("monotonic_us")) is not int
                or not isinstance(src.get("camera"), str)
                or not src["camera"]
                or not all(
                    x == sha
                    for x in (
                        c["source_sha256"],
                        inf["source_sha256"],
                        raw["source_sha256"],
                        frame["sha256"],
                    )
                )
                or not (eid == snap["_timing_event_id"] == c["event_id"])
                or frame["captured_at"] != src["captured_at"]
                or inf["pipeline_id"] != doc["pipeline_id"]
                or not (validate(doc)[1] == src["format_id"] == raw["format_id"] == c["format_id"])
                or src["context_id"] != c["observation_context"]
                or not src["clock_id"]
            ):
                return None
            try:
                blob = self.store.image(sha) if image is None else image
            except FileNotFoundError:
                from original_dials import saved
                with self.store.connect() as db:
                    evidence = saved(db, sha, src["format_id"], doc["pipeline_id"])
                positions = [inf["dial_positions"][d["index"]]["position"] for d in doc["dials"]]
                if (not evidence or not evidence.get("fits") or evidence["positions"] != positions
                        or evidence["calibration"] != inf.get("profile")
                        or self.setup.status()["revision"] != evidence["calibration"]):
                    return None
                keys = ("bands_ft3", "fits", "reference_sha256", "photo_center_ft3", "register_ft3", "resolution_ft3")
                found = {key: evidence[key] for key in keys if key in evidence}
            else:
                found = self.fit_original(doc, inf, blob, raw["consistency"]["dial_indices"])
            if found:
                return dict(found, source=dict(src))
        except (OSError, ValueError, TypeError, KeyError, IndexError, ArithmeticError):
            return None
