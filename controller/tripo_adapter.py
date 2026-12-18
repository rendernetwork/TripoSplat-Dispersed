"""TripoSplat T2 input, payload, and output rules."""

import hashlib
import json
import os
import re
import stat
import tarfile
from pathlib import Path

from PIL import Image


NAME = "TripoSplat T2"
MIN_VRAM_GIB = 12
RESULT_DIRECTORY = "output"
SUPPORTED = {".png", ".jpg", ".jpeg", ".webp", ".bmp"}
PINNED = {
    "model.py": "e8cb5aaa95c5cb4907b37621c3f8148965131b7703ed52178edffdeabdf5b623",
    "triposplat.py": "745e9cfa520d1c19e770479c109eaeec92003d3036f94d8dc86ca8e1c914aca6",
    "triposplat_batch.py": "aaa511cf57e6131781cd32172fec38b80f0ee865b873eb8aaea418947e6ae41b",
    "LICENSE": "9bca624970eb854fb4391320d52f91af0b4965970b309abed48d7159f9a262b9",
}


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def is_link(path):
    properties = path.lstat()
    return stat.S_ISLNK(properties.st_mode) or bool(
        getattr(properties, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def inputs(inbox):
    images = []
    for directory, children, files in os.walk(inbox):
        folder = Path(directory)
        children[:] = [name for name in children if not is_link(folder / name)]
        for name in files:
            path = folder / name
            if path.suffix.lower() in SUPPORTED and not is_link(path) and path.is_file():
                images.append(path)
    return sorted(images, key=lambda path: path.as_posix().casefold())


def manifest_entry(number, relative, source):
    with Image.open(source) as image:
        image.verify()
    with Image.open(source) as image:
        image.load()
    label = re.sub(r"[^a-zA-Z0-9_-]+", "_", relative.stem).strip("_") or "image"
    return {
        "name": f"{number:04d}_{label[:54]}{relative.suffix.lower()}",
        "original": relative.as_posix(), "sha256": digest(source), "bytes": source.stat().st_size,
    }


def payload_files(_settings):
    remote = Path(__file__).resolve().parents[1] / "worker"
    model = remote / "upstream"
    runner = remote / "triposplat_batch.py"
    result = {"model.py": model / "model.py", "triposplat.py": model / "triposplat.py",
              "LICENSE": model / "LICENSE", "triposplat_batch.py": runner}
    for name, path in result.items():
        if not path.is_file():
            raise FileNotFoundError(f"Required TripoSplat file is missing: {path}")
        if name in PINNED and digest(path) != PINNED[name]:
            raise ValueError(f"{name} differs from the validated T2 version. Review the change before re-pinning it.")
    return remote / "bootstrap.sh", {**result, **{name: remote / name for name in ("run_batch.py", "run_parallel.py", "download_tripo.py")}}


def package(path, files, manifest, originals):
    with tarfile.open(path, "w:gz", compresslevel=1) as archive:
        for name, source in files.items():
            archive.add(source, arcname=name)
        archive.add(manifest, arcname="input-manifest.json")
        for item in json.loads(manifest.read_text(encoding="utf-8")):
            archive.add(originals / item["original"], arcname="inputs/" + item["name"])


def verify(folder, record):
    if record["gaussians"] != 393_216:
        raise ValueError("Unexpected Gaussian count.")
    if not record["all_ply_floats_finite"] or not record["splat_geometry_valid"]:
        raise ValueError("On-worker geometry verification failed.")
    for extension in ("ply", "splat"):
        candidates = list(folder.glob(f"*.{extension}"))
        if len(candidates) != 1:
            raise ValueError(f"Expected exactly one .{extension} export.")
        file = candidates[0]
        if file.stat().st_size != record[f"{extension}_bytes"] or digest(file) != record[f"{extension}_sha256"]:
            raise ValueError(f"Downloaded .{extension} does not match the worker's hash.")
    previews = list(folder.glob("*_input.webp"))
    if len(previews) != 1:
        raise ValueError("Missing conditioning WebP.")
    with Image.open(previews[0]) as image:
        image.load()
