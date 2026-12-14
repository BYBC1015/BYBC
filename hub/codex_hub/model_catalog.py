"""Public, bounded model capabilities shared by the Hub and its device bridge."""
from __future__ import annotations

import re
from datetime import datetime
from collections.abc import Mapping
from typing import Any


MODEL_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,99}$")
EFFORTS = {"none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra"}
PREFERRED_CODEX_MODEL = "gpt-6.3-astra"
LEGACY_PREFERENCES = ['GPT-6.1 series when reported', 'GPT-5.6 high', 'GPT-6 medium',
                      'GPT-6 high', 'Controller: GPT-6 Astra medium/high/xhigh']
MODEL_GUIDANCE = (
    "总控和执行均优先选择 GPT-6.3 Astra（gpt-6.3-astra）。简短查询用 medium，"
    "常规工作用 high，复杂诊断、深度审查和 PrivateServer 制作批次用 xhigh，"
    "重大故障或复杂架构按需使用 max。只选择设备上报的型号和档位。"
)


def preferred_model(models):
    """Only use the 6.3 policy on devices reporting a usable execution level."""
    return next((row for row in models if row["model"] == PREFERRED_CODEX_MODEL
                 and any(e["reasoningEffort"] in {"medium", "high", "xhigh"}
                         for e in row["supportedReasoningEfforts"])), None)


def normalize_provider_health(payload: Any) -> dict[str, Any]:
    """Allowlist passive observations; no errors, credentials or request data."""
    raw = payload if isinstance(payload, dict) else {}
    rows = raw.get('models') if raw.get('source') == 'cli-outcome' else []
    reasons = {'reachable': 'turn_completed', 'unreachable': 'transport_error',
               'auth_required': 'authentication_error', 'rate_limited': 'rate_limit'}
    models, seen = [], set()
    for row in rows[:32] if isinstance(rows, list) else []:
        if not isinstance(row, dict):
            continue
        model, state = row.get('model'), row.get('state')
        if not isinstance(model, str) or not MODEL_ID_RE.fullmatch(model) or model in seen:
            continue
        if not isinstance(state, str) or state not in reasons or row.get('reason') != reasons[state]:
            continue
        value = str(row.get('observed_at') or '')[:40]
        try:
            stamp = datetime.fromisoformat(value.replace('Z', '+00:00'))
            if stamp.tzinfo is None:
                continue
        except ValueError:
            continue
        models.append(dict(model=model, state=state, reason=reasons[state], observed_at=stamp.isoformat()))
        seen.add(model)
    return {'source': 'cli-outcome', 'models': models}


def normalize_codex_catalog(payload: Any) -> dict[str, Any]:
    """Drop private cache fields and normalize cache and model/list wire formats."""
    raw = payload if isinstance(payload, dict) else {}
    rows = raw.get("models", raw.get("data", []))
    models: list[dict[str, Any]] = []
    seen: set[str] = set()
    for row in rows[:200] if isinstance(rows, list) else []:
        if not isinstance(row, dict) or row.get("hidden") is True:
            continue
        if row.get("visibility") not in (None, "list"):
            continue
        model = str(row.get("model") or row.get("slug") or row.get("id") or "").strip()
        if not MODEL_ID_RE.fullmatch(model) or model in seen:
            continue
        seen.add(model)
        efforts = row.get("supportedReasoningEfforts", row.get("supported_reasoning_levels", []))
        normalized_efforts = []
        for item in efforts[:20] if isinstance(efforts, list) else []:
            effort = (item.get("reasoningEffort") or item.get("effort")) if isinstance(item, dict) else item
            if isinstance(effort, str) and effort in EFFORTS and effort not in [value["reasoningEffort"] for value in normalized_efforts]:
                normalized_efforts.append({"reasoningEffort": effort})
        default = str(row.get("defaultReasoningEffort") or row.get("default_reasoning_level") or "")
        if default not in [item["reasoningEffort"] for item in normalized_efforts]:
            default = ""
        models.append({
            "model": model,
            "displayName": str(row.get("displayName") or row.get("display_name") or model)[:140],
            "supportedReasoningEfforts": normalized_efforts,
            "defaultReasoningEffort": default,
            "isDefault": row.get("isDefault") is True,
        })
    source = str(raw.get("source") or "device")
    return {
        "models": models,
        "source": source if source in {"app-server", "models-cache", "device", "unavailable"} else "device",
        "fetched_at": str(raw.get("fetched_at") or "")[:40],
    }


def normalize_device_capabilities(payload: Any) -> dict[str, Any]:
    raw = payload if isinstance(payload, dict) else {}
    backend = str(raw.get("execution_backend") or "").strip().lower()[:40]
    result = {"execution_backend": backend, "codex": normalize_codex_catalog(raw.get("codex"))}
    machine = str(raw.get("machine_name") or "").strip()
    if re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,79}', machine):
        result['machine_name'] = machine
    if raw.get('runtime_kind') == 'durable-agent':
        result['runtime_kind'] = 'durable-agent'
    if raw.get('model_services') is True:
        result['model_services'] = True
    if raw.get("execution_mode") in {"codex-cli", "codex-desktop", "hermes-cli", "manual"}:
        result["execution_mode"] = raw["execution_mode"]
    if 'provider_health' in raw:
        result['provider_health'] = normalize_provider_health(raw['provider_health'])
    return result


def build_project_model_catalog(
    memberships: list[dict[str, Any]], capabilities_by_device: Mapping[int, dict[str, Any]]
) -> dict[str, Any]:
    devices = []
    for member in memberships:
        if member.get("permission") not in {"write", "admin"} or member.get("agent_tasks_only"):
            continue
        device_id = int(member["device_id"])
        capabilities = normalize_device_capabilities(capabilities_by_device.get(device_id, {}))
        if member.get("server_ai_provider"):
            capabilities["execution_backend"] = str(member["server_ai_provider"])
        devices.append({
            "device_id": device_id,
            "device_label": member.get("device_label", ""),
            **capabilities,
        })
    return {"devices": devices}
