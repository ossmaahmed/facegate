"""Head-turn liveness: did this burst show the head turning the way we asked?

A printed photo and a phone screen show a still face: neither can turn. So the page asks
for a random direction, and a burst only counts when it starts with the face looking at
the camera and then turns the requested way inside the same window.

The measurement comes from the five keypoints the detector already returns: the nose tip
projected onto the line between the eyes. Looking straight ahead puts it in the middle;
turning moves it toward one eye. Everything is measured inside one burst, so the shape of
the face, the distance to the camera and the lens cancel out.
"""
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


def judge(turns, direction, threshold=TURN_THRESHOLD, centre=TURN_CENTRE,
          needed=TURN_FRAMES, frame_ms=DEFAULT_FRAME_MS):
    """What the burst showed, whether it passed or not.

    turns is one measurement per frame: positive means the person turned to their own
    right, None means no face in that frame. The numbers in the report are the point: on
    a refused attempt they separate "the head did not move" from "the head moved the
    other way" (which would mean the direction is wired backwards) and from "no face".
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
        "reason": "no_face",
    }
    if not known:
        return report
    if len(known) < 4:
        report["reason"] = "too_few_frames"
        return report

    facing = [index for index, value in enumerate(values) if value is not None and abs(value) <= centre]
    if not facing:
        # The head was already turned when the window opened. That is a photo held at an
        # angle, not a person turning on request.
        report["best_turn"] = round(max(sign * value for value in known), 3) + 0.0
        report["other_way"] = round(max(-sign * value for value in known), 3) + 0.0
        report["reason"] = "not_facing"
        return report

    start = facing[0]
    after = [sign * values[index] for index in range(start + 1, len(values)) if values[index] is not None]
    best = max(after, default=0.0)
    other = max((-value for value in after), default=0.0)
    report["best_turn"] = round(best, 3) + 0.0
    report["other_way"] = round(other, 3) + 0.0
    if best >= threshold and sum(1 for value in after if value >= threshold) >= needed:
        report.update(turn=True, reason="turned")
        return report
    if other >= threshold:
        # A strong turn, but the wrong way: the instruction and the measurement disagree.
        report["reason"] = "wrong_way"
        return report
    report["reason"] = "not_turned"
    return report
