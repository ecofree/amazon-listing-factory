from __future__ import annotations

from pathlib import Path
from typing import Any

from .copy_polish import copy_artifact_current
from .io import file_sha256, read_json
from .job import load_job
from .paths import FACTORY_ROOT, resolve_job_owned_path
from .plugin import ProductPlugin
from .status import input_revision_id
from .template_runtime import (
    FINAL_TEMPLATE_STATES,
    load_template_env,
    resolve_template_path,
    template_job_with_defaults,
    template_mode,
    template_output_path,
)


TEMPLATE_INPUT_POLICY_VERSION = 'template-input-v21-source-shape-assembly-required-release-slots'
_TEMPLATE_JOB_FIELDS = (
    "seed_asin",
    "category_id",
    "brand",
    "sku_prefix",
    "marketplace",
    "template_path",
    "condition",
    "manufacturer",
    "quantity",
    "fulfillment",
    "inventory_available",
    "product_id",
    "product_id_type",
    "gtin_exempt",
    "country",
    "dangerous_goods",
    "list_price",
    "shipping_template",
    "batteries_required",
    "batteries_included",
    "contains_battery",
    "is_fragile",
    "conditional_dispositions",
    "business_input",
    "measurement_decisions",
    "package_level",
    "seller_id",
)


def template_input_fingerprint(
    *,
    job_path: Path,
    template_path: Path,
    output_path: Path,
    mode: str,
    write_excel: bool,
    job: dict[str, Any],
    plugin_config: dict[str, Any],
    image_bindings: dict[str, Any],
    allow_descriptive_blanks: bool = False,
) -> str:
    from .product_family import _BED_PART_DIMENSIONS, effective_product_facts, read_product_family
    dimension_keys = {'size', 'dimensions', 'length', 'width', 'height', 'item_depth'} | _BED_PART_DIMENSIONS
    resolved_dimensions = {}
    family_path = job_path / "source" / "product_family_v3.json"
    if family_path.is_file():
        family = read_product_family(family_path)
        for child in family['family']['children']:
            facts = effective_product_facts(child, family['category_id'])
            resolved_dimensions[child['asin']] = {key: facts[key] for key in dimension_keys if key in facts}
    return input_revision_id(
        {
            "policy": 'template-draft-v23-source-shape-assembly' if mode == 'draft' else TEMPLATE_INPUT_POLICY_VERSION,
            "mode": str(mode),
            "write_excel": bool(write_excel),
            "output_path": str(output_path.resolve()),
            "template_path": str(template_path.resolve()),
            "template_sha256": file_sha256(template_path),
            "family_sha256": _optional_sha(family_path),
            "product_dimensions": resolved_dimensions,
            "copy_sha256": _optional_sha(job_path / "reports" / "copy_v1.json"),
            "image_cells": image_bindings,
            **({"allow_descriptive_blanks": True} if allow_descriptive_blanks else {}),
            "job": {
                key: job.get(key)
                for key in _TEMPLATE_JOB_FIELDS
                if key in job
            },
            "plugin_config": {
                key: plugin_config.get(key)
                for key in (
                    "product_type",
                    "amazon_product_type",
                    "template",
                    "item_type_keyword",
                    "backend_search_terms",
                )
                if key in plugin_config
            },
        }
    )


def template_plan_current(
    *,
    job_dir: str | Path,
    plugin: ProductPlugin,
    config_path: str = "",
    mode: str = "submit_ready",
    write_excel: bool = True,
    allow_descriptive_blanks: bool | None = None, release=None,
) -> bool:
    job_path = Path(job_dir).resolve()
    if not copy_artifact_current(
        job_dir=job_path,
        plugin=plugin,
        config_path=config_path,
        mode=mode,
    ):
        return False
    plan_path = job_path / "template" / "plan.json"
    if not plan_path.is_file():
        return False
    plan = read_json(plan_path)
    if not isinstance(plan, dict):
        return False
    job = load_job(job_path)
    env = load_template_env(
        str(FACTORY_ROOT / "config.env"),
        str(FACTORY_ROOT / "config.local.env"),
        job.get("config_path", ""),
        config_path,
    )
    job = template_job_with_defaults(job, env=env)
    resolved_mode = template_mode(env, mode)
    stored_allowance = plan.get('allow_descriptive_blanks', False)
    if allow_descriptive_blanks is not None and stored_allowance != allow_descriptive_blanks:
        return False
    allowed_states = FINAL_TEMPLATE_STATES if resolved_mode=='submit_ready' else {'draft','draft_with_blockers'}
    if plan.get('artifact_state') == 'delivery_with_warnings' and not stored_allowance:
        return False
    if plan.get('artifact_state') not in allowed_states:
        return False
    template_path = resolve_template_path(
        plugin,
        job,
        factory_root=FACTORY_ROOT,
    )
    output_path = template_output_path(job_path, plugin.product_type, job['seed_asin'], mode=resolved_mode)
    if write_excel and not _matches_receipt(output_path, str(plan.get('workbook_sha256') or '')):
        return False
    from .template_engine import _published_image_plan
    from .publish import assert_published_release_complete
    try:
        bound = assert_published_release_complete(job_dir=job_path, plugin=plugin, read_only=True,release=release) if resolved_mode == 'submit_ready' else None
        images, _ = _published_image_plan(job_path, plugin=plugin, current_rows=bound, read_only=True)
    except (OSError, ValueError, KeyError, RuntimeError):
        return False
    expected = template_input_fingerprint(
        job_path=job_path,
        template_path=template_path,
        output_path=output_path,
        mode=resolved_mode,
        write_excel=write_excel,
        job=job,
        plugin_config=plugin.merged_config(),
        image_bindings=images,
        allow_descriptive_blanks=stored_allowance,
    )
    if str(plan.get("template_input_fingerprint") or "") != expected:
        return False
    if Path(str(plan.get("template_path") or "")).resolve() != template_path.resolve():
        return False
    if Path(str(plan.get("output_path") or "")).resolve() != output_path.resolve():
        return False
    if str(plan.get("template_mode") or "") != resolved_mode:
        return False
    return True


def committed_draft_workbook(job_path: Path, stage: dict[str, Any], *, since: float) -> bool:
    from datetime import datetime

    if stage.get('status') != 'success':
        return False
    try:
        if datetime.fromisoformat(stage.get('completed_at', '')).timestamp() < since:
            return False
        plan_path = job_path / 'template/plan.json'
        artifact = stage.get('artifact') or {}
        if artifact.get('kind') != 'template_plan' or not _matches_receipt(plan_path, artifact.get('sha256', '')):
            return False
        plan = read_json(plan_path)
        if plan.get('template_mode') != 'draft' or plan.get('artifact_state') != 'draft':
            return False
        workbook = resolve_job_owned_path(job_path, plan['draft_template_path'])
        return workbook.suffix == '.xlsm' and _matches_receipt(workbook, plan.get('workbook_sha256', ''))
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return False


def _matches_receipt(path: Path, expected_sha256: str) -> bool:
    return bool(expected_sha256 and path.is_file() and file_sha256(path) == expected_sha256)


def _optional_sha(path: Path) -> str:
    return file_sha256(path) if path.is_file() else ""
