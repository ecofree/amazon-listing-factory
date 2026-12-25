from __future__ import annotations

from pathlib import Path
from typing import Any

from core.image_prompt_compiler import (
    IMAGE_PROMPT_SCHEMA_VERSION,
    PROMPT_CONTRACT_VERSION,
    _prompt_row,
    validate_image_prompt,
)
from core.image_tasks import (
    IMAGE_TASK_POLICY_VERSION,
    IMAGE_TASK_SCHEMA_VERSION,
    _task_fingerprint,
    validate_image_task,
)


def current_product_feature(*, feature='frame_support', object_id='frame'):
    return {'feature_id': feature, 'object_id': object_id, 'physical_facts': ['Visible frame support and its joints']}


def current_image_task(
    role: str = "main",
    *,
    child: str = "B1",
    blocked_reason: str = "",
    source_sha256: str = "a" * 64,
    category_id: str = "bathroom_cabinet",
    reason_code: str = "",
) -> dict[str, Any]:
    family = role.split("_", 1)[0]
    base: dict[str, Any] = {
        "schema_version": IMAGE_TASK_SCHEMA_VERSION,
        "policy_version": IMAGE_TASK_POLICY_VERSION,
        "category_id": category_id,
        "child": child,
        "role": role,
        "role_family": family,
        "logical_task_id": f"generate:{child}:{role}",
        "output_dir": f"images/generated/{child}/{role}",
        "prompt_contract_version": PROMPT_CONTRACT_VERSION,
        "category_image_policy": {'main_image_policy': 'product_first_lifestyle'},
        "formation_status": "blocked" if blocked_reason else "ready",
        "formation_reason": blocked_reason,
        "source_path": "" if blocked_reason else "images/source.png",
        "source_sha256": "" if blocked_reason else source_sha256,
    }
    if blocked_reason:
        base["formation_reason_code"] = reason_code or "deterministic_block"
        base['formation_failure_owner'] = 'brief'
    else:
        measurement={'mode':'source_image' if family=='size' else 'optional','measurement_groups':[]}
        references = [
            {
                "kind": "edit_base", "child": child, "source_id": "source_00",
                "purpose": "Edit this product view", "evidence_ids": [],
                "path": "images/func-source.png" if family == "func" else "images/source.png",
                "sha256": source_sha256,
                "extent": "whole_view", "visible_evidence": [current_product_feature()],
            }
        ]
        base.update({
            "family_design_id": "family-design",
            "family_art_direction": {'style':'White oak and warm neutral daylight.'},
            "source_intent_revision_id": "source-intent-revision",
            "source_index": 0,
            "generation_references": references,
            "edit_base_sha256": source_sha256,
            "reference_mode": f"{family}_source_edit",
            "product_facts": {"product": category_id, "sold_unit_count":1},
            "measurement_authority":measurement,
            "image_direction":dict(extent='whole_view',cues=[],features=[]),
            "execution_profile": (
                "reference_infographic_design"
                if family == "func"
                else "source_size_visual_restyle"
                if family == "size"
                else "reference_edit_soft_lock"
            ),
        })
    base["task_fingerprint"] = _task_fingerprint(base)
    base["input_revision_id"] = base["task_fingerprint"]
    validate_image_task(base)
    return base


def current_prompt_artifact(
    job: str | Path,
    task: dict[str, Any],
) -> dict[str, Any]:
    row = _prompt_row(Path(job), task)
    validate_image_prompt(row)
    return {"schema_version": IMAGE_PROMPT_SCHEMA_VERSION, "prompts": [row]}
