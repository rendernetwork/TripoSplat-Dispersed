import hashlib
import hmac
import io
import json
import os
import shutil
import sys
import subprocess
import time
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from PIL import Image

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "controller"))

import tripo_adapter
import workflow
from dispersed_client import AssignmentTimeout, Dispersed, DispersedError, NoCompatibleOffer, SSH, WorkerTransportError, api_error_detail, offer_key, signed_request, ssh_endpoint
from launcher import compute_settings, stop_launcher


class LauncherTests(unittest.TestCase):
    def test_api_signature_and_query_share_wire_format(self):
        request = signed_request("PUT", "/v1/jobs/test/cancel",
                                 {"page": 1, "filter[job_uuid]": "a b"}, {"reason": "Done", "n": 1},
                                 "pk_demo", "sk_demo", "1706918400000", "0" * 32)
        body = b'{"n":1,"reason":"Done"}'
        query = "filter%5Bjob_uuid%5D=a%20b&page=1"
        end = hashlib.sha256(body).hexdigest()
        sign = hmac.new(b"sk_demo", f"pk_demo|1706918400000|{'0' * 32}|PUT|/v1/jobs/test/cancel|{query}|{end}".encode(),
                        "sha256").hexdigest()
        self.assertEqual(request.get_header("X-signature"), sign)
        self.assertEqual(request.data, body)
        self.assertTrue(request.full_url.endswith("?" + query))

    def test_legacy_settings_migrate_without_reauthentication(self):
        saved = {"gpu_label": "NVIDIA RTX 3090", "rate_limit_eur_per_hour": 0.20,
                 "identity_path": "existing-key", "allowed_ips": ["192.0.2.1/32"]}
        settings, rate = compute_settings(saved, tripo_adapter)
        self.assertIsNone(rate)
        self.assertIsNone(settings["gpu_label"])
        self.assertEqual(settings["identity_path"], "existing-key")
        self.assertEqual(settings["max_gpu_count"], 4)
        self.assertEqual(settings["min_vram_gib"], 12)
        custom, rate = compute_settings({"selection_version": 2, "gpu_label": "NVIDIA RTX 3090",
                                        "max_hourly_rate_usd": 0.20}, tripo_adapter)
        self.assertEqual(rate, 0.20)
        self.assertEqual(custom["gpu_label"], "NVIDIA RTX 3090")

    def test_auto_selects_dual_gpu_above_legacy_price_ceiling(self):
        offer = {"hardware_summary": {"gpu_model_label": "NVIDIA RTX 3080 Ti",
                                      "gpu_count": 2, "min_gpu_vram_gib": 12, "ram_gib": 78,
                                      "gpu_registry_uuid": "0198ac1c-7ab7-4f0b-b394-5013c58675bf"},
                 "availability": {"available_count": 1}, "pricing": {"hourly_rate_usd": .28},
                 "region_code": "test"}
        api = Dispersed("pk_fixture", "sk_fixture")
        with patch.object(api, "request", return_value={"data": [offer], "limit": 50, "total": 1}) as request:
            result = api.quote(12, None, None, image_count=14)
            self.assertEqual(result, offer)
            self.assertNotIn("filter[max_hourly_rate_usd]", request.call_args.args[2])
            self.assertNotIn("filter[gpu_name]", request.call_args.args[2])
            with self.assertRaises(NoCompatibleOffer):
                api.quote(12, 0.20, None, image_count=14)
            api.create("fixture", result, "ssh-ed25519 fixture", ["192.0.2.1/32"], image_count=14)
            body = request.call_args.kwargs["body"]
            self.assertEqual(body["min_gpu_count"], 2)
            self.assertEqual(body["max_gpu_count"], 2)
            self.assertEqual(body["min_ram_gb"], 32)
            self.assertEqual(body["max_timeout_assign_ms"], 300000)

    def test_connects_to_current_and_legacy_ssh_users(self):
        failed = Mock()
        failed.command.side_effect = subprocess.CalledProcessError(
            255, "ssh", stderr=b"Permission denied (publickey)")
        working = Mock()
        with patch.object(workflow, "SSH", side_effect=[failed, working]) as ssh:
            result = workflow.connect_worker(("test.proxy.dispersed.com", 1234),
                                             Path("key"), Path("session"),
                                             time.monotonic() + 10, "/tmp/test")
            self.assertIs(result, working)
            self.assertEqual([call.kwargs["username"] for call in ssh.call_args_list],
                             ["dispersed", "duser"])

    def test_parallel_worker_preserves_success_after_a_shard_failure(self):
        fake_worker = """
import json
import os
from pathlib import Path
import sys
root = Path(__file__).parent
shard = Path(sys.argv[1])
manifest = json.loads((shard / "input-manifest.json").read_text())
device = os.environ["CUDA_VISIBLE_DEVICES"]
records = []
if device == "0":
    for item in manifest:
        dest = root / "jobs" / "datasets" / Path(item["name"]).stem
        dest.mkdir()
        (dest / "verified.txt").write_text(device)
        records.append({"input": item["name"], "state": "complete"})
(shard / "progress.json").write_text(json.dumps({"runs": records}))
(shard / "batch-report.json").write_text(json.dumps({"runs": records}))
sys.exit(0 if device == "0" else 2)
"""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            shutil.copy2(HERE.parent / "worker" / "run_parallel.py", root / "run_parallel.py")
            (root / "run_batch.py").write_text(fake_worker)
            # No CUDA or model downloads are needed to exercise the process coordinator.
            (root / "torch.py").write_text("class cuda:\n    @staticmethod\n    def device_count(): return 2\n")
            manifest = [{"name": f"{i:04d}_sample.png"} for i in range(6)]
            (root / "input-manifest.json").write_text(json.dumps(manifest))
            result = subprocess.run([sys.executable, str(root / "run_parallel.py")],
                                    env={**os.environ, "CUDA_VISIBLE_DEVICES": "0,1"},
                                    capture_output=True, text=True, timeout=20)
            self.assertEqual(result.returncode, 2, result.stderr)
            report = json.loads((root / "batch-report.json").read_text())
            self.assertEqual(report["gpu_workers"], 2)
            self.assertEqual(report["completed_count"], 3)
            self.assertEqual(report["missing_inputs"], [item["name"] for item in manifest[1::2]])
            progress = json.loads((root / "progress.json").read_text())
            self.assertEqual([record["input"] for record in progress["runs"]],
                             [item["name"] for item in manifest[::2]])

    def test_selects_the_published_ssh_port(self):
        self.assertEqual(ssh_endpoint({"node_urls": [
            {"hostname": "mlpipe2-us-east-1.proxy.dispersed.com", "port": 14610, "protocol": "tcp",
             "description": "SSH"},
            {"hostname": "mlpipe2-us-east-1.proxy.dispersed.com", "port": 15000, "protocol": "https",
             "tls": True},
        ]}), ("mlpipe2-us-east-1.proxy.dispersed.com", 14610))
        with self.assertRaises(DispersedError):
            ssh_endpoint({"node_urls": [{"hostname": "unrelated.example", "port": 22, "protocol": "ssh"}]})

    def test_api_error_response_shows_reason_and_redacts_credentials(self):
        error = Mock()
        error.read.return_value = json.dumps({"message": "Invalid configuration",
                                              "errors": [{"field": "max_timeout_assign_ms", "message": "Out of range"}],
                                              "detail": "Ref pk_private and sk_private"}).encode()
        detail = api_error_detail(error, "pk_private", "sk_private")
        self.assertIn("Invalid configuration", detail)
        self.assertIn("max_timeout_assign_ms: Out of range", detail)
        self.assertNotIn("pk_private", detail)
        self.assertNotIn("sk_private", detail)

    def test_transient_worker_read_reconnects_without_duplicate_partial_bytes(self):
        ssh = SSH(("fixture.proxy.dispersed.com", 1234), Path("key"), Path("."), lambda: 60)
        output = io.BytesIO()
        def read_once(command, limit=35, output=None):
            if not getattr(read_once, "failed", False):
                output.write(b"partial")
                read_once.failed = True
                raise subprocess.CalledProcessError(255, "ssh", stderr=b"Connection reset by peer")
            output.write(b"complete")
        with patch.object(ssh, "command", side_effect=read_once), patch("dispersed_client.time.sleep"):
            ssh.read_command("tar -cf -", output=output)
        self.assertEqual(output.getvalue(), b"complete")

    def test_worker_read_exhaustion_reports_actual_ssh_error(self):
        ssh = SSH(("fixture.proxy.dispersed.com", 1234), Path("key"), Path("."), lambda: 60)
        with patch.object(ssh, "command", side_effect=subprocess.CalledProcessError(
                           255, "ssh", stderr=b"Connection timed out")), patch("dispersed_client.time.sleep"):
            with self.assertRaisesRegex(WorkerTransportError, "Connection timed out"):
                ssh.read_command("cat progress.json")
            self.assertEqual(ssh.command.call_count, 4)

    def test_assignment_timeout_includes_provider_reason_without_retrying_user_cancel(self):
        api = Dispersed("pk_fixture", "sk_fixture")
        with patch.object(api, "job", return_value={"status": "CANCELLED",
                                                    "status_reason": "Assignment timeout exceeded",
                                                    "started_at": None}), patch.object(api, "runs", return_value=[]):
            with self.assertRaisesRegex(AssignmentTimeout, "Assignment timeout exceeded"):
                api.ready_run("fixture", time.monotonic() + 10, None)
        with patch.object(api, "job", return_value={"status": "CANCELLED",
                                                    "status_reason": "Cancelled by consumer",
                                                    "started_at": None}), patch.object(api, "runs", return_value=[]):
            with self.assertRaisesRegex(DispersedError, "Cancelled by consumer") as caught:
                api.ready_run("fixture", time.monotonic() + 10, None)
            self.assertNotIsInstance(caught.exception, AssignmentTimeout)

    @staticmethod
    def fixture_offer(model, region, rate, count=2):
        return {"hardware_summary": {"gpu_model_label": model, "gpu_count": count,
                                     "min_gpu_vram_gib": 16,
                                     "gpu_registry_uuid": "0198ac1c-7ab7-4f0b-b394-5013c58675bf"},
                "availability": {"available_count": 1},
                "pricing": {"hourly_rate_usd": rate}, "region_code": region}

    def test_requotes_with_preference_for_a_new_configuration(self):
        first = self.fixture_offer("RTX 4070 Ti SUPER", "us-east-2", 0.60)
        alternative = self.fixture_offer("RTX 4090", "eu-south-2", 0.72)
        api = Dispersed("fixture", "fixture")
        with patch.object(api, "available_offers", return_value=[first, alternative]) as lookup:
            self.assertEqual(api.wait_for_offer(12, None, None, attempted={offer_key(first)}), alternative)
            self.assertEqual(lookup.call_count, 1)
        with patch.object(api, "available_offers", return_value=[first]):
            self.assertEqual(api.wait_for_offer(12, None, None, wait_seconds=0,
                                                attempted={offer_key(first)}), first)

    def test_retries_only_after_confirming_prior_attempt_stopped(self):
        first = self.fixture_offer("RTX 4070 Ti SUPER", "us-east-2", 0.60)
        second = self.fixture_offer("RTX 4090", "eu-south-2", 0.72)
        with tempfile.TemporaryDirectory() as directory:
            session = Path(directory)
            active = session / ".active.json"
            journal = {"title": "fixture", "session": str(session), "submitted": False}
            api = Mock()
            api.wait_for_offer.side_effect = [first, second]
            api.create.side_effect = [{"uuid": "attempt-1"}, {"uuid": "attempt-2"}]
            api.ready_run.side_effect = [
                AssignmentTimeout("CANCELLED", "Assignment timeout exceeded"),
                ({"uuid": "run-2"}, ("fixture.proxy.dispersed.com", 1234)),
            ]
            run, endpoint = workflow.reserve_worker(api, tripo_adapter, {}, None, 12, "fixture", session,
                                                   active, journal, "ssh-ed25519 fixture",
                                                   ["192.0.2.1/32"], time.monotonic() + 30)
            self.assertEqual(run["uuid"], "run-2")
            self.assertEqual(journal["job_id"], "attempt-2")
            self.assertEqual(api.create.call_count, 2)
            api.stop.assert_called_once()
            self.assertEqual(api.stop.call_args.args[0], "attempt-1")
            self.assertLess(next(i for i, call in enumerate(api.method_calls) if call[0] == "stop"),
                            max(i for i, call in enumerate(api.method_calls) if call[0] == "create"))
            self.assertEqual(api.wait_for_offer.call_args.kwargs["attempted"], {offer_key(first)})
            history = json.loads((session / "assignment-attempts.json").read_text())
            self.assertEqual([attempt["status"] for attempt in history], ["assignment_timeout", "ready"])
            self.assertEqual(history[0]["reason"], "Assignment timeout exceeded")
            self.assertTrue(history[0]["shutdown_confirmed"])

    def test_no_offers_rechecks_without_submitting_a_job(self):
        first = self.fixture_offer("RTX 4070 Ti SUPER", "us-east-2", 0.60)
        with tempfile.TemporaryDirectory() as directory:
            session = Path(directory)
            api = Mock()
            api.wait_for_offer.side_effect = [NoCompatibleOffer("No capacity"), first]
            api.create.return_value = {"uuid": "job-2"}
            api.ready_run.return_value = ({"uuid": "run-2"}, ("test.proxy.dispersed.com", 1234))
            journal = {"title": "fixture", "session": str(session), "submitted": False}
            workflow.reserve_worker(api, tripo_adapter, {}, None, 12, "fixture", session,
                                    session / ".active.json", journal, "fixture",
                                    ["192.0.2.1/32"], time.monotonic() + 30)
            self.assertEqual(api.wait_for_offer.call_count, 2)
            api.create.assert_called_once()
            history = json.loads((session / "assignment-attempts.json").read_text())
            self.assertEqual([attempt["status"] for attempt in history], ["no_offer", "ready"])
            self.assertEqual(history[0]["reason"], "No capacity")

    def test_assignment_retries_exhausted_returns_originals(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            inbox = root / "inbox"
            inbox.mkdir()
            source = inbox / "test.png"
            Image.new("RGB", (12, 12), "red").save(source)
            key = root / "fixture"
            key.write_text("offline key")
            key.with_suffix(".pub").write_text("ssh-ed25519 AAAA fixture")
            bootstrap = root / "bootstrap.sh"
            bootstrap.touch()
            api = Mock()
            api.wait_for_offer.return_value = self.fixture_offer("RTX 4070 Ti SUPER", "us-east-2", 0.60)
            api.create.side_effect = [{"uuid": "attempt-1"}, {"uuid": "attempt-2"}]
            api.ready_run.side_effect = AssignmentTimeout("CANCELLED", "Assignment timeout exceeded")
            settings = {"identity_path": str(key), "allowed_ips": ["192.0.2.1/32"],
                        "assignment_attempts": 2}
            with patch.object(tripo_adapter, "payload_files", return_value=(bootstrap, {})):
                with self.assertRaisesRegex(DispersedError, "after 2 attempts"):
                    workflow.dispatch(api, tripo_adapter, root, settings, [source], None, 15)
            self.assertTrue(source.exists())
            self.assertFalse((root / "processing" / ".dispersed-active.json").exists())
            session = next((root / "processing").glob("dispersed-*"))
            history = json.loads((session / "assignment-attempts.json").read_text())
            self.assertEqual(len(history), 2)
            self.assertTrue(all(attempt["shutdown_confirmed"] for attempt in history))
            failure = json.loads((session / "failure.json").read_text())
            self.assertEqual(failure["phase"], "worker assignment")
            self.assertIn("Assignment timeout exceeded", failure["reason"])

    def run_fixture(self, fail_second):
        with tempfile.TemporaryDirectory(prefix="Dispersed inbox test ") as directory:
            root = Path(directory)
            paths = [root / "inbox" / name / "Same picture.png" for name in ("group A", "group B")]
            for path in paths:
                path.parent.mkdir(parents=True)
                Image.new("RGB", (12, 12), "red").save(path)
            key = root / "fake key"
            key.write_text("offline test fixture")
            key.with_suffix(".pub").write_text("ssh-ed25519 AAAA offline-test")
            bootstrap = root / "bootstrap.sh"
            bootstrap.touch()
            api = Mock()
            api.wait_for_offer.return_value = {"hardware_summary": {"gpu_model_label": "RTX 3090", "gpu_count": 1, "min_gpu_vram_gib": 24},
                                               "pricing": {"hourly_rate_usd": 0.15}, "region_code": "test"}
            api.create.return_value = {"uuid": "offline-job"}
            api.ready_run.return_value = ({"uuid": "offline-run"}, ("test.proxy.dispersed.com", 1234))
            api.cost.return_value = {"simulation": True}
            encoded = io.BytesIO()
            Image.new("RGB", (12, 12), "red").save(encoded, "WEBP")
            seed_result = b"fixture output"
            checksum = hashlib.sha256(seed_result).hexdigest()
            recovery = []
            settings = {"identity_path": str(key), "allowed_ips": ["192.0.2.1/32"]}
            for i in (1, 2):
                recovery.append({
                    "input": f"{i:04d}_Same_picture.png",
                    "state": "failed" if i == 2 and fail_second else "complete",
                    "gaussians": 393216, "all_ply_floats_finite": True, "splat_geometry_valid": True,
                    "ply_bytes": len(seed_result), "splat_bytes": len(seed_result),
                    "ply_sha256": checksum, "splat_sha256": checksum,
                })

            def command(command, limit=35, output=None):
                if output:
                    with tarfile.open(fileobj=output, mode="w") as archive:
                        for item in recovery:
                            if item["state"] == "failed":
                                continue
                            name = Path(item["input"]).stem
                            for file, data in [("out.ply", seed_result), ("out.splat", seed_result),
                                               ("out_input.webp", encoded.getvalue())]:
                                entry = tarfile.TarInfo(f"{name}/{file}")
                                entry.size = len(data)
                                archive.addfile(entry, io.BytesIO(data))
                    return None
                if "progress.json" in command:
                    return json.dumps({"runs": recovery}).encode()
                if "bootstrap.exit" in command:
                    return b"2\n" if fail_second else b"0\n"
                return b""

            with patch.object(workflow, "SSH") as client, patch.object(tripo_adapter, "payload_files", return_value=(bootstrap, {})):
                client.return_value.command.side_effect = command
                client.return_value.read_command.side_effect = command
                if fail_second:
                    with self.assertRaisesRegex(DispersedError, "Recovered 1/2"):
                        workflow.dispatch(api, tripo_adapter, root, settings, paths, 0.20, 15)
                else:
                    workflow.dispatch(api, tripo_adapter, root, settings, paths, 0.20, 15)
            count = 1 if fail_second else 2
            self.assertEqual(len(list((root / "output").rglob("*.splat"))), count)
            self.assertEqual(len(list((root / "completed").rglob("*.png"))), count)
            self.assertEqual(paths[1].exists(), fail_second)
            self.assertFalse((root / "processing" / ".dispersed-active.json").exists())
            self.assertEqual(api.create.call_args.args[-1], ["192.0.2.1/32"])
            api.stop.assert_called_once()

    def test_round_trip_with_duplicate_names(self):
        self.run_fixture(fail_second=False)

    def test_partial_result_preserves_retryable_source(self):
        self.run_fixture(fail_second=True)

    def test_stop_uses_saved_job_and_returns_interrupted_input(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            session = root / "processing" / "dispersed-interrupted"
            staged = session / "sources" / "radio.png"
            staged.parent.mkdir(parents=True)
            staged.write_bytes(b"source image")
            current = root / "processing" / ".dispersed-active.json"
            workflow.json_file(current, {
                "title": "offline interrupted run",
                "session": str(session),
                "submitted": True,
                "job_id": "recorded-job",
            })
            workflow.json_file(session / "input-manifest.json", [{
                "original": "radio.png", "name": "0001_radio.png", "sha256": "fixture",
            }])
            api = Mock()
            api.stop.side_effect = DispersedError("Shutdown unconfirmed")
            with patch("launcher.client", return_value=api):
                with self.assertRaisesRegex(DispersedError, "Shutdown unconfirmed"):
                    stop_launcher(root, root / "inbox", tripo_adapter.NAME)
                self.assertTrue(current.exists())
                self.assertTrue(staged.exists())
                api.stop.side_effect = None
                stop_launcher(root, root / "inbox", tripo_adapter.NAME)
            self.assertEqual(api.stop.call_args.args[0], "recorded-job")
            self.assertEqual((root / "inbox" / "radio.png").read_bytes(), b"source image")
            self.assertFalse(current.exists())

    def test_release_contains_pinned_payload(self):
        bootstrap, files = tripo_adapter.payload_files({})
        self.assertTrue(bootstrap.is_file())
        self.assertTrue(all(path.is_file() for path in files.values()))
        self.assertNotIn(b"\r", bootstrap.read_bytes())

    def test_shared_prompt_returns_with_the_image_that_needs_retry(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            session = root / "processing"
            sources = session / "sources"
            sources.mkdir(parents=True)
            sidecar = {"original": "scene.txt", "sha256": "prompt-hash"}
            items = []
            for name in ("scene.jpg", "scene.png"):
                (sources / name).touch()
                items.append({"original": name, "name": f"source-{name}", "sha256": name,
                              "sidecars": [sidecar]})
            (sources / "scene.txt").write_text("chair,lamp")
            inbox, completed = root / "inbox", root / "completed"
            workflow.retry_or_complete(session, items, {"source-scene.jpg": "scene"},
                                       inbox, completed)
            self.assertTrue((completed / "scene.jpg").exists())
            self.assertTrue((inbox / "scene.png").exists())
            self.assertEqual((inbox / "scene.txt").read_text(), "chair,lamp")


if __name__ == "__main__":
    unittest.main()
