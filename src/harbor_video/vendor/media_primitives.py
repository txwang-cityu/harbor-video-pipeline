"""Portable subset of the original harness PTS exporter, kept private."""
from __future__ import annotations
from bisect import bisect_left
from fractions import Fraction
from pathlib import Path
from types import SimpleNamespace
import json
import math
import os
import re
import shutil
import subprocess
import uuid


def require(condition, message):
    if not condition:
        raise ValueError(message)


core = SimpleNamespace(require=require)


def ffmpeg():
    requested = os.environ.get("FFMPEG", "ffmpeg")
    resolved = shutil.which(requested)
    if resolved is None:
        raise RuntimeError("ffmpeg unavailable: install it or set FFMPEG to its executable")
    return resolved


def write(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + "." + str(uuid.uuid4()) + ".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, allow_nan=False) + "\n", encoding="utf-8")
    os.replace(temporary, path)


def encoding_for(policy=None):
    require(policy is None or policy in ("legacy_640", "source_resolution"), "Unsupported clip spatial policy")
    native = policy == "source_resolution"
    return {"codec": "libx264", "preset": "ultrafast", "crf": 18 if native else 25,
            "pixel_format": "yuv420p", "scale_filter": None if native else "640:-2",
            "spatial_resampling": not native}


clip_policy = SimpleNamespace(encoding_for=encoding_for)

def command(arguments, level="error"):
    result = subprocess.run([ffmpeg(), "-hide_banner", "-loglevel", level, "-nostdin", "-y",
                             "-threads", "2", "-filter_threads", "1", "-filter_complex_threads", "1",
                             *map(str, arguments)], capture_output=True, text=True)
    core.require(result.returncode == 0, "ffmpeg transport failed: " + result.stderr[-1500:])
    return result

def parse_showinfo(raw):
    timebase = re.search(r"config in time_base:\s*(\d+/\d+)", raw)
    core.require(timebase is not None, "ffmpeg did not expose a source timestamp timebase")
    pts = [int(value) for value in re.findall(r"\bn:\s*\d+\s+pts:\s*(-?\d+)\s+pts_time:", raw)]
    core.require(bool(pts) and pts == sorted(set(pts)), "Decoded source PTS must be unique and chronological")
    return {"time_base": timebase.group(1), "pts": pts}

def parse_dimensions(raw):
    dimensions = {(int(w), int(h)) for w, h in re.findall(r"\bs:(\d+)x(\d+)\b", raw)}
    core.require(len(dimensions) == 1, "Decoded video must have one consistent pixel dimension")
    return list(next(iter(dimensions)))

def seconds(index, pts):
    return float((pts - index["origin_pts"]) * Fraction(index["time_base"]))

def select_interval(index, start, end):
    """Return every source PTS in the exact task-time interval [start,end)."""
    time_base = Fraction(index["time_base"])
    # Compare integer source PTS with rational cutoffs, without rounding a frame
    # timestamp to float before deciding whether it is causally available.
    low = index["origin_pts"] + Fraction(str(start)) / time_base
    high = index["origin_pts"] + Fraction(str(end)) / time_base
    return index["pts"][bisect_left(index["pts"], low):bisect_left(index["pts"], high)]

def export_clip(source, index, interval, start, end, destination, preserve_timing=False,
                spatial_policy=None, metadata_out=None):
    """Export all interval frames as a silent MP4, verifying original source PTS."""
    if not interval:
        return None
    clip = "delta.mp4"
    seek = max(0, start - 1)
    low, high = interval[0], interval[-1]
    encoding = clip_policy.encoding_for(spatial_policy)
    filters = f"select=between(pts\\,{low}\\,{high}),showinfo,setpts=PTS-STARTPTS"
    if encoding['scale_filter'] is not None:
        filters += ',scale=' + encoding['scale_filter']
    timing = []
    if preserve_timing:
        # Retain source timestamp precision for VFR clips. libx264 can otherwise
        # emit a zero-duration final packet, which MP4 edit lists hide on decode
        # (and makes one-frame clips unplayable). Give only that packet the
        # remaining pre-cut duration, rounded up to the source timestamp tick.
        time_base = Fraction(index["time_base"])
        final_duration = max(1, math.ceil(Fraction(str(end)) / time_base
                                          + index["origin_pts"] - high))
        # Source titles, comments and chapters can describe later actions.
        timing = ["-map_metadata", "-1", "-map_chapters", "-1",
                  "-enc_time_base", index["time_base"], "-bsf:v",
                  f"setts=duration=if(eq(N\\,{len(interval)-1})\\,{final_duration}\\,DURATION)"]
    # Seeking only accelerates decoding. The integer-PTS filter excludes future
    # B/GOP frames; encoding also removes all source audio/subtitle/data streams.
    result = command(["-copyts", "-ss", f"{seek:.9f}", "-t", f"{end-seek+1:.9f}", "-i", source,
                      "-map", "0:v:0", "-an", "-sn", "-dn",
                      "-vf", filters,
                      "-fps_mode", "vfr", *timing, "-c:v", encoding['codec'], "-threads", "2", "-preset", encoding['preset'],
                      "-crf", str(encoding['crf']), "-pix_fmt", encoding['pixel_format'], "-movflags", "+faststart",
                      destination / clip], "info")
    actual = parse_showinfo(result.stderr)
    core.require(actual["pts"] == interval and actual["time_base"] == index["time_base"],
                 "Delta clip includes unexpected or missing source PTS")
    if preserve_timing or metadata_out is not None:
        decoded = command(["-i", destination / clip, "-map", "0:v:0", "-an", "-sn", "-dn",
                           "-vf", "showinfo", "-fps_mode", "passthrough", "-f", "null", "-"], "info")
        output = parse_showinfo(decoded.stderr)
    if preserve_timing:
        core.require(len(output["pts"]) == len(interval), "Encoded clip lost source frames on playback")
        source_base, output_base = Fraction(index["time_base"]), Fraction(output["time_base"])
        core.require(all(abs((value - output["pts"][0]) * output_base -
                             (source_pts - interval[0]) * source_base) <= max(source_base, output_base)
                         for value, source_pts in zip(output["pts"], interval)),
                     "Encoded clip changed source frame timing")
    if metadata_out is not None:
        source_dimensions = parse_dimensions(result.stderr)
        encoded_dimensions = parse_dimensions(decoded.stderr)
        if spatial_policy == 'source_resolution':
            core.require(encoded_dimensions == source_dimensions, "Source-resolution clip changed pixel dimensions")
        else:
            core.require(encoded_dimensions[0] == 640, "Legacy clip width differs from 640")
        metadata_out.update(source=source_dimensions, encoded=encoded_dimensions)
    return clip
