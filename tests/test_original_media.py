"""Integration checks using tiny synthetic media, never benchmark videos/models.

Run from APP: python -B -m unittest harbor_video.vendor.test_media
Temporary files default to the shared workbench; PROTOCOL_TEST_TMPDIR can
select an available memory-backed test directory instead of the full local /tmp.
"""
from __future__ import annotations

from fractions import Fraction
import json
import math
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from PIL import Image, PngImagePlugin

from harbor_video.vendor import media
from harbor_video.vendor.media_primitives import command, parse_showinfo, select_interval

APP = Path(__file__).resolve().parents[1]


class FfmpegConfigurationTests(unittest.TestCase):
    def test_explicit_executable_is_respected(self):
        with patch.dict(os.environ, {"FFMPEG": "/explicit/ffmpeg"}):
            with patch("harbor_video.vendor.media.shutil.which",
                       return_value="/resolved/explicit/ffmpeg") as resolve:
                media._configure_ffmpeg()
                self.assertEqual(os.environ["FFMPEG"], "/resolved/explicit/ffmpeg")
                resolve.assert_called_once_with("/explicit/ffmpeg")

    def test_invalid_explicit_executable_fails_without_fallback(self):
        with patch.dict(os.environ, {"FFMPEG": "/missing/ffmpeg"}):
            with patch("harbor_video.vendor.media.shutil.which", return_value=None) as resolve:
                with self.assertRaisesRegex(RuntimeError, "explicitly configured FFMPEG"):
                    media._configure_ffmpeg()
                resolve.assert_called_once_with("/missing/ffmpeg")
                self.assertEqual(os.environ["FFMPEG"], "/missing/ffmpeg")


class MediaErrorHandlingTests(unittest.TestCase):
    def test_operating_system_failures_remain_media_errors(self):
        with patch("harbor_video.vendor.media._configure_ffmpeg", side_effect=OSError("synthetic decoder failure")):
            with self.assertRaises(RuntimeError):
                media.build_index(Path("unused-source"), Path("unused-cache"))
            with self.assertRaises(RuntimeError):
                media.publish_media(Path("unused-dataset"), {}, {}, 0,
                                    Path("unused-public"), Path("unused-private"))


class CausalMediaTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        parent = Path(os.environ.get("PROTOCOL_TEST_TMPDIR", tempfile.gettempdir()))
        parent.mkdir(parents=True, exist_ok=True)
        cls.root = Path(tempfile.mkdtemp(prefix="media-", dir=parent))
        cls.dataset = cls.root / "dataset"
        (cls.dataset / "videos").mkdir(parents=True)
        cls.source = cls.dataset / "videos" / "synthetic.mp4"
        os.environ.setdefault("FFMPEG", media.FFMPEG)
        # Dense initial 10 Hz timestamps followed by irregular frame gaps. The
        # source includes audio and a title to check both are absent publicly.
        command(["-f", "lavfi", "-i", "testsrc2=size=96x64:rate=10:duration=1.2",
                 "-f", "lavfi", "-i", "sine=frequency=440:duration=1.2",
                 "-map", "0:v:0", "-map", "1:a:0",
                 "-vf", "select=not(eq(n\\,3)+eq(n\\,4)+eq(n\\,8))",
                 "-fps_mode", "vfr", "-c:v", "libx264", "-crf", "18",
                 "-pix_fmt", "yuv420p", "-c:a", "aac", "-metadata",
                 "title=PRIVATE_SOURCE_TITLE", cls.source])
        cls.video = {"id": "synthetic", "path": "videos/synthetic.mp4",
                     "duration_s": 1.2, "goal": "Synthetic media transport test"}
        cls.index = media.build_index(cls.source, cls.root / "initial_index.json")

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.root)

    def setUp(self):
        self.run = Path(tempfile.mkdtemp(prefix="run-", dir=self.root))
        self.addCleanup(shutil.rmtree, self.run)

    def coarse(self, cut):
        return {"id": "coarse", "kind": "coarse", "cut_s": cut}

    def fine(self, cut=.8, point=None, name="input.png"):
        point = self.index["pts"][1] if point is None else point
        assets = self.dataset / "assets"
        assets.mkdir(exist_ok=True)
        image = assets / name
        command(["-copyts", "-i", self.source, "-map", "0:v:0", "-an", "-sn", "-dn",
                 "-vf", f"select=eq(pts\\,{point}),showinfo", "-frames:v", "1", image], "info")
        with Image.open(image) as opened:
            pixels = opened.convert("RGB")
            metadata = PngImagePlugin.PngInfo()
            metadata.add_text("private_annotation", "PRIVATE_GOLD_MUST_NOT_PUBLISH")
            pixels.save(image, pnginfo=metadata)
        return {"id": "fine", "kind": "fine", "cut_s": cut,
                "input_image": str(image.relative_to(self.dataset)),
                "frame": {"source_pts": point,
                          "source_s": float((point - self.index["origin_pts"]) * Fraction(self.index["time_base"])),
                          "time_base": self.index["time_base"], "origin_pts": self.index["origin_pts"],
                          "cut_s": cut, "strictly_pre_cut": True, "width": 96, "height": 64}}

    def publish(self, question, start=0, name="observation"):
        return media.publish_media(self.dataset, self.video, question, start,
                                   self.run / name, self.run / "indices")

    def test_index_caches_without_hash_fields_and_detects_source_change(self):
        source = self.run / "source.mp4"
        shutil.copyfile(self.source, source)
        cache = self.run / "index.json"
        first = media.build_index(source, cache)
        self.assertEqual(first["origin_pts"], first["pts"][0])
        self.assertGreater(len(first["pts"]), 4)
        self.assertNotIn("sha256", json.dumps(first))
        self.assertNotIn("hash", json.dumps(first))
        with patch("harbor_video.vendor.media.command", side_effect=AssertionError("cache was decoded again")):
            self.assertEqual(media.build_index(source, cache), first)
        stat = source.stat()
        os.utime(source, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1000000))
        with self.assertRaisesRegex(ValueError, "changed"):
            media.build_index(source, cache)

    def test_fraction_boundaries_remain_strict_at_dense_source_pts(self):
        base = Fraction(self.index["time_base"])
        point = self.index["pts"][2]
        exact = (point - self.index["origin_pts"]) * base
        self.assertEqual(exact, Fraction("0.2"))
        for suffix, cut, includes_point in (
            ("before", math.nextafter(.2, 0), False),
            ("exact", .2, False),
            ("after", math.nextafter(.2, 1), True),
        ):
            result = self.publish(self.coarse(cut), name=suffix)
            expected = select_interval(self.index, 0, cut)
            self.assertEqual(point in expected, includes_point)
            self.assertEqual(result["frame_count"], len(expected))
            self.assertLess(result["source_last_s"], cut)
            self.assertEqual(result["source_first_s"], 0)

    def test_vfr_clip_is_silent_native_sized_and_metadata_free(self):
        result = self.publish(self.coarse(.85), start=.15)
        expected = select_interval(self.index, .15, .85)
        self.assertTrue(any(b - a > self.index["pts"][1] - self.index["pts"][0]
                            for a, b in zip(expected, expected[1:])))
        self.assertEqual(result["frame_count"], len(expected))
        self.assertEqual(result["dimensions"], {"source": [96, 64], "encoded": [96, 64]})
        self.assertFalse(result["audio"])
        self.assertNotIn("current_frame", result)
        clip = self.run / "observation" / result["clip"]
        decoded = command(["-i", clip, "-map", "0:v:0", "-an", "-vf", "showinfo",
                           "-fps_mode", "passthrough", "-f", "null", "-"], "info")
        self.assertEqual(len(parse_showinfo(decoded.stderr)["pts"]), len(expected))
        probe = subprocess.run([os.environ.get("FFMPEG", media.FFMPEG), "-hide_banner", "-i", str(clip)],
                               capture_output=True, text=True)
        self.assertNotIn("Audio:", probe.stderr)
        self.assertNotIn("PRIVATE_SOURCE_TITLE", probe.stderr)
        serialized = json.dumps(result)
        for private in ("source_pts", "input_image", "reference", "frame", str(self.dataset), str(self.source)):
            if private == "frame":
                continue  # frame_count is intentionally public.
            self.assertNotIn(private, serialized)

    def test_fine_preserves_supplied_native_frame_pixels_and_strips_png_metadata(self):
        question = self.fine()
        self.assertNotEqual(question["frame"]["source_pts"], select_interval(self.index, 0, .8)[-1])
        result = self.publish(question)
        self.assertEqual(result["current_frame"], "current.png")
        self.assertEqual(result["current_frame_dimensions"], [96, 64])
        with Image.open(self.dataset / question["input_image"]) as canonical, Image.open(self.run / "observation/current.png") as output:
            self.assertEqual(canonical.convert("RGB").tobytes(), output.tobytes())
            self.assertEqual(output.size, (96, 64))
            self.assertEqual(output.info, {})

    def test_equal_cut_has_no_clip_but_keeps_canonical_fine_frame(self):
        result = self.publish(self.fine(name="repeat.png"), start=.8)
        self.assertIsNone(result["clip"])
        self.assertEqual(result["frame_count"], 0)
        self.assertIsNone(result["source_first_s"])
        self.assertIsNone(result["source_last_s"])
        self.assertIsNone(result["dimensions"])
        self.assertTrue((self.run / "observation/current.png").is_file())
        self.assertFalse((self.run / "observation/delta.mp4").exists())

    def test_prior_task_tail_uses_final_kind_and_exports_remaining_frames(self):
        # The chain coordinator synthesizes this transport-only coarse question;
        # it has no annotation ID, reference, image or legacy level field.
        tail = {"kind": "coarse", "cut_s": self.video["duration_s"]}
        start = .8
        result = self.publish(tail, start=start, name="prior_task_tail")
        expected = select_interval(self.index, start, self.video["duration_s"])
        self.assertTrue(expected)
        self.assertEqual(result["interval_s"], [start, self.video["duration_s"]])
        self.assertEqual(result["frame_count"], len(expected))
        self.assertGreaterEqual(result["source_first_s"], start)
        self.assertLess(result["source_last_s"], self.video["duration_s"])
        self.assertFalse(result["audio"])
        self.assertEqual(result["dimensions"], {"source": [96, 64], "encoded": [96, 64]})
        self.assertNotIn("current_frame", result)
        clip = self.run / "prior_task_tail" / result["clip"]
        self.assertTrue(clip.is_file())
        decoded = command(["-i", clip, "-map", "0:v:0", "-an", "-vf", "showinfo",
                           "-fps_mode", "passthrough", "-f", "null", "-"], "info")
        self.assertEqual(len(parse_showinfo(decoded.stderr)["pts"]), len(expected))
        self.assertFalse((self.run / "prior_task_tail/current.png").exists())

    def test_empty_prior_task_tail_has_no_media_or_frame(self):
        duration = self.video["duration_s"]
        tail = {"kind": "coarse", "cut_s": duration}
        result = self.publish(tail, start=duration, name="empty_prior_task_tail")
        self.assertEqual(result["interval_s"], [duration, duration])
        self.assertEqual(result["frame_count"], 0)
        for field in ("clip", "source_first_s", "source_last_s", "dimensions"):
            self.assertIsNone(result[field])
        self.assertFalse(result["audio"])
        self.assertNotIn("current_frame", result)
        self.assertEqual(list((self.run / "empty_prior_task_tail").iterdir()), [])

    def test_future_and_exact_cut_fine_frames_are_rejected(self):
        for label, cut, point in (("future", .8, self.index["pts"][-1]),
                                  ("atcut", .2, self.index["pts"][2])):
            with self.subTest(label=label):
                question = self.fine(cut=cut, point=point, name=label + ".png")
                with self.assertRaisesRegex(ValueError, "strictly before"):
                    self.publish(question, name=label)

    def test_unknown_frame_pts_and_wrong_pixels_are_rejected(self):
        question = self.fine(name="wrong.png")
        question["frame"]["source_pts"] += 1
        with self.assertRaisesRegex(ValueError, "not a decoded source frame"):
            self.publish(question, name="unknown")
        question["frame"]["source_pts"] -= 1
        image = self.dataset / question["input_image"]
        with Image.open(image) as source:
            changed = source.convert("RGB")
        changed.putpixel((0, 0), (255, 0, 255))
        changed.save(image)
        with self.assertRaisesRegex(ValueError, "pixels differ"):
            self.publish(question, name="wrong")

    def test_outputs_cannot_modify_dataset_or_escape_input_roots(self):
        with self.assertRaisesRegex(ValueError, "outside the read-only dataset"):
            media.publish_media(self.dataset, self.video, self.coarse(.2), 0,
                                self.dataset / "output", self.run / "indices")
        with self.assertRaisesRegex(ValueError, "outside the read-only dataset"):
            media.publish_media(self.dataset, self.video, self.coarse(.2), 0,
                                self.run / "output", self.dataset / "indices")
        question = self.fine(name="escape.png")
        question["input_image"] = "../outside.png"
        with self.assertRaisesRegex(ValueError, "outside the dataset"):
            self.publish(question)


if __name__ == "__main__":
    unittest.main()
