"""Submit one persistent SSH job, stream back verified assets, and stop it."""

import json
from ipaddress import ip_network
import shlex
import subprocess
import tarfile
import time
from pathlib import Path
from uuid import uuid4

from dispersed_client import (AssignmentTimeout, DispersedError, NoCompatibleOffer,
                              SSH, WorkerTransportError, offer_key, status_detail, transport_detail)


def json_file(path, value):
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(value, indent=2, ensure_ascii=False), encoding="utf-8")
    temporary.replace(path)


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def remaining(deadline):
    seconds = deadline - time.monotonic()
    if seconds <= 0:
        raise TimeoutError("The configured job window elapsed.")
    return seconds


def recover_files(ssh, remote, session, records, adapter, destinations):
    folders = [Path(record["input"]).stem for record in records]
    arguments = " ".join(shlex.quote(name) for name in folders)
    archive = session / "recovering.tar"
    scratch = session / f"recovery-{uuid4().hex}"
    scratch.mkdir()
    with archive.open("wb") as stream:
        ssh.read_command(f"cd {remote}/jobs/datasets && tar -cf - -- {arguments}",
                    limit=getattr(adapter, "RECOVERY_SECONDS", 180), output=stream)
    with tarfile.open(archive, "r:") as stream:
        members = stream.getmembers()
        if any(Path(part.name).parts[:1] not in [(folder,) for folder in folders]
               or not (part.isfile() or part.isdir()) for part in members):
            raise ValueError("Unexpected files in the worker archive.")
        stream.extractall(scratch, members, filter="data")
    for record, name in zip(records, folders):
        adapter.verify(scratch / name, record)
        dest = destinations / name
        if dest.exists():
            adapter.verify(dest, record)
        else:
            (scratch / name).rename(dest)
        yield record["input"], dest
    archive.unlink()
    if not any(scratch.iterdir()):
        scratch.rmdir()


def source_groups(items):
    groups = {}
    for item in items:
        for source in [item, *item.get("sidecars", [])]:
            group = groups.setdefault(source["original"], (source["sha256"], set()))
            if group[0] != source["sha256"]:
                raise ValueError(f"Source changed during preparation: {source['original']}")
            group[1].add(item["name"])
    return groups


def retry_or_complete(session, items, recovered, inbox, completed):
    held = []
    for original, (_, consumers) in source_groups(items).items():
        source = session / "sources" / original
        if not source.is_file():
            continue
        target = (completed if consumers.issubset(recovered) else inbox) / original
        if target.exists():
            held.append(source)
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        source.rename(target)
    if held:
        print(f"Some originals remain in {session / 'sources'} because a destination filename already exists.", flush=True)


def stop_recorded(api, journal, reason):
    job_id = journal.get("job_id")
    if not job_id and journal.get("submitted"):
        matches = api.find(journal["title"])
        if len(matches) != 1:
            raise DispersedError(f"Submission outcome is unknown. Check the console for {journal['title']} before retrying.")
        job_id = matches[0]["uuid"]
    if job_id:
        api.stop(job_id, reason)


def connect_worker(endpoint, identity, session, deadline, remote, preferred_username=None):
    # Current Dispersed images use dispersed. Earlier SSH recipes used duser.
    usernames = (preferred_username,) if preferred_username else ("dispersed", "duser")
    probe_until = min(deadline, time.monotonic() + 75)
    last_error = None
    while time.monotonic() < probe_until:
        for username in usernames:
            if time.monotonic() >= probe_until:
                break
            ssh = SSH(endpoint, identity, session, lambda: remaining(deadline), username=username)
            try:
                ssh.command(f"mkdir -p {remote}", limit=min(15, max(1, probe_until - time.monotonic())))
                print(f"      Connected to worker as {username}", flush=True)
                return ssh
            except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as error:
                last_error = error
        if time.monotonic() < probe_until:
            time.sleep(min(4, probe_until - time.monotonic()))
    detail = (getattr(last_error, "stderr", None) or b"").decode("utf-8", "replace").strip()
    message = "Could not open SSH to the worker with the configured key and allowlist."
    if detail:
        message += f" {detail.splitlines()[-1]}"
    raise DispersedError(message) from None


def reserve_worker(api, adapter, settings, rate_limit, item_count, title, session,
                   active, journal, key_text, allowed_ips, deadline):
    history_path = session / "assignment-attempts.json"
    attempts = []
    attempted = set()
    max_attempts = settings.get("assignment_attempts", 4)
    requirements = dict(getattr(adapter, "COMPUTE", {}))
    quote_options = dict(requirements)
    if settings.get("region_code"):
        quote_options["region_code"] = settings["region_code"]

    for number in range(1, max_attempts + 1):
        remaining(deadline)
        if number > 1:
            print("      Rechecking live capacity for a different GPU configuration.", flush=True)
        # There is only one current job in the active journal. Earlier attempts
        # must be confirmed terminal before replacing it, so Stop cannot lose a job.
        journal.clear()
        journal.update(title=f"{title} attempt {number}", session=str(session), submitted=False)
        json_file(active, journal)
        attempt = {"attempt": number, "title": journal["title"], "status": "searching"}
        attempts.append(attempt)
        json_file(history_path, attempts)
        print(f"      Assignment attempt {number}/{max_attempts}", flush=True)
        try:
            offer = api.wait_for_offer(
                settings.get("min_vram_gib", adapter.MIN_VRAM_GIB), rate_limit,
                settings.get("gpu_label"), wait_seconds=min(settings.get("offer_wait_seconds", 120), remaining(deadline)),
                attempted=attempted, max_gpu_count=settings.get("max_gpu_count", 4),
                image_count=item_count, **quote_options,
            )
            hardware = offer["hardware_summary"]
            count = hardware["gpu_count"]
            price = offer["pricing"]["hourly_rate_usd"]
            attempt.update(status="quoted", gpu=hardware["gpu_model_label"],
                           gpu_count=count, vram_per_gpu=hardware["min_gpu_vram_gib"],
                           region=offer["region_code"], quoted_hourly_rate=price)
            json_file(history_path, attempts)
            print(f"      {count} x {hardware['gpu_model_label']} ({hardware['min_gpu_vram_gib']} GiB each) "
                  f"in {offer['region_code']} quoted at {price:.2f}/hour", flush=True)
            print(f"      Up to {min(count, item_count)} parallel image workers.", flush=True)
            journal["submitted"] = True
            json_file(active, journal)
            # A known rejection has a definite outcome. A lost/5xx response
            # may have submitted a job and must be reconciled before retrying.
            try:
                job = api.create(journal["title"], offer, key_text, allowed_ips,
                                 image_count=item_count, **requirements)
            except DispersedError as error:
                if any(f"HTTP {code} " in str(error) for code in (400, 401, 403, 404, 422)):
                    journal["submitted"] = False
                    json_file(active, journal)
                raise
            journal["job_id"] = job["uuid"]
            attempt.update(status="submitted", job_id=job["uuid"])
            json_file(active, journal)
            json_file(session / "job.json", journal)
            json_file(history_path, attempts)
            print(f"      Job {job['uuid']}", flush=True)
            run, endpoint = api.ready_run(job["uuid"], deadline, rate_limit)
            journal["run_id"] = run["uuid"]
            attempt.update(status="ready", run_id=run["uuid"])
            json_file(active, journal)
            json_file(session / "job.json", journal)
            json_file(history_path, attempts)
            return run, endpoint
        except AssignmentTimeout as error:
            attempt.update(status="assignment_timeout", reason=error.reason, job_status=error.status)
            json_file(history_path, attempts)
            print(f"      Attempt {number} failed: {error}. No worker ran or received inputs.", flush=True)
            stop_recorded(api, journal, f"{title}: assignment timed out")
            attempt["shutdown_confirmed"] = True
            json_file(history_path, attempts)
            if number == max_attempts:
                raise DispersedError(
                    f"Dispersed could not assign a worker after {max_attempts} attempts. "
                    f"Last reason: {error.reason}. Retry history: {history_path}"
                ) from None
            attempted.add(offer_key(offer))
        except NoCompatibleOffer as error:
            attempt.update(status="no_offer", reason=str(error))
            json_file(history_path, attempts)
            print(f"      Attempt {number}: {error} No job submitted.", flush=True)
            if number == max_attempts:
                raise DispersedError(
                    f"No compatible worker was obtained after {max_attempts} attempts. "
                    f"Last reason: {error}. Retry history: {history_path}"
                ) from None
        except (Exception, KeyboardInterrupt) as error:
            attempt.update(status="failed_before_ready", reason=str(error))
            json_file(history_path, attempts)
            raise


def dispatch(api, adapter, root, settings, image_paths, rate_limit, max_minutes):
    bootstrap, payload = adapter.payload_files(settings)
    identity = Path(settings["identity_path"])
    key_text = identity.with_name(identity.name + ".pub").read_text(encoding="ascii").strip()
    if not identity.is_file() or not key_text.startswith(("ssh-ed25519 ", "ssh-rsa ", "ecdsa-sha2-")):
        raise ValueError("A local SSH private key and its matching .pub file are required.")
    allowed_ips = settings.get("allowed_ips")
    if not isinstance(allowed_ips, list) or not allowed_ips:
        raise ValueError("Set allowed_ips in the launcher settings to the controller's public IP or CIDR. Dispersed blocks SSH when it is omitted.")
    allowed_ips = [str(ip_network(address, strict=False)) for address in allowed_ips]

    inbox = root / "inbox"
    items = [adapter.manifest_entry(i, path.relative_to(inbox), path) for i, path in enumerate(image_paths, 1)]
    processing = root / "processing"
    processing.mkdir(exist_ok=True)
    active = processing / ".dispersed-active.json"
    batch_id = time.strftime("%Y%m%d-%H%M%S") + "-" + uuid4().hex[:8]
    title = f"{adapter.NAME} {batch_id}"
    session = processing / f"dispersed-{batch_id}"
    completed = root / "completed" / f"dispersed-{batch_id}"
    destinations = root / getattr(adapter, "RESULT_DIRECTORY", "datasets") / f"dispersed-{batch_id}"
    originals = source_groups(items)
    journal = {"title": title, "session": str(session), "submitted": False}
    try:
        with active.open("x", encoding="utf-8") as stream:
            json.dump(journal, stream)
    except FileExistsError:
        raise DispersedError("A Dispersed run needs attention. Use --stop to check the recorded job before trying again.") from None

    recovered = {}
    failed = None
    stop_confirmed = False
    phase = "input preparation"
    try:
        session.mkdir()
        json_file(session / "input-manifest.json", items)
        print(f"[1/5] Preparing {len(items)} images ({sum(item['bytes'] for item in items)/1e6:.1f} MB)", flush=True)
        for original, (checksum, _) in originals.items():
            source = inbox / original
            dest = session / "sources" / original
            dest.parent.mkdir(parents=True, exist_ok=True)
            source.rename(dest)
            if adapter.digest(dest) != checksum:
                raise ValueError(f"An input changed while preparing the job: {original}")
        bundle = session / "inputs.tar.gz"
        adapter.package(bundle, payload, session / "input-manifest.json", session / "sources")

        phase = "worker assignment"
        print("[2/5] Finding and submitting a Dispersed compute node", flush=True)
        deadline = time.monotonic() + max_minutes * 60
        run, endpoint = reserve_worker(api, adapter, settings, rate_limit, len(items), title,
                                       session, active, journal, key_text, allowed_ips, deadline)
        phase = "SSH connection"
        remote = f"/tmp/creative-lab-{batch_id}"
        ssh = connect_worker(endpoint, identity, session, deadline, remote, settings.get("ssh_username"))
        phase = "upload and worker startup"
        print("[3/5] Uploading inputs and starting the pipeline", flush=True)
        ssh.upload((bundle, bootstrap), remote)
        ssh.command(f"cd {remote}; nohup bash bootstrap.sh > worker.log 2>&1 < /dev/null &")

        phase = "processing and output recovery"
        print("[4/5] Processing and recovering verified exports", flush=True)
        destinations.mkdir(parents=True)
        reported = None
        last_phase = None
        expected = {item["name"] for item in items}
        while True:
            raw = ssh.read_command(f"cd {remote} && if test -f bootstrap.exit; then cat bootstrap.exit; fi")
            exit_code = int(raw) if raw.strip() else None
            raw = ssh.read_command(f"cd {remote} && if test -f progress.json; then cat progress.json; else printf '{{}}'; fi")
            status = json.loads(raw)
            if status.get("phase") and status["phase"] != last_phase:
                last_phase = status["phase"]
                print(f"      {last_phase}", flush=True)
            progress = status.get("runs", [])
            ready = [record for record in progress if record["state"] == "complete" and record["input"] not in recovered]
            if any(record["input"] not in expected for record in ready):
                raise ValueError("The worker reported an unknown input.")
            if len(progress) != reported:
                print(f"      {len(progress)}/{len(items)} processed, {len(recovered)} verified on this PC", flush=True)
                reported = len(progress)
            recovery_batch = getattr(adapter, "RECOVERY_BATCH", 6)
            if len(ready) >= recovery_batch or (exit_code is not None and ready):
                for name, dest in recover_files(ssh, remote, session, ready[:recovery_batch * 2], adapter, destinations):
                    recovered[name] = dest.name
                    json_file(session / "recovered.json", recovered)
                continue
            if exit_code is not None:
                (session / "worker.log").write_bytes(ssh.read_command(f"tail -n 200 {remote}/worker.log"))
                report = ssh.read_command(f"if test -f {remote}/batch-report.json; then cat {remote}/batch-report.json; fi")
                if report:
                    (session / "batch-report.json").write_bytes(report)
                if exit_code or len(recovered) != len(items):
                    for record in progress:
                        if record["state"] == "failed" and record.get("error"):
                            print(f"      {record['input']}: {record['error']}", flush=True)
                    raise DispersedError(f"Recovered {len(recovered)}/{len(items)} images; worker exit code {exit_code}. "
                                         f"See {session / 'worker.log'}.")
                break
            remaining(deadline)
            time.sleep(5)
    except (Exception, KeyboardInterrupt) as error:
        if isinstance(error, (subprocess.CalledProcessError, subprocess.TimeoutExpired)):
            failed = WorkerTransportError(transport_detail(error))
        else:
            failed = error
        reason = str(failed) or type(failed).__name__
        provider_state = {}
        if isinstance(failed, WorkerTransportError) and journal.get("job_id"):
            try:
                provider_state["job"] = status_detail(api.job(journal["job_id"]))
                provider_state["runs"] = [status_detail(run) for run in api.runs(journal["job_id"])]
                print(f"      Provider state: {provider_state['job']}; workers: "
                      f"{', '.join(provider_state['runs']) or 'none'}", flush=True)
            except (DispersedError, OSError):
                print("      Could not retrieve the current provider state.", flush=True)
        print(f"      Failure during {phase}: {reason}", flush=True)
        if session.is_dir():
            try:
                json_file(session / "failure.json", {"phase": phase, "reason": reason,
                                                      "type": type(failed).__name__, "job_id": journal.get("job_id"),
                                                      "provider_state": provider_state})
            except OSError:
                print("      Could not save the failure report; see the console message above.", flush=True)
    finally:
        print("[5/5] Stopping the Dispersed worker", flush=True)
        try:
            stop_recorded(api, journal, f"{title} local controller finished")
            stop_confirmed = True
            if journal.get("run_id"):
                try:
                    json_file(session / "cost-summary.json", api.cost(journal["run_id"]))
                except (DispersedError, OSError):
                    print("      Final cost is available under this job run in Dispersed.", flush=True)
        except (Exception, KeyboardInterrupt) as error:
            json_file(active, journal)
            print(f"      {error}", flush=True)
        finally:
            retry_or_complete(session, items, recovered, inbox, completed)
            if stop_confirmed:
                (session / "inputs.tar.gz").unlink(missing_ok=True)
                active.unlink(missing_ok=True)
    if failed:
        if stop_confirmed:
            print(f"      Shutdown confirmed. {len(recovered)}/{len(items)} images verified; "
                  "remaining originals returned to inbox or retained under processing if a name conflicts.", flush=True)
        raise failed
    if not stop_confirmed:
        raise DispersedError("The exports were recovered, but GPU shutdown still needs verification.")
    print(f"Complete. {len(recovered)} verified {getattr(adapter, 'RESULT_LABEL', 'export pairs')}.\n{destinations}", flush=True)
