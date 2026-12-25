from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any

from .image_role_utils import role_key


class RequiredRolePolicyError(ValueError):
    pass


def main_image_policy(plugin: Any) -> str:
    config = plugin.merged_config() if hasattr(plugin, "merged_config") else {}
    image_config = config.get("image_generation") if isinstance(config, dict) else None
    policy = str((image_config or {}).get("main_image_policy") or "").strip()
    if policy not in {"white_background", "product_first_lifestyle"}:
        raise RequiredRolePolicyError(
            f"{getattr(plugin, 'category_id', 'unknown')} must declare a valid image_generation.main_image_policy"
        )
    return policy


def structural_component_checks(plugin: Any, *, required: bool = False) -> list[str]:
    config = plugin.merged_config() if hasattr(plugin, "merged_config") else {}
    image_config = config.get("image_generation") if isinstance(config, dict) else None
    raw = image_config.get("structure_invariants") if isinstance(image_config, dict) else None
    checks = [str(item or "").strip() for item in raw] if isinstance(raw, list) else []
    if any(not item for item in checks) or len(checks) != len(set(checks)) or len(checks) > 16:
        raise RequiredRolePolicyError("image_generation.structure_invariants must contain 1-16 unique nonblank items")
    if required and not checks:
        raise RequiredRolePolicyError("image_generation.structure_invariants is required for production")
    return checks


def compiled_image_policy(plugin: Any) -> dict[str, Any]:
    # Only the main canvas rule affects image execution. Copy, template ordering
    # and category documentation do not change a pending image request.
    policy = {"main_image_policy": main_image_policy(plugin)}
    policy["policy_id"] = hashlib.sha256(json.dumps(policy, sort_keys=True).encode()).hexdigest()
    return policy


@dataclass(frozen=True)
class RequiredRolePolicy:
    category_id: str
    counts: dict[str, int]
    policy_id: str


def required_role_policy(plugin: Any) -> RequiredRolePolicy:
    config = plugin.merged_config() if hasattr(plugin, "merged_config") else {}
    policy = config.get("required_role_policy") if isinstance(config, dict) else None
    raw = policy.get("counts") if isinstance(policy, dict) else None
    if not isinstance(raw, dict) or not raw:
        raise RequiredRolePolicyError(
            f"{getattr(plugin, 'category_id', 'unknown')} must declare "
            "required_role_policy.counts explicitly"
        )
    counts: dict[str, int] = {}
    for role, value in raw.items():
        normalized = role_key(str(role))
        if not normalized:
            raise RequiredRolePolicyError(f"Required role name is blank: {role!r}")
        try:
            count = int(value)
        except (TypeError, ValueError) as exc:
            raise RequiredRolePolicyError(f"Invalid required role count for {role}: {value}") from exc
        if count < 1:
            raise RequiredRolePolicyError(f"Required role count must be positive for {role}: {value}")
        if normalized in counts:
            raise RequiredRolePolicyError(f"Required role is declared more than once: {normalized}")
        counts[normalized] = count
    if counts.get("main") != 1:
        raise RequiredRolePolicyError("RequiredRolePolicy must declare exactly one main image")
    if set(counts) != {"main", "scene", "size", "func"}:
        raise RequiredRolePolicyError(
            "RequiredRolePolicy must declare only main, scene, size, and func"
        )
    category_id = str(getattr(plugin, "category_id", "") or "")
    raw_policy = json.dumps(
        {"category_id": category_id, "counts": counts},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return RequiredRolePolicy(
        category_id=category_id,
        counts=counts,
        policy_id=hashlib.sha256(raw_policy.encode("utf-8")).hexdigest(),
    )
