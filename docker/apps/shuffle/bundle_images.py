"""Package the two Shuffle build stages for offline import by k3s workers.

The Go services supply their own commands. The helper needs the Python
interpreter and its packages. Both run with an explicit PATH in the cluster.
"""

import hashlib
import io
import json
import platform
import tarfile
import tempfile
from pathlib import Path


def _add_json(archive, name, obj):
    data = json.dumps(obj, separators=(",", ":"), sort_keys=True).encode()
    item = tarfile.TarInfo(name)
    item.size = len(data)
    archive.addfile(item, io.BytesIO(data))


def _image(archive, name, root, arch):
    with tempfile.TemporaryDirectory() as work:
        layer = Path(work) / "layer.tar"
        with tarfile.open(layer, "w", dereference=False) as tar:
            for path in sorted(root.iterdir()):
                if path.name not in {"dev", "proc", "run", "sys", ".dockerenv"}:
                    tar.add(path, arcname=path.name)
        with layer.open("rb") as file:
            digest = hashlib.file_digest(file, "sha256").hexdigest()
        layer_name = f"{digest}/layer.tar"
        archive.add(layer, arcname=layer_name)
    config = {
        "architecture": arch,
        "os": "linux",
        "rootfs": {"type": "layers", "diff_ids": [f"sha256:{digest}"]},
        "config": {
            "Env": ["PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin", "LANG=C.UTF-8"],
            "WorkingDir": "/",
            "Cmd": ["/bin/sh"],
        },
        "history": [{"created_by": "SREGym Shuffle workload build"}],
    }
    config_name = (
        hashlib.sha256(json.dumps(config, separators=(",", ":"), sort_keys=True).encode()).hexdigest() + ".json"
    )
    _add_json(archive, config_name, config)
    return {"Config": config_name, "RepoTags": [name], "Layers": [layer_name]}


def bundle(output, images, arch):
    output.mkdir(mode=0o700, exist_ok=True)
    metadata = output / "bundle.json"
    if not metadata.exists():
        metadata.write_text(json.dumps({"architecture": arch, "images": {}}))
    if json.loads(metadata.read_text())["architecture"] != arch:
        raise ValueError("Shuffle images and the preload bundle target different architectures")
    # Leave any existing offline image bundle in place.
    workers = output / "workers.tar"
    if workers.exists():
        workers = output / "workers-shuffle.tar"
    with tarfile.open(workers, "w") as archive:
        manifest = [_image(archive, name, root, arch) for name, root in images.items()]
        _add_json(archive, "manifest.json", manifest)


if __name__ == "__main__":
    bundle(
        Path("/opt/sregym-preload"),
        {
            "ghcr.io/sregym/shuffle-orders:20261013.1": Path("/orderfs"),
            "ghcr.io/sregym/shuffle-helper:20261013.1": Path("/helperfs"),
        },
        {"x86_64": "amd64", "aarch64": "arm64"}[platform.machine()],
    )
