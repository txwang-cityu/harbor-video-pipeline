"""Compile a read-only released dataset into private coordinator plans."""
from __future__ import annotations

from pathlib import Path
import hashlib
from .vendor import controller


def compile_dataset(dataset: Path, out: Path, domains=None, video_ids=None,
                    mode="single", chain_seed=20261107) -> dict:
    """Freeze selected original questions; no video/model work is performed.

    ``out`` is new host-only storage, never an agent Docker build context. Paths in
    the resulting plan refer to the supplied dataset on this machine. Run this
    again after moving the dataset to a different machine.
    """
    dataset, out = Path(dataset).resolve(), Path(out).resolve()
    if not dataset.is_dir() or not (dataset / "manifest.json").is_file():
        raise ValueError("dataset must contain a released manifest.json")
    controller.outside_dataset(dataset, out)
    result = controller.prepare(dataset, out, domains=domains, video_ids=video_ids,
                                mode=mode, chain_seed=chain_seed)
    plan = controller.read(result["plan"])
    # Fail at compilation, before a paid or long-running launch, on unavailable
    # selected media. Paths remain private and files are never copied to the SUT.
    for document in plan["videos"]:
        paths = [document["video"]["path"]]
        for question in document["items"]:
            if question["kind"] == "fine":
                paths.extend([question["input_image"], question["reference_image"]])
        for relative in paths:
            if not controller.inside(dataset, relative).is_file():
                raise ValueError("selected dataset media is unavailable: " + relative)
    marker = dataset / "SYNTHETIC_FIXTURE.json"
    synthetic = False
    if marker.is_file() and not marker.is_symlink():
        declared = controller.read(marker)
        synthetic = declared == {
            "schema": "harbor_video_synthetic_fixture_v1",
            "generator": "harbor_video.fixtures.create_fixture",
            "manifest_sha256": hashlib.sha256((dataset / "manifest.json").read_bytes()).hexdigest(),
        }
    plan["synthetic_fixture"] = synthetic
    controller.put(result["plan"], plan)
    return result
