"""Dispersed job lifecycle and SSH transport for creative pipeline adapters."""

import hashlib
import hmac
import json
import math
import os
import re
import secrets
import subprocess
import time
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import quote, urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener
from uuid import UUID


API = "https://api.dispersed.com"
TERMINAL = {"COMPLETED", "CANCELLED", "FAILED"}
SSH_RECIPE = "019c6e12-aa90-4569-8b74-e6d558c72e05"
SSH_IMAGE = "dispersednetwork/pytorch-pytorch:2.7.1-cuda12.8-cudnn9-runtime"


# Relative GPU throughput hints for independent, GPU-bound image batches.
# Actual TripoSplat performance varies with the scene, CUDA stack, and node.
GPU_SPEED_HINTS = {
    "RTX 5090": 2.6, "RTX 4090": 2.0, "RTX 5080": 1.55,
    "RTX 4080": 1.45, "RTX 5070 Ti": 1.25, "RTX 4070 Ti": 1.05,
    "RTX 3090 Ti": 1.1, "RTX 3090": 1.0, "RTX 3080 Ti": 0.95,
    "RTX 3080": 0.85, "RTX 4070": 0.9, "RTX 5060 Ti": 0.8,
    "RTX A6000": 1.0, "RTX 6000 Ada": 1.7, "RTX PRO 6000": 2.5,
    "A100": 1.5, "H100": 2.5, "H200": 2.5, "L40S": 1.7, "L40": 1.6,
}


def throughput_hint(label):
    # Match longer model names first, so Ti variants use their own weight.
    for model in sorted(GPU_SPEED_HINTS, key=len, reverse=True):
        if re.search(r"\b" + re.escape(model) + r"\b", label, re.IGNORECASE):
            return GPU_SPEED_HINTS[model]
    return 1.0


def rank_offer(offer, image_count):
    hardware = offer["hardware_summary"]
    workers = min(hardware["gpu_count"], image_count)
    return (workers * throughput_hint(hardware["gpu_model_label"]),
            -offer["pricing"]["hourly_rate_usd"],
            offer["availability"]["available_count"])


class DispersedError(RuntimeError):
    pass


class NoCompatibleOffer(DispersedError):
    pass


class WorkerTransportError(DispersedError):
    pass


class AssignmentTimeout(DispersedError):
    """Dispersed confirmed that assignment expired before any job run existed."""

    def __init__(self, status, reason):
        self.status = status
        self.reason = reason
        super().__init__(f"Job ended before a worker was assigned ({status}): {reason}")


def offer_key(offer):
    hardware = offer["hardware_summary"]
    return (hardware["gpu_registry_uuid"], hardware["gpu_count"], offer["region_code"])


def status_detail(record):
    reason = record.get("status_reason") or record.get("failed_reason") or record.get("cancelled_reason")
    return f"{record['status']}: {reason}" if reason else record["status"]


def api_error_detail(error, public_key, secret_key):
    # Only report textual error messages from structured provider responses.
    # Do not dump request bodies, raw HTML, response headers, or credentials.
    try:
        payload = json.loads(error.read(16384))
    except (ValueError, OSError, UnicodeError):
        return ""
    if not isinstance(payload, dict):
        return ""
    messages = []
    for key in ("detail", "message", "title", "error", "error_description"):
        value = payload.get(key)
        if isinstance(value, str):
            messages.append(value)
        elif isinstance(value, dict):
            for field in ("message", "detail", "description"):
                if isinstance(value.get(field), str):
                    messages.append(value[field])
    validation = payload.get("errors")
    if isinstance(validation, list):
        for item in validation:
            if isinstance(item, dict):
                message = item.get("message") or item.get("msg") or item.get("detail")
                if isinstance(message, str):
                    field = item.get("field") or item.get("loc")
                    if isinstance(field, list):
                        field = ".".join(str(part) for part in field)
                    messages.append(f"{field}: {message}" if isinstance(field, str) else message)
            elif isinstance(item, str):
                messages.append(item)
    detail = " | ".join(dict.fromkeys(" ".join(message.split()) for message in messages if message.strip()))
    for credential in (public_key, secret_key):
        if credential:
            detail = detail.replace(credential, "[redacted]")
    detail = re.sub(r"\b(?:pk_|sk_)[A-Za-z0-9_-]+", "[redacted]", detail)
    return detail[:600]


class RejectRedirect(HTTPRedirectHandler):
    def redirect_request(self, request, file, code, message, headers, new_url):
        return None


def signed_request(method, path, query, body, public_key, secret_key, timestamp=None, nonce=None):
    query_string = urlencode(sorted(query.items()), quote_via=quote)
    payload = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False).encode() if body is not None else b""
    timestamp = timestamp or str(time.time_ns() // 1_000_000)
    nonce = nonce or secrets.token_hex(16)
    message = "|".join((public_key, timestamp, nonce, method, path, query_string, hashlib.sha256(payload).hexdigest()))
    signature = hmac.new(secret_key.encode(), message.encode(), hashlib.sha256).hexdigest()
    headers = {"X-API-Key": public_key, "X-Time": timestamp, "X-Nonce": nonce, "X-Signature": signature,
               "Accept": "application/json", "Content-Type": "application/json"}
    url = API + path + ("?" + query_string if query_string else "")
    return Request(url, data=payload if body is not None else None, headers=headers, method=method)


class Dispersed:
    def __init__(self, public_key, secret_key):
        self.public_key = public_key
        self.secret_key = secret_key
        self.opener = build_opener(RejectRedirect())

    def request(self, method, path, query=None, body=None):
        request = signed_request(method, path, query or {}, body, self.public_key, self.secret_key)
        try:
            with self.opener.open(request, timeout=25) as response:
                return json.load(response)
        except HTTPError as error:
            detail = api_error_detail(error, self.public_key, self.secret_key)
            message = f"Dispersed returned HTTP {error.code} for {method} {path}."
            if detail:
                message += f" {detail}"
            raise DispersedError(message) from None

    def available_offers(self, vram, rate_limit, gpu_label, *, ram=16, storage=24,
                         region_code=None, max_gpu_count=4, image_count=1):
        filters = {
            "filter[min_gpu_count]": 1, "filter[max_gpu_count]": max_gpu_count,
            "filter[min_vram_gb]": vram, "filter[min_ram_gb]": ram,
            "filter[min_storage_gb]": storage,
            "filter[workload_image]": SSH_IMAGE.split(":", 1)[0],
            "filter[workload_tag]": SSH_IMAGE.split(":", 1)[1], "limit": 50,
        }
        if rate_limit is not None:
            filters["filter[max_hourly_rate_usd]"] = rate_limit
        if gpu_label:
            filters["filter[gpu_name]"] = gpu_label

        choices = []
        page = 1
        while True:
            response = self.request("GET", "/v1/compute/offers", {**filters, "page": page})
            for offer in response["data"]:
                hardware = offer["hardware_summary"]
                rate = offer["pricing"]["hourly_rate_usd"]
                count = hardware["gpu_count"]
                if (
                    offer["availability"]["available_count"] > 0
                    and 1 <= count <= max_gpu_count
                    and hardware.get("gpu_registry_uuid")
                    and hardware["min_gpu_vram_gib"] >= vram
                    and hardware.get("ram_gib", 0) >= ram * min(count, image_count)
                    and (region_code is None or offer["region_code"] == region_code)
                    and math.isfinite(rate) and rate >= 0
                    and (rate_limit is None or rate <= rate_limit)
                ):
                    choices.append(offer)
            if not response["data"] or page * response["limit"] >= response["total"]:
                break
            page += 1
        return sorted(choices, key=lambda offer: rank_offer(offer, image_count), reverse=True)

    def quote(self, vram, rate_limit, gpu_label, **options):
        choices = self.available_offers(vram, rate_limit, gpu_label, **options)
        if not choices:
            price = "no price ceiling" if rate_limit is None else f"at most {rate_limit:.2f}/hour"
            raise NoCompatibleOffer(
                f"No compatible node available ({vram} GiB per GPU, "
                f"up to {options.get('max_gpu_count', 4)} GPU(s), {price})."
            )
        return choices[0]

    def wait_for_offer(self, vram, rate_limit, gpu_label, *, wait_seconds=120,
                       attempted=(), **options):
        attempted = set(attempted)
        started = time.monotonic()
        deadline = started + wait_seconds
        while True:
            choices = self.available_offers(vram, rate_limit, gpu_label, **options)
            fresh = [offer for offer in choices if offer_key(offer) not in attempted]
            if fresh:
                return fresh[0]
            seconds = deadline - time.monotonic()
            # Prefer a different hardware/region combination. If no alternative
            # comes online after a short refresh window, a previous configuration
            # may now have available capacity and is eligible again.
            if choices and (time.monotonic() - started >= 30 or seconds <= 0):
                print("      No different configuration available; retrying the best current quote.", flush=True)
                return choices[0]
            if seconds <= 0:
                price = "no price ceiling" if rate_limit is None else f"at most {rate_limit:.2f}/hour"
                raise NoCompatibleOffer(
                    f"No compatible GPU configuration available ({vram} GiB per GPU, "
                    f"up to {options.get('max_gpu_count', 4)} GPU(s), {price})."
                )
            waiting_for = "a different GPU configuration" if choices else "compatible GPU capacity"
            print(f"      Waiting for {waiting_for} ({int(seconds)}s remaining)...", flush=True)
            time.sleep(min(15, seconds))

    def create(self, title, offer, public_ssh_key, allowed_ips, *, ram=16, storage=24, image_count=1):
        hardware = offer["hardware_summary"]
        count = hardware["gpu_count"]
        parameters = {"sshkey": public_ssh_key, "allowed_ips": allowed_ips}
        return self.request("POST", f"/v1/job-recipes/{SSH_RECIPE}/cook", body={
            "title": title, "task": "PERSISTENT",
            "min_gpu_count": count, "max_gpu_count": count, "max_node_count": 1,
            "gpu_registry_uuid": str(UUID(hardware["gpu_registry_uuid"])),
            "min_vram_gb": hardware["min_gpu_vram_gib"],
            "min_ram_gb": ram * min(count, image_count), "min_storage_gb": storage,
            "allowed_region_codes": [offer["region_code"]],
            "max_timeout_assign_ms": 300_000, "max_timeout_start_ms": 600_000,
            "parameters": {"type": "docker", "parameters": parameters},
        })

    def job(self, job_id):
        return self.request("GET", f"/v1/jobs/{UUID(job_id)}")

    def find(self, title):
        jobs = self.request("GET", "/v1/jobs", {"filter[title]": title, "limit": 2})["data"]
        return [job for job in jobs if job.get("title") == title]

    def runs(self, job_id):
        return self.request("GET", "/v1/job-runs", {"filter[job_uuid]": str(UUID(job_id)), "limit": 20})["data"]

    def ready_run(self, job_id, deadline, rate_limit):
        previous_job = None
        previous_runs = {}
        while time.monotonic() < deadline:
            job = self.job(job_id)
            detail = status_detail(job)
            if detail != previous_job:
                print(f"      Job status: {detail}", flush=True)
                previous_job = detail
            runs = self.runs(job_id)
            if job["status"] in TERMINAL:
                reason = job.get("status_reason") or "No reason provided by Dispersed"
                if "assignment timeout" in reason.casefold() and not runs and not job.get("started_at"):
                    raise AssignmentTimeout(job["status"], reason)
                run_details = "; ".join(f"{run['uuid']}: {status_detail(run)}" for run in runs)
                message = f"Job ended before SSH was ready ({job['status']}): {reason}."
                if run_details:
                    message += f" Worker states: {run_details}."
                raise DispersedError(message)
            for run in runs:
                run_detail = status_detail(run)
                if previous_runs.get(run["uuid"]) != run_detail:
                    print(f"      Dispersed run {run['uuid']}: {run_detail}", flush=True)
                    previous_runs[run["uuid"]] = run_detail
                if run["status"] in TERMINAL:
                    continue
                for name in ("hourly_rate_usd", "prep_hourly_rate_usd"):
                    rate = run.get(name)
                    if rate is not None and (not math.isfinite(rate) or rate < 0):
                        raise DispersedError("The assigned worker reported an invalid hourly rate.")
                    if rate is not None and rate_limit is not None and rate > rate_limit:
                        raise DispersedError(f"Assigned rate {rate:.3f}/hour exceeds the configured ceiling.")
                endpoint = ssh_endpoint(run)
                if run["status"] == "RUNNING" and endpoint and run.get("hourly_rate_usd") is not None:
                    print(f"      Assigned compute rate: {run['hourly_rate_usd']:.3f}/hour (Dispersed quote)", flush=True)
                    return run, endpoint
            time.sleep(min(5, max(0, deadline - time.monotonic())))
        raise TimeoutError(f"The controller window elapsed waiting for Dispersed to start. Last job status: "
                           f"{previous_job or 'unavailable'}.")

    def stop(self, job_id, reason):
        last_error = None
        for _ in range(6):
            try:
                job = self.job(job_id)
                active = [run for run in self.runs(job_id) if run["status"] not in TERMINAL]
                if job["status"] in TERMINAL and not active:
                    return
                if job["status"] not in TERMINAL:
                    try:
                        self.request("PUT", f"/v1/jobs/{UUID(job_id)}/cancel", body={"reason": reason})
                    except (DispersedError, OSError) as error:
                        last_error = error
                for run in active:
                    if run["status"] != "CANCELLING":
                        try:
                            self.request("PUT", f"/v1/job-runs/{UUID(run['uuid'])}/cancel", body={"reason": reason})
                        except (DispersedError, OSError) as error:
                            last_error = error
            except (DispersedError, OSError) as error:
                last_error = error
            time.sleep(3)
        raise DispersedError(f"Could not verify GPU shutdown for {job_id}. Check the Dispersed console.") from last_error

    def cost(self, run_id):
        return self.request("GET", f"/v1/job-runs/{UUID(run_id)}/cost-summary")


def ssh_endpoint(run):
    ports = run.get("node_urls") or []
    tcp = [port for port in ports if port["protocol"].lower() in {"tcp", "ssh"} and not port.get("tls")]
    marked = [port for port in tcp if port["protocol"].lower() == "ssh" or "ssh" in (port.get("description") or "").lower()]
    candidates = marked or tcp
    if len(candidates) != 1:
        return None
    candidate = candidates[0]
    host = candidate["hostname"]
    port = candidate["port"]
    if not re.fullmatch(r"[A-Za-z0-9.-]+\.proxy\.dispersed\.com", host) or not isinstance(port, int) or not 0 < port < 65536:
        raise DispersedError("The assigned SSH endpoint has an unexpected hostname or port.")
    return host, port


def transport_detail(error):
    stderr = getattr(error, "stderr", None)
    if isinstance(stderr, bytes):
        stderr = stderr.decode("utf-8", "replace")
    message = " | ".join(line.strip() for line in (stderr or "").splitlines() if line.strip())
    if isinstance(error, subprocess.TimeoutExpired):
        base = f"SSH/SCP timed out after {error.timeout:.0f}s"
    else:
        base = f"SSH/SCP exited with code {error.returncode}"
    return f"{base}: {message[:600]}" if message else base


class SSH:
    def __init__(self, endpoint, key, workdir, timeout, *, username="dispersed"):
        host, self.port = endpoint
        if not re.fullmatch(r"[a-z_][a-z0-9_-]*", username):
            raise DispersedError("Invalid SSH username.")
        self.target = f"{username}@{host}"
        self.workdir = Path(workdir)
        self.timeout = timeout
        self.environment = {name: value for name, value in os.environ.items() if not name.upper().startswith("DISPERSED_")}
        self.options = ["-F", "none", "-i", str(key), "-o", "BatchMode=yes", "-o", "IdentitiesOnly=yes",
                        "-o", "StrictHostKeyChecking=accept-new", "-o", "UserKnownHostsFile=known_hosts",
                        "-o", "ForwardAgent=no", "-o", "ClearAllForwardings=yes",
                        "-o", "ConnectTimeout=10", "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=4"]

    def command(self, command, limit=35, output=None):
        return subprocess.run(["ssh", *self.options, "-p", str(self.port), self.target, command],
                              cwd=self.workdir, env=self.environment, check=True, timeout=min(limit, self.timeout()),
                              stdout=output if output else subprocess.PIPE, stderr=subprocess.PIPE).stdout

    def retry_transport(self, action, label):
        # Retries are safe only for read-only commands or re-uploading the same
        # inputs before the worker has started. Do not replay a launch command.
        for attempt in range(1, 5):
            try:
                return action()
            except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as error:
                detail = transport_detail(error)
                if isinstance(error, subprocess.CalledProcessError) and error.returncode != 255:
                    raise DispersedError(f"{label}: {detail}") from None
                if attempt == 4:
                    raise WorkerTransportError(f"{label} failed after four connection attempts: {detail}") from None
                delay = min(4 * attempt, self.timeout())
                print(f"      {label}: {detail}. Reconnecting in {delay:.0f}s "
                      f"(retry {attempt}/3)...", flush=True)
                time.sleep(delay)

    def read_command(self, command, limit=35, output=None):
        def read():
            if output is not None:
                output.seek(0)
                output.truncate()
            return self.command(command, limit=limit, output=output)
        return self.retry_transport(read, "Worker read")

    def upload(self, files, remote):
        def transfer():
            subprocess.run(["scp", *self.options, "-P", str(self.port), *map(str, files), f"{self.target}:{remote}/"],
                           cwd=self.workdir, env=self.environment, check=True, timeout=self.timeout(),
                           stderr=subprocess.PIPE)
        self.retry_transport(transfer, "Input upload")
