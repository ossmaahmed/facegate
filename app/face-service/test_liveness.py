"""Tests for the head-turn judge. Standard library only: run from face-service/ with

    python3 -m unittest test_liveness

A measurement is one number per frame: how far the nose sits off the middle of the eye
line, positive when the person turned to their own right. Zero is looking at the camera.
"""
import importlib
import os
import unittest

import liveness


# Looking at the camera, then turning to the person's own right inside the same window.
TURN_RIGHT = [0.0, 0.02, 0.05, 0.3, 0.55, 0.7, 0.75, 0.8, 0.7, 0.6, 0.5, 0.4, 0.3, 0.2, 0.1, 0.05]
# The same motion the other way.
TURN_LEFT = [-value for value in TURN_RIGHT]
# A person standing still, jittering by a few thousandths.
STILL = [0.01, -0.02, 0.03, 0.0, -0.01, 0.02, 0.0, 0.01, -0.02, 0.01, 0.0, 0.02, -0.01, 0.0, 0.01, -0.02]


class TurnTests(unittest.TestCase):
    def test_turning_the_way_that_was_asked_passes(self):
        self.assertTrue(liveness.judge(TURN_RIGHT, "right")["turn"])
        self.assertTrue(liveness.judge(TURN_LEFT, "left")["turn"])

    def test_turning_the_other_way_does_not_pass_and_says_so(self):
        report = liveness.judge(TURN_RIGHT, "left")
        self.assertFalse(report["turn"])
        self.assertEqual(report["reason"], "wrong_way")
        self.assertGreaterEqual(report["other_way"], liveness.TURN_THRESHOLD)

    def test_standing_still_does_not_pass(self):
        report = liveness.judge(STILL, "right")
        self.assertFalse(report["turn"])
        self.assertEqual(report["reason"], "not_turned")

    def test_a_photo_held_at_an_angle_never_faces_the_camera(self):
        """The head is already turned when the window opens: nobody turned it on request."""
        held = [0.62, 0.63, 0.61, 0.64, 0.62, 0.63, 0.62, 0.61, 0.63, 0.62, 0.61, 0.62, 0.63, 0.62, 0.61, 0.62]
        report = liveness.judge(held, "right")
        self.assertFalse(report["turn"])
        self.assertEqual(report["reason"], "not_facing")

    def test_no_face_at_all(self):
        report = liveness.judge([None] * 16, "right")
        self.assertFalse(report["turn"])
        self.assertEqual(report["reason"], "no_face")
        self.assertEqual(report["seen"], 0)

    def test_a_burst_with_hardly_any_face_is_not_judged(self):
        report = liveness.judge([None, 0.0, None, 0.7, None, None, None, None], "right")
        self.assertEqual(report["reason"], "too_few_frames")

    def test_one_noisy_frame_cannot_carry_the_burst(self):
        one_spike = [0.0, 0.01, 0.0, 0.8, 0.01, 0.0, 0.02, 0.0, 0.01, 0.0, 0.02, 0.01, 0.0, 0.01, 0.0, 0.02]
        report = liveness.judge(one_spike, "right")
        self.assertFalse(report["turn"])
        self.assertEqual(report["reason"], "not_turned")

    def test_a_missing_frame_inside_the_turn_does_not_hide_it(self):
        frames = list(TURN_RIGHT)
        frames[6] = None
        self.assertTrue(liveness.judge(frames, "right")["turn"])

    def test_the_report_carries_the_numbers_behind_a_refusal(self):
        report = liveness.judge(STILL, "right", frame_ms=92)
        self.assertEqual(report["frame_ms"], 92)
        self.assertEqual(report["needed"], liveness.TURN_THRESHOLD)
        self.assertEqual(report["frames"], len(STILL))
        self.assertEqual(report["seen"], len(STILL))
        self.assertLess(report["best_turn"], liveness.TURN_THRESHOLD)

    def test_a_frozen_burst_shows_up_as_one_distinct_frame(self):
        self.assertEqual(liveness.judge([0.01] * 16, "right")["distinct"], 1)
        self.assertGreater(liveness.judge(STILL, "right")["distinct"], 1)

    def test_a_stricter_threshold_refuses_a_small_turn(self):
        gentle = [0.0, 0.02, 0.1, 0.25, 0.3, 0.32, 0.3, 0.28, 0.25, 0.2, 0.15, 0.1, 0.05, 0.02, 0.0, 0.0]
        self.assertTrue(liveness.judge(gentle, "right", threshold=0.25)["turn"])
        self.assertFalse(liveness.judge(gentle, "right", threshold=0.5)["turn"])

    def test_the_threshold_comes_from_the_environment(self):
        os.environ["TURN_THRESHOLD"] = "0.9"
        try:
            reloaded = importlib.reload(liveness)
            self.assertEqual(reloaded.TURN_THRESHOLD, 0.9)
            self.assertFalse(reloaded.judge(TURN_RIGHT, "right")["turn"])
        finally:
            del os.environ["TURN_THRESHOLD"]
            importlib.reload(liveness)


if __name__ == "__main__":
    unittest.main()
