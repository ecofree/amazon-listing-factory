from __future__ import annotations

import argparse
import json
import os
import sys
import uuid
from pathlib import Path

for stream in (sys.stdout, sys.stderr):
    try:
        stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.job import create_job, load_job
from core import api_registry, model_router
from core.io import load_env, read_json
from core.paths import FACTORY_ROOT
from core.plugin import discover_plugins, load_plugin
from core.status import job_run_lock, load_status


def cmd_workspace_init(args):
    from core.batch_ledger import initialize_fresh_workspace
    result=initialize_fresh_workspace(decision_id=args.decision_id,reason=args.reason,fresh=args.fresh)
    print(json.dumps(result,ensure_ascii=False,indent=2));return 0


def cmd_batch(args):
    from core.batch_ledger import BatchLedger, order_type
    from core.production_batch import create_batch, run_batch
    ledger = BatchLedger(args.state)
    ledger.require_workspace()
    if args.action in {'maintenance-pause','backup','verify-backup','restore-rehearsal','migrate-ledger','restore-receipt'}:
        from core.workspace_maintenance import pause_for_maintenance,backup_workspace,verify_backup,restore_isolated,migrate_ledger,recover_service_sidecar
        if args.action=='maintenance-pause':result=pause_for_maintenance(ledger,decision_id=args.decision_id,reason=args.reason)
        elif args.action=='backup':
            result=backup_workspace(ledger,args.destination,decision_id=args.decision_id,reason=args.reason)
            result={k:result[k] for k in ('schema','ledger_schema','complete','missing_roots','decision_id')}
        elif args.action=='verify-backup':
            record=verify_backup(args.snapshot);result={'complete':record['complete'],'files':len(record['files']),'missing_roots':record['missing_roots']}
        elif args.action=='restore-rehearsal':result=restore_isolated(args.snapshot,args.destination)
        elif args.action=='migrate-ledger':result=migrate_ledger(ledger,snapshot=args.snapshot,decision_id=args.decision_id,reason=args.reason)
        else:result=recover_service_sidecar(ledger,args.admission_id,reason=args.reason)
        print(json.dumps(result,ensure_ascii=False,indent=2));return 0
    if args.action in {'create', 'freeze'}:
        if not args.input:
            raise ValueError('batch create requires --input')
        manifest = read_json(args.input)
        if args.action == 'freeze':
            import uuid
            entries = manifest.get('jobs', [])
            if not entries or any(e.get('purpose') != 'image_test' or len(set(e.get('child_ids', []))) != 2 or e.get('image_roles') or e.get('stages') for e in entries):
                raise ValueError('冻结测试需要 image_test、两个已核实子体及全量原图，阶段和图位选择须留空')
            manifest = {**manifest, 'atomic': True, 'jobs': [{**e, 'freeze_id': uuid.uuid4().hex} for e in entries]}
        ledger = create_batch(args.state, manifest, fresh_freeze=args.action=='freeze')
    elif args.action == 'run':
        selected = tuple(dict.fromkeys([*getattr(args, 'order_ids', []), *([args.order_id] if args.order_id else [])]))
        run_batch(args.state, drain=args.drain, job_ids=selected, first_pass=args.first_pass)
    elif args.action in {'pause', 'resume'}:
        if args.action=='resume':ledger.require_workspace()
        ledger.pause(args.action == 'pause')
    elif args.action=='rebind-source':
        from core.production_batch import production_revision
        ledger.rebind_source(expected=args.expected_revision,revision=production_revision(),decision_id=args.decision_id,reason=args.reason)
    elif args.action=='revise-order':
        if args.input:
            revised=read_json(args.input)
        else:
            from core.production_batch import configuration_revision
            row=next((r for r in ledger.rows() if r['id']==args.order_id),None)
            if not row:raise ValueError('指定订单未登记')
            revised=json.loads(row['spec'])
            revised['config_semantics_sha256']=configuration_revision(revised['config_path'],
                metadata_config=read_json(Path(row['path'])/'job.json').get('config_path',''))
        ledger.revise_order(args.order_id,spec=revised,expected_spec=args.expected_revision,decision_id=args.decision_id,reason=args.reason)
    elif args.action=='configure-dispatch':
        ledger.configure_dispatch(read_json(args.input),expected_revision=args.expected_revision,decision_id=args.decision_id,reason=args.reason)
    elif args.action == 'serve':
        from core.batch_console import serve
        serve(ledger.path, port=args.port, dispatch=args.dispatch)
        return 0
    rows = ledger.rows()
    print(json.dumps({'state': str(ledger.path), 'paused': bool(ledger.settings()['paused']),
        'enrollment_results':getattr(ledger,'enrollment_results',[]),
        'counts': {state: sum(row['state'] == state for row in rows) for state in sorted({row['state'] for row in rows})},
        'jobs': [{**{key: row[key] for key in ('id', 'path', 'state', 'attempt', 'reason', 'package')},
                  'task_type': order_type(json.loads(row['spec']))} for row in rows],
        'cost': ledger.cost()}, ensure_ascii=False, indent=2))
    return 0


def env_flag(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in {"1", "true", "yes", "on"}


def _category_from_args_or_job(args: argparse.Namespace, job: dict) -> str:
    category = str(getattr(args, "category", "") or job.get("category_id") or "").strip()
    if not category:
        raise RuntimeError("Category is required; pass --category or create the job with category_id in job.json")
    return category


def _load_plugin_for_job(args: argparse.Namespace, job: dict):
    return load_plugin(_category_from_args_or_job(args, job))


def _assert_plugin_production_ready(plugin) -> None:
    lifecycle = str(plugin.merged_config().get("lifecycle") or "").strip().lower()
    if lifecycle != "production_ready":
        raise RuntimeError(
            f"Category {plugin.category_id} is not production-ready (lifecycle={lifecycle or 'missing'})"
        )


def cmd_plugins(_args: argparse.Namespace) -> int:
    plugins = discover_plugins()
    rows = []
    for plugin in plugins.values():
        rows.append(
            {
                "category_id": plugin.category_id,
                "product_type": plugin.product_type,
                "display_name": plugin.display_name,
                "lifecycle": str(plugin.merged_config().get("lifecycle") or "missing"),
                "missing_files": plugin.missing_files(),
            }
        )
    print(json.dumps(rows, indent=2, ensure_ascii=False))
    return 0


def cmd_validate(args: argparse.Namespace) -> int:
    config_path = getattr(args, "config", "") or str(FACTORY_ROOT / "config.local.env")
    load_env(config_path, override=False)
    plugins = discover_plugins()
    errors = []
    runtime_issue = _runtime_requirement_issue()
    if runtime_issue:
        errors.append({"python": sys.executable, "error": runtime_issue})
    warnings = []
    registry_errors, registry_warnings = model_router.validate_routes()
    errors.extend(registry_errors)
    warnings.extend(registry_warnings)
    for plugin in plugins.values():
        lifecycle = str(plugin.merged_config().get("lifecycle") or "").strip().lower()
        if lifecycle == "unsupported":
            warnings.append({"category_id": plugin.category_id, "warning": "lifecycle is unsupported; validation skipped and production entry points reject this category"})
            continue
        missing = plugin.missing_files()
        if missing:
            errors.append({"category_id": plugin.category_id, "error": f"missing files: {', '.join(missing)}"})
        errors.extend(_validate_plugin_policy(plugin))
        lifecycle_errors = _validate_lifecycle(plugin)
        errors.extend(lifecycle_errors)
        if lifecycle_errors:
            continue
        warnings.extend(_validate_template_config(plugin))
    print(json.dumps({"plugins": sorted(plugins), "errors": errors, "warnings": warnings}, indent=2, ensure_ascii=False))
    return 1 if errors else 0


def cmd_validate_api_registry(args: argparse.Namespace) -> int:
    from core.io import load_env

    config_path = args.config or str(FACTORY_ROOT / "config.local.env")
    load_env(config_path, override=False)
    errors, warnings = model_router.validate_routes(require_smoke=bool(getattr(args, "strict_smoke", False)))
    print(json.dumps({"errors": errors, "warnings": warnings}, indent=2, ensure_ascii=False))
    return 1 if errors else 0


def cmd_provider_smoke(args: argparse.Namespace) -> int:
    from core.io import load_env
    from core.provider_smoke import smoke_registry_provider
    from core.provider_smoke_store import upsert_smoke_result

    config_path = args.config or str(FACTORY_ROOT / "config.local.env")
    load_env(config_path, override=False)
    results = smoke_registry_provider(args.provider, scope=args.scope)
    if args.write_result:
        for result in results:
            upsert_smoke_result(result)
    print(json.dumps({"results": results}, indent=2, ensure_ascii=False))
    return 1 if any(str(result.get("status") or "") != "passed" for result in results) else 0


def cmd_normalize_env(args: argparse.Namespace) -> int:
    from core.env_layout import normalize_env_text, removed_obsolete_keys

    path = Path(args.path)
    raw = path.read_text(encoding="utf-8-sig")
    normalized = normalize_env_text(raw)
    removed = removed_obsolete_keys(raw)
    changed = normalized != raw
    if args.write and changed:
        path.write_text(normalized, encoding="utf-8")
    print(
        json.dumps(
            {
                "path": str(path),
                "changed": changed,
                "written": bool(args.write and changed),
                "removed_obsolete_keys": removed,
            },
            indent=2,
            ensure_ascii=False,
        )
    )
    return 0


def cmd_new_job(args: argparse.Namespace) -> int:
    config_path = args.config or str(FACTORY_ROOT / "config.local.env")
    detected: dict[str, object] = {}
    if args.category.strip().lower() in {"auto", "detect"}:
        route = _detect_category_for_asin(args.asin, marketplace=args.marketplace, config_path=config_path)
        if not route["category_id"]:
            raise RuntimeError(f"Could not auto-detect category for {args.asin}: {route}")
        plugin = load_plugin(str(route["category_id"]))
        detected = route
    else:
        plugin = load_plugin(args.category)
    _assert_plugin_production_ready(plugin)
    job = create_job(
        plugin=plugin,
        seed_asin=args.asin,
        brand=args.brand,
        sku_prefix=args.sku_prefix,
        template_path=args.template,
        marketplace=args.marketplace,
        config_path=config_path,
        manufacturer=args.manufacturer,
        country=args.country,
        condition=args.condition,
        quantity=args.quantity,
        fulfillment=args.fulfillment,
        list_price=args.list_price,
        shipping_template=args.shipping_template,
        gtin_exempt=args.gtin_exempt,
        product_id_type=args.product_id_type,
        product_id=args.product_id,
        out_root=args.out_root,
        design_pack_path=args.design_pack,
        brand_brief_path=args.brand_brief,
        business_input_path=getattr(args,'business_input',''),
        seller_id=getattr(args,'seller_id',''),listing_intent=getattr(args,'listing_intent','standard'),
        max_family_members=getattr(args,'max_family_members',None),
    )
    payload: dict[str, object] = {"job": str(job), "job_json": str(job / "job.json"), "category_id": plugin.category_id}
    if detected:
        payload["detected"] = detected
    print(json.dumps(payload, indent=2, ensure_ascii=False))
    return 0


def cmd_classify_asin(args: argparse.Namespace) -> int:
    route = _detect_category_for_asin(args.asin, marketplace=args.marketplace, config_path=args.config)
    print(json.dumps(route, indent=2, ensure_ascii=False))
    return 0 if route.get("category_id") else 1


def _detect_category_for_asin(asin: str, *, marketplace: str = "US", config_path: str = "") -> dict[str, object]:
    from core.category_guard import guess_category_from_raw
    from core.io import load_env
    from core.batch_ledger import BatchLedger, AdmissionDenied
    database,key,lease=(os.environ.get(k) for k in ('FACTORY_BATCH_DB','FACTORY_BATCH_JOB','FACTORY_BATCH_LEASE'))
    if not database or not key or not lease:
        raise AdmissionDenied('Category discovery requires an enrolled source-discovery worker')
    worker=BatchLedger(database).worker(key,lease)
    spec=json.loads(worker['spec'])
    if spec.get('purpose') != 'source_discovery' or str(spec.get('seed_asin') or '').upper()!=str(asin).strip().upper():
        raise AdmissionDenied('Discovery authorization does not name this ASIN and purpose')
    receipt_root=Path(worker['path'])/'source/apify_requests'

    errors: list[str] = []
    raw: dict[str, object] = {}
    source = "apify"
    try:
        from core.source_fetch.apify import _apify_tokens_from_env, env_any
        from core.source_fetch.apify_client import ApifyClient

        env = load_env(config_path or FACTORY_ROOT / "config.local.env")
        client = ApifyClient(
            tokens=_apify_tokens_from_env(env, required=True),
            actor_id=env_any(env, "APIFY_ACTOR_ID", required=True),
            marketplace=marketplace,
            timeout_seconds=180,
            receipt_root=receipt_root,
        )
        raw = client.fetch_product(asin)
    except Exception as exc:
        errors.append(f"apify: {type(exc).__name__}: {exc}")
        raw = {}
    route = guess_category_from_raw(raw) if raw else None
    if route:
        return {
            "asin": asin,
            "category_id": route.category_id,
            "score": route.score,
            "confidence": route.confidence,
            "positive_hits": route.positive_hits,
            "title": route.title,
            "source": source,
            "all_scores": route.all_scores,
            "errors": errors,
        }
    return {"asin": asin, "category_id": "", "score": 0, "confidence": "low", "positive_hits": [], "title": "", "source": source, "all_scores": {}, "errors": errors}


def cmd_run(args: argparse.Namespace) -> int:
    from core.production import JobRunRequest, run_job

    _assert_runtime_dependencies()
    job_dir = Path(args.job)
    job = load_job(job_dir)
    plugin = _load_plugin_for_job(args, job)
    _assert_plugin_production_ready(plugin)
    config_path = getattr(args, "config", "") or str(job.get("config_path") or "") or str(FACTORY_ROOT / "config.local.env")
    load_env(config_path, override=False)
    stages = [stage.strip() for stage in args.stages.split(",") if stage.strip()] if args.stages else None
    write_excel = bool(args.write_excel or (not args.production and (stages is None or "template" in stages)))
    selection_path = getattr(args, 'generation_tasks', None)
    if selection_path is not None and (not isinstance(selection_path, str) or not selection_path.strip()):
        raise ValueError('--generation-tasks requires a nonempty JSON file path')
    selection = json.loads(Path(selection_path).read_text(encoding='utf-8-sig')) if selection_path is not None else None
    if selection_path is not None and (not isinstance(selection, list) or not selection):
        raise ValueError('--generation-tasks requires a nonempty JSON list of current task identities')
    planning_path=getattr(args,'planning_tasks',None)
    planning=json.loads(Path(planning_path).read_text(encoding='utf-8-sig')) if planning_path is not None else None
    if planning_path is not None and (not isinstance(planning,list) or not planning):
        raise ValueError('--planning-tasks requires a nonempty JSON list of child/role/visual_design_kit_id')
    request = JobRunRequest(
        job_dir=job_dir,
        planning_tasks=None if planning is None else tuple(planning),
        image_roles=tuple(getattr(args,'image_roles', None) or ()),
        generation_tasks=None if selection is None else tuple(selection),
        all_generation_tasks=getattr(args, 'all_generation_tasks', False),
        brand_brief_path=getattr(args, 'brand_brief', '') or '',
        plugin=plugin,
        config_path=config_path,
        workers=args.workers,
        limit=args.limit,
        child_ids=tuple(value.strip().upper() for value in (getattr(args, 'children', '') or '').split(',') if value.strip()),
        upload=args.upload,
        write_excel=write_excel,
        template_mode=getattr(args, "template_mode", "") or ("submit_ready" if args.production else "draft"),
        production=bool(args.production),
        resume=bool(args.resume),
        dry_run=bool(args.dry_run),
        retry_copy=bool(getattr(args, "retry_copy", False)),
        execution_policy=getattr(args, 'execution_policy', 'progressive'),
    )
    summary = run_job(request, stages=stages)
    print(json.dumps(summary, indent=2, ensure_ascii=False))
    if selection is not None and not args.dry_run and not summary.get('error') and summary.get('workflow_status')!='failed':
        return {'success':0,'partial_success':4}.get((summary.get('generation_invocation') or {}).get('status'),1)
    return {"success": 0, "pending": 1, "partial_success": 4, "dry_run": 0}.get(
        str(summary.get("workflow_status") or ""), 1
    )


def cmd_resolve_image_response(args: argparse.Namespace) -> int:
    from core.image_response import resolve_response

    job = Path(args.job)
    with job_run_lock(job):
        result = resolve_response(job, args.receipt, action=args.action, reason=args.reason)
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0


def cmd_review_source(args: argparse.Namespace) -> int:
    from core.final_source_intents import record_source_intent_review

    row = record_source_intent_review(
        args.job,
        child=args.child,
        source_index=args.source_index,
        role=args.role,
        reason=args.reason,
    )
    print(json.dumps(row, indent=2, ensure_ascii=False))
    return 0


def _runtime_requirement_issue() -> str:
    """Check the declared ranges in the selected interpreter without downloading or installing packages."""
    import subprocess
    command = [
        sys.executable, "-B", "-m", "pip", "--isolated", "--disable-pip-version-check", "--no-cache-dir",
        "--no-input", "install", "--dry-run", "--no-index", "--no-deps", "--quiet", "--report", "-",
        "-r", str(FACTORY_ROOT / "requirements.txt"),
    ]
    try:
        result = subprocess.run(command, capture_output=True, text=True, errors="replace", timeout=30)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return f"Could not check installed production requirements: {exc}"
    if result.returncode:
        return next((line for line in result.stderr.splitlines() if line.startswith("ERROR:")),
                    "Could not verify the declared runtime requirements with this interpreter")
    try:
        missing = [row["metadata"]["name"] for row in json.loads(result.stdout)["install"]]
    except (ValueError, KeyError, TypeError):
        return "The installed pip returned an unreadable dependency report"
    return "Unmet installed requirements: " + ", ".join(missing) if missing else ""


def _assert_runtime_dependencies() -> None:
    missing: list[str] = []
    for module, package in (("PIL", "Pillow"), ("openpyxl", "openpyxl"), ("jsonschema", "jsonschema")):
        try:
            __import__(module)
        except ModuleNotFoundError:
            missing.append(package)
    if missing:
        raise RuntimeError(
            "Current Python environment is missing required production dependency/dependencies: "
            + ", ".join(missing)
            + ". Use the configured Codex/bundled Python or install the missing packages before running factory.py."
        )


def cmd_revise(args: argparse.Namespace) -> int:
    from core.batch_ledger import BatchLedger,workspace_ledger_path
    from core.batch_console import evidence,apply_action
    ledger=BatchLedger(workspace_ledger_path());ledger.require_workspace()
    row=next((r for r in ledger.rows() if Path(r['path']).resolve()==Path(args.job).resolve()),None)
    if not row:raise ValueError('Revision requires the original enrolled order')
    original={};candidate_sha=args.candidate_sha256
    if args.original_manifest:
        from core.paths import resolve_job_owned_path
        from core.io import file_sha256
        job=Path(row['path']).resolve()
        manifest=resolve_job_owned_path(job,args.original_manifest)
        original={'original_candidate':{'path':manifest.relative_to(job).as_posix(),'sha256':file_sha256(manifest)}}
        candidate_sha=candidate_sha or read_json(manifest)['candidate_sha256']
    result=apply_action(ledger,{'id':row['id'],'action':'revise','decision_id':args.decision_id,
        **({'display_copy':read_json(args.display_copy)} if getattr(args,'display_copy',None) else {}),
        'expected_snapshot':evidence(ledger,row['id'])['snapshot'],'child':args.child,'role':args.role,
        'candidate_sha256':candidate_sha,'revision_mode':args.mode,'reason':args.reason,
        'acknowledge_risk':args.acknowledge_risk,'upscale_artifact_confirmed':args.upscale_artifact_confirmed,**original})
    print(json.dumps(result,indent=2,ensure_ascii=False))
    return 1 if result.get('status')=='rejected' else 0


def cmd_update_business_inputs(args: argparse.Namespace) -> int:
    from core.job import update_business_inputs
    result=update_business_inputs(args.job,args.input,expected_job_sha256=args.expected_job_sha256,
        decision_id=args.decision_id,reason=args.reason)
    print(json.dumps(result,ensure_ascii=False,indent=2))
    return 0


def cmd_resolve_service_response(args: argparse.Namespace) -> int:
    from core.service_response import resolve_service_response
    receipt = Path(args.receipt).resolve()
    job = Path(args.job).resolve()
    allowed = receipt.is_relative_to(job / 'source') or receipt.is_relative_to(job / 'reports')
    if not allowed:
        raise ValueError('Service receipt must belong to the enrolled job/diagnostic source or reports directory')
    with job_run_lock(job):
        result = resolve_service_response(receipt, action=args.action, reason=args.reason)
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0


def cmd_planning_status(args: argparse.Namespace) -> int:
    from core.visual_design_kit import planning_status
    job=Path(args.job).resolve()
    plugin=load_plugin(load_job(job)['category_id'])
    print(json.dumps(planning_status(job,plugin,child=args.child),indent=2,ensure_ascii=False))
    return 0


def cmd_resolve_planning_response(args: argparse.Namespace) -> int:
    from core.planning_journal import PlanningJournal, journal_path
    from core.planning_identity import journal_scope
    from core.io import environment_values
    job=Path(args.job).resolve()
    if args.response_body and args.action!='import_usage':raise ValueError('--response-body requires import_usage and a matching supplier record')
    with job_run_lock(job):
        scope=journal_scope(job,args.child)
        journal=PlanningJournal(journal_path(job,args.child),child=args.child,scope_key=scope,initialize=False)
        settings=environment_values(FACTORY_ROOT/'config.env',FACTORY_ROOT/'config.local.env',load_job(job).get('config_path',''))
        row=journal.read()['requests'][args.request_id]
        if args.replacement_role and args.action!='retry_once':
            raise ValueError('--replacement-role requires retry_once')
        if args.action=='import_usage':
            if not args.usage_csv:raise ValueError('Usage reconciliation requires --usage-csv')
            matched=journal.import_provider_export(job,args.request_id,args.usage_csv,response_body=args.response_body,
                source_provider=args.source_provider,settings=settings)
            if args.response_body and not matched:raise ValueError('Returned body has no matching original supplier record')
        if args.action=='recover_received':
            import time
            journal.recover_idle_requests(job,queue=None,only=args.request_id,now=time.time(),settings=settings)
        elif row['status']!='retry_authorized' and args.action!='import_usage':
            journal.settle_attempt(args.request_id,job=job,trace=row['context']['trace'],known_unsent=row.get('physical_count')==0)
        row=journal.read()['requests'][args.request_id]
        if args.action in {'retry_once','close_unknown'} and row['status'] in {'unknown','retry_authorized','closed','rejected'}:
            correction=journal.corrected_output(job,row,args.replacement_role) if args.replacement_role else None
            row=journal.resolve_request(args.request_id,reason=args.reason,replacement=args.action=='retry_once',corrected_output=correction)
        result={'request_id':args.request_id,'status':row['status'],
                'resolution':row.get('resolution'),'provider_result':row.get('provider_result'),
                'new_planning_posts':0,**({'matched':bool(matched)} if args.action=='import_usage' else {}),
                'recovery_mode':args.action,'recovery_issue':row.get('recovery_issue'),
                'original_recovery':journal.recovery_status(job,args.request_id,row)}
    print(json.dumps(result,indent=2,ensure_ascii=False))
    return 0


def cmd_measurement_source(args: argparse.Namespace) -> int:
    from core.measurement_sources import configure_statement_measurements
    job=Path(args.job).resolve();plugin=load_plugin(load_job(job)['category_id'])
    result=configure_statement_measurements(job,plugin,read_json(args.input),apply=args.apply,
        proposal_sha256=args.proposal_sha256,decision_id=args.decision_id,reason=args.reason)
    print(json.dumps(result,ensure_ascii=False,indent=2));return 0


def cmd_recovery_contract(args: argparse.Namespace) -> int:
    """Explicit local operations dispatched to their existing stage owners."""
    from core.image_response import finalize_received_result
    from core.candidate_state import adopt_saved_candidate
    from core.image_tasks import reproject_image_contracts
    job=Path(args.job).resolve();request=read_json(args.input)
    options=dict(apply=args.apply,proposal_sha256=args.proposal_sha256,decision_id=args.decision_id,reason=args.reason)
    if args.command in {'adopt-saved-candidate','reproject-image-contracts'}:
        owner=adopt_saved_candidate if args.command=='adopt-saved-candidate' else reproject_image_contracts
        result=owner(job,load_plugin(load_job(job)['category_id']),request,**options)
    else:
        result=finalize_received_result(job,request,**options)
    print(json.dumps(result,ensure_ascii=False,indent=2));return 0


def cmd_role_restoration(args: argparse.Namespace) -> int:
    from core.visual_design_kit import restore_role_contract,cancel_role_restoration
    job=Path(args.job).resolve()
    if args.command=='cancel-role-restoration':
        result=cancel_role_restoration(job,child=args.child,decision_id=args.decision_id,
            expected_artifact_sha256=args.expected_artifact_sha256,reason=args.reason)
    else:
        plugin=load_plugin(load_job(job)['category_id'])
        result=restore_role_contract(job,plugin,read_json(args.input),apply=args.apply,
            decision_id=args.decision_id,reason=args.reason,proposal_sha256=args.proposal_sha256)
    print(json.dumps(result,ensure_ascii=False,indent=2));return 0


def cmd_planning_action(args: argparse.Namespace) -> int:
    """Current planning authorities only; no old-format conversion or model request."""
    from core.visual_design_kit import require_current_plan_contract,adopt_planner_proposal
    job=Path(args.job).resolve();require_current_plan_contract(job)
    result=adopt_planner_proposal(job,child=args.child,role=args.role,response_path=args.response_path,
        response_sha256=args.response_sha256,key=args.key,authorization_id=args.decision_id,reason=args.reason)
    print(json.dumps(result,ensure_ascii=False,indent=2));return 0


def cmd_status(args: argparse.Namespace) -> int:
    job_path = Path(args.job)
    if bool(getattr(args, "repair_running", False)):
        from core.status import mark_interrupted_running

        with job_run_lock(job_path):
            mark_interrupted_running(
                job_path,
                reason="Operator explicitly repaired stale running state from status command",
            )
    state = load_status(job_path)
    from core.status import runtime_presence
    from core.candidate_state import candidate_inventory
    from core.image_response import response_submission_metrics
    from core.release_manifest import RELEASE_ARTIFACT
    release_path = job_path / "reports" / RELEASE_ARTIFACT
    release = read_json(release_path) if release_path.is_file() else {}
    retryable_generation = [
        {
            "logical_task_id": str(logical_id),
            "child": str(row.get("child") or ""),
            "role": str(row.get("role") or ""),
            "error": str(row.get("error") or ""),
        }
        for logical_id, row in (state.get("tasks") or {}).items()
        if isinstance(row, dict)
        and row.get("status") == "retryable"
        and str(logical_id).startswith("generate:")
    ]
    try:
        physical_files = sum(path.is_file() for path in (job_path / 'images' / 'generated').glob('*/*/*.candidate*.png'))
    except OSError:
        physical_files = None
    payload = {
        **state,
        **runtime_presence(job_path,state),
        **candidate_inventory(job_path,release.get('rows',[])),
        **response_submission_metrics(job_path),
        "release_diagnostics": (release.get("diagnostics") or {}) if isinstance(release, dict) else {},
        "physical_candidate_file_count": physical_files,
        "candidate_count_scope": "Files on disk include old revisions; release diagnostics are the last evaluated snapshot, not a new acceptance.",
        "release_snapshot_at": release.get('updated_at', '') if isinstance(release, dict) else '',
        "provider_waiting": retryable_generation,
    }
    print(json.dumps(payload, indent=2, ensure_ascii=False))
    return 0


def cmd_validate_template(args: argparse.Namespace) -> int:
    job_dir = Path(args.job)
    plan_path = Path(args.plan) if args.plan else job_dir / "template" / "plan.json"
    try:
        if plan_path.resolve() != (job_dir / 'template' / 'plan.json').resolve():
            raise ValueError('Template validation requires this job\'s canonical plan; arbitrary unbound plans are not accepted')
        mode = getattr(args, 'template_mode', '') or 'submit_ready'
        plan_only = bool(getattr(args, 'rebuild', False))
        job = load_job(job_dir)
        plugin = _load_plugin_for_job(args, job)
        if plan_only:
            from core.template_engine import build_template_plan
            plan = build_template_plan(job_dir=job_dir, plugin=plugin, config_path=getattr(args, 'config', ''),
                                       validate_only=True, template_mode=mode)
            current = True  # Recomputed from current inputs, without activating the result.
        else:
            plan = read_json(plan_path)
            from core.template_contract import template_plan_current
            current = template_plan_current(job_dir=job_dir, plugin=plugin, config_path=getattr(args, 'config', ''),
                                            mode=mode, write_excel=True)
        if not isinstance(plan, dict) or not isinstance(plan.get('audit'), list):
            raise ValueError('Template plan is not a current plan object')
        audit = [item for item in plan['audit'] if isinstance(item, dict)]
        errors = [item for item in audit if str(item.get("severity") or "").strip().lower() == "error"]
        warnings = [item for item in audit if str(item.get("severity") or "").strip().lower() == "warning"]
        if not current:
            errors.append({'severity': 'error', 'message': 'Template inputs, mode, permissions or output receipts are stale/missing'})
        result = {
            "ok": not errors,
            "validation_scope": 'plan_only' if plan_only else 'workbook_and_current_contract',
            "upload_ready": not errors and not plan_only and mode == 'submit_ready',
            "plan": str(plan_path),
            "errors": len(errors),
            "warnings": len(warnings),
            "first_errors": errors[:5],
        }
        print(json.dumps(result, indent=2, ensure_ascii=False))
        return 0 if not errors else 1
    except Exception as exc:
        print(
            json.dumps(
                {"ok": False, "plan": str(plan_path), "error": f"{type(exc).__name__}: {exc}"},
                indent=2,
                ensure_ascii=False,
            )
        )
        return 1


def cmd_ingest_search_terms(args: argparse.Namespace) -> int:
    from core.search_terms import ingest_search_term_csvs

    summary = ingest_search_term_csvs(
        args.paths,
        db_path=args.db,
        category=args.category,
    )
    print(json.dumps(summary.as_dict(), indent=2, ensure_ascii=False))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Amazon multi-category listing factory.")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser('batch', help='Create, run, inspect or serve an explicitly enrolled persistent batch.')
    p.add_argument('action', choices=('create','freeze','run','status','pause','resume','serve','rebind-source','revise-order','configure-dispatch',
                                    'maintenance-pause','backup','verify-backup','restore-rehearsal','migrate-ledger','restore-receipt'))
    from core.batch_ledger import workspace_ledger_path
    p.add_argument('--state', default=str(FACTORY_ROOT/'runtime/production.sqlite'), help='Only the configured workspace ledger is executable; no independent spending domains.')
    p.add_argument('--input', default='', help='Explicit job manifest, seller bindings or full revised execution spec.')
    p.add_argument('--drain', action='store_true', help='Exit after runnable work drains; default dispatcher stays resident.')
    p.add_argument('--first-pass', action='store_true', help='Run each named frozen image-test order through its first worker attempt and exit.')
    p.add_argument('--decision-id', default='')
    p.add_argument('--reason', default='')
    p.add_argument('--expected-revision', default='')
    p.add_argument('--order-id', default='')
    p.add_argument('--order-ids', nargs='+', default=[], help='Run only these enrolled orders; all other orders stay outside dispatch scope.')
    p.add_argument('--snapshot',default='',help='Verified immutable original-workspace snapshot for explicit maintenance.')
    p.add_argument('--destination',default='',help='New snapshot/rehearsal directory; never overwrites existing paths.')
    p.add_argument('--admission-id',default='',help='Original admission with missing service metadata and a saved body.')
    p.add_argument('--existing-job',default='',help='Exact original job path for explicitly scoped enrollment; never copied or scanned.')
    p.add_argument('--port', type=int, default=8766)
    p.add_argument('--dispatch',action='store_true',help='Explicitly run the existing resident dispatcher alongside the console; UI alone sends no work.')
    p.set_defaults(func=cmd_batch)

    p = sub.add_parser("plugins", help="List product plugins.")
    p.set_defaults(func=cmd_plugins)

    p = sub.add_parser("validate", help="Validate product plugins and provider policy.")
    p.add_argument("--config", default="")
    p.set_defaults(func=cmd_validate)

    p = sub.add_parser("validate-api-registry", help="Validate API Registry model routes only.")
    p.add_argument("--config", default="")
    p.add_argument("--strict-smoke", action="store_true", help="Require smoke_required providers to have a matching passed smoke result.")
    p.set_defaults(func=cmd_validate_api_registry)

    p = sub.add_parser("provider-smoke", help="Run a live provider connectivity/capability smoke test.")
    p.add_argument("--provider", required=True)
    p.add_argument("--scope", default="")
    p.add_argument("--config", default="")
    p.add_argument("--write-result", action="store_true")
    p.set_defaults(func=cmd_provider_smoke)

    p = sub.add_parser("normalize-env", help="Normalize env file grouping and remove retired provider-route keys.")
    p.add_argument("--path", default=str(FACTORY_ROOT / "config.local.env"))
    p.add_argument("--write", action="store_true")
    p.set_defaults(func=cmd_normalize_env)

    p=sub.add_parser('workspace-init',help='Explicit fresh installation only; never replaces existing financial configuration or creates spending permission.')
    p.add_argument('--fresh',action='store_true')
    p.add_argument('--decision-id',required=True);p.add_argument('--reason',required=True)
    p.set_defaults(func=cmd_workspace_init)

    p = sub.add_parser('update-business-inputs', help='Apply one scoped, evidence-backed business decision; sends no requests.')
    p.add_argument('--job', required=True)
    p.add_argument('--input', required=True)
    p.add_argument('--expected-job-sha256', required=True)
    p.add_argument('--decision-id', required=True)
    p.add_argument('--reason', required=True)
    p.set_defaults(func=cmd_update_business_inputs)

    p = sub.add_parser("new-job", help="Create a product-neutral factory job.")
    p.add_argument('--business-input', default='', help='Scoped business-input-v2 JSON; SKU inventory/price require seller and expiry.')
    p.add_argument('--seller-id', default='')
    p.add_argument('--listing-intent', default='standard')
    p.add_argument("--category", required=True, help="Product plugin category, or 'auto' to classify the ASIN first.")
    p.add_argument("--asin", required=True)
    p.add_argument("--brand", required=True)
    p.add_argument("--sku-prefix", required=True)
    p.add_argument("--template", default="")
    p.add_argument("--marketplace", default="US")
    p.add_argument("--config", default="")
    p.add_argument("--manufacturer", default="")
    p.add_argument("--country", default="")
    p.add_argument("--condition", default="")
    p.add_argument("--quantity", default="")
    p.add_argument("--fulfillment", default="")
    p.add_argument("--list-price", default="")
    p.add_argument("--shipping-template", default="")
    gtin = p.add_mutually_exclusive_group()
    gtin.add_argument("--gtin-exempt", dest="gtin_exempt", action="store_true")
    gtin.add_argument("--not-gtin-exempt", dest="gtin_exempt", action="store_false")
    p.set_defaults(gtin_exempt=None)
    p.add_argument("--product-id-type", default="")
    p.add_argument("--product-id", default="")
    p.add_argument("--out-root", default=str(Path(__file__).resolve().parents[1] / "jobs"))
    p.add_argument("--max-family-members", type=int, help="For candidate selection only: skip an oversized family after the seed response.")
    p.add_argument("--design-pack", default="", help="Optional approved local design-pack JSON; imported into this job.")
    p.add_argument("--brand-brief", default="", help="Optional brand design brief JSON; does not change product facts or seller defaults.")
    p.set_defaults(func=cmd_new_job)

    p = sub.add_parser("classify-asin", help="Classify an ASIN into a configured product plugin before creating a job.")
    p.add_argument("--asin", required=True)
    p.add_argument("--marketplace", default="US")
    p.add_argument("--config", default="")
    p.set_defaults(func=cmd_classify_asin)

    p = sub.add_parser("run", help="Run one or more pipeline stages for a job.")
    p.add_argument("--job", required=True)
    p.add_argument("--category", default="")
    p.add_argument("--config", default="")
    p.add_argument("--brand-brief", default="", help="Replace the brand design brief from JSON before running; include brief to change design direction. Dry runs do not apply it.")
    p.add_argument("--stages", default="", help="Comma-separated debug stages handled by the canonical production controller.")
    p.add_argument("--workers", type=int, default=0, help="Generation concurrency cap; 0 selects a hardware/provider-aware limit.")
    p.add_argument("--limit", type=int, default=0)
    p.add_argument('--children', default='', help='Explicit comma-separated child ASINs for a new frozen debug scope; all source images are selected')
    p.add_argument('--image-roles', nargs='+', help='Freeze named image-test slots, such as main or scene_02. The default covers the selected gallery.')
    generation_scope = p.add_mutually_exclusive_group()
    p.add_argument('--planning-tasks', default=None, help='Brief-only selection of {child,role,visual_design_kit_id}; optional revision_note asks the planner to reconsider that role against specific audit feedback')
    generation_scope.add_argument('--generation-tasks', default=None, help='Nonempty JSON list of {child,role,task_fingerprint}; generate-only debug execution, validated before state changes')
    generation_scope.add_argument('--all-generation-tasks', action='store_true', help='Explicitly return from limited testing to all tasks in the current RunScope; does not clear receipts or expand RunScope')
    p.add_argument("--upload", action="store_true")
    p.add_argument("--write-excel", action="store_true", help="Write XLSM; enabled automatically whenever the selected stages include template.")
    p.add_argument("--resume", action="store_true", help="Resume from the current job_state.json stage state.")
    p.add_argument('--execution-policy', choices=('progressive', 'strict'), default='progressive', help='Progressive: defer future prerequisites; strict: require immediate-delivery readiness before starting.')
    p.add_argument("--retry-copy", action="store_true", help="Explicitly retry terminal copy failures for the current input revision.")
    p.add_argument("--dry-run", action="store_true", help="Preview stages; explicit task selections also validate current tasks/prompts without provider calls or receipt recovery.")
    p.add_argument("--production", action="store_true", help="Run the production flow through image delivery, publishing, and template export.")
    p.add_argument(
        "--template-mode",
        choices=["draft", "submit_ready"],
        default="",
        help="Template/copy workflow mode. submit_ready requires current AI copy and complete release data.",
    )
    p.set_defaults(func=cmd_run)

    p = sub.add_parser("resolve-image-response", help="Resolve one paid image receipt without sending a request.")
    p.add_argument("--job", required=True)
    p.add_argument("--receipt", required=True)
    p.add_argument("--action", choices=["confirmed_not_generated", "approve_one_resend", "approve_unavailable_result_resend"], required=True)
    p.add_argument("--reason", required=True)
    p.set_defaults(func=cmd_resolve_image_response)

    p = sub.add_parser(
        "review-source-role",
        help="Review one SHA-bound local source role.",
    )
    p.add_argument("--job", required=True)
    p.add_argument("--child", required=True)
    p.add_argument("--source-index", required=True, type=int)
    p.add_argument("--role", required=True, choices=["main", "scene", "func", "size", "reference_only", "excluded_wrong_variant"])
    p.add_argument("--reason", required=True)
    p.set_defaults(func=cmd_review_source)

    p = sub.add_parser("revise", help="Revise a candidate; publication_reprocess is local Lanczos recovery for confirmed upscale artifacts only.")
    p.add_argument("--mode", choices=["targeted_edit", "full_redraw", "publication_reprocess"], default="targeted_edit")
    p.add_argument('--original-manifest', help='Original candidate manifest inside this order for a current-source full_redraw.')
    p.add_argument('--display-copy', help='JSON containing the selected title and labels with their same-child source evidence and targets.')
    p.add_argument("--upscale-artifact-confirmed", action="store_true", help="Confirm an observed upscale artifact on --candidate-sha256; required for publication_reprocess.")
    p.add_argument("--candidate-sha256", default="")
    p.add_argument("--job", required=True)
    p.add_argument("--category", default="")
    p.add_argument("--config", default="")
    p.add_argument("--child", required=True)
    p.add_argument("--role", required=True)
    p.add_argument("--reason", required=True)
    p.add_argument("--production", action="store_true")
    p.add_argument('--decision-id',required=True)
    p.add_argument('--acknowledge-risk',action='store_true',help='Explicitly authorize this one revision under the original spending policy.')
    p.set_defaults(func=cmd_revise)

    p = sub.add_parser('resolve-service-response', help='Resolve one scoped fetch/copy/OCR/observation/planning/diagnostic receipt; no request or candidate approval.')
    p.add_argument('--job', required=True)
    p.add_argument('--receipt', required=True)
    p.add_argument('--action', required=True, choices=['recover_saved_response', 'confirmed_not_executed', 'approve_one_retry', 'approve_received_retry'])
    p.add_argument('--reason', required=True)
    p.set_defaults(func=cmd_resolve_service_response)

    p = sub.add_parser('planning-status', help='Read-only current evidence/contract issues, original pending request IDs; no recovery or POST.')
    p.add_argument('--job', required=True)
    p.add_argument('--child', default='')
    p.set_defaults(func=cmd_planning_status)

    p = sub.add_parser('resolve-planning-response', help='Recover saved planning replies, close unavailable results, or authorize a single replacement for the specified receipt; sends no request.')
    p.add_argument('--job', required=True)
    p.add_argument('--child', required=True)
    p.add_argument('--request-id', required=True)
    p.add_argument('--action', required=True, choices=['recover_received', 'import_usage', 'retry_once', 'close_unknown'])
    p.add_argument('--usage-csv', help='Existing provider export with a matching original HTTP request identifier')
    p.add_argument('--source-provider',default='',help='Original registry account that supplied the usage export; required for a receipt with no transport log')
    p.add_argument('--response-body', help='Original HTTP body for import_usage, verified against the matched supplier response SHA-256')
    p.add_argument('--reason', default='',help='Reason for retry_once or close_unknown')
    p.add_argument('--replacement-role',default='',help='Corrected role on the same original child photograph')
    p.set_defaults(func=cmd_resolve_planning_response)

    p=sub.add_parser('configure-measurement-source',help='Preview an explicit size-only product-statement permission or revocation. This only records source evidence for the size role.')
    p.add_argument('--job',required=True);p.add_argument('--input',required=True,help='JSON child/role/action; authorize also requires source_id and declared fact fields')
    p.add_argument('--apply',action='store_true')
    for field in ('proposal-sha256','decision-id','reason'):p.add_argument('--'+field,default='')
    p.set_defaults(func=cmd_measurement_source)

    for command in ('reproject-image-contracts','adopt-saved-candidate','finalize-received-result'):
        p=sub.add_parser(command,help='Explicit local-only recovery through the current owner. Default preview.')
        p.add_argument('--job',required=True);p.add_argument('--input',required=True,help='Exact scope and SHA-bound evidence JSON')
        p.add_argument('--apply',action='store_true')
        for field in ('proposal-sha256','decision-id','reason'):p.add_argument('--'+field,default='')
        p.set_defaults(func=cmd_recovery_contract)

    p=sub.add_parser('restore-role-contract',help='Preview one pending role against exact saved acceptance/candidate evidence; --apply records a local zero-request transaction.')
    p.add_argument('--job',required=True);p.add_argument('--input',required=True,help='JSON request with child/role/expected_kit_id and immutable snapshot/origin/candidate references')
    p.add_argument('--apply',action='store_true')
    for field in ('decision-id','reason','proposal-sha256'):p.add_argument('--'+field,default='')
    p.set_defaults(func=cmd_role_restoration)

    p=sub.add_parser('cancel-role-restoration',help='Cancel only an unfinished local restoration with exact plan SHA; remote requests and spending are never cancelled or reset.')
    for field in ('job','child','decision-id','expected-artifact-sha256','reason'):p.add_argument('--'+field,required=True)
    p.set_defaults(func=cmd_role_restoration)

    p=sub.add_parser('adopt-planning-proposal',help='Adopt one verified planning response for its original role.')
    for field in ('job','child','decision-id','reason','role','response-path','response-sha256','key'):
        p.add_argument('--'+field,required=True)
    p.set_defaults(func=cmd_planning_action)

    p = sub.add_parser("status", help="Print job status.")
    p.add_argument("--job", required=True)
    p.add_argument("--repair-running", action="store_true", help="Explicitly convert stale running stages/tasks to resumable terminal states.")
    p.set_defaults(func=cmd_status)

    p = sub.add_parser("validate-template", help="Validate template plan/audit before Amazon upload.")
    p.add_argument("--job", required=True)
    p.add_argument("--category", default="")
    p.add_argument("--config", default="")
    p.add_argument("--plan", default="", help="Existing template plan JSON. Defaults to JOB/template/plan.json.")
    p.add_argument("--rebuild", action="store_true", help="Rebuild template/plan.json before validating.")
    p.add_argument(
        "--template-mode",
        choices=["draft", "submit_ready"],
        default="",
        help="Template/copy workflow mode used when --rebuild is set.",
    )
    p.set_defaults(func=cmd_validate_template)

    p = sub.add_parser("ingest-search-terms", help="Import Amazon search-term CSV files into the local title-reference database.")
    p.add_argument("paths", nargs="+", help="CSV files or directories containing CSV files.")
    p.add_argument("--db", default="", help="SQLite database path. Defaults to data/search_terms.sqlite.")
    p.add_argument("--category", default="", help="Optional category override, e.g. bed, cabinet, tree, plants.")
    p.set_defaults(func=cmd_ingest_search_terms)

    for command in sub.choices.values():
        if command.get_default('func') in {cmd_resolve_image_response,cmd_review_source,cmd_update_business_inputs,cmd_resolve_service_response,
                cmd_resolve_planning_response,cmd_measurement_source,cmd_recovery_contract,cmd_role_restoration,cmd_planning_action}:
            if '--decision-id' not in command._option_string_actions:
                command.add_argument('--decision-id',default='',help='Original decision ID; required for an enrolled order mutation.')
    return parser


def _validate_plugin_policy(plugin) -> list[dict[str, str]]:
    errors: list[dict[str, str]] = []
    config = plugin.merged_config()
    image_pref = plugin.model_preferences().get("image_gen") or {}
    if image_pref:
        errors.append(
            {
                "category_id": plugin.category_id,
                "error": "model_preferences.image_gen is retired; configure image providers in configs/api_registry.json",
            }
        )
    if str(config.get("lifecycle") or "").strip().lower() == "production_ready":
        try:
            from core.required_role_policy import main_image_policy, required_role_policy, structural_component_checks

            required_role_policy(plugin)
            main_image_policy(plugin)
            structural_component_checks(plugin, required=True)
        except Exception as exc:
            errors.append({"category_id": plugin.category_id, "error": f"invalid image policy: {exc}"})
    return errors


def _validate_lifecycle(plugin) -> list[dict[str, str]]:
    lifecycle = str(plugin.merged_config().get("lifecycle") or plugin.merged_config().get("active") or "").strip().lower()
    if lifecycle != "production_ready":
        return [
            {
                "category_id": plugin.category_id,
                "error": f"plugin lifecycle is '{lifecycle or 'missing'}'; production_ready is required",
            }
        ]
    return []


def _validate_template_config(plugin) -> list[dict[str, str]]:
    warnings: list[dict[str, str]] = []
    template_cfg = plugin.merged_config().get("template")
    if not isinstance(template_cfg, dict):
        warnings.append({"category_id": plugin.category_id, "warning": "production-ready plugin has no manifest.template config"})
    else:
        env_key = str(template_cfg.get("path_env") or "").strip()
        value = os.environ.get(env_key, "") if env_key else ""
        value = value or str(template_cfg.get("default_path") or "").strip()
        if value and not _resolve_path(value).exists():
            warnings.append({"category_id": plugin.category_id, "warning": f"template file not found: {_resolve_path(value)}"})
    return warnings


def _resolve_path(value: str) -> Path:
    path = Path(os.path.expandvars(value))
    if path.is_absolute():
        return path
    return (FACTORY_ROOT / path).resolve()


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    try:
        from contextlib import nullcontext
        reviewed=None;authority=nullcontext()
        mutations={cmd_resolve_image_response,cmd_review_source,cmd_update_business_inputs,cmd_resolve_service_response,
                   cmd_resolve_planning_response,cmd_measurement_source,cmd_recovery_contract,cmd_role_restoration,cmd_planning_action}
        if getattr(args,'job',None) and not getattr(args,'list',False) and getattr(args,'apply',True) and args.func in mutations:
            from core.batch_ledger import BatchLedger,workspace_ledger_path,action_authority
            from core.production_batch import queue_planning_receipt, review_revision
            try:path=workspace_ledger_path()
            except ValueError:
                if (FACTORY_ROOT/'configs/production_workspace.json').exists() or (FACTORY_ROOT/'runtime/production.sqlite').exists():raise
                path=None
            if path is not None and path.is_file():
                ledger=BatchLedger(path)
                row=next((r for r in ledger.rows() if Path(r['path']).resolve()==Path(args.job).resolve()),None)
                if row:
                    if row['state']=='running':raise ValueError('A current worker owns this order; pause and settle it first')
                    decision=getattr(args,'decision_id','')
                    request={k:v for k,v in vars(args).items() if k!='func'}
                    request['reason']=str(getattr(args,'reason','') or '')
                    previous=ledger.begin_action(row['id'],decision,request)
                    if previous and 'exit_code' in previous:return previous['exit_code']
                    reviewed=(ledger,row,decision)
                    authority=action_authority(ledger,decision)
        with authority:code=int(args.func(args))
        if reviewed:
            ledger,row,decision=reviewed
            if code==0 and args.func is cmd_resolve_planning_response:
                if args.action!='close_unknown':
                    queue_planning_receipt(ledger,row,args.child,args.request_id)
            elif code==0:
                ledger.requeue(row['id'],review_revision=review_revision(Path(args.job),ledger=ledger),explicit=True)
            ledger.finish_action(decision,{'exit_code':code,'requests_sent':0})
        return code
    except Exception as exc:
        from core.status import JobLockError

        if isinstance(exc, JobLockError):
            print(json.dumps({"status": "lock_conflict", "error": str(exc)}, ensure_ascii=False))
            return 2
        print(
            json.dumps(
                {"status": "failed", "error": f"{type(exc).__name__}: {exc}"},
                ensure_ascii=False,
            )
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
