"""Private memory-gap diagnostics, independent of experiment grading."""

import json
import os
import re
import sys
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from threading import Event

from onoda.adapters.pi.vte import job_failed, vte_job_counts
from onoda.canonical import sha256_digest
from onoda.errors import OnodaError
from onoda.science.orca_broker import BrokerJournalEntry
from onoda.science.orca_local import read_produced
from onoda.store import Store


@contextmanager
def trace_host_clock(path: Path) -> Iterator[None]:
    """Keep host clock evidence outside the signed Pi spool and public handoff."""
    # Darwin MONOTONIC_RAW advances during sleep. Linux MONOTONIC_RAW does not.
    elapsed, awake = {
        "darwin": ("CLOCK_MONOTONIC_RAW", "CLOCK_UPTIME_RAW"),
        "linux": ("CLOCK_BOOTTIME", "CLOCK_MONOTONIC"),
    }.get(sys.platform, (None, None))
    if not (elapsed and awake and hasattr(time, elapsed) and hasattr(time, awake)):
        elapsed = awake = None
    stop = Event()
    origin: int | None = None

    def sample(phase: str) -> None:
        nonlocal origin
        utc_ns = time.time_ns()
        mono_ns = time.monotonic_ns()
        estimate = None
        if elapsed and awake:
            offset = time.clock_gettime_ns(getattr(time, elapsed)) - time.clock_gettime_ns(
                getattr(time, awake)
            )
            if origin is None:
                origin = offset
            estimate = offset - origin
        row = {
            "schema": "onoda.host-clock/1",
            "phase": phase,
            "utc_ns": utc_ns,
            "monotonic_ns": mono_ns,
            "elapsed_clock": elapsed,
            "awake_clock": awake,
            "suspend_estimate_ns": estimate,
        }
        stream.write(json.dumps(row) + "\n")
        stream.flush()

    def monitor() -> None:
        while not stop.wait(1):
            sample("sample")

    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as stream, ThreadPoolExecutor(max_workers=1) as pool:
        sample("start")
        worker = pool.submit(monitor)
        try:
            yield
        finally:
            stop.set()
            worker.result()
            sample("end")


@dataclass(frozen=True)
class JobDiagnostics:
    receipt_jobs: int
    receipt_failures: int
    host_executions: int
    host_failed_ids: list[str]
    host_timeout_ids: list[str]
    host_unclassified_ids: list[str]
    unspooled_ids: list[str]
    host_unclassified_reasons: dict[str, str]


def reconcile_jobs(
    store: Store, run_id: str, entries: tuple[BrokerJournalEntry, ...], jobs: Path
) -> JobDiagnostics:
    receipts = vte_job_counts(store, run_id)
    unspooled = {
        job
        for event in store.events(run_id)
        if event.type == "pi.broker-unspooled"
        for job in event.payload["jobs"]
    }
    executions = 0
    failed: list[str] = []
    timeouts: list[str] = []
    unknown: dict[str, str] = {}
    for entry in entries:
        if entry.event != "reply" or not entry.executed_here:
            continue
        executions += 1
        job = entry.job_id
        assert job is not None and entry.output_sha256 is not None
        if entry.reason == "timeout":
            timeouts.append(job)
        if entry.status == "failed":
            failed.append(job)
            continue
        if job in unspooled:
            log = _host_log(jobs, entry)
            if isinstance(log, str):
                unknown[job] = log
                continue
        else:
            log = store.get_bytes(entry.output_sha256)
        if job_failed(entry.status, log):
            failed.append(job)
    return JobDiagnostics(
        receipts.jobs,
        receipts.failed,
        executions,
        failed,
        timeouts,
        list(unknown),
        sorted(unspooled),
        unknown,
    )


def _host_log(jobs: Path, entry: BrokerJournalEntry) -> bytes | str:
    """An unspooled log is outside the store. Only its journal digest binds it to the job."""
    sid = entry.scheduler_job_id
    if not sid or not re.fullmatch(r"job-[0-9]+", sid):
        return "invalid_job_id"
    path = jobs / sid / "job.out"
    try:
        if path.parent.is_symlink():
            return "read_refused"
        data = read_produced(path)
    except (OnodaError, OSError):
        return "read_refused"
    return data if sha256_digest(data) == entry.output_sha256 else "digest_mismatch"
