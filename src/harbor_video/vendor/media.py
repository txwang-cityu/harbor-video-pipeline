"""Provider-neutral causal media transport; all indices stay on the controller host.

The source dataset is read-only. This module reuses the legacy harness's integer
PTS decoder and verified clip exporter without its annotation or SHA contracts.
"""
from __future__ import annotations

from contextlib import contextmanager
from fractions import Fraction
from functools import wraps
import fcntl
import json
import math
import os
from pathlib import Path
import shutil
import tempfile

from PIL import Image

from .media_primitives import write, command, export_clip, parse_dimensions, parse_showinfo, seconds, select_interval

FFMPEG = "ffmpeg"


def _configure_ffmpeg():
    explicit = os.environ.get("FFMPEG")
    if explicit is not None:
        executable = shutil.which(explicit)
        if executable is None:
            raise RuntimeError("The explicitly configured FFMPEG executable is unavailable")
    else:
        executable = shutil.which("ffmpeg") or shutil.which(FFMPEG)
        if executable is None:
            raise RuntimeError("No ffmpeg executable is available on PATH or at the benchmark fallback")
    # The reused exporter resolves FFMPEG at each invocation. Both its index and
    # export commands must use the same declared executable.
    os.environ["FFMPEG"] = executable


def _number(value, name):
    if type(value) not in (int, float) or not math.isfinite(value):
        raise ValueError(name + " must be a finite number")
    return value


def _source_stat(source):
    stat = source.stat()
    return {"path": str(source), "size": stat.st_size, "mtime_ns": stat.st_mtime_ns,
            "device": stat.st_dev, "inode": stat.st_ino}


@contextmanager
def _locked(path):
    with path.open("a") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(stream, fcntl.LOCK_UN)


def _validate_index(value):
    if not isinstance(value, dict):
        raise ValueError("Invalid source PTS index")
    try:
        base = Fraction(value["time_base"])
        pts = value["pts"]
        valid = (base > 0 and isinstance(pts, list) and bool(pts)
                 and all(type(point) is int for point in pts)
                 and pts == sorted(set(pts))
                 and type(value["origin_pts"]) is int and value["origin_pts"] == pts[0])
    except (KeyError, TypeError, ValueError, ZeroDivisionError):
        valid = False
    if not valid:
        raise ValueError("Invalid source PTS index")
    return value


def _media_errors(function):
    @wraps(function)
    def guarded(*args, **kwargs):
        try:
            return function(*args, **kwargs)
        except OSError as error:
            raise RuntimeError("Unable to read or write benchmark media") from error
    return guarded


@_media_errors
def build_index(source: Path, cache_path: Path) -> dict:
    """Index every decoded source PTS once, guarding cache reuse by file stat.

    The cache has no content hashes and belongs exclusively to the host. A
    source/stat mismatch is an error; an existing cache is never silently replaced.
    """
    _configure_ffmpeg()
    source, cache_path = Path(source).resolve(), Path(cache_path).resolve()
    if not source.is_file():
        raise ValueError("Source video is unavailable")
    if source == cache_path:
        raise ValueError("Source video and index cache must be separate files")
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    with _locked(cache_path.with_name(cache_path.name + ".lock")):
        identity = _source_stat(source)
        if cache_path.exists():
            value = _validate_index(json.loads(cache_path.read_text(encoding="utf-8")))
            if value.get("source_stat") != identity:
                raise ValueError("Source video changed since the cached PTS index was built")
            return value
        result = command(["-copyts", "-i", source, "-map", "0:v:0", "-an", "-sn", "-dn",
                          "-vf", "showinfo", "-fps_mode", "passthrough", "-f", "null", "-"], "info")
        value = parse_showinfo(result.stderr)
        value["origin_pts"] = value["pts"][0]
        value["source_stat"] = identity
        _validate_index(value)
        if _source_stat(source) != identity:
            raise RuntimeError("Source video changed while its PTS index was being built")
        write(cache_path, value)
        return value


def _dataset_file(dataset, relative, name):
    if not isinstance(relative, str) or not relative or Path(relative).is_absolute():
        raise ValueError(name + " must be a dataset-relative file")
    path = (dataset / relative).resolve()
    if not path.is_relative_to(dataset) or not path.is_file():
        raise ValueError(name + " is missing or outside the dataset")
    return path


def _private_output(dataset, path, name):
    path = Path(path).resolve()
    if path.is_relative_to(dataset):
        raise ValueError(name + " must be outside the read-only dataset")
    return path


def _native_input(dataset, question, source, index, cut, destination, temporary_parent):
    frame = question.get("frame")
    if not isinstance(frame, dict) or type(frame.get("source_pts")) is not int:
        raise ValueError("Fine question needs its canonical input frame PTS")
    point = frame["source_pts"]
    if point not in index["pts"]:
        raise ValueError("Canonical input frame PTS is not a decoded source frame")
    base = Fraction(index["time_base"])
    source_time = (point - index["origin_pts"]) * base
    if source_time < 0 or source_time >= Fraction(str(cut)):
        raise ValueError("Canonical input frame is not strictly before the question cutoff")
    try:
        if "time_base" in frame and Fraction(frame["time_base"]) != base:
            raise ValueError("Canonical input frame time base differs from the source")
    except (TypeError, ZeroDivisionError):
        raise ValueError("Canonical input frame has an invalid time base") from None
    if "origin_pts" in frame and frame["origin_pts"] != index["origin_pts"]:
        raise ValueError("Canonical input frame timestamp origin differs from the source")
    if "cut_s" in frame and Fraction(str(_number(frame["cut_s"], "frame.cut_s"))) != Fraction(str(cut)):
        raise ValueError("Canonical input frame cutoff differs from the question cutoff")
    if frame.get("strictly_pre_cut", True) is not True:
        raise ValueError("Canonical input frame is not declared strictly pre-cut")
    if "source_s" in frame:
        declared = _number(frame["source_s"], "frame.source_s")
        if abs(float(source_time) - declared) > max(1e-9, float(base) / 2):
            raise ValueError("Canonical input frame time disagrees with its source PTS")
    canonical = _dataset_file(dataset, question.get("input_image"), "input_image")
    # Decode exactly the declared frame, which can deliberately precede the last
    # pre-cut frame. Never substitute a newly chosen cutoff screenshot.
    with tempfile.TemporaryDirectory(prefix="cross-agent-frame-", dir=temporary_parent) as scratch:
        decoded = Path(scratch) / "source.png"
        seek = max(0, seconds(index, point) - 1)
        result = command(["-copyts", "-ss", f"{seek:.9f}", "-i", source,
                          "-map", "0:v:0", "-an", "-sn", "-dn", "-vf",
                          f"select=eq(pts\\,{point}),showinfo", "-frames:v", "1", decoded], "info")
        actual = parse_showinfo(result.stderr)
        if actual["pts"] != [point] or actual["time_base"] != index["time_base"]:
            raise RuntimeError("Canonical frame decoding changed its source PTS")
        dimensions = parse_dimensions(result.stderr)
        try:
            with Image.open(canonical) as provided, Image.open(decoded) as original:
                provided.load()
                original.load()
                if provided.format != "PNG":
                    raise ValueError("Canonical input_image must be a PNG")
                if "A" in provided.getbands() and provided.getchannel("A").getextrema() != (255, 255):
                    raise ValueError("Canonical input_image must have opaque native pixels")
                pixels = provided.convert("RGB")
                expected = original.convert("RGB")
                if pixels.size != expected.size or pixels.tobytes() != expected.tobytes():
                    raise ValueError("Canonical input_image pixels differ from the declared source frame")
                if list(pixels.size) != dimensions:
                    raise ValueError("Canonical input_image dimensions differ from the native source")
                if any(name in frame and frame[name] != dimensions[pos]
                       for pos, name in enumerate(("width", "height"))):
                    raise ValueError("Canonical input frame dimensions disagree with its metadata")
                # A fresh RGB object preserves all caption/scene pixels and strips
                # PNG text, EXIF, ICC and other metadata from the published file.
                clean = Image.frombytes("RGB", pixels.size, pixels.tobytes())
                clean.save(destination / "current.png", format="PNG")
        except OSError as error:
            raise ValueError("Canonical input_image could not be decoded") from error
    return dimensions


@_media_errors
def publish_media(dataset: Path, video: dict, question: dict, start: float,
                  destination: Path, index_cache: Path) -> dict:
    """Publish only a causal incremental clip and the supplied fine input PNG.

    Returned filenames are relative to destination. No gold, source paths,
    source frame metadata, annotation fields or private cache paths are returned.
    Media failures are exceptions, never a model score or an empty success.
    """
    _configure_ffmpeg()
    dataset = Path(dataset).resolve()
    destination = _private_output(dataset, destination, "Media destination")
    index_cache = _private_output(dataset, index_cache, "PTS index cache")
    source = _dataset_file(dataset, video.get("path"), "video.path")
    video_id = video.get("id")
    if not isinstance(video_id, str) or not video_id or Path(video_id).name != video_id or video_id in {".", ".."}:
        raise ValueError("Invalid video identity")
    if index_cache.suffix != ".json":
        index_cache = index_cache / (video_id + ".json")
    start, cut = _number(start, "start"), _number(question.get("cut_s"), "cut_s")
    duration = _number(video.get("duration_s"), "duration_s")
    if not 0 <= start <= cut <= duration:
        raise ValueError("Media interval must satisfy 0 <= start <= cut <= duration")
    if question.get("kind") not in {"fine", "coarse"}:
        raise ValueError("Question kind must be fine or coarse")
    index = build_index(source, index_cache)
    interval = select_interval(index, start, cut)
    destination.mkdir(parents=True, exist_ok=True)
    current_dimensions = None
    if question["kind"] == "fine":
        current_dimensions = _native_input(dataset, question, source, index, cut,
                                           destination, index_cache.parent)
    dimensions = {}
    clip = export_clip(source, index, interval, start, cut, destination,
                       preserve_timing=True, spatial_policy="source_resolution", metadata_out=dimensions)
    if _source_stat(source) != index["source_stat"]:
        raise RuntimeError("Source video changed while the observation was being exported")
    observation = {"interval_s": [start, cut], "clip": clip, "audio": False,
                   "source_first_s": seconds(index, interval[0]) if interval else None,
                   "source_last_s": seconds(index, interval[-1]) if interval else None,
                   "frame_count": len(interval), "dimensions": dimensions or None}
    if current_dimensions is not None:
        observation.update(current_frame="current.png", current_frame_dimensions=current_dimensions)
    return observation
