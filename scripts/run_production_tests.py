"""Curated production contracts, isolated process groups, one shared 60s wall budget."""
from __future__ import annotations

import ast
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

PRODUCTION_TEST_MODULES = (
    "tests.test_remediation_execution",
    "tests.test_copy_v1_contract",
    "tests.test_image_branch_v1",
    "tests.test_image_handoff",
    "tests.test_provider_runtime_v1",
    "tests.test_flow_regressions",
    "tests.test_generation_state_contract",
    "tests.test_root_cause_remediation",
    "tests.test_status_revision_contract",
    "tests.test_env_layout",
    "tests.test_publish_storage",
    "tests.test_model_router",
    "tests.test_provider_smoke",
    "tests.test_template_field_plan_contracts",
    "tests.test_search_terms",
    "tests.test_us_measurement_contract",
    "tests.test_freeze_recovery",
    "tests.test_visual_design_remediation",
    "tests.test_visual_flow_contract",
)
MAX_CASES = 100
MAX_SECONDS = 60.0
# Separate interpreters AND roots: patched globals/runtime ledgers cannot leak.
GROUP_COUNT = min(8, os.cpu_count() or 1)
# Measured contract costs only balance execution; every discovered case still runs.
CASE_WEIGHTS = {
    'test_pipeline_stops_only_when_a_stage_has_no_usable_output': 46,
    'test_terminal_run_state_is_not_rewritten_by_unrelated_active_error': 30,
    'test_original_initial_plan_arriving_before_first_archive_finishes_order': 42,
    'test_manifest_recovery_owns_currentness_and_repairs_receipt': 17,
    'test_apify_normalized_facts_match_product_family_schema': 12,
    'test_saved_images_are_delivered_and_eligible_for_publication': 12,
    'test_paddleocr_structured_text_drives_local_roles_and_isolates_a_failed_source': 8,
    'test_normalize_env_removes_obsolete_provider_route_keys_and_preserves_values': 7,
    'test_original_revision_worker_recovers_body_and_consumes_decision_once': 5,
    'test_workspace_console_decisions_are_fenced_and_idempotent': 5,
    'test_metric_display_and_rounding_are_bound_to_physical_values': 4,
    'test_dns_resolution_failure_is_retryable': 3,
    'test_auto_generation_admits_three_child_lanes_across_three_providers': 3,
    'test_visual_planning_uses_configured_sol_route': 3,
    'test_model_provider_smoke_passes_text_and_image_steps_with_sse': 2,
    'test_batch_requeues_capacity_without_failing_logical_task': 2,
    'test_paused_resident_waits_and_resume_dispatches': 2,
    'test_switch_storage_preserves_verified_urls_and_recovers_only_missing_upload': 2,
    'test_field_plan_owns_mode_specific_main_image_readiness': 2,
    'test_style_route_accounting_and_recovery': 8,
    'test_one_photo_and_one_style_survive_local_changes': 7,
}


def _declared_cases(module):
    # The parent only schedules cases. Import the application once in the workers that execute them.
    path = ROOT.joinpath(*module.split('.')).with_suffix('.py')
    tree = ast.parse(path.read_text(encoding='utf-8-sig'), filename=str(path))
    names = [f'{module}.{cls.name}.{method.name}' for cls in tree.body if isinstance(cls, ast.ClassDef)
             for method in cls.body if isinstance(method, (ast.FunctionDef, ast.AsyncFunctionDef)) and method.name.startswith('test')]
    if not names:
        raise ValueError(f'No declared production cases in {module}')
    return names


def _terminate_process_tree(process) -> None:
    if process.poll() is not None:
        return
    if os.name == 'nt':
        subprocess.run(['taskkill', '/PID', str(process.pid), '/T', '/F'],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
    else:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    try:
        process.wait(timeout=3)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()


def _synthetic_config(value):
    import re
    from urllib.parse import urlparse
    if isinstance(value,dict):
        return {key: '' if re.search(r'^(key|token|access_token|api_?key|api_?token|authorization|bearer_token|secret.*|password|headers)$',key,re.I)
                else _synthetic_config(item) for key,item in value.items()}
    if isinstance(value,list):return [_synthetic_config(item) for item in value]
    if isinstance(value,str) and value.startswith(('http://','https://')):
        parsed=urlparse(value)
        if parsed.username or parsed.password or '/p/' in parsed.path or re.search(r'token|api.?key|secret|signature|(?:^|&)key=',parsed.query,re.I):return 'https://fixture.invalid/redacted'
    return value


def _test_input_files():
    files={Path("requirements.txt"):(ROOT / "requirements.txt").read_bytes()}
    for folder in ('core', 'products', 'schemas', 'configs', 'scripts', 'tests', 'templates'):
        source = ROOT / folder
        for directory, subdirs, names in os.walk(source):
            subdirs[:] = [d for d in subdirs if d != '__pycache__']
            for name in names:
                path = Path(directory) / name
                image_fixture = path.is_relative_to(ROOT/'tests'/'fixtures') and path.suffix.lower() in {'.jpg', '.jpeg', '.png', '.webp'}
                if not image_fixture and path.suffix not in {'.py', '.json', '.yaml', '.yml', '.xlsm', '.html', '.js', '.css', '.ps1'}:
                    continue
                target = path.relative_to(ROOT)
                if folder=='configs' and path.suffix=='.json':
                    import json
                    files[target]=json.dumps(_synthetic_config(json.loads(path.read_text(encoding='utf-8-sig'))),ensure_ascii=False).encode('utf-8')
                else:files[target]=path.read_bytes()
    # No production dotenv, jobs, runtime or inherited credentials.
    files[Path('sitecustomize.py')]=b'from tests.offline_guard import install\ninstall()\n'
    return files


def _copy_test_inputs(destination, files=None):
    files=_test_input_files() if files is None else files
    for directory in {path.parent for path in files}:
        (destination/directory).mkdir(parents=True,exist_ok=True)
    for path,data in files.items():
        (destination/path).write_bytes(data)
    (destination / 'tmp').mkdir()


class TimedResult(unittest.TextTestResult):
    def startTest(self, test):
        self.started = time.monotonic()
        self.cpu = time.process_time()
        print(f'TEST_START id={test.id()}', flush=True)
        super().startTest(test)

    def stopTest(self, test):
        super().stopTest(test)
        if len(self.errors)+len(self.failures)==1:
            case,trace=(self.errors or self.failures)[0]
            if case is test:
                self.stream.writeln(f'FIRST_FAILURE {test.id()}\n{trace}')
                self.stream.flush()
        print(f'TEST_TIMING seconds={time.monotonic()-self.started:.3f} id={test.id()} cpu={time.process_time()-self.cpu:.3f}', flush=True)


def _groups(names):
    if len(names) != len(set(names)):
        raise ValueError('Duplicate production test identity')
    groups, loads = [[] for _ in range(GROUP_COUNT)], [0] * GROUP_COUNT
    for name in sorted(names, key=lambda n: (-CASE_WEIGHTS.get(n.rsplit('.', 1)[-1], 1), n)):
        index = min(range(GROUP_COUNT), key=lambda i: (loads[i], i))
        groups[index].append(name)
        loads[index] += CASE_WEIGHTS.get(name.rsplit('.', 1)[-1], 1)
    assert sorted(n for group in groups for n in group) == sorted(names)
    return groups


def _run_group(index, names):
    started = time.monotonic()
    # Keep a stack trace for a slow import or in-flight case before the parent stops the group.
    def snapshot():
        frame = sys._current_frames().get(threading.main_thread().ident)
        print(f'GROUP_SLOW index={index} seconds={time.monotonic()-started:.3f} cpu={time.process_time():.3f}',flush=True)
        while frame:
            print(f'  {frame.f_code.co_filename}:{frame.f_lineno} {frame.f_code.co_name}',flush=True)
            frame = frame.f_back
    timer = None
    if 'ALF_SUITE_DEADLINE' in os.environ:
        timer = threading.Timer(max(.01, float(os.environ.pop('ALF_SUITE_DEADLINE'))-started-4),snapshot)
        timer.daemon = True
        timer.start()
    from tests.offline_guard import install
    install()
    suite = unittest.TestSuite()
    for name in names:
        if name.rsplit('.',2)[0] not in sys.modules:
            print(f'TEST_IMPORT seconds={time.monotonic()-started:.3f} id={name}',flush=True)
        suite.addTest(unittest.defaultTestLoader.loadTestsFromName(name))
    def case_ids(branch):
        for node in branch:
            if isinstance(node,unittest.TestSuite):
                yield from case_ids(node)
            else:
                yield node.id()
    for module in {case.rsplit('.',2)[0] for case in case_ids(suite)} & set(PRODUCTION_TEST_MODULES):
        actual = unittest.defaultTestLoader.loadTestsFromModule(sys.modules[module])
        if sorted(case_ids(actual)) != sorted(_declared_cases(module)):
            raise ValueError(f'Declared production inventory differs from unittest discovery: {module}')
    print(f'GROUP_READY index={index} load_seconds={time.monotonic()-started:.3f}', flush=True)
    runner=unittest.TextTestRunner(verbosity=2, resultclass=TimedResult)
    if timer:
        # These disposable jobs exercise application transactions and atomic
        # replacement, not power loss. Keep real disk barriers in directed runs.
        import sqlite3
        from unittest.mock import patch
        connect=sqlite3.connect
        scratch=ROOT/'tmp'
        def fixture_db(database,*args,**kwargs):
            db=connect(database,*args,**kwargs)
            if not kwargs.get('uri') and isinstance(database,(str,Path)) and Path(database).is_relative_to(scratch):
                db.execute('PRAGMA synchronous=OFF')
            return db
        print('FIXTURE_STORAGE buffered_worker_tmp_sqlite mock_fsync real_transactions_and_renames',flush=True)
        with patch.object(sqlite3,'connect',fixture_db),patch.object(os,'fsync',return_value=None) as sync:
            result=runner.run(suite)
            print(f'FIXTURE_FSYNC_CALLS {sync.call_count}',flush=True)
    else:
        result=runner.run(suite)
    if timer:
        timer.cancel()
    print(f'PRODUCTION_TEST_GROUP index={index} cases={suite.countTestCases()}', flush=True)
    return 0 if result.wasSuccessful() else 1


def main():
    if sys.argv[1:2] == ['--group-worker']:
        if len(sys.argv) < 4:
            raise SystemExit('Group worker requires its assigned test names')
        return _run_group(int(sys.argv[2]), sys.argv[3:])
    started = time.monotonic()
    groups = _groups([name for module in PRODUCTION_TEST_MODULES for name in _declared_cases(module)])
    count = sum(len(group) for group in groups)
    if count > MAX_CASES:
        print(f'PRODUCTION_TEST_BUDGET_EXCEEDED cases={count} limit={MAX_CASES}', flush=True)
        return 1
    print(f'PRODUCTION_TEST_SUITE cases={count} limit={MAX_CASES} groups={GROUP_COUNT}', flush=True)
    allowed = {'SYSTEMROOT', 'WINDIR', 'COMSPEC', 'PATH', 'PATHEXT', 'SYSTEMDRIVE',
               'TEMP', 'TMP', 'NUMBER_OF_PROCESSORS', 'PROCESSOR_ARCHITECTURE', 'PYTHONPATH',
               'ALF_TEST_ROOT', 'AUDIT_SANDBOX_ROOT'}
    exit_code = 0
    (ROOT/'tmp').mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='production-contracts-',dir=ROOT/'tmp') as temporary:
        root = Path(temporary)
        processes=[];launched={};finished={}
        try:
            roots=[root/str(index) for index in range(len(groups))]
            files=_test_input_files()
            print(f'TEST_INPUTS files={len(files)} elapsed={time.monotonic()-started:.3f}', flush=True)
            # Prepare independent copies before the busy workers start competing for disk I/O.
            copy_start=time.monotonic()
            with ThreadPoolExecutor(max_workers=len(roots)) as pool:
                list(pool.map(lambda work: _copy_test_inputs(work,files), roots))
            copied=time.monotonic()-copy_start
            for index, (group,work) in enumerate(zip(groups,roots)):
                env = {k: v for k, v in os.environ.items() if k.upper() in allowed}
                env.update(PYTHONDONTWRITEBYTECODE='1', PYTHONUTF8='1', PYTHONPATH=str(work),
                           ALF_SUITE_DEADLINE=str(started+MAX_SECONDS),
                           OPENBLAS_NUM_THREADS='1', MKL_NUM_THREADS='1', OMP_NUM_THREADS='1',
                           TEMP=str(work/'tmp'), TMP=str(work/'tmp'), NO_PROXY='localhost,127.0.0.1,::1')
                log_path = root / f'{index}.log'
                with log_path.open('wb') as log:
                    launched[index]=time.monotonic()
                    process = subprocess.Popen([sys.executable, '-B', '-X', 'utf8', str(work/'scripts/run_production_tests.py'),
                        '--group-worker', str(index), *group], cwd=work, env=env, stdout=log, stderr=subprocess.STDOUT,
                        creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if os.name == 'nt' else 0,
                        start_new_session=os.name != 'nt')
                processes.append((index,process,log_path))
            # Isolated roots share neither credentials, artifacts nor resource ledgers.
            # Keep one wall-clock budget for all groups, including setup and cleanup.
            while len(finished)<len(processes):
                for index,process,_ in processes:
                    if index not in finished and process.poll() is not None:finished[index]=time.monotonic()
                if len(finished)==len(processes):break
                if time.monotonic()-started>=MAX_SECONDS:
                    print(f'PRODUCTION_TEST_TIME_BUDGET_EXCEEDED hard_deadline={MAX_SECONDS:.1f}',flush=True)
                    exit_code=1;break
                time.sleep(.05)
        finally:
            for _,process,_ in processes:_terminate_process_tree(process)
        for index,process,log_path in processes:
            if process.returncode!=0:exit_code=1
            print(log_path.read_text(encoding='utf-8',errors='replace'),end='')
            seconds=finished.get(index,time.monotonic())-launched[index]
            print(f'PRODUCTION_TEST_GROUP_EXIT index={index} returncode={process.returncode} seconds={seconds:.3f} log_bytes={log_path.stat().st_size}',flush=True)
        cleanup_start=time.monotonic()
    elapsed=time.monotonic()-started
    print(f'PRODUCTION_TEST_PHASES copy_seconds={copied:.3f} cleanup_seconds={time.monotonic()-cleanup_start:.3f}',flush=True)
    print(f'PRODUCTION_TEST_RESULT cases={count} seconds={elapsed:.3f} limit={MAX_SECONDS:.1f}', flush=True)
    if elapsed>MAX_SECONDS:
        print('PRODUCTION_TEST_TIME_BUDGET_EXCEEDED including setup and cleanup',flush=True)
        return 1
    return exit_code


if __name__ == '__main__':
    sys.exit(main())
