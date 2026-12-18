"""Run one validated TripoSplat worker per GPU and publish combined progress."""
from pathlib import Path
import json
import os
import subprocess
import sys
import time

import torch


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def publish(path, content):
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(content, indent=2), encoding="utf-8")
    temporary.replace(path)


def visible_devices():
    count = torch.cuda.device_count()
    if count == 0:
        raise RuntimeError("No CUDA GPU was detected on the worker.")
    configured = os.environ.get("CUDA_VISIBLE_DEVICES")
    if configured:
        devices = [device.strip() for device in configured.split(",")]
        if len(devices) >= count:
            return devices[:count]
    return [str(index) for index in range(count)]


def run_parallel(root, devices, manifest):
    started = time.monotonic()
    (root / "jobs" / "datasets").mkdir(parents=True)
    worker_count = min(len(devices), len(manifest))
    shard_folder = root / "shards"
    shard_folder.mkdir()
    workers = []
    print(f"Processing {len(manifest)} images using {worker_count} GPU workers", flush=True)

    try:
        for index, device in enumerate(devices[:worker_count]):
            shard = shard_folder / f"gpu-{index}"
            shard.mkdir()
            assigned = manifest[index::worker_count]
            publish(shard / "input-manifest.json", assigned)
            environment = os.environ.copy()
            environment["CUDA_VISIBLE_DEVICES"] = device
            environment.setdefault("OMP_NUM_THREADS", str(max(1, min(4, (os.cpu_count() or 1) // worker_count))))
            with (shard / "worker.log").open("wb") as log:
                process = subprocess.Popen(
                    [sys.executable, "-u", str(root / "run_batch.py"), str(shard)],
                    cwd=root, env=environment, stdout=log, stderr=subprocess.STDOUT,
                )
            workers.append((shard, process))
            print(f"GPU {device}: {len(assigned)} images (log: {shard.name}/worker.log)", flush=True)

        previous_count = -1
        while True:
            observations = []
            for shard, _ in workers:
                progress = shard / "progress.json"
                if progress.exists():
                    observations.extend(read_json(progress)["runs"])
            if len(observations) != previous_count:
                observations.sort(key=lambda record: record["input"])
                publish(root / "progress.json", {"runs": observations})
                complete = sum(record["state"] == "complete" for record in observations)
                print(f"PROGRESS {len(observations)}/{len(manifest)} processed, "
                      f"{complete} verified on worker", flush=True)
                previous_count = len(observations)
            if all(process.poll() is not None for _, process in workers):
                # All children have exited and their atomic progress files are final.
                # Re-read once to account for a child exiting during this iteration.
                observations = [
                    record
                    for shard, _ in workers
                    if (shard / "progress.json").exists()
                    for record in read_json(shard / "progress.json")["runs"]
                ]
                observations.sort(key=lambda record: record["input"])
                publish(root / "progress.json", {"runs": observations})
                break
            time.sleep(2)

        expected = {item["name"] for item in manifest}
        completed = {record["input"] for record in observations if record["state"] == "complete"}
        reports = []
        for shard, process in workers:
            report_path = shard / "batch-report.json"
            report = read_json(report_path) if report_path.exists() else {}
            reports.append({"worker": shard.name, "exit_code": process.returncode, "report": report})
            if process.returncode:
                log = (shard / "worker.log").read_text(encoding="utf-8", errors="replace")
                print(f"{shard.name} exited {process.returncode}:", flush=True)
                print(log[-4000:], flush=True)

        success = completed == expected and all(process.returncode == 0 for _, process in workers)
        publish(root / "batch-report.json", {
            "state": "passed" if success else "partial",
            "gpu_workers": worker_count,
            "input_count": len(manifest),
            "completed_count": len(completed),
            "batch_wall_seconds": time.monotonic() - started,
            "missing_inputs": sorted(expected - completed),
            "workers": reports,
            "runs": observations,
        })
        print(f"Completed {len(completed)}/{len(manifest)} verified assets", flush=True)
        return 0 if success else 2
    finally:
        for _, process in workers:
            if process.poll() is None:
                process.terminate()
        for _, process in workers:
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()


def main():
    root = Path(__file__).resolve().parent
    manifest = read_json(root / "input-manifest.json")
    if not manifest:
        raise RuntimeError("Empty batch.")
    if len({item["name"] for item in manifest}) != len(manifest):
        raise RuntimeError("The input manifest contains duplicate names.")
    devices = visible_devices()
    if len(devices) == 1 or len(manifest) == 1:
        environment = os.environ.copy()
        environment["CUDA_VISIBLE_DEVICES"] = devices[0]
        return subprocess.call([sys.executable, "-u", str(root / "run_batch.py")], cwd=root, env=environment)
    return run_parallel(root, devices, manifest)


if __name__ == "__main__":
    sys.exit(main())
