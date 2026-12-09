"""Head-turn liveness: did this burst show the head turning the way we asked?

A printed photo and a phone screen show a still face: neither can turn. So the page asks
for a random direction, and a burst only counts when it starts with the face looking at
the camera and then turns the requested way inside the same window.

The measurement comes from the five keypoints the detector already returns: the nose tip
projected onto the line between the eyes. Looking straight ahead puts it in the middle;
turning moves it toward one eye, and the offset is proportional to the tangent of the yaw
(1.4 x tan(yaw) for an ordinary face), so a quarter turn of the head is a big number and a
5 degree wobble is a small one. Everything is measured inside one burst, so the shape of
the face, the distance to the camera and the lens cancel out.

What counts is the change inside the burst, not the position: a face that starts a little
off-centre, or a photo held at an angle and never moved, is not a head that turned.
"""
import math
import os

# What a burst looked like before the client started telling us its spacing.
DEFAULT_FRAME_MS = 92
# How far off centre the nose has to travel, in units of the eye gap: 0 is centred, 1 is
# the nose level with an eye. Half the eye gap is roughly a 20-25 degree turn.
TURN_THRESHOLD = float(os.environ.get("TURN_THRESHOLD", "0.5"))
# A frame this close to centre counts as "looking at the camera".
TURN_CENTRE = float(os.environ.get("TURN_CENTRE", "0.25"))
# How many frames have to show the turn, so one noisy frame cannot carry a burst.
TURN_FRAMES = int(os.environ.get("TURN_FRAMES", "2"))


def _distinct(values):
    """How many frames differ from the one before them: a frozen burst shows as 1."""
    known = [value for value in values if value is not None]
    if not known:
        return 0
    count = 1
    previous = known[0]
    for value in known[1:]:
        if abs(value - previous) > 1e-4:
            count += 1
        previous = value
    return count


def _median(values):
    ordered = sorted(values)
    middle = len(ordered) // 2
    if len(ordered) % 2:
        return ordered[middle]
    return (ordered[middle - 1] + ordered[middle]) / 2.0


def offset_from_kps(kps):
    """Where the nose sits along the eye line: 0 is centred, positive is their own right.

    kps is the detector's five keypoints in image coordinates: left eye, right eye, nose,
    then the two mouth corners. The projection is scale free, so how far away the face is
    and how big it is in pixels both drop out. None when there is nothing to measure.
    """
    try:
        points = [[float(point[0]), float(point[1])] for point in kps]
    except (TypeError, ValueError, IndexError):
        return None
    if len(points) < 3:
        return None
    (left_x, left_y), (right_x, right_y), (nose_x, nose_y) = points[0], points[1], points[2]
    axis_x, axis_y = right_x - left_x, right_y - left_y
    span = axis_x * axis_x + axis_y * axis_y
    if span <= 0:
        return None
    where = ((nose_x - left_x) * axis_x + (nose_y - left_y) * axis_y) / span
    if not math.isfinite(where):
        return None
    return (0.5 - where) * 2.0


def judge(turns, direction, threshold=TURN_THRESHOLD, centre=TURN_CENTRE,
          needed=TURN_FRAMES, frame_ms=DEFAULT_FRAME_MS):
    """What the burst showed, whether it passed or not.

    turns is one measurement per frame: positive means the person turned to their own
    right, None means no face in that frame.

    The turn is the movement inside the burst, measured from the frames it opened with to
    the frames after them. span is how much the measurement moved at all: it separates a
    head that barely moved from a measurement that never moved, which are different
    faults and want different fixes.
    """
    sign = -1.0 if direction == "left" else 1.0
    values = [None if turn is None else float(turn) for turn in turns]
    known = [value for value in values if value is not None]
    report = {
        "turn": False,
        "direction": direction,
        "frames": len(values),
        "seen": len(known),
        "distinct": _distinct(values),
        "frame_ms": int(frame_ms or DEFAULT_FRAME_MS),
        "best_turn": 0.0,
        "needed": round(float(threshold), 3),
        "other_way": 0.0,
        "base": 0.0,
        "span": 0.0,
        "reason": "no_face",
    }
    if not known:
        return report
    if len(known) < 4:
        report["reason"] = "too_few_frames"
        return report

    report["span"] = round(max(known) - min(known), 3)
    if report["span"] < 0.01:
        # The number did not move at all while the face was found in every frame. Nothing
        # here can be judged, and saying "did not turn" would be a lie about what happened.
        report["reason"] = "frozen"
        return report

    start = next(index for index, value in enumerate(values) if value is not None)
    base = _median(known[:3])
    report["base"] = round(base, 3)
    after = [value for value in values[start + 1:] if value is not None]
    best = max((sign * (value - base) for value in after), default=0.0)
    other = max((-(sign * (value - base)) for value in after), default=0.0)
    report["best_turn"] = round(best, 3) + 0.0
    report["other_way"] = round(other, 3) + 0.0
    if best >= threshold and sum(1 for value in after if sign * (value - base) >= threshold) >= needed:
        report.update(turn=True, reason="turned")
        return report
    if other >= threshold:
        # A strong turn, but the wrong way: the instruction and the measurement disagree.
        report["reason"] = "wrong_way"
        return report
    if abs(base) > centre:
        # It was already turned when the window opened, and it stayed there. That is a
        # photo held at an angle, not a person turning on request.
        report["reason"] = "not_facing"
        return report
    report["reason"] = "not_turned"
    return report
