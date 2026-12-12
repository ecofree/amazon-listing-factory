"""Process recovery, live console and transport drills in disposable synthetic workspaces."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path

from unittest.mock import patch

from tests.offline_guard import install
install()

from core.batch_ledger import BatchLedger
from core.io import read_json, write_json


ROOT = Path(__file__).resolve().parents[1]


def worker_main() -> None:
    import psutil
    job = Path(sys.argv[1])
    marker = Path(sys.argv[2])
    delay = float(sys.argv[3])
    ledger = BatchLedger(sys.argv[4])
    ledger.attach_process(ledger.worker(*sys.argv[5:7]),os.getpid(),psutil.Process().create_time())
    with marker.open("a", encoding="utf-8") as handle:
        handle.write("worker-started\n")
        handle.flush()
    time.sleep(delay)
    write_json(job / "job_state.json", {
        "tasks": {}, "stages": {"copy": {"status": "success"}},
    })
    write_json(job / "reports" / "production_summary_v3.json", {
        "snapshot_at": datetime.now(timezone.utc).isoformat(),
        "workflow_status": "success",
        "stage_times": {"copy": 0.01},
        "run_environment": {"stages": ["copy"]},
    })


def dispatcher_main() -> None:
    from core import production_batch as batch

    database, marker, drain, revision, delay = sys.argv[1:]
    def worker_command(_ledger, row):
        return [
            sys.executable, "-B", "-c",
            "from tests.test_dispatcher_os_recovery import worker_main; worker_main()",
            row["path"], marker, delay, database, row["id"], row["lease"],
        ]

    with (
        patch.object(BatchLedger, "require_workspace"),
        patch.object(batch, "production_revision", return_value=revision),
        patch.object(batch, "reconcile_operational_state"),
        patch.object(batch, "_worker_command", side_effect=worker_command),
    ):
        batch.run_batch(database, drain=drain == "1", poll_seconds=0.02)


def review_crash_main() -> None:
    import json
    from unittest.mock import patch
    from core import batch_console as console
    from core.batch_ledger import BatchLedger

    database, body_json, candidate_json = sys.argv[1:]
    body = json.loads(body_json)
    candidate = json.loads(Path(candidate_json).read_text(encoding="utf-8"))
    def crash_before_wake(*_args, **_kwargs):
        os._exit(73)

    with (
        patch.object(console, "evidence", return_value={"snapshot": body["expected_snapshot"]}),
        patch("core.release_manifest.build_release_manifest", return_value={"rows": [candidate]}),
        patch.object(BatchLedger, "requeue", side_effect=crash_before_wake),
    ):
        console.apply_action(BatchLedger(database), body)


def _safe_env() -> dict[str, str]:
    allowed = {
        "PATH", "PATHEXT", "SYSTEMROOT", "WINDIR", "COMSPEC", "SYSTEMDRIVE",
        "LD_LIBRARY_PATH", "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE",
    }
    env = {key: value for key, value in os.environ.items() if key.upper() in allowed}
    env.update(
        PYTHONPATH=str(ROOT), PYTHONDONTWRITEBYTECODE="1", PYTHONUTF8="1",
        HOME=tempfile.gettempdir(), USERPROFILE=tempfile.gettempdir(),
        TEMP=tempfile.gettempdir(), TMP=tempfile.gettempdir(),
        NO_PROXY="localhost,127.0.0.1,::1",
    )
    return env


def _run_child(function: str, args: list[str], *, timeout: float = 15) -> subprocess.Popen:
    code = f"from tests.test_dispatcher_os_recovery import {function}; {function}()"
    return subprocess.Popen(
        [sys.executable, "-B", "-c", code, *args],
        cwd=ROOT, env=_safe_env(), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
    )


def _wait_for(predicate, timeout: float = 10) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return bool(predicate())


def _make_order(root: Path, *, revision: str, stages: list[str] | None = None):
    ledger = BatchLedger(root / "ledger.sqlite")
    ledger.create(policy={
        "workers": 1, "max_attempts": 3,
        "job_timeout_seconds": 30, 
        
    }, source_revision=revision)
    job = root / "order-job"
    (job / "reports").mkdir(parents=True)
    write_json(job / "job.json", {"config_path": ""})
    from core.production_batch import configuration_revision
    spec = {
        "seed_asin": "B000000001", "seller_id": "os-recovery-fixture",
        "category": "bed_frame", "brand": "Fixture", "sku_prefix": "FIX",
        "config_path": "", "config_semantics_sha256": configuration_revision(""),
        "stages": stages or ["copy"], "upload": False,
    }
    row = ledger.enqueue(spec, job)
    ledger.initialized(row["id"])
    return ledger, job, row


class DispatcherOSRecoveryTests(unittest.TestCase):
    def test_gateway_deadlines_over_loopback_http(self):
        from tests.test_visual_design_remediation import verify_loopback_transport_deadlines
        verify_loopback_transport_deadlines(self)

    def test_console_process_restart_preserves_pause_and_reports_live_dispatcher(self):
        import subprocess,sys,re,tempfile
        from scripts.run_production_tests import _terminate_process_tree
        from tempfile import TemporaryDirectory
        from urllib.request import build_opener,ProxyHandler
        from urllib.error import URLError
        from core.paths import FACTORY_ROOT
        from core.production_batch import production_revision
        self.assertTrue((FACTORY_ROOT/'sitecustomize.py').is_file())
        self.assertTrue(Path(tempfile.gettempdir()).resolve().is_relative_to(FACTORY_ROOT.resolve()))
        database=FACTORY_ROOT/'runtime/production.sqlite'
        self.assertFalse(database.exists(),'Never replace any existing workspace for a service test')
        ledger=BatchLedger(database);ledger.create(policy={},source_revision=production_revision());ledger.pause()
        opener=build_opener(ProxyHandler({}));process=None
        env={k:v for k,v in os.environ.items() if not k.startswith('FACTORY_BATCH_')}
        env.update(FACTORY_ALERT_CHANNEL='webhook',FACTORY_ALERT_WEBHOOK_URL='https://fixture.invalid/never-called')
        try:
            for expected_pause in (True,False):
                ledger.pause(expected_pause)
                with TemporaryDirectory() as tmp, (Path(tmp)/'console.log').open('w+b') as log:
                    process=subprocess.Popen([sys.executable,'-B','scripts/factory.py','batch','serve','--dispatch','--port','0'],
                        cwd=FACTORY_ROOT,env=env,stdout=log,stderr=log,
                        creationflags=subprocess.CREATE_NO_WINDOW if os.name=='nt' else 0)
                    try:
                        deadline=time.monotonic()+15;health=None
                        while time.monotonic()<deadline and process.poll() is None:
                            log.seek(0);match=re.search(rb'http://127\.0\.0\.1:(\d+)',log.read(8192))
                            if match:
                                try:
                                    with opener.open('http://127.0.0.1:'+match[1].decode()+'/healthz',timeout=5) as response:
                                        health=json.load(response);break
                                except (URLError,TimeoutError):pass
                            time.sleep(.05)
                        self.assertIsNotNone(health,'Service did not establish a healthy dispatcher')
                        self.assertTrue(health['ready']);self.assertEqual(expected_pause,health['paused'])
                        if os.name=='nt' and expected_pause:
                            observed=Path(tmp)/'observation'
                            sampler=subprocess.run(['powershell.exe','-NoProfile','-NonInteractive','-File',
                                str(FACTORY_ROOT/'scripts/Observe-ProductionConsole.ps1'),'-OutputDirectory',str(observed),
                                '-Hours','0.001','-IntervalSeconds','1','-Port',match[1].decode()],
                                capture_output=True,text=True,timeout=15,creationflags=subprocess.CREATE_NO_WINDOW)
                            self.assertEqual(0,sampler.returncode,sampler.stderr)
                            summary=read_json(observed/'observation.json')
                            self.assertEqual(0,summary['unavailable_samples']);self.assertTrue(summary['window_complete'])
                            self.assertEqual(0,summary['requests_submitted'])
                    finally:
                        _terminate_process_tree(process)
                        process.wait(timeout=5)
                    self.assertEqual(expected_pause,bool(ledger.settings()['paused']))
                    self.assertEqual(0,ledger.cost()['admitted_requests'])
        finally:
            if process is not None:_terminate_process_tree(process)
            database.unlink(missing_ok=True)

    def test_os_killed_dispatcher_is_replaced_without_duplicate_worker(self) -> None:
        from core import production_batch as batch

        with tempfile.TemporaryDirectory(prefix="dispatcher-os-restart-") as tmp:
            root = Path(tmp)
            revision = "os-dispatcher-restart"
            ledger, job, row = _make_order(root, revision=revision)
            marker = root / "worker-starts.txt"
            first = _run_child("dispatcher_main", [
                str(ledger.path), str(marker), "0", revision, "0.8",
            ])
            second = None
            try:
                self.assertTrue(_wait_for(marker.is_file), "first dispatcher did not launch a worker")
                self.assertTrue(_wait_for(lambda: bool(ledger.rows()[0]["pid"])),
                                "worker PID was not attached to its lease")
                import psutil
                dispatcher_pid,creation=ledger.settings()['dispatcher'].split(':')
                dispatcher=psutil.Process(int(dispatcher_pid))
                self.assertEqual(float(creation),dispatcher.create_time())
                dispatcher.kill()
                first.wait(timeout=5)
                running = ledger.rows()[0]
                self.assertEqual("running", running["state"])
                self.assertTrue(batch._alive(running), "worker must survive OS termination of its dispatcher")

                second = _run_child("dispatcher_main", [
                    str(ledger.path), str(marker), "1", revision, "0.8",
                ])
                self.assertEqual(0, second.wait(timeout=12), "replacement dispatcher failed")
                settled = ledger.rows()[0]
                self.assertEqual("completed", settled["state"])
                self.assertEqual(1, settled["attempt"], "replacement must adopt the original lease")
                self.assertEqual(1, len(marker.read_text(encoding="utf-8").splitlines()),
                                 "replacement must not launch a duplicate worker")
                self.assertIsNone(settled["lease"])
            finally:
                for process in (first, second):
                    if process is not None and process.poll() is None:
                        process.kill()
                        process.wait(timeout=5)
                current = ledger.rows()[0]
                if current["state"] == "running" and current.get("pid"):
                    from core.process_lock import stop_process
                    stop_process(current["pid"], current["process_start"])

if __name__ == "__main__":
    unittest.main()
