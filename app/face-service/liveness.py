"""Blink liveness: a live person blinks, a printed photo or a phone screen does not.

The signal is the mean brightness inside the two eye boxes divided by the brightness of
the skin just below them. When the eyes close the dark iris disappears behind the lid, so
that ratio rises; a blink is a short rise and a return to normal inside one burst.

This is a heuristic, not an anti-spoofing model. It stops the obvious attack (a photo or a
still screen held up to the camera) and its threshold needs calibrating on the real camera.

A real webcam is not a lab: the face moves, the light drifts, and a few frames of a burst
land on a turned head and come back empty. So the detector compares each moment with the
frames just around it rather than with one fixed number, and it accepts a one to three
frame dip anywhere inside the burst as long as the eyes come back open afterwards.
"""
import os

# How far above its own local baseline the eye/skin ratio has to rise to count as a blink.
# Raising it asks for a more obvious blink (fewer false accepts, more missed blinks);
# lowering it accepts a smaller one (easier on a dim webcam, more chance that noise in
# the eye box counts as a blink). 0.03 is deliberately forgiving: on an ordinary laptop
# camera in ordinary room light a real blink often moves this ratio by only 0.03-0.05.
DELTA = float(os.environ.get("LIVENESS_DELTA", "0.03"))

# A blink is 100-400 ms. A dip longer than this is somebody holding their eyes shut.
# It is a time budget, not a frame count: how many frames that is depends on how fast the
# browser sampled the burst, and a faster burst must not make the rule stricter.
MAX_CLOSED_MS = int(os.environ.get("LIVENESS_MAX_CLOSED_MS", "500"))
# What a burst looked like before the client started telling us its spacing.
DEFAULT_FRAME_MS = 220
# Frames used on each side to work out what "open eyes" means for that moment.
BASELINE_FRAMES = 4
# How far a rise has to clear the frame-to-frame jitter to be believed.
NOISE_FACTOR = 2.5
# Below this the jitter is camera quantisation, not a shaky face.
NOISE_FLOOR = 0.004


def eye_ratio(eye_mean, skin_mean):
    """Brightness of the eyes relative to the skin under them."""
    if not skin_mean or skin_mean <= 0:
        return None
    return float(eye_mean) / float(skin_mean)


def _median(values):
    ordered = sorted(values)
    middle = len(ordered) // 2
    if len(ordered) % 2:
        return ordered[middle]
    return (ordered[middle - 1] + ordered[middle]) / 2.0


def max_closed_frames(frame_ms):
    """How many frames of this burst fit in the "eyes held shut" budget.

    Rounded up on purpose: the rule must never become stricter just because the burst
    got faster. At the old 220 ms spacing this is three frames, exactly as before.
    """
    spacing = float(frame_ms or DEFAULT_FRAME_MS)
    if spacing <= 0:
        spacing = DEFAULT_FRAME_MS
    return max(1, int(-(-MAX_CLOSED_MS // spacing)))


def _dips(values, delta, closed_frames=3):
    """Runs of one to MAX_CLOSED_FRAMES raised frames, tolerating one empty frame.

    Empty frames (no face found in that one) are treated as unknown rather than as
    "eyes open", so a turned head in the middle of a blink does not split it in two.
    """
    present = [v for v in values if v is not None]
    if not present:
        return []
    level = _median(present) + delta * 0.5
    runs = []
    index = 0
    while index < len(values):
        value = values[index]
        if value is not None and value >= level:
            start = index
            end = index
            gap = 0
            while end + 1 < len(values) and (end - start + 1) < closed_frames + 1:
                nxt = values[end + 1]
                if nxt is None and gap == 0:
                    gap = 1
                    end += 1
                    continue
                if nxt is not None and nxt >= level:
                    end += 1
                    continue
                break
            runs.append((start, end))
            index = end + 1
        else:
            index += 1
    return runs


def _neighbours(values, index, step, count):
    """The nearest `count` known ratios walking away from `index`."""
    found = []
    cursor = index + step
    while 0 <= cursor < len(values) and len(found) < count:
        if values[cursor] is not None:
            found.append(values[cursor])
        cursor += step
    return found


def _distinct(values):
    """How many frames differ from the one before them: a frozen burst shows as 1."""
    known = [value for value in values if value is not None]
    if not known:
        return 0
    count = 1
    previous = known[0]
    for value in known[1:]:
        if abs(value - previous) > 1e-5:
            count += 1
        previous = value
    return count


def analyse(ratios, delta=DELTA, frame_ms=DEFAULT_FRAME_MS):
    """What the burst actually showed, whether it was a blink or not.

    The numbers are the point: on a missed blink the caller needs to tell "the eyes
    barely moved" (a threshold or a dark room) from "no face was found at all" (the
    person was out of frame, or the landmarks failed on that lighting). best_rise is the
    largest eye/skin rise measured, needed is what that rise had to clear, and seen says
    how many of the frames had a face in them at all.
    """
    values = [None if r is None else float(r) for r in ratios]
    known = [value for value in values if value is not None]
    closed_frames = max_closed_frames(frame_ms)
    report = {
        "blink": False,
        "frames": len(values),
        "seen": len(known),
        "distinct": _distinct(values),
        "frame_ms": int(frame_ms or DEFAULT_FRAME_MS),
        "max_closed_frames": closed_frames,
        "best_rise": 0.0,
        "needed": round(float(delta), 4),
        "open_ratio": round(_median(known), 4) if known else None,
        "jitter": 0.0,
        "reason": "no_face",
    }
    if len(known) < 4:
        return report
    best = 0.0
    best_needed = float(delta)
    found_dip = False
    for start, end in _dips(values, delta, closed_frames):
        before = _neighbours(values, start, -1, BASELINE_FRAMES)
        after = _neighbours(values, end, 1, BASELINE_FRAMES)
        if not before or not after:
            continue  # no open-eye frame on one side: unproven, not a blink
        open_frames = before + after
        baseline = _median(open_frames)
        peak = max(value for value in values[start:end + 1] if value is not None)
        jitter = _median([abs(value - baseline) for value in open_frames])
        needed = max(delta, NOISE_FACTOR * jitter, NOISE_FLOOR)
        rise = peak - baseline
        found_dip = True
        if rise > best:
            best = rise
            best_needed = needed
        if rise >= needed:
            report.update({
                "blink": True,
                "reason": "blink",
                "best_rise": round(rise, 4),
                "needed": round(needed, 4),
                "jitter": round(jitter, 5),
            })
            return report
    if not found_dip:
        # Nothing even looked like a dip, so report the biggest single step instead of a
        # flat zero: it still separates a still face from a jittery one.
        steps = [
            values[index + 1] - values[index]
            for index in range(len(values) - 1)
            if values[index] is not None and values[index + 1] is not None
        ]
        best = max(steps) if steps else 0.0
        best_needed = max(delta, NOISE_FLOOR)
    report.update({
        "best_rise": round(best, 4),
        "needed": round(best_needed, 4),
        "reason": "too_small" if found_dip else "no_dip",
    })
    return report


def detect_blink(ratios, delta=DELTA, frame_ms=DEFAULT_FRAME_MS):
    """True when the sequence shows a short dip in eye openness that comes back.

    Each candidate dip is judged against the open-eye frames immediately around it, so a
    slow drift in the light, or the person leaning closer, does not hide or fake a blink.
    A dip that runs into the end of the burst is not a blink: the eyes have to open
    again inside the window, which is what a photo or a still screen never does.
    """
    return analyse(ratios, delta, frame_ms)["blink"]
