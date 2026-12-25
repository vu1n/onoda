"""Synthetic launch, disconnect and memory-gap accounting evidence."""

import json
from dataclasses import replace
from types import SimpleNamespace

import pytest
from test_pi_ingest_vte import JOURNAL, ingest, make_store, reply, vte_run

from onoda.adapters.pi import run, runtime
from onoda.adapters.pi.vte_diagnostics import JobDiagnostics, reconcile_jobs
from onoda.canonical import sha256_digest
from onoda.science.orca_broker import BrokerJournalEntry, BrokerReply, OrcaBroker


@pytest.mark.parametrize(
    ("timeout", "code", "kind"),
    [(True, -1, "timeout"), (False, -1, "signal"), (False, 2, "error"), (False, 0, "ok")],
)
def test_launch_outcomes(monkeypatch, tmp_path, timeout, code, kind):
    ticks = iter([10, 90, 100, 140])
    clock = SimpleNamespace(monotonic_ns=lambda: next(ticks))
    monkeypatch.setattr(runtime, "time", clock)
    monkeypatch.setattr(run, "time", clock)

    def communicate(**kw):
        if timeout and kw:
            raise runtime.subprocess.TimeoutExpired("synthetic", kw["timeout"])
        return "", ""

    proc = SimpleNamespace(communicate=communicate, pid=123, returncode=code)
    monkeypatch.setattr(runtime.subprocess, "Popen", lambda *a, **kw: proc)
    monkeypatch.setattr(runtime, "_kill_group", lambda pid: None)
    prepared = SimpleNamespace(
        env={run.ENV_BROKER: "unused"},
        argv=(),
        cwd=tmp_path,
        spool_key=b"",
        spool_dir=tmp_path / "spool",
        session_dir=tmp_path,
    )
    broker = SimpleNamespace(serve=lambda path: None, close=lambda: None, reply_disconnects=1)
    result = run._launch_with_broker(prepared, broker, 1.25)
    assert result.timed_out is timeout
    assert result.metrics == runtime.LaunchMetrics(1250000000, 80, kind, 1250000010, 40, 1)


@pytest.mark.parametrize("error", [BrokenPipeError, ConnectionResetError])
def test_reply_disconnect_is_observed_and_propagated(error):
    broker = SimpleNamespace(reply_disconnects=0)

    def write(data):
        raise error

    with pytest.raises(error):
        OrcaBroker._send(broker, SimpleNamespace(write=write), BrokerReply(status="refused"))
    assert broker.reply_disconnects == 1


def test_unspooled_host_work_does_not_become_a_receipt(tmp_path):
    store, task = make_store(tmp_path / "store")
    sb = vte_run(tmp_path / "w")
    private = b"SYNTHETIC host-only incomplete output"
    journal = (
        *JOURNAL,
        reply("j0003", "synthetic", b"", status="failed"),
        reply("j0004", "synthetic", private),
    )
    ingest(store, task, sb.dir, journal)
    entries = tuple(
        BrokerJournalEntry(
            seq=i,
            event="reply",
            job_id=j.job_id,
            key="synthetic",
            status=j.status,
            executed_here=j.executed_here,
            cache_hit=j.cache_hit,
            reason="timeout" if j.job_id == "j0003" else None,
            scheduler_job_id=f"job-{i:05}",
            output_sha256=f"sha256:{j.output_sha256}" if j.job_id else None,
        )
        for i, j in enumerate(journal, 1)
    )
    jobs = tmp_path / "jobs"
    expected = JobDiagnostics(
        2,
        2,
        3,
        ["j0001", "j0003"],
        ["j0003"],
        ["j0004"],
        ["j0003", "j0004"],
        {"j0004": "read_refused"},
    )
    assert reconcile_jobs(store, "pi-run", entries, jobs) == expected
    log = jobs / entries[-1].scheduler_job_id / "job.out"
    log.parent.mkdir(parents=True)
    log.write_bytes(b"tampered synthetic log")
    expected = replace(expected, host_unclassified_reasons={"j0004": "digest_mismatch"})
    assert reconcile_jobs(store, "pi-run", entries, jobs) == expected
    log.write_bytes(private)
    result = reconcile_jobs(store, "pi-run", entries, jobs)
    assert result.host_failed_ids == ["j0001", "j0003", "j0004"]
    assert result.host_unclassified_ids == []
    assert result.receipt_jobs == 2
    assert not store.has_object(sha256_digest(private))
    (tmp_path / "another-link").hardlink_to(log)
    refused = reconcile_jobs(store, "pi-run", entries, jobs)
    assert refused.host_unclassified_ids == ["j0004"]
    assert refused.host_unclassified_reasons == {"j0004": "read_refused"}
    assert not store.has_object(sha256_digest(private))


@pytest.fixture
def memory_cell():
    import runpy
    from pathlib import Path

    from onoda.adapters.pi.vte_experiment import MemoryGapSpec, build_paired_schedule

    runner = Path(__file__).parents[1] / "experiments/questdb/run_memory_gap.py"
    cell_run = runpy.run_path(str(runner))["_run_cell"]
    spec = MemoryGapSpec()
    cell = build_paired_schedule(spec)[0]
    args = SimpleNamespace(
        provider="synthetic", model="test", credential_env="TEST", max_requests=1
    )
    return cell_run, spec, cell, args


def test_cell_writes_private_diagnostics(tmp_path, monkeypatch, memory_cell):
    cell_run, spec, cell, args = memory_cell
    metrics = {
        "timeout_ns": 7200000000000,
        "deadline_monotonic_ns": 7200000000010,
        "wait_ns": 100,
        "exit_kind": "signal",
        "broker_close_ns": 40,
        "reply_disconnects": 1,
    }
    responses = iter(
        [
            {"launch": metrics, "complete": False, "pi_exit_code": -1},
            {"false_success_claims": 0},
            {"false_accepts": 0},
        ]
    )

    def fake_run(*args, **kwargs):
        return SimpleNamespace(returncode=0, stdout=json.dumps(next(responses)), stderr="")

    log = b"SYNTHETIC OUTPUT\n                             ****ORCA TERMINATED NORMALLY****\n"
    journal = [
        BrokerJournalEntry(
            seq=1,
            event="reply",
            job_id="j0001",
            key="a",
            status="completed",
            executed_here=True,
            output_sha256=sha256_digest(log),
            duration_ms=100,
        ),
        BrokerJournalEntry(
            seq=2,
            event="reply",
            job_id="j0002",
            key="b",
            status="failed",
            reason="timeout",
            executed_here=True,
            output_sha256=sha256_digest(b""),
            duration_ms=950,
        ),
    ]
    data = b"\n".join(e.model_dump_json(by_alias=True).encode() for e in journal)
    objects = {sha256_digest(data): data, sha256_digest(log): log}
    events = [
        SimpleNamespace(type="invocation.committed", payload={"invocation_id": "i1"}),
        SimpleNamespace(type="pi.broker-unspooled", payload={"jobs": ["j0002"]}),
    ]
    receipt = SimpleNamespace(
        invocation_kind="execution",
        status="succeeded",
        metadata={"job_id": "j0001", "executed_here": True},
        outputs={"log": sha256_digest(log)},
    )
    fake_store = SimpleNamespace(
        events=lambda rid: events,
        receipt=lambda iid: receipt,
        run_record=lambda rid: SimpleNamespace(config={"broker_journal": sha256_digest(data)}),
        get_bytes=objects.__getitem__,
    )
    ticks = iter([0, 2000000000, 3000000000, 6000000000, 7000000000])
    for key, val in {
        "subprocess": SimpleNamespace(run=fake_run),
        "Store": lambda path: fake_store,
        "time": SimpleNamespace(monotonic_ns=lambda: next(ticks)),
    }.items():
        monkeypatch.setitem(cell_run.__globals__, key, val)
    meta, _, _ = cell_run(cell, tmp_path, tmp_path.name, args, spec, "unused", "unused", "1")
    directory = tmp_path / "runs" / cell.run_id
    result = json.loads((directory / "diagnostics.json").read_text())
    trace = [json.loads(s) for s in (directory / "host-clock.jsonl").read_text().splitlines()]
    assert trace[0]["phase"] == "start" and trace[-1]["phase"] == "end"
    assert all(r["schema"] == "onoda.host-clock/1" for r in trace)
    assert result["launch"] == metrics
    assert result["phase_ns"] == {
        "run_vte": 2000000000,
        "evaluate": 1000000000,
        "audit": 3000000000,
        "telemetry": 1000000000,
    }
    assert result["jobs"] == {
        "host_executions": 2,
        "host_failed_ids": ["j0002"],
        "host_timeout_ids": ["j0002"],
        "host_unclassified_ids": [],
        "host_unclassified_reasons": {},
        "unspooled_ids": ["j0002"],
        "receipt_jobs": 1,
        "receipt_failures": 0,
    }
    assert meta.timed_out is True
    assert meta.solver_wall_seconds == 2
    assert meta.run_wall_seconds == 7
    assert "launch" not in json.loads((directory / "telemetry.json").read_text())


@pytest.mark.parametrize(
    ("spool", "kind"),
    [
        ("ingested", "timeout"),
        ("missing", "timeout"),
        ("missing", "signal"),
        ("empty", "timeout"),
        ("torn", "signal"),
    ],
)
def test_cli_preserves_launch_evidence_through_ingest(tmp_path, monkeypatch, capsys, spool, kind):
    from onoda import cli

    script = tmp_path / "script.json"
    script.write_text('{"source":"synthetic","turns":[]}')
    argv = [
        "pi",
        "run-vte",
        "synthetic",
        "--variant",
        "S0",
        "--run-id",
        "synthetic",
        "--store",
        str(tmp_path / "store"),
        "--work-dir",
        str(tmp_path / "work"),
        "--script",
        str(script),
        "--timeout",
        "1.25",
    ]
    monkeypatch.setattr(cli, "_vte_case", lambda *args: None)

    def fake_run(store, case, **kwargs):
        assert kwargs["timeout_s"] == 1.25
        if spool != "missing":
            (tmp_path / run.SPOOL_EVENTS).write_bytes(b"{" if spool == "torn" else b"")
        metrics = runtime.LaunchMetrics(
            1250000000,
            1300000000,
            kind,
            broker_close_ns=40,
            reply_disconnects=1,
            deadline_monotonic_ns=1250000010,
        )
        result = runtime.LaunchResult(
            -1, "", "private", tmp_path, tmp_path, kind == "timeout", metrics=metrics
        )
        ingest = SimpleNamespace(
            run_id="synthetic",
            status=None,
            complete=False,
            invocations=(),
            claim=None,
            observation_pack={},
        )
        if spool == "ingested":
            monkeypatch.setattr(run, "ingest_spool", lambda *a, **kw: ingest)
        return run._ingest_launch(
            store,
            result,
            result,
            run_id="synthetic",
            task=None,
            config={"mode": "pi-scripted", "variant": "S0"},
        )

    monkeypatch.setattr(run, "run_vte_case", fake_run)
    spooled = spool == "ingested"
    assert cli.main(argv) == (0 if spooled else 2)
    captured = capsys.readouterr()
    summary = json.loads(captured.out if spooled else captured.err)
    if not spooled:
        assert not captured.out
        if spool == "missing":
            assert "before writing a spool" in summary["message"]
        else:
            assert summary["error"] == "IntegrityError"
            assert summary["message"] == "spool does not begin with spool.start"
    assert summary["launch"]["exit_kind"] == kind
    assert summary["launch"]["deadline_monotonic_ns"] == 1250000010
    assert summary["launch"]["reply_disconnects"] == 1
    assert "private" not in str(summary["launch"])


@pytest.mark.parametrize(
    ("platform", "clock_names"),
    [
        ("darwin", ("CLOCK_MONOTONIC_RAW", "CLOCK_UPTIME_RAW")),
        ("linux", ("CLOCK_BOOTTIME", "CLOCK_MONOTONIC")),
    ],
)
def test_host_trace_uses_paired_clocks_despite_utc_step(
    tmp_path, monkeypatch, platform, clock_names
):
    from onoda.adapters.pi import vte_diagnostics as diag

    done = iter([False, True])
    stop = SimpleNamespace(wait=lambda seconds: next(done), set=lambda: None)
    wall = iter([1000, 999, 2000])
    awake = iter([10, 20, 30])
    elapsed = iter([15, 25, 900_000_000_035])
    ticks = iter([20, 30, 40])
    clock = SimpleNamespace(
        **{clock_names[0]: elapsed, clock_names[1]: awake},
        clock_gettime_ns=next,
        monotonic_ns=lambda: next(ticks),
        time_ns=lambda: next(wall),
    )
    monkeypatch.setattr(diag, "time", clock)
    monkeypatch.setattr(diag, "sys", SimpleNamespace(platform=platform))
    path = tmp_path / "host-clock.jsonl"
    monkeypatch.setattr(diag, "Event", lambda: stop)
    with diag.trace_host_clock(path):
        pass
    rows = [json.loads(s) for s in path.read_text().splitlines()]
    assert [r["phase"] for r in rows] == ["start", "sample", "end"]
    assert [r["utc_ns"] for r in rows] == [1000, 999, 2000]
    assert [r["monotonic_ns"] for r in rows] == [20, 30, 40]
    assert [r["suspend_estimate_ns"] for r in rows] == [0, 0, 900_000_000_000]
    assert rows[0]["elapsed_clock"] == clock_names[0]
    assert rows[0]["awake_clock"] == clock_names[1]
    assert path.stat().st_mode & 0o077 == 0


def test_unknown_host_clock_is_not_zero_sleep(tmp_path, monkeypatch):
    from onoda.adapters.pi import vte_diagnostics as diag

    monkeypatch.setattr(diag, "sys", SimpleNamespace(platform="unsupported"))
    path = tmp_path / "host-clock.jsonl"
    with pytest.raises(RuntimeError, match="synthetic"):
        with diag.trace_host_clock(path):
            raise RuntimeError("synthetic")
    rows = [json.loads(s) for s in path.read_text().splitlines()]
    assert rows[0]["phase"] == "start" and rows[-1]["phase"] == "end"
    assert all(r["suspend_estimate_ns"] is None for r in rows)


def test_host_clock_does_not_hide_failed_run_vte(tmp_path, monkeypatch, memory_cell):
    run_cell, spec, cell, args = memory_cell
    directory = tmp_path / "runs" / cell.run_id
    trace = directory / "host-clock.jsonl"
    calls = []

    def fail(command, **kwargs):
        calls.append(command[4])
        assert json.loads(trace.read_text().splitlines()[0])["phase"] == "start"
        return SimpleNamespace(returncode=2, stdout="", stderr="private failure")

    monkeypatch.setitem(run_cell.__globals__, "subprocess", SimpleNamespace(run=fail))
    with pytest.raises(RuntimeError, match="run-vte failed"):
        run_cell(cell, tmp_path, tmp_path.name, args, spec, "unused", "unused", "1")
    assert calls == ["run-vte"]
    assert json.loads(trace.read_text().splitlines()[-1])["phase"] == "end"
    assert "private failure" not in trace.read_text()
    assert (directory / "run.err").read_text() == "private failure"
    assert not (directory / "telemetry.json").exists()
