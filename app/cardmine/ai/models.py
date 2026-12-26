"""对话模型预设：归一化、默认项合并、解析与网关 /models 拉取。"""

import re
from typing import Any

from .client import AIClient, AIError

VALID_REASONING_EFFORTS = frozenset({"", "low", "medium", "high", "xhigh", "max"})
DEFAULT_MODEL_ID = "default"
MAX_MODEL_ID_CHARS = 160
MAX_LABEL_CHARS = 80
MAX_PRESET_ID_CHARS = 80


def effective_gateway(
    settings: dict[str, Any],
    *,
    base_url: str | None = None,
    api_key: str | None = None,
) -> tuple[str, str]:
    """返回建议答案生效的 (base_url, api_key)，可由表单临时输入覆盖。"""
    resolved_url = (
        (base_url or "").strip()
        or (settings.get("ai_answer_base_url") or "").strip()
        or (settings.get("ai_base_url") or "").strip()
    ).rstrip("/")
    resolved_key = (
        (api_key or "").strip()
        or (settings.get("ai_answer_api_key") or "").strip()
        or (settings.get("ai_api_key") or "").strip()
    )
    return resolved_url, resolved_key


def default_model_config(settings: dict[str, Any]) -> dict[str, str]:
    model = (
        (settings.get("ai_answer_model") or "").strip()
        or (settings.get("ai_chat_model") or "").strip()
    )
    effort = (settings.get("ai_answer_reasoning_effort") or "").strip()
    if effort not in VALID_REASONING_EFFORTS:
        effort = ""
    return {"model": model, "reasoning_effort": effort}


def format_display_label(model: str, label: str = "", reasoning_effort: str = "") -> str:
    clean_label = (label or "").strip()
    clean_model = (model or "").strip()
    clean_effort = (reasoning_effort or "").strip()
    if clean_label:
        return clean_label
    if not clean_model:
        return ""
    if clean_effort:
        return f"{clean_model} ({clean_effort})"
    return clean_model


def _slugify_id(raw: str) -> str:
    slug = re.sub(r"[^a-zA-Z0-9._-]+", "-", (raw or "").strip()).strip("-._")
    return slug[:MAX_PRESET_ID_CHARS] or "model"


def _unique_id(preferred: str, used: set[str]) -> str:
    base = _slugify_id(preferred)
    if base == DEFAULT_MODEL_ID:
        base = f"{base}-preset"
    candidate = base
    suffix = 2
    while candidate in used:
        tail = f"-{suffix}"
        candidate = f"{base[: MAX_PRESET_ID_CHARS - len(tail)]}{tail}"
        suffix += 1
    used.add(candidate)
    return candidate


def normalize_presets(raw_items: Any, *, strict: bool = False) -> list[dict[str, Any]]:
    """清洗并校验 ai_answer_models；strict=True 时对非法项抛 ValueError。"""
    if raw_items is None:
        return []
    if not isinstance(raw_items, list):
        if strict:
            raise ValueError("对话模型预设必须是列表")
        return []

    result: list[dict[str, Any]] = []
    used_ids: set[str] = {DEFAULT_MODEL_ID}
    for index, item in enumerate(raw_items):
        if not isinstance(item, dict):
            if strict:
                raise ValueError(f"第 {index + 1} 条模型预设格式无效")
            continue
        model = str(item.get("model") or "").strip()[:MAX_MODEL_ID_CHARS]
        if not model:
            if strict:
                raise ValueError(f"第 {index + 1} 条模型预设的模型名不能为空")
            continue
        label = str(item.get("label") or "").strip()[:MAX_LABEL_CHARS]
        effort = str(item.get("reasoning_effort") or "").strip()
        if effort not in VALID_REASONING_EFFORTS:
            if strict:
                raise ValueError(f"模型 {model} 的思考强度不受支持：{effort}")
            effort = ""
        enabled = bool(item.get("enabled", True))
        raw_id = str(item.get("id") or "").strip()
        preferred = raw_id or (f"{model}-{effort}" if effort else model)
        preset_id = _unique_id(preferred, used_ids)
        result.append(
            {
                "id": preset_id,
                "model": model,
                "label": label,
                "reasoning_effort": effort,
                "enabled": enabled,
            }
        )
    return result


def list_chat_models(settings: dict[str, Any]) -> dict[str, Any]:
    """返回对话抽屉可用的非密钥模型列表（含默认项与已启用预设）。"""
    default_cfg = default_model_config(settings)
    default_model = default_cfg["model"]
    default_effort = default_cfg["reasoning_effort"]
    default_label = format_display_label(default_model, "", default_effort) or "默认模型"

    models: list[dict[str, Any]] = [
        {
            "id": DEFAULT_MODEL_ID,
            "model": default_model,
            "label": "",
            "reasoning_effort": default_effort,
            "display_label": default_label,
            "is_default": True,
        }
    ]
    for preset in normalize_presets(settings.get("ai_answer_models")):
        if not preset["enabled"]:
            continue
        # 若预设与默认模型和思考强度完全一致且没有自定义显示名，避免下拉出现重复项
        if (
            default_model
            and preset["model"] == default_model
            and preset["reasoning_effort"] == default_effort
            and preset["label"] in ("", default_model)
        ):
            continue
        models.append(
            {
                "id": preset["id"],
                "model": preset["model"],
                "label": preset["label"],
                "reasoning_effort": preset["reasoning_effort"],
                "display_label": format_display_label(
                    preset["model"], preset["label"], preset["reasoning_effort"]
                ),
                "is_default": False,
            }
        )
    return {"default_id": DEFAULT_MODEL_ID, "models": models}


def resolve_chat_model(
    settings: dict[str, Any], preset_id: str | None = None
) -> dict[str, Any]:
    """解析 preset_id；为空、不存在或已停用时静默回退到全局默认模型。"""
    catalog = list_chat_models(settings)
    target = (preset_id or "").strip()
    if target:
        for item in catalog["models"]:
            if item["id"] == target:
                return item
    return catalog["models"][0]


def fetch_gateway_models(
    settings: dict[str, Any],
    *,
    base_url: str | None = None,
    api_key: str | None = None,
) -> dict[str, Any]:
    resolved_url, resolved_key = effective_gateway(
        settings, base_url=base_url, api_key=api_key
    )
    if not resolved_url:
        raise ValueError("请先填写答案或 Chat Base URL")
    client = AIClient(resolved_url, resolved_key, chat_model="")
    try:
        items = client.list_models()
    except AIError:
        raise
    return {"base_url": resolved_url, "models": items}
