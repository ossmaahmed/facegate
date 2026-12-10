"""Frame choice and enrolment quality: the parts of /verify and /enroll that do not need
the face model, so they can be tested with plain images."""
import os
import unittest
from types import SimpleNamespace

import cv2
import numpy as np

import main


def jpeg(image) -> bytes:
    ok, buf = cv2.imencode(".jpg", image, [int(cv2.IMWRITE_JPEG_QUALITY), 92])
    assert ok
    return buf.tobytes()


def sharp_image(seed: int = 1, size: int = 240):
    rng = np.random.default_rng(seed)
    return rng.integers(0, 255, (size, size, 3), dtype=np.uint8)


def blurred(image):
    return cv2.GaussianBlur(image, (0, 0), 4)


def face(height, score=0.9, x=0.0):
    return SimpleNamespace(bbox=np.array([x, 0.0, x + height * 0.8, height], dtype=np.float32),
                           det_score=score)


class SharpnessTests(unittest.TestCase):
    def test_a_blurred_frame_scores_lower_than_a_sharp_one(self):
        image = sharp_image()
        self.assertGreater(main.sharpness(jpeg(image)), main.sharpness(jpeg(blurred(image))))

    def test_something_that_is_not_an_image_is_zero(self):
        self.assertEqual(main.sharpness(b"not an image"), 0.0)


class SelectFrameTests(unittest.TestCase):
    def test_the_sharpest_frame_is_chosen_and_its_neighbours_come_with_it(self):
        burst = [jpeg(blurred(sharp_image(i))) for i in range(5)]
        burst[3] = jpeg(sharp_image(3))
        picked = main.select_frames(burst, keep=3)
        self.assertEqual(picked[0], 3)
        self.assertEqual(sorted(picked), [2, 3, 4])

    def test_the_sharpest_frame_at_the_end_still_gets_two_frames(self):
        burst = [jpeg(blurred(sharp_image(i))) for i in range(4)]
        burst[0] = jpeg(sharp_image(0))
        self.assertEqual(sorted(main.select_frames(burst, keep=3)), [0, 1, 2])

    def test_a_short_burst_is_taken_whole(self):
        burst = [jpeg(sharp_image(i)) for i in range(2)]
        self.assertEqual(sorted(main.select_frames(burst, keep=3)), [0, 1])
        self.assertEqual(main.select_frames([jpeg(sharp_image())], keep=3), [0])

    def test_no_frames_is_no_work(self):
        self.assertEqual(main.select_frames([]), [])


class BestMatchTests(unittest.TestCase):
    def setUp(self):
        self.matrix = np.eye(3, dtype=np.float32)

    def test_the_best_frame_decides(self):
        # Frame 0 embeds to nobody (a blurred frame the detector could not read),
        # frame 1 embeds to person 2 with a score over the line.
        frames = [b"zero", b"one", b"two"]

        def embed(frame):
            if frame == b"zero":
                return None
            if frame == b"one":
                return np.array([0.1, 0.2, 0.97], dtype=np.float32)
            return np.array([0.97, 0.1, 0.2], dtype=np.float32)

        score, row, index = main.best_match(frames, [0, 1], embed, self.matrix)
        self.assertAlmostEqual(score, 0.97, places=5)
        self.assertEqual((row, index), (2, 1))

    def test_a_weak_burst_keeps_its_weak_score(self):
        frames = [b"one"]

        def embed(frame):
            return np.array([0.2, 0.3, 0.4], dtype=np.float32)

        score, row, index = main.best_match(frames, [0], embed, self.matrix)
        self.assertLess(score, main.MATCH_THRESHOLD)
        self.assertEqual(row, 2)
        self.assertEqual(index, 0)


class EnrolmentQualityTests(unittest.TestCase):
    def test_a_photo_with_no_face_is_refused(self):
        self.assertEqual(main.enrolment_problem([]), "no_face")

    def test_a_face_too_small_in_the_frame_is_refused(self):
        self.assertEqual(main.enrolment_problem([face(60)]), "too_small")

    def test_a_second_person_close_to_the_camera_is_refused(self):
        self.assertEqual(main.enrolment_problem([face(200, x=0.0), face(180, x=300.0)]), "many_faces")

    def test_a_face_in_the_background_does_not_block_the_photo(self):
        self.assertEqual(main.enrolment_problem([face(200, x=0.0), face(40, x=400.0)]), "")

    def test_a_face_the_detector_is_not_sure_about_is_refused(self):
        self.assertEqual(main.enrolment_problem([face(200, score=0.3)]), "unclear")

    def test_a_clear_face_is_accepted(self):
        self.assertEqual(main.enrolment_problem([face(200)]), "")


class EnrolmentSharpnessTests(unittest.TestCase):
    def test_a_blurred_face_falls_below_the_enrolment_floor(self):
        image = sharp_image(7, 400)
        bbox = np.array([100, 80, 300, 320], dtype=np.float32)
        crop = main._face_crop(image, bbox)
        sharp = main._detail(cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY))
        soft = main._detail(cv2.cvtColor(blurred(crop), cv2.COLOR_BGR2GRAY))
        self.assertGreater(sharp, main.ENROLL_MIN_SHARPNESS)
        self.assertLess(soft, main.ENROLL_MIN_SHARPNESS)


if __name__ == "__main__":
    unittest.main()
