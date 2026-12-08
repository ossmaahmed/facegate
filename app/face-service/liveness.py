"""Blink liveness: a live person blinks, a printed photo or a phone screen does not.

The signal is the mean brightness inside the two eye boxes divided by the brightness of
the skin just below them. When the eyes close the dark iris disappears behind the lid, so
that ratio rises; a blink is a clear rise and a return inside one burst of frames.

This is a heuristic, not an anti-spoofing model. It stops the obvious attack (a photo or a
still screen held up to the camera) and its threshold needs calibrating on the real camera.
"""
import os

# How far above its own baseline the eye/skin ratio has to rise to count as a blink.
DELTA = float(os.environ.get("LIVENESS_DELTA", "0.06"))


def eye_ratio(eye_mean, skin_mean):
    """Brightness of the eyes relative to the skin under them."""
    if not skin_mean or skin_mean <= 0:
        return None
    return float(eye_mean) / float(skin_mean)


def detect_blink(ratios, delta=DELTA):
    """True when the sequence rises clearly above its own baseline and comes back.

    A peak on the first or last frame is not a blink: the burst has to contain both the
    closed eyes and the open ones around them.
    """
    values = [float(r) for r in ratios if r is not None]
    if len(values) < 3:
        return False
    baseline_values = sorted(values)[: max(1, len(values) // 2)]
    baseline = sum(baseline_values) / len(baseline_values)
    peak = max(values)
    if peak - baseline < delta:
        return False
    return 0 < values.index(peak) < len(values) - 1
