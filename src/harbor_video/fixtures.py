"""Tiny synthetic gated release for offline protocol checks; never benchmark data."""
from __future__ import annotations

from fractions import Fraction
import hashlib
from pathlib import Path
import shutil
import subprocess
import tempfile
from uuid import NAMESPACE_URL, uuid5

from .vendor import controller as c
from .vendor.media import build_index
from .vendor.media_primitives import command, ffmpeg


def create_fixture(out: Path) -> Path:
    """Create one domain with five real, silent, 5-second 64x48 videos.

    Each video has coarse -> eligible fine -> omitted fine -> coarse. Synthetic
    checkers can return present for operation_001 and absent for operation_002.
    A real decoded pre-cut input image is supplied, so strict-PTS media export is
    exercised. No provider, native CLI, authentication or original data is used.
    """
    out = Path(out).resolve()
    if out.exists():
        raise FileExistsError(out)
    out.mkdir(parents=True)
    (out / "videos").mkdir()
    (out / "annotations/synthetic").mkdir(parents=True)
    (out / "assets").mkdir()
    first = out / "videos/synthetic_01.mp4"
    subprocess.run([ffmpeg(), "-hide_banner", "-loglevel", "error", "-nostdin",
                    "-f", "lavfi", "-i", "testsrc2=size=64x48:rate=2:duration=5",
                    "-an", "-c:v", "libx264", "-threads", "1", "-pix_fmt", "yuv420p",
                    str(first)], check=True, capture_output=True)
    with tempfile.TemporaryDirectory(prefix="harbor-fixture-index-") as temporary:
        index = build_index(first, Path(temporary) / "index.json")
    source_pts = index["pts"][1]
    frame = {"source_pts": source_pts, "source_s": float((source_pts - index["origin_pts"]) * Fraction(index["time_base"])),
             "time_base": index["time_base"], "origin_pts": index["origin_pts"],
             "strictly_pre_cut": True, "width": 64, "height": 48}
    picture = out / "assets/input.png"
    command(["-copyts", "-i", first, "-map", "0:v:0", "-an", "-sn", "-dn",
             "-vf", f"select=eq(pts\\,{source_pts})", "-frames:v", "1", picture])
    shutil.copyfile(picture, out / "assets/reference.png")
    videos, operations = [], []
    for number in range(1, 6):
        video_id = f"synthetic_{number:02d}"
        path = f"videos/{video_id}.mp4"
        if number > 1:
            shutil.copyfile(first, out / path)
        identities = [str(uuid5(NAMESPACE_URL, f"harbor-video-fixture/{video_id}/{slot}")) for slot in range(4)]
        questions = []
        for slot, (kind, cut) in enumerate((("coarse", 1), ("fine", 2), ("fine", 3), ("coarse", 4))):
            question = {"id": identities[slot], "kind": kind, "cut_s": cut,
                        "question": "Mark where to place the tool." if kind == "fine" else "What should I do next?",
                        "reference_answer": "Place the tool on the left.",
                        "rubric" if kind == "coarse" else "criteria": [
                            {"criterion_id": "placement", "statement": "Place the tool on the left.", "weight": 1}]}
            if kind == "fine":
                question.update(input_image="assets/input.png", reference_image="assets/reference.png", frame=dict(frame))
                operations.append({"fine_id": identities[slot], "coarse_id": identities[0],
                                   "operation": "Place the tool." if slot == 1 else "Tighten the screw.",
                                   "video_id": video_id, "domain": "synthetic"})
            questions.append(question)
        video = {"id": video_id, "domain": "synthetic", "goal": "Assemble the synthetic fixture.",
                 "duration_s": 5, "path": path}
        c.put(out / f"annotations/synthetic/{video_id}.json", {"video": video, "items": questions}, exclusive=True)
        videos.append({"video_id": video_id, "domain": "synthetic"})
    c.put(out / "operation_map.json", {"schema": "coarse_fine_operations_v1",
                                      "dataset_version": {"fixture": "1"}, "entries": operations}, exclusive=True)
    c.put(out / "manifest.json", {"format_version": 2, "question_scoring": "operation_gated", "videos": videos,
                                "fine_question_routing": {"policy": "parent_operation_present", "omitted_score": 0,
                                                          "mapping_file": "operation_map.json"}}, exclusive=True)
    c.put(out / "SYNTHETIC_FIXTURE.json", {
        "schema": "harbor_video_synthetic_fixture_v1",
        "generator": "harbor_video.fixtures.create_fixture",
        "manifest_sha256": hashlib.sha256((out / "manifest.json").read_bytes()).hexdigest(),
    }, exclusive=True)
    return out
