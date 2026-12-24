"""Private memory-gap diagnostics, independent of experiment grading."""

import re
from dataclasses import dataclass
from pathlib import Path

from onoda.adapters.pi.vte import job_failed, vte_job_counts
from onoda.canonical import sha256_digest
from onoda.errors import OnodaError
from onoda.science.orca_broker import BrokerJournalEntry
from onoda.science.orca_local import read_produced
from onoda.store import Store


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
