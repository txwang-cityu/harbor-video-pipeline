"""Render private release packets as ordinary user requests with media attachments.

This module never invokes a provider and never copies controller packets into a
worker. Only media paths explicitly named in the current packet are published.
"""
from __future__ import annotations

from pathlib import Path
import re
import shutil

from .controller import inside


def _root(path, label):
    path = Path(path)
    if path.is_symlink():
        raise ValueError(label + " must not be a symlink")
    return path.resolve()


def _view(root, relative):
    root = str(root)
    if not root.startswith("/") or "\n" in root or "\r" in root:
        raise ValueError("Worker-visible roots must be absolute paths on one line")
    return root.rstrip("/") + "/" + relative


def _same_bytes(first, second):
    if first.stat().st_size != second.stat().st_size:
        return False
    with first.open("rb") as left, second.open("rb") as right:
        while True:
            a, b = left.read(1024 * 1024), right.read(1024 * 1024)
            if a != b:
                return False
            if not a:
                return True


def render(request, observation_source, observation_destination, workspace, *,
           observation_view="/observations", workspace_view="/workspace"):
    """Publish listed attachments and return a natural English user message.

    The returned image_output is relative to workspace. All packet identifiers,
    timing metadata, task counts, references and answer schemas stay private.
    Earlier published attachments are retained for ordinary conversation memory.
    """
    if not isinstance(request, dict):
        raise ValueError("A current release packet is required")
    turn = request.get("turn_id")
    match = re.fullmatch(r"q_([0-9]+)", turn or "")
    if not match or int(match.group(1)) < 1:
        raise ValueError("Invalid private turn identifier")
    number = int(match.group(1))
    suffix = f"{number:04d}"
    goal, question, kind = (request.get(key) for key in ("goal", "question", "kind"))
    if not isinstance(goal, str) or not goal.strip():
        raise ValueError("Missing current goal")
    if not isinstance(question, str) or not question.strip():
        raise ValueError("Missing current user question")
    if kind not in {"coarse", "fine"}:
        raise ValueError("Unsupported response kind")
    observation = request.get("observation")
    if not isinstance(observation, dict):
        raise ValueError("Missing current observations")
    source = _root(observation_source, "Observation source")
    destination = _root(observation_destination, "Observation destination")
    output_root = _root(workspace, "Workspace")
    if destination.is_relative_to(source) or source.is_relative_to(destination):
        raise ValueError("Source observations and published attachments must be separate")
    if output_root.is_relative_to(source) or source.is_relative_to(output_root):
        raise ValueError("Workspace must not expose the source observation directory")
    _view(observation_view, "attachment")
    _view(workspace_view, "guidance/reply.png")

    copies = []
    def attachment(metadata, key, filename, extension):
        relative = metadata.get(key)
        if relative is None:
            return None
        if not isinstance(relative, str) or not relative:
            raise ValueError("Invalid listed attachment")
        original = inside(source, relative)
        if original.suffix.lower() != extension or not original.is_file():
            raise ValueError("Listed attachment must be a regular " + extension + " file")
        target = inside(destination, filename)
        if target.exists() and (not target.is_file() or not _same_bytes(original, target)):
            raise ValueError("Published attachment already exists with different bytes")
        copies.append((original, target, filename))
        return _view(observation_view, filename)

    prior = request.get("previous_task_completion")
    prior_clip = None
    if prior is not None:
        if not isinstance(prior, dict) or not isinstance(prior.get("observation"), dict):
            raise ValueError("Invalid previous task observation")
        prior_clip = attachment(prior["observation"], "clip",
                                f"previous_recording_{suffix}.mp4", ".mp4")
    clip = attachment(observation, "clip", f"recording_{suffix}.mp4", ".mp4")
    photograph = None
    if kind == "fine":
        photograph = attachment(observation, "current_frame", f"photo_{suffix}.png", ".png")
        if photograph is None:
            raise ValueError("A picture is required for visual guidance")

    image_output = f"guidance/reply_{suffix}.png" if kind == "fine" else None
    if image_output is not None:
        # Validate the output route before publishing any files. The responder
        # writes the image; the coordinator never creates an answer for it.
        inside(output_root, image_output)
    sequence = request.get("task_sequence")
    new_task = isinstance(sequence, dict) and sequence.get("new_task") is True and number > 1
    parts = []
    if new_task or prior is not None:
        if prior_clip:
            parts.append("I finished the previous task. Here is the rest of what I did: " + prior_clip)
        else:
            parts.append("I finished the previous task.")
        parts.append("I have another task now. My goal is: " + goal.strip())
    elif number == 1:
        parts.append("I am working toward this goal: " + goal.strip())
    if clip:
        description = ("Here is what I have done so far: "
                       if number == 1 or new_task or prior is not None
                       else "Here is what I have done since my last message: ")
        parts.append(description + clip)
    parts.append(question.strip())
    if photograph:
        parts.append(
            "Here is my current picture: " + photograph + "\n"
            "Please mark this picture to show me what to do and save it as "
            + _view(workspace_view, image_output) + ". "
            "Use arrows, outlines, labels or numbered steps as helpful. "
            "Keep the complete original picture visible at its original size; "
            "you may add clearly labeled explanation panels beside it. "
            "Do not hide existing captions. Please explain the guidance in English."
        )
    else:
        parts.append("Please explain what I should do in English.")
    for original, target, filename in copies:
        if not target.exists():
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(original, target)
    return {"prompt": "\n\n".join(parts) + "\n", "image_output": image_output,
            "published_files": [filename for _, _, filename in copies]}
