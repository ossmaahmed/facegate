"""Tests for the blink detector. Standard library only: run from face-service/ with

    python3 -m unittest test_liveness

The ratios here are eye brightness over skin brightness: open eyes sit around 0.90-0.95,
a blink pushes the ratio up for one to three frames.
"""
import importlib
import os
import unittest

import liveness


OPEN = [0.93, 0.94, 0.92, 0.93, 0.95, 0.93, 0.94, 0.92, 0.93, 0.94, 0.93, 0.92]


def with_dip(dip, at=5):
    values = list(OPEN)
    values[at:at + len(dip)] = dip
    return values


class EyeRatioTests(unittest.TestCase):
    def test_ratio_is_eyes_over_skin(self):
        self.assertAlmostEqual(liveness.eye_ratio(90, 100), 0.9)

    def test_no_skin_reading_is_not_a_ratio(self):
        self.assertIsNone(liveness.eye_ratio(90, 0))
        self.assertIsNone(liveness.eye_ratio(90, None))


class DetectBlinkTests(unittest.TestCase):
    def test_open_eyes_all_the_way_through_is_not_a_blink(self):
        self.assertFalse(liveness.detect_blink(OPEN))

    def test_a_single_closed_frame_is_a_blink(self):
        self.assertTrue(liveness.detect_blink(with_dip([1.02])))

    def test_a_small_dip_still_counts_at_the_default_delta(self):
        """A dim webcam in ordinary room light moves this ratio by very little."""
        self.assertTrue(liveness.detect_blink(with_dip([0.975])))

    def test_two_closed_frames_are_a_blink(self):
        self.assertTrue(liveness.detect_blink(with_dip([1.01, 1.02])))

    def test_a_dip_with_no_open_frame_after_it_is_not_a_blink(self):
        """Eyes shut when the window ends proves nothing: a photo can do that too."""
        values = list(OPEN[:6]) + [1.02, 1.02, 1.02]
        self.assertFalse(liveness.detect_blink(values))

    def test_a_dip_on_the_first_frame_is_not_a_blink(self):
        self.assertFalse(liveness.detect_blink([1.02, 0.93, 0.94, 0.92, 0.93, 0.94]))

    def test_eyes_held_shut_across_the_whole_window_is_not_a_blink(self):
        self.assertFalse(liveness.detect_blink([1.02, 1.02, 1.02, 1.02, 0.93, 0.94]))

    def test_a_flat_photo_is_not_a_blink(self):
        self.assertFalse(liveness.detect_blink([0.93] * 14))

    def test_camera_noise_is_not_a_blink(self):
        noisy = [0.930, 0.936, 0.929, 0.934, 0.928, 0.935, 0.931, 0.937, 0.930, 0.934]
        self.assertFalse(liveness.detect_blink(noisy))

    def test_a_missing_frame_inside_the_blink_does_not_hide_it(self):
        """A turned head loses a frame; the blink either side of it is still a blink."""
        self.assertTrue(liveness.detect_blink(with_dip([1.01, None, 1.02])))

    def test_the_baseline_follows_a_drifting_light(self):
        """Leaning closer lifts every ratio; a blink on top of that is still a blink."""
        drifted = [round(value + 0.06, 3) for value in OPEN]
        drifted[5] = round(drifted[5] + 0.045, 3)
        self.assertTrue(liveness.detect_blink(drifted))
        self.assertFalse(liveness.detect_blink([round(value + 0.06, 3) for value in OPEN]))

    def test_too_few_frames_to_judge(self):
        self.assertFalse(liveness.detect_blink([0.9, 1.2]))
        self.assertFalse(liveness.detect_blink([None, None, None, None]))

    def test_a_stricter_delta_ignores_a_small_dip(self):
        self.assertFalse(liveness.detect_blink(with_dip([0.975]), delta=0.09))

    def test_a_looser_delta_accepts_a_smaller_one(self):
        self.assertTrue(liveness.detect_blink(with_dip([0.955]), delta=0.02))
        self.assertFalse(liveness.detect_blink(with_dip([0.955]), delta=0.06))


class AnalyseTests(unittest.TestCase):
    """A miss has to say what was measured, not only that nothing was seen."""

    def test_a_blink_reports_the_rise_it_found(self):
        report = liveness.analyse(with_dip([1.02]))
        self.assertTrue(report["blink"])
        self.assertEqual(report["reason"], "blink")
        self.assertGreaterEqual(report["best_rise"], report["needed"])
        self.assertEqual(report["frames"], len(OPEN))
        self.assertEqual(report["seen"], len(OPEN))

    def test_a_still_face_reports_no_dip(self):
        flat = [0.93, 0.93, 0.94, 0.93, 0.93, 0.93, 0.94, 0.93, 0.93, 0.93, 0.94, 0.93]
        report = liveness.analyse(flat)
        self.assertFalse(report["blink"])
        self.assertEqual(report["reason"], "no_dip")
        self.assertLess(report["best_rise"], report["needed"])

    def test_a_dip_that_is_too_small_reports_the_gap(self):
        report = liveness.analyse(with_dip([0.95]))
        self.assertFalse(report["blink"])
        self.assertEqual(report["reason"], "too_small")
        self.assertLess(report["best_rise"], report["needed"])
        self.assertAlmostEqual(report["needed"], 0.03, places=2)

    def test_a_burst_with_no_face_in_it_says_so(self):
        report = liveness.analyse([None, None, None, None])
        self.assertFalse(report["blink"])
        self.assertEqual(report["reason"], "no_face")
        self.assertEqual(report["seen"], 0)
        self.assertIsNone(report["open_ratio"])


class BurstTimingTests(unittest.TestCase):
    """A faster burst must not be judged more strictly than a slow one.

    The numbers are the ones the real camera reports: open eyes around 0.64, a blink
    lifting the ratio by about 0.04.
    """

    OPEN_EYES = 0.64
    CLOSED = 0.68

    def burst(self, closed_frames, before=5, after=5):
        return [self.OPEN_EYES] * before + [self.CLOSED] * closed_frames + [self.OPEN_EYES] * after

    def test_the_shut_eye_limit_is_time_not_a_frame_count(self):
        self.assertEqual(liveness.max_closed_frames(220), 3)
        self.assertGreaterEqual(liveness.max_closed_frames(75), 6)

    def test_a_half_second_blink_passes_at_the_fast_spacing(self):
        """Six frames at 75 ms is 450 ms of closure: a normal blink, not held eyes."""
        self.assertTrue(liveness.detect_blink(self.burst(6), frame_ms=75))
        self.assertTrue(liveness.detect_blink(self.burst(6), frame_ms=100))

    def test_eyes_still_shut_when_the_burst_ends_are_refused(self):
        self.assertFalse(liveness.detect_blink([self.OPEN_EYES] * 8 + [self.CLOSED] * 8, frame_ms=75))

    def test_the_report_carries_the_spacing_and_the_frame_budget(self):
        report = liveness.analyse(self.burst(2, before=6, after=8), frame_ms=75)
        self.assertTrue(report["blink"])
        self.assertEqual(report["frame_ms"], 75)
        self.assertEqual(report["max_closed_frames"], liveness.max_closed_frames(75))

    def test_a_frozen_burst_shows_up_as_one_distinct_frame(self):
        self.assertEqual(liveness.analyse([self.OPEN_EYES] * 16)["distinct"], 1)
        moving = [value + (0.002 if index % 2 else 0.0) for index, value in enumerate([self.OPEN_EYES] * 16)]
        self.assertGreater(liveness.analyse(moving)["distinct"], 1)

    def test_jitter_keeps_five_decimals(self):
        """A still face jitters by a few hundred-thousandths; four decimals hid it."""
        quiet = [0.64000, 0.64003, 0.63998, 0.64001, 0.64002, 0.63999]
        report = liveness.analyse(quiet + [self.CLOSED] * 2 + quiet, frame_ms=75)
        self.assertTrue(report["blink"])
        self.assertGreater(report["jitter"], 0)
        self.assertLess(report["jitter"], 0.00005)


class EnvironmentTests(unittest.TestCase):
    def test_the_delta_comes_from_the_environment(self):
        os.environ["LIVENESS_DELTA"] = "0.11"
        try:
            reloaded = importlib.reload(liveness)
            self.assertEqual(reloaded.DELTA, 0.11)
        finally:
            del os.environ["LIVENESS_DELTA"]
            importlib.reload(liveness)

    def test_the_default_is_more_forgiving_than_the_old_hard_coded_value(self):
        self.assertLess(liveness.DELTA, 0.06)


if __name__ == "__main__":
    unittest.main()
