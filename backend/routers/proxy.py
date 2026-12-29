"""
代理转发路由 - 兼容 OpenAI 和 Claude 接口
"""
from typing import Optional, Any
from datetime import datetime
import asyncio
import hashlib
import hmac
import json
import logging
import time
from fastapi import APIRouter, Depends, HTTPException, Header, Request
from fastapi.responses import StreamingResponse, JSONResponse, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from config import settings, export_config
from database import get_db, async_session_maker
from services.pool_manager import pool_manager
from services.proxy_service import proxy_service
from services.proxy_trace_service import proxy_trace_service

from services.responses_capability_service import responses_capability_service
from services.protocol_routing_service import protocol_routing_service


router = APIRouter()
logger = logging.getLogger("cpa.proxy")
STREAM_RETRY_LIMIT = 3
REQUEST_RETRY_LIMIT = 3
# 永久失败（余额不足、Key 无效等）禁用 Key 后继续尝试的最大次数
# 设置较大值确保能遍历足够多的 Key
PERMANENT_FAILURE_DISABLE_LIMIT = 20
SESSION_KEY_HEADER = "x-cpa-session-key"
STICKY_SESSION_HEADERS = (
    SESSION_KEY_HEADER,
    "x-session-id",
    "x-conversation-id",
    "x-client-id",
)
CLAUDE_MESSAGES_NATIVE_PROVIDERS = {"claude", "cc"}
CLAUDE_MESSAGES_NATIVE_EXCLUDED_PROVIDERS = {"skk"}
CLAUDE_MESSAGES_NATIVE_PROTOCOL = "anthropic_messages"
CLAUDE_MODEL_KEYWORDS = ("claude", "sonnet", "opus", "haiku")
RESPONSES_CAPABILITY_MODEL_PREFIXES = ("gpt-", "deepseek-")


def is_responses_capability_candidate(model: Optional[str]) -> bool:
    actual_model, _, _ = _parse_model_directive(model or "")
    model_base, _ = _strip_model_suffix(actual_model)
    normalized = model_base.lower()
    return any(normalized.startswith(prefix) for prefix in RESPONSES_CAPABILITY_MODEL_PREFIXES)


def log_proxy_hit(path: str, body: dict, protocol: Optional[str] = None, request: Optional[Request] = None):
    model = body.get("model") if isinstance(body, dict) else None
    stream = body.get("stream") if isinstance(body, dict) else None
    protocol_name = protocol or {
        "/v1/chat/completions": "openai_chat_completions",
        "/v1/responses": "openai_responses",
        "/v1/messages": "claude_messages",
    }.get(path, "unknown")
    if request is None:
        logger.info("[CPA HIT] protocol=%s path=%s model=%s stream=%s", protocol_name, path, model, stream)
        return

    from services.protocol_routing_service import protocol_routing_service

    headers = dict(request.headers)
    client_type = protocol_routing_service.identify_client(headers)
    client_ip = request.client.host if request.client else "unknown"
    user_agent = headers.get("user-agent", "")[:200]
    session_id = next(
        (headers.get(name) for name in STICKY_SESSION_HEADERS if headers.get(name)),
        "",
    )
    session_hint = hashlib.sha256(session_id.encode("utf-8")).hexdigest()[:12] if session_id else ""
    logger.info(
        "[CPA HIT] protocol=%s path=%s model=%s stream=%s client=%s client_ip=%s user_agent=%s session=%s",
        protocol_name,
        path,
        model,
        stream,
        client_type,
        client_ip,
        user_agent,
        session_hint,
    )


def should_pass_through_error(status_code: int) -> bool:
    """判断该状态码是否应直接透传上游响应（不换 Key、不冷却、不重试）"""
    from config import export_config
    codes = export_config.get("pass_through_error_codes") or []
    return status_code in codes


def should_cooldown_key(status_code: int) -> bool:
    if should_pass_through_error(status_code):
        return False
    return status_code in {401, 403, 429} or status_code >= 500


def is_nginx_error_response(response_data: Any) -> bool:
    """判断是否是 nginx/代理层返回的错误页（非业务错误），这类错误应该换 Key 重试"""
    if not isinstance(response_data, dict):
        return False
    error = response_data.get("error")
    if not isinstance(error, dict):
        return False
    message = str(error.get("message") or "")
    # nginx/代理返回的 HTML 错误页特征
    return "<html" in message.lower() or "<body" in message.lower() or "badrequest" in message.lower().replace(" ", "")


def should_retry_on_status(status_code: int, response_data: Any) -> bool:
    """判断该状态码是否应该换 Key 重试（而不是直接返回）"""
    if should_pass_through_error(status_code):
        return False
    if status_code in {401, 403, 429} or status_code >= 500:
        return True
    # 4xx 中，如果是 nginx/代理层的错误页，也应该换 Key 重试
    if 400 <= status_code < 500 and is_nginx_error_response(response_data):
        return True
    return False


def is_cloudflare_524_response(status_code: int, response_data: Any) -> bool:
    if status_code != 524 or not isinstance(response_data, dict):
        return False
    return (
        bool(response_data.get("cloudflare_error"))
        or str(response_data.get("error_code") or "") == "524"
        or str(response_data.get("status") or "") == "524"
        or str(response_data.get("error_name") or "") == "origin_response_timeout"
    )


def append_continue_message(body: Optional[dict], content: str = "继续") -> dict:
    next_body = dict(body or {})
    messages = list(next_body.get("messages") or [])
    messages.append({"role": "user", "content": content})
    next_body["messages"] = messages
    return next_body


DEFAULT_SAME_KEY_CONTINUE_PROMPT = "继续处理用户原始请求。如果当前分组不支持图片生成，请不要再次调用图片生成能力，改用文本方式完成或说明可执行的替代方案。"
DEFAULT_SAME_KEY_CONTINUE_KEYWORDS = [
    "不支持生成图片",
    "请切换分组",
    "does not support image generation",
    "image generation is not supported",
]


def get_same_key_continue_rules() -> list[dict]:
    from config import export_config
    rules = export_config.get("provider_continue_error_rules")
    if isinstance(rules, list):
        return [rule for rule in rules if isinstance(rule, dict) and rule.get("enabled", True)]
    prompts = export_config.get("provider_continue_prompts") or {}
    if isinstance(prompts, dict) and prompts:
        return [
            {
                "provider": provider,
                "keywords": DEFAULT_SAME_KEY_CONTINUE_KEYWORDS,
                "prompt": prompt,
                "status_codes": [400, 403],
                "enabled": True,
            }
            for provider, prompt in prompts.items()
        ]
    return [{
        "provider": "*",
        "keywords": DEFAULT_SAME_KEY_CONTINUE_KEYWORDS,
        "prompt": DEFAULT_SAME_KEY_CONTINUE_PROMPT,
        "status_codes": [400, 403],
        "enabled": True,
    }]


def get_provider_continue_prompt(provider: Optional[str]) -> str:
    provider_key = (provider or "").strip().lower()
    for rule in get_same_key_continue_rules():
        rule_provider = str(rule.get("provider") or "*").strip().lower()
        if rule_provider in {"*", "default", provider_key}:
            prompt = str(rule.get("prompt") or "").strip()
            if prompt:
                return prompt
    return DEFAULT_SAME_KEY_CONTINUE_PROMPT


def has_same_key_continue_rule_for_provider(provider: Optional[str]) -> bool:
    provider_key = (provider or "").strip().lower()
    for rule in get_same_key_continue_rules():
        rule_provider = str(rule.get("provider") or "*").strip().lower()
        if rule_provider in {"*", "default", provider_key}:
            return True
    return False


def should_continue_with_same_key(status_code: int, response_data: Any, provider: Optional[str] = None) -> bool:
    message = "\n".join(collect_upstream_error_texts(response_data)).lower()
    if not message:
        return False
    provider_key = (provider or "").strip().lower()
    for rule in get_same_key_continue_rules():
        status_codes = rule.get("status_codes") or [400, 403]
        try:
            normalized_status_codes = {int(item) for item in status_codes}
        except (TypeError, ValueError):
            normalized_status_codes = {400, 403}
        if status_code not in normalized_status_codes:
            continue
        rule_provider = str(rule.get("provider") or "*").strip().lower()
        if rule_provider not in {"*", "default", provider_key}:
            continue
        keywords = rule.get("keywords") or DEFAULT_SAME_KEY_CONTINUE_KEYWORDS
        if any(str(keyword).lower() in message for keyword in keywords if keyword):
            return True
    return False


def get_request_profile(body: Optional[dict]) -> str:
    """按请求内容区分普通文本和图片请求。"""
    if not isinstance(body, dict):
        return "default"
    serialized = json.dumps(body, ensure_ascii=False)
    if any(marker in serialized for marker in ('"image_url"', '"input_image"', '"type": "image"', '"type":"image"')):
        return "vision"
    return "default"


def get_request_protocol(path: str) -> str:
    normalized = (path or "").lstrip("/")
    if normalized in {"v1/messages", "messages"}:
        return "anthropic_messages"
    if normalized in {"v1/responses", "responses"}:
        return "openai_responses"
    if normalized in {"v1/chat/completions", "chat/completions"}:
        return "openai_chat"
    return "unknown"


def get_sticky_session_key(
    headers: dict,
    model: Optional[str] = None,
    *,
    path: str = "",
    body: Optional[dict] = None,
) -> Optional[str]:
    if not settings.proxy_session_sticky_enabled:
        return None
    session_value = next((headers.get(name) for name in STICKY_SESSION_HEADERS if headers.get(name)), None)
    if session_value:
        client_type = protocol_routing_service.identify_client(headers)
        protocol = get_request_protocol(path) if settings.proxy_session_protocol_aware else ""
        profile = get_request_profile(body) if settings.proxy_session_profile_aware else ""
        raw_key = f"{session_value}\n{client_type}\n{model or ''}\n{protocol}\n{profile}"
        return "session:" + hashlib.sha256(raw_key.encode("utf-8")).hexdigest()

    if not settings.proxy_session_sticky_fallback_enabled:
        return None

    auth = headers.get("authorization") or headers.get("x-api-key") or ""
    user_agent = headers.get("user-agent") or ""
    if not auth and not user_agent and not model:
        return None
    protocol = get_request_protocol(path) if settings.proxy_session_protocol_aware else ""
    profile = get_request_profile(body) if settings.proxy_session_profile_aware else ""
    raw_key = f"{auth}\n{user_agent}\n{model or ''}\n{protocol}\n{profile}"
    return "fallback:" + hashlib.sha256(raw_key.encode("utf-8")).hexdigest()


class ProviderDirective(list[str]):
    """携带排除 Provider 信息的正向 Provider 列表。"""

    def __init__(self, providers: list[str] | None = None, excluded_providers: list[str] | None = None, excluded_key_names: list[str] | None = None):
        super().__init__(providers or [])
        self.excluded_providers = excluded_providers or []
        self.excluded_key_names = excluded_key_names or []

    def __bool__(self) -> bool:
        return bool(len(self) or self.excluded_providers)


def _parse_model_directive(raw_model: str) -> tuple[str, list[str], Optional[str]]:
    """解析模型名中的 Provider 和 Key 指令。"""
    import re
    if not raw_model or not raw_model.startswith('{'):
        return raw_model, ProviderDirective(), None

    match = re.match(r'^\{([^}]+)\}(.*)$', raw_model)
    if not match:
        return raw_model, ProviderDirective(), None

    directive = match.group(1).strip()
    actual_model = match.group(2).strip()
    provider_part, separator, key_part = directive.partition('|')
    key_name = None
    excluded_key_names: list[str] = []
    if separator:
        key_part = key_part.strip()
        if key_part.startswith('!'):
            excluded_key_names = [value.strip() for value in key_part[1:].split(',') if value.strip()]
        else:
            key_name = key_part or None

    providers: list[str] = []
    excluded_providers: list[str] = []
    provider_part = provider_part.strip()
    if provider_part.startswith('!'):
        excluded_providers.extend(
            value.strip().lower()
            for value in provider_part[1:].split(',')
            if value.strip()
        )
    else:
        providers.extend(
            value.strip().lower()
            for value in provider_part.split(',')
            if value.strip()
        )

    providers = list(dict.fromkeys(providers))
    excluded_providers = list(dict.fromkeys(excluded_providers))
    if providers:
        providers = [provider for provider in providers if provider not in excluded_providers]
    return actual_model, ProviderDirective(providers, excluded_providers, excluded_key_names), key_name


def _strip_model_suffix(model: str) -> tuple[str, str]:
    """去掉模型名中的 [...] 后缀，返回 (基础名, 后缀)。
    例：'gpt-5.5[1m]' → ('gpt-5.5', '[1m]')
        'gpt-5.5'     → ('gpt-5.5', '')
    """
    import re
    match = re.search(r'(\[.*?\])$', model)
    if match:
        suffix = match.group(1)
        base = model[:match.start()].strip()
        return base, suffix
    return model, ''


def _model_supports_suffix(model_name: str, suffix: str) -> bool:
    """判断模型是否支持指定后缀（简单判断：模型名本身不含该后缀时，认为不支持）。
    实际上这里保守处理：只要映射目标不含该后缀，就尝试加上后缀。
    """
    if not suffix:
        return True
    return suffix.lower() in model_name.lower()


PERMANENT_BALANCE_FAILURE_KEYWORDS = [
    "预扣费额度失败",
    "用户剩余额度",
    "需要预扣费额度",
    "余额不足",
    "额度不足",
    "insufficient_user_quota",
    "insufficient quota",
    "insufficient balance",
    "insufficient credits",
    "insufficient account balance",
    "insufficient_balance",
    "not enough credits",
    "balance not enough",
    "quota exceeded",
]
PERMANENT_KEY_FAILURE_KEYWORDS = [
    "无api",
    "无 api",
    "没有api",
    "没有 api",
    "没有可用api",
    "没有可用 api",
    "api不存在",
    "api 不存在",
    "key无效",
    "密钥无效",
    "no api",
    "api key not found",
    "invalid api key",
    "invalid_api_key",
    "incorrect api key",
    "user has been banned",
    "account has been banned",
    "key has been banned",
    "user banned",
    "account banned",
    "banned",
    "账号已封禁",
    "用户已封禁",
    "账户已封禁",
    "账号被封禁",
    "用户被封禁",
    "账户被封禁",
]
PERMANENT_ACCOUNT_INACTIVE_KEYWORDS = [
    "user_inactive",
    "user inactive",
    "account_inactive",
    "account inactive",
    "用户未激活",
    "账号未激活",
    "账户未激活",
]


def collect_upstream_error_texts(response_data: Any) -> list[str]:
    texts: list[str] = []
    if isinstance(response_data, str):
        texts.append(response_data)
        return texts
    if not isinstance(response_data, dict):
        return texts

    error_data = response_data.get("error")
    if isinstance(error_data, dict):
        for key in ("message", "code", "type", "param"):
            value = error_data.get(key)
            if value:
                texts.append(str(value))
    elif isinstance(error_data, str):
        texts.append(error_data)

    for key in ("message", "code", "type", "detail"):
        value = response_data.get(key)
        if value:
            texts.append(str(value))

    return texts


def is_permanent_key_failure(status_code: Optional[int], response_data: Any) -> bool:
    message = "\n".join(collect_upstream_error_texts(response_data)).lower()
    if not message:
        return False
    if any(keyword in message for keyword in PERMANENT_BALANCE_FAILURE_KEYWORDS):
        return True
    if any(keyword in message for keyword in PERMANENT_ACCOUNT_INACTIVE_KEYWORDS):
        return True
    if status_code in {401, 403, 404} and any(keyword in message for keyword in PERMANENT_KEY_FAILURE_KEYWORDS):
        return True
    return False


def _extract_remaining_quota(message: str) -> Optional[float]:
    """从余额不足错误信息中提取用户剩余额度数值（⚡单位）"""
    import re
    patterns = [
        r"用户剩余额度[：:]\s*[⚡$]?\s*([\d.]+)",
        r"remaining[_\s]?quota[：:\s]+[⚡$]?\s*([\d.]+)",
        r"balance[：:\s]+[⚡$]?\s*([\d.]+)",
    ]
    for pattern in patterns:
        match = re.search(pattern, message, re.IGNORECASE)
        if match:
            try:
                return float(match.group(1))
            except ValueError:
                pass
    return None


def _get_weight_for_remaining_quota(remaining: float, provider: Optional[str] = None) -> Optional[int]:
    """根据剩余额度和配置规则返回降权值或处理动作。
    返回值：
      - 正整数：降权到该权重
      - 0：关闭 Key（disable）
      - -1：不处理（none）
      - None：无匹配规则，默认关闭
    provider: 当前 Key 的提供商，用于过滤规则的 providers 字段（留空匹配所有）
    """
    from config import export_config
    rules = export_config.get("balance_downgrade_rules") or []
    current_provider = (provider or "").strip().lower()

    for rule in rules:
        if not isinstance(rule, dict):
            continue

        # 提供商过滤：规则有 providers 字段时，只对指定提供商生效
        rule_providers = rule.get("providers")
        if rule_providers and isinstance(rule_providers, list):
            allowed = [p.strip().lower() for p in rule_providers if p.strip()]
            if allowed and current_provider not in allowed:
                continue

        min_val = rule.get("min")
        max_val = rule.get("max")
        action = rule.get("action", "disable")

        in_range = True
        if min_val is not None:
            try:
                if remaining < float(min_val):
                    in_range = False
            except (TypeError, ValueError):
                in_range = False
        if max_val is not None:
            try:
                if remaining >= float(max_val):
                    in_range = False
            except (TypeError, ValueError):
                in_range = False

        if not in_range:
            continue

        if action == "none":
            return -1
        if action == "disable":
            return 0
        if action == "weight":
            try:
                w = int(rule.get("weight", 1))
                return max(1, w)
            except (TypeError, ValueError):
                return 1

    return None


def is_balance_insufficient_failure(response_data: Any) -> bool:
    """判断是否是余额不足错误（需要特殊处理降权逻辑）"""
    message = "\n".join(collect_upstream_error_texts(response_data)).lower()
    if not message:
        return False
    return any(keyword in message for keyword in PERMANENT_BALANCE_FAILURE_KEYWORDS)


def is_service_unavailable_error(response_data: Any) -> bool:
    """判断上游是否明确表示当前服务或账号暂不可用。"""
    if not isinstance(response_data, dict):
        return False
    error = response_data.get("error")
    if not isinstance(error, dict):
        return False
    msg = str(error.get("message") or "").lower()
    err_type = str(error.get("type") or "").lower()
    if err_type in {"api_error", "server_error", "rate_limit_error"} and any(marker in msg for marker in (
        "temporarily unavailable",
        "暂时没有可用账号",
        "暂时无可用账号",
        "no available account",
        "no available channel",
        "upstream unavailable",
        "service unavailable",
    )):
        return True
    return False


def normalize_retryable_upstream_status(status_code: int, response_data: Any) -> int:
    """将被上游包装成 2xx 的错误响应归一为可处理的失败状态。"""
    if status_code < 400 and is_balance_insufficient_failure(response_data):
        return 403
    if status_code < 400 and (is_nginx_error_response(response_data) or is_service_unavailable_error(response_data)):
        return 502
    return status_code


async def disable_failed_api_key(db: AsyncSession, api_key: Any, reason: str):
    api_key.is_active = False
    api_key.updated_at = datetime.utcnow()
    await db.commit()
    pool_manager.clear_key_cooldown(api_key.id)
    provider = getattr(api_key, "provider", None)
    if provider:
        pool_manager.reset_index(provider)
    reason_preview = str(reason or "").replace("\n", " ")[:180]
    logger.warning(f"[CPA KEY DISABLED] api_key_id={api_key.id} provider={provider} reason={reason_preview}")


import json as _json_module

BB_IMAGE_MODELS = [
    "gpt-image-1",
    "gpt-image-2",
    "gpt-image-2-pro",
    "gpt-image-2.5",
    "gpt-image-2.5-flare",
    "gpt-image-2.5-sunburst",
    "gpt-image-2.6",
    "gpt-image-2.6-flare",
    "gpt-image-2.6-sunburst",
    "nano-banana-pro",
    "nano-banana-pro-4k",
]
BB_TO_BBIMG_THRESHOLD = 0.18   # 低于此值且 >= 0.04 时转为 bbimg
BB_DISABLE_THRESHOLD = 0.04    # 低于此值时关闭 Key


async def migrate_bb_key_to_bbimg(db: AsyncSession, api_key: Any, reason: str):
    """将 bb Key 迁移为 bbimg，支持模型改为图片模型"""
    import json as _j
    api_key.provider = "bbimg"
    api_key.supported_models = _j.dumps(BB_IMAGE_MODELS, ensure_ascii=False)
    api_key.updated_at = datetime.utcnow()
    await db.commit()
    pool_manager.clear_key_cooldown(api_key.id)
    pool_manager.reset_index("bb")
    pool_manager.reset_index("bbimg")
    reason_preview = str(reason or "").replace("\n", " ")[:180]
    logger.warning(f"[CPA KEY BB->BBIMG] api_key_id={api_key.id} reason={reason_preview}")


async def downgrade_key_weight(db: AsyncSession, api_key: Any, new_weight: int, reason: str):
    """降低 Key 权重"""
    api_key.weight = new_weight
    api_key.updated_at = datetime.utcnow()
    await db.commit()
    provider = getattr(api_key, "provider", None)
    if provider:
        pool_manager.reset_index(provider)
    reason_preview = str(reason or "").replace("\n", " ")[:180]
    logger.warning(f"[CPA KEY DOWNGRADED] api_key_id={api_key.id} provider={provider} new_weight={new_weight} reason={reason_preview}")


async def handle_permanent_key_failure(
    db: AsyncSession,
    api_key: Any,
    *,
    status_code: Optional[int],
    response_data: Any,
    sticky_session_key: Optional[str],
) -> bool:
    """处理永久性 Key 失败。返回 True 表示已处理（调用方应 continue 换 Key）"""
    if is_balance_insufficient_failure(response_data):
        if sticky_session_key:
            pool_manager.clear_session_binding(sticky_session_key)
        reason = " | ".join(collect_upstream_error_texts(response_data))
        full_message = "\n".join(collect_upstream_error_texts(response_data))
        remaining = _extract_remaining_quota(full_message)

        # 检查供应商迁移规则（如 bb → bbimg）
        if remaining is not None:
            from config import export_config as _ec
            migration_rules = _ec.get("provider_migration_rules") or []
            current_provider = (getattr(api_key, "provider", "") or "").strip().lower()
            for rule in migration_rules:
                if not isinstance(rule, dict):
                    continue
                if (rule.get("from_provider") or "").strip().lower() != current_provider:
                    continue
                min_bal = float(rule.get("min_balance") or 0)
                max_bal = rule.get("max_balance")
                if remaining < min_bal:
                    # 低于最小值，走后续关闭逻辑
                    break
                if max_bal is not None and remaining >= float(max_bal):
                    # 超出此规则范围，继续检查下一条规则
                    continue
                # 命中规则：迁移供应商
                import json as _j
                to_provider = (rule.get("to_provider") or "").strip()
                new_models = rule.get("supported_models") or []
                if to_provider:
                    api_key.provider = to_provider
                if new_models:
                    api_key.supported_models = _j.dumps(new_models, ensure_ascii=False)
                api_key.updated_at = datetime.utcnow()
                await db.commit()
                pool_manager.clear_key_cooldown(api_key.id)
                pool_manager.reset_index(current_provider)
                if to_provider:
                    pool_manager.reset_index(to_provider)
                await disable_failed_api_key(db, api_key, reason)
                logger.warning(f"[CPA KEY MIGRATED AND DISABLED] api_key_id={api_key.id} {current_provider}->{to_provider} remaining={remaining}")
                return True

        await disable_failed_api_key(db, api_key, reason)
        if sticky_session_key:
            pool_manager.clear_session_binding(sticky_session_key)
        return True
        return True

    message = "\n".join(collect_upstream_error_texts(response_data)).lower()
    if not message:
        return False
    is_inactive_account = any(keyword in message for keyword in PERMANENT_ACCOUNT_INACTIVE_KEYWORDS)
    is_invalid_key = status_code in {401, 403, 404} and any(
        keyword in message for keyword in PERMANENT_KEY_FAILURE_KEYWORDS
    )
    if is_inactive_account or is_invalid_key:
        if sticky_session_key:
            pool_manager.clear_session_binding(sticky_session_key)
        reason = " | ".join(collect_upstream_error_texts(response_data))
        await disable_failed_api_key(db, api_key, reason)
        return True

    return False


async def select_api_key(
    db: AsyncSession,
    *,
    model: Optional[str],
    sticky_session_key: Optional[str],
    tried_key_ids: list[int],
    filter_providers: Optional[list[str]] = None,
    filter_key_name: Optional[str] = None,
    exclude_providers: Optional[list[str]] = None,
    exclude_key_names: Optional[list[str]] = None,
    trace_ctx: Any = None,
):
    directive_excluded = getattr(filter_providers, "excluded_providers", None) or []
    directive_excluded_keys = getattr(filter_providers, "excluded_key_names", None) or []
    excluded_values = [
        *(exclude_providers or []),
        *directive_excluded,
    ]
    if tried_key_ids:
        excluded_values.extend(pool_manager.unhealthy_providers())
    exclude_providers = list(dict.fromkeys(excluded_values)) or None
    exclude_key_names = list(dict.fromkeys([
        *(exclude_key_names or []),
        *directive_excluded_keys,
    ])) or None
    sticky_ttl_seconds = settings.proxy_session_sticky_ttl_seconds if sticky_session_key else 0
    return await pool_manager.get_next_key(
        db,
        model=model,
        exclude_key_ids=tried_key_ids,
        sticky_session_key=sticky_session_key,
        sticky_ttl_seconds=sticky_ttl_seconds,
        prefer_bound_key=True,
        providers=list(filter_providers) if filter_providers else None,
        key_name=filter_key_name,
        exclude_providers=exclude_providers or None,
        exclude_key_names=exclude_key_names or None,
        trace_context=trace_ctx,
    )


async def build_upstream_body_for_key(
    db: AsyncSession,
    api_key,
    body: Optional[dict],
    request_model: Optional[str],
    filter_providers: Optional[list[str]] = None,
):
    """根据系统模型映射构建上游请求体"""
    if not isinstance(body, dict) or not request_model:
        return body, request_model
    plan = await pool_manager.build_model_match_plan(db, request_model, providers=filter_providers)
    upstream_model = pool_manager.resolve_upstream_model_for_key(api_key, request_model, plan)
    if not upstream_model or upstream_model == body.get("model"):
        return body, upstream_model
    upstream_body = dict(body)
    upstream_body["model"] = upstream_model
    return upstream_body, upstream_model


def _trace_attempt(
    trace_ctx,
    *,
    api_key: Any,
    requested_model: Optional[str],
    upstream_model: Optional[str],
    status_code: Optional[int],
    upstream_latency_ms: int,
    action: str,
    response_data: Any = None,
) -> None:
    if trace_ctx is None:
        return
    trace_ctx.add_attempt(
        api_key_id=getattr(api_key, "id", None),
        provider=getattr(api_key, "provider", None),
        key_name=getattr(api_key, "name", None),
        requested_model=requested_model,
        upstream_model=upstream_model,
        status_code=status_code,
        upstream_latency_ms=upstream_latency_ms,
        pass_through=bool(status_code and should_pass_through_error(status_code)),
        retry=bool(status_code and should_retry_on_status(status_code, response_data)),
        cooldown=bool(status_code and should_cooldown_key(status_code)),
        permanent_failure=bool(is_permanent_key_failure(status_code, response_data)),
        service_unavailable=bool(is_service_unavailable_error(response_data)),
        action=action,
    )


async def _record_protocol_capability(
    db: AsyncSession,
    api_key: Any,
    model: Optional[str],
    path: str,
    status_code: Optional[int],
    response_data: Any = None,
    request_profile: str = "default",
) -> None:
    if not protocol_routing_service.enabled() or not api_key or not model:
        return
    normalized_path = (path or "").lstrip("/")
    protocol = {
        "v1/chat/completions": "openai_chat",
        "v1/responses": "openai_responses",
        "v1/messages": "anthropic_messages",
    }.get(normalized_path)
    if getattr(api_key, "provider", "").strip().lower() in {"google", "gemini"} or getattr(api_key, "api_type", "").strip().lower() == "gemini":
        protocol = "gemini_v1beta"
    if not protocol:
        return
    supported = status_code is not None and status_code < 400
    if not supported:
        explicit_unsupported_statuses = {404, 405, 415, 501}
        error_text = "\n".join(collect_upstream_error_texts(response_data)).lower()
        protocol_unsupported_markers = (
            "unknown endpoint",
            "invalid path",
            "no route",
            "method not allowed",
            "not implemented",
            "unsupported endpoint",
            "unsupported api",
            "unsupported protocol",
            "unsupported method",
        )
        is_explicit_protocol_error = status_code in explicit_unsupported_statuses or (
            status_code in {400, 422} and any(marker in error_text for marker in protocol_unsupported_markers)
        )
        if not is_explicit_protocol_error:
            return
    detail = str(response_data)[:2000] if not supported and response_data is not None else None
    try:
        await protocol_routing_service.record_capability(
            db,
            provider=getattr(api_key, "provider", ""),
            base_url=getattr(api_key, "base_url", ""),
            model=model,
            protocol=protocol,
            request_profile=request_profile,
            supported=supported,
            status_code=status_code,
            detail=detail,
        )
    except Exception:
        logger.exception("[CPA PROTOCOL CAPABILITY] failed to persist capability result")
        try:
            await db.rollback()
        except Exception:
            logger.exception("[CPA PROTOCOL CAPABILITY] failed to rollback capability write")


async def _save_trace(
    db: AsyncSession,
    trace_ctx,
    *,
    api_key: Any = None,
    status_code: Optional[int] = None,
    result_status: Optional[str] = None,
    started_at: float,
    upstream_latency_ms: int,
    error_summary: Any = None,
) -> None:
    if trace_ctx is None:
        return
    await proxy_trace_service.save(
        db,
        trace_ctx,
        api_key=api_key,
        status_code=status_code,
        result_status=result_status or ("success" if status_code and status_code < 400 else "error"),
        latency_ms=int((time.perf_counter() - started_at) * 1000),
        upstream_latency_ms=upstream_latency_ms,
        error_summary=error_summary,
    )


async def forward_stream_with_retry(
    db: AsyncSession,
    method: str,
    path: str,
    headers: dict,
    body: dict,
    request: Request,
    user_id: Optional[int] = None,
    original_model: Optional[str] = None,
    force_providers: Optional[list] = None,
    force_key_name: Optional[str] = None,
    skip_gemini: bool = False,
):
    raw_model = body.get("model") if isinstance(body, dict) else None
    actual_model, filter_providers, filter_key_name = _parse_model_directive(raw_model or "")
    # 接口层传入的 force_providers 优先级更高（已在接口层解析过）
    if force_providers is not None:
        filter_providers = ProviderDirective(
            list(force_providers),
            getattr(force_providers, "excluded_providers", None),
            getattr(force_providers, "excluded_key_names", None),
        )
    if force_key_name is not None:
        filter_key_name = force_key_name
    # 如果有指令，替换 body 里的模型为实际模型
    if filter_providers or filter_key_name:
        body = dict(body)
        body["model"] = actual_model
        # original_model 用去掉前缀的实际模型名（对用户透明，不暴露 {bb} 前缀）
        if not original_model:
            original_model = actual_model
    model = body.get("model") if isinstance(body, dict) else None
    trace_ctx = proxy_trace_service.create_context(
        requested_model=raw_model,
        actual_model=model,
        provider=(filter_providers[0] if filter_providers and len(filter_providers) == 1 else None),
        providers=filter_providers or None,
        key_name=filter_key_name,
        user_id=user_id,
    )
    if trace_ctx:
        trace_ctx.set_route("path", path)
        trace_ctx.set_route("method", method)
        trace_ctx.set_route("request_type", "stream")
        trace_ctx.set_route("directive", {
            "raw_model": raw_model,
            "actual_model": actual_model,
            "providers": filter_providers,
            "key_name": filter_key_name,
        })
    trace_started_at = time.perf_counter()
    trace_upstream_ms = 0
    trace_selected_api_key = None
    sticky_session_key = get_sticky_session_key(headers, model, path=path, body=body)
    tried_key_ids = []
    last_status_code = 503
    last_response_headers = {}
    last_response_body = {"error": {"message": "cpa_没有可用的 API Key"}}

    retry_count = 0
    disable_count = 0
    same_key_retry_count = 0
    request_deadline = time.monotonic() + max(1, settings.proxy_retry_total_budget_seconds)
    auto_continue_used = False
    service_unavailable_providers: list[str] = []
    SERVICE_UNAVAILABLE_BYPASS_LIMIT = 10

    while retry_count < STREAM_RETRY_LIMIT and disable_count < PERMANENT_FAILURE_DISABLE_LIMIT:
        if time.monotonic() >= request_deadline:
            logger.warning("[CPA RETRY BUDGET EXCEEDED] stream model=%s", model)
            break
        api_key = await select_api_key(
            db,
            model=model,
            sticky_session_key=sticky_session_key,
            tried_key_ids=tried_key_ids,
            filter_providers=filter_providers or None,
            filter_key_name=filter_key_name,
            exclude_providers=service_unavailable_providers or None,
            trace_ctx=trace_ctx,
        )
        if not api_key:
            # 指定 provider 在"同 Key 重试"配置中且已拿到过上游响应时，清空排除列表重试同一 Key
            _retry_same_providers = export_config.get("retry_same_key_providers") or []
            _should_retry_same = (
                tried_key_ids
                and last_status_code != 503
                and isinstance(_retry_same_providers, list)
                and any(
                    p.strip().lower() in [fp.strip().lower() for fp in (filter_providers or [])]
                    for p in _retry_same_providers
                    if p
                )
            )
            if _should_retry_same:
                logger.warning(f"[CPA STREAM RETRY SAME KEY] provider in retry_same_key_providers, clearing tried_key_ids to retry same key")
                tried_key_ids.clear()
                api_key = await select_api_key(
                    db,
                    model=model,
                    sticky_session_key=sticky_session_key,
                    tried_key_ids=tried_key_ids,
                    filter_providers=filter_providers or None,
                    filter_key_name=filter_key_name,
                    exclude_providers=service_unavailable_providers or None,
                    trace_ctx=trace_ctx,
                )
            if not api_key:
                break

        tried_key_ids.append(api_key.id)
        logger.warning(f"[CPA STREAM RETRY] retry={retry_count} disable={disable_count} api_key_id={api_key.id} model={model} path={path}")

        upstream_body, upstream_model = await build_upstream_body_for_key(db, api_key, body, model, filter_providers or None)

        # 命中流式缓冲规则，或 provider 配置了错误继续规则时，先缓冲窗口以便拦截流内错误
        use_buffer = (
            not proxy_service._is_gemini_api_key(api_key)
            and (
                proxy_service._match_stream_buffer_rule(api_key, upstream_model)
                or has_same_key_continue_rule_for_provider(getattr(api_key, "provider", None))
            )
        )
        if use_buffer:
            stream_fn = proxy_service.forward_stream_buffered
        else:
            stream_fn = proxy_service.forward_stream

        attempt_started_at = time.perf_counter()
        remaining_budget_seconds = max(request_deadline - time.monotonic(), 0.1)
        status_code, response_headers, stream_response, retryable = await stream_fn(
            db=db,
            api_key=api_key,
            method=method,
            path=path,
            headers=headers,
            body=upstream_body,
            client_request=request,
            user_id=user_id,
            original_model=original_model,
            attempt_timeout_seconds=remaining_budget_seconds,
            _skip_gemini=skip_gemini,
        )
        attempt_ms = int((time.perf_counter() - attempt_started_at) * 1000)
        trace_upstream_ms += attempt_ms
        trace_selected_api_key = api_key
        normalized_status_code = normalize_retryable_upstream_status(status_code, stream_response)
        if normalized_status_code != status_code:
            logger.warning("[CPA UPSTREAM RETRYABLE ERROR] normalizing stream status to %s api_key_id=%s path=%s", normalized_status_code, api_key.id, path)
            status_code = normalized_status_code
        if status_code < 400:
            await _record_protocol_capability(db, api_key, upstream_model, path, status_code, stream_response)
            _trace_attempt(
                trace_ctx,
                api_key=api_key,
                requested_model=model,
                upstream_model=upstream_model,
                status_code=status_code,
                upstream_latency_ms=attempt_ms,
                action="success",
                response_data=stream_response,
            )
            pool_manager.clear_key_cooldown(api_key.id)
            pool_manager.record_provider_success(getattr(api_key, "provider", None))
            if sticky_session_key:
                pool_manager.bind_session_to_key(
                    sticky_session_key,
                    api_key.id,
                    settings.proxy_session_sticky_ttl_seconds,
                    provider=getattr(api_key, "provider", None),
                    model=model,
                )
            await _save_trace(
                db,
                trace_ctx,
                api_key=api_key,
                status_code=status_code,
                started_at=trace_started_at,
                upstream_latency_ms=trace_upstream_ms,
            )
            return status_code, response_headers, stream_response, api_key

        last_status_code = status_code
        last_response_headers = response_headers
        last_response_body = stream_response
        await _record_protocol_capability(db, api_key, upstream_model, path, status_code, stream_response)
        if status_code >= 500:
            pool_manager.record_provider_failure(getattr(api_key, "provider", None))

        if (
            settings.proxy_retry_same_key_enabled
            and same_key_retry_count < max(0, settings.proxy_retry_same_key_limit)
            and retryable
            and time.monotonic() < request_deadline
        ):
            same_key_retry_count += 1
            delay = max(0, settings.proxy_retry_same_key_delay_ms) / 1000
            if delay:
                await asyncio.sleep(delay)
            _trace_attempt(trace_ctx, api_key=api_key, requested_model=model, upstream_model=upstream_model,
                           status_code=status_code, upstream_latency_ms=attempt_ms,
                           action="same_key_stream_retry", response_data=stream_response)
            tried_key_ids.pop()
            logger.warning("[CPA SAME KEY STREAM RETRY] api_key_id=%s status=%s retry=%s", api_key.id, status_code, same_key_retry_count)
            continue

        # 服务暂不可用：切换到其他提供商的 Key，不计入重试次数，对客户端透明
        if is_service_unavailable_error(stream_response):
            _trace_attempt(
                trace_ctx,
                api_key=api_key,
                requested_model=model,
                upstream_model=upstream_model,
                status_code=status_code,
                upstream_latency_ms=attempt_ms,
                action="switch_provider",
                response_data=stream_response,
            )
            provider = getattr(api_key, "provider", None) or ""
            if provider and provider not in service_unavailable_providers:
                service_unavailable_providers.append(provider)
            pool_manager.mark_key_cooldown(api_key.id, pool_manager.get_cooldown_seconds_for_status(503))
            logger.warning(f"[CPA SERVICE UNAVAILABLE SWITCH] api_key_id={api_key.id} provider={provider} excluded_providers={service_unavailable_providers}")
            if len(service_unavailable_providers) >= SERVICE_UNAVAILABLE_BYPASS_LIMIT:
                break
            continue

        if is_balance_insufficient_failure(stream_response):
            failed_provider = str(getattr(api_key, "provider", "") or "").strip()
            if failed_provider:
                filter_providers = ProviderDirective(
                    [failed_provider],
                    getattr(filter_providers, "excluded_providers", None),
                    getattr(filter_providers, "excluded_key_names", None),
                )
            # 原生协议能力预选或客户端固定的 Key 余额不足时，解除 Key 名限制，
            # 保持同一 Provider 后继续选择下一把 Key。
            filter_key_name = None

        if await handle_permanent_key_failure(
            db,
            api_key,
            status_code=status_code,
            response_data=stream_response,
            sticky_session_key=sticky_session_key,
        ):
            # 永久失败：禁用 Key，不消耗 retry_count，继续尝试下一个
            _trace_attempt(
                trace_ctx,
                api_key=api_key,
                requested_model=model,
                upstream_model=upstream_model,
                status_code=status_code,
                upstream_latency_ms=attempt_ms,
                action="disable_or_downgrade",
                response_data=stream_response,
            )
            disable_count += 1
            continue

        if not auto_continue_used and should_continue_with_same_key(status_code, stream_response, getattr(api_key, "provider", None)):
            _trace_attempt(
                trace_ctx,
                api_key=api_key,
                requested_model=model,
                upstream_model=upstream_model,
                status_code=status_code,
                upstream_latency_ms=attempt_ms,
                action="same_key_continue",
                response_data=stream_response,
            )
            continue_prompt = get_provider_continue_prompt(getattr(api_key, "provider", None))
            auto_continue_body = append_continue_message(body, continue_prompt)
            auto_continue_upstream_body, _auto_continue_upstream_model = await build_upstream_body_for_key(
                db,
                api_key,
                auto_continue_body,
                model,
                filter_providers or None,
            )
            auto_continue_used = True
            logger.warning(f"[CPA STREAM SAME KEY CONTINUE] api_key_id={api_key.id} provider={getattr(api_key, 'provider', None)} model={model} path={path}")
            auto_continue_attempt_started_at = time.perf_counter()
            status_code, response_headers, stream_response, retryable = await stream_fn(
                db=db,
                api_key=api_key,
                method=method,
                path=path,
                headers=headers,
                body=auto_continue_upstream_body,
                client_request=request,
                user_id=user_id,
                original_model=original_model,
            )
            auto_continue_attempt_ms = int((time.perf_counter() - auto_continue_attempt_started_at) * 1000)
            trace_upstream_ms += auto_continue_attempt_ms
            if status_code < 400:
                _trace_attempt(
                    trace_ctx,
                    api_key=api_key,
                    requested_model=model,
                    upstream_model=_auto_continue_upstream_model,
                    status_code=status_code,
                    upstream_latency_ms=auto_continue_attempt_ms,
                    action="same_key_continue_success",
                    response_data=stream_response,
                )
                pool_manager.clear_key_cooldown(api_key.id)
                if sticky_session_key:
                    pool_manager.bind_session_to_key(
                        sticky_session_key,
                        api_key.id,
                        settings.proxy_session_sticky_ttl_seconds,
                        provider=getattr(api_key, "provider", None),
                        model=model,
                    )
                await _save_trace(
                    db,
                    trace_ctx,
                    api_key=api_key,
                    status_code=status_code,
                    started_at=trace_started_at,
                    upstream_latency_ms=trace_upstream_ms,
                )
                return status_code, response_headers, stream_response, api_key
            _trace_attempt(
                trace_ctx,
                api_key=api_key,
                requested_model=model,
                upstream_model=_auto_continue_upstream_model,
                status_code=status_code,
                upstream_latency_ms=auto_continue_attempt_ms,
                action="same_key_continue_failed",
                response_data=stream_response,
            )
            last_status_code = status_code
            last_response_headers = response_headers
            last_response_body = stream_response

        if should_cooldown_key(status_code):
            cooldown_seconds = pool_manager.get_cooldown_seconds_for_status(status_code)
            pool_manager.mark_key_cooldown(api_key.id, cooldown_seconds)
            logger.warning(f"[CPA KEY COOLDOWN] api_key_id={api_key.id} status={status_code} seconds={cooldown_seconds} path={path}")

        if not retryable:
            _trace_attempt(
                trace_ctx,
                api_key=api_key,
                requested_model=model,
                upstream_model=upstream_model,
                status_code=status_code,
                upstream_latency_ms=attempt_ms,
                action="pass_through" if should_pass_through_error(status_code) else "return_error",
                response_data=stream_response,
            )
            await _save_trace(
                db,
                trace_ctx,
                api_key=api_key,
                status_code=status_code,
                started_at=trace_started_at,
                upstream_latency_ms=trace_upstream_ms,
                error_summary=stream_response,
            )
            break

        _trace_attempt(
            trace_ctx,
            api_key=api_key,
            requested_model=model,
            upstream_model=upstream_model,
            status_code=status_code,
            upstream_latency_ms=attempt_ms,
            action="retry_next_key",
            response_data=stream_response,
        )
        retry_count += 1

    await _save_trace(
        db,
        trace_ctx,
        api_key=trace_selected_api_key,
        status_code=last_status_code,
        started_at=trace_started_at,
        upstream_latency_ms=trace_upstream_ms,
        error_summary=last_response_body,
    )
    return last_status_code, last_response_headers, last_response_body, None


async def forward_request_with_retry(
    db: AsyncSession,
    method: str,
    path: str,
    headers: dict,
    body: Optional[dict] = None,
    user_id: Optional[int] = None,
    original_model: Optional[str] = None,
    force_providers: Optional[list] = None,
    force_key_name: Optional[str] = None,
    skip_gemini: bool = False,
):
    raw_model = body.get("model") if isinstance(body, dict) else None
    actual_model, filter_providers, filter_key_name = _parse_model_directive(raw_model or "")
    if force_providers is not None:
        filter_providers = ProviderDirective(
            list(force_providers),
            getattr(force_providers, "excluded_providers", None),
            getattr(force_providers, "excluded_key_names", None),
        )
    if force_key_name is not None:
        filter_key_name = force_key_name
    if filter_providers or filter_key_name:
        body = dict(body) if body else {}
        body["model"] = actual_model
        # original_model 用去掉前缀的实际模型名（对用户透明，不暴露 {bb} 前缀）
        if not original_model:
            original_model = actual_model
    model = body.get("model") if isinstance(body, dict) else None
    trace_ctx = proxy_trace_service.create_context(
        requested_model=raw_model,
        actual_model=model,
        provider=(filter_providers[0] if filter_providers and len(filter_providers) == 1 else None),
        providers=filter_providers or None,
        key_name=filter_key_name,
        user_id=user_id,
    )
    if trace_ctx:
        trace_ctx.set_route("path", path)
        trace_ctx.set_route("method", method)
        trace_ctx.set_route("directive", {
            "raw_model": raw_model,
            "actual_model": actual_model,
            "providers": filter_providers,
            "key_name": filter_key_name,
        })
    trace_started_at = time.perf_counter()
    trace_upstream_ms = 0
    trace_selected_api_key = None
    sticky_session_key = get_sticky_session_key(headers, model, path=path, body=body)
    tried_key_ids = []
    last_status_code = 503
    last_response_headers = {}
    last_response_body = {"error": {"message": "cpa_没有可用的 API Key"}}

    retry_count = 0          # 非永久失败的重试次数
    disable_count = 0        # 永久失败禁用 Key 的次数
    same_key_retry_count = 0
    request_deadline = time.monotonic() + max(1, settings.proxy_retry_total_budget_seconds)
    auto_continue_used = False
    service_unavailable_providers: list[str] = []
    SERVICE_UNAVAILABLE_BYPASS_LIMIT = 10

    while retry_count < REQUEST_RETRY_LIMIT and disable_count < PERMANENT_FAILURE_DISABLE_LIMIT:
        if time.monotonic() >= request_deadline:
            logger.warning("[CPA RETRY BUDGET EXCEEDED] request model=%s", model)
            break
        api_key = await select_api_key(
            db,
            model=model,
            sticky_session_key=sticky_session_key,
            tried_key_ids=tried_key_ids,
            filter_providers=filter_providers or None,
            filter_key_name=filter_key_name,
            exclude_providers=service_unavailable_providers or None,
            trace_ctx=trace_ctx,
        )
        if not api_key:
            # 指定 provider 在"同 Key 重试"配置中且已拿到过上游响应时，清空排除列表重试同一 Key
            _retry_same_providers = export_config.get("retry_same_key_providers") or []
            _should_retry_same = (
                tried_key_ids
                and last_status_code != 503
                and isinstance(_retry_same_providers, list)
                and any(
                    p.strip().lower() in [fp.strip().lower() for fp in (filter_providers or [])]
                    for p in _retry_same_providers
                    if p
                )
            )
            if _should_retry_same:
                logger.warning(f"[CPA REQUEST RETRY SAME KEY] provider in retry_same_key_providers, clearing tried_key_ids to retry same key")
                tried_key_ids.clear()
                api_key = await select_api_key(
                    db,
                    model=model,
                    sticky_session_key=sticky_session_key,
                    tried_key_ids=tried_key_ids,
                    filter_providers=filter_providers or None,
                    filter_key_name=filter_key_name,
                    exclude_providers=service_unavailable_providers or None,
                    trace_ctx=trace_ctx,
                )
            if not api_key:
                break

        tried_key_ids.append(api_key.id)
        logger.warning(f"[CPA REQUEST RETRY] retry={retry_count} disable={disable_count} api_key_id={api_key.id} model={model} path={path}")
        upstream_body, upstream_model = await build_upstream_body_for_key(db, api_key, body, model, filter_providers or None)
        attempt_started_at = time.perf_counter()
        remaining_budget_seconds = max(request_deadline - time.monotonic(), 0.1)
        status_code, response_headers, response_data = await proxy_service.forward_request(
            db=db,
            api_key=api_key,
            method=method,
            path=path,
            headers=headers,
            body=upstream_body,
            user_id=user_id,
            original_model=original_model,
            attempt_timeout_seconds=remaining_budget_seconds,
            _skip_gemini=skip_gemini,
        )
        attempt_ms = int((time.perf_counter() - attempt_started_at) * 1000)
        trace_upstream_ms += attempt_ms
        trace_selected_api_key = api_key
        normalized_status_code = normalize_retryable_upstream_status(status_code, response_data)
        if normalized_status_code != status_code:
            logger.warning("[CPA UPSTREAM RETRYABLE ERROR] normalizing status to %s api_key_id=%s path=%s", normalized_status_code, api_key.id, path)
            status_code = normalized_status_code
        if status_code < 400:
            if not skip_gemini:
                await _record_protocol_capability(db, api_key, upstream_model, path, status_code, response_data)
            _trace_attempt(
                trace_ctx,
                api_key=api_key,
                requested_model=model,
                upstream_model=upstream_model,
                status_code=status_code,
                upstream_latency_ms=attempt_ms,
                action="success",
                response_data=response_data,
            )
            pool_manager.clear_key_cooldown(api_key.id)
            pool_manager.record_provider_success(getattr(api_key, "provider", None))
            if sticky_session_key:
                pool_manager.bind_session_to_key(
                    sticky_session_key,
                    api_key.id,
                    settings.proxy_session_sticky_ttl_seconds,
                    provider=getattr(api_key, "provider", None),
                    model=model,
                )
            await _save_trace(
                db,
                trace_ctx,
                api_key=api_key,
                status_code=status_code,
                started_at=trace_started_at,
                upstream_latency_ms=trace_upstream_ms,
            )
            return status_code, response_headers, response_data, api_key

        last_status_code = status_code
        last_response_headers = response_headers
        last_response_body = response_data
        if not skip_gemini:
            await _record_protocol_capability(db, api_key, upstream_model, path, status_code, response_data)
        if status_code >= 500:
            pool_manager.record_provider_failure(getattr(api_key, "provider", None))

        if (
            settings.proxy_retry_same_key_enabled
            and same_key_retry_count < max(0, settings.proxy_retry_same_key_limit)
            and should_retry_on_status(status_code, response_data)
            and not is_permanent_key_failure(status_code, response_data)
            and time.monotonic() < request_deadline
        ):
            same_key_retry_count += 1
            delay = max(0, settings.proxy_retry_same_key_delay_ms) / 1000
            if delay:
                await asyncio.sleep(delay)
            _trace_attempt(trace_ctx, api_key=api_key, requested_model=model, upstream_model=upstream_model,
                           status_code=status_code, upstream_latency_ms=attempt_ms,
                           action="same_key_retry", response_data=response_data)
            logger.warning("[CPA SAME KEY RETRY] api_key_id=%s status=%s retry=%s", api_key.id, status_code, same_key_retry_count)
            tried_key_ids.pop()
            continue

        # 服务暂不可用：切换到其他提供商的 Key，不计入重试次数，对客户端透明
        if is_service_unavailable_error(response_data):
            _trace_attempt(
                trace_ctx,
                api_key=api_key,
                requested_model=model,
                upstream_model=upstream_model,
                status_code=status_code,
                upstream_latency_ms=attempt_ms,
                action="switch_provider",
                response_data=response_data,
            )
            provider = getattr(api_key, "provider", None) or ""
            if provider and provider not in service_unavailable_providers:
                service_unavailable_providers.append(provider)
            pool_manager.mark_key_cooldown(api_key.id, pool_manager.get_cooldown_seconds_for_status(503))
            logger.warning(f"[CPA SERVICE UNAVAILABLE SWITCH] api_key_id={api_key.id} provider={provider} excluded_providers={service_unavailable_providers}")
            if len(service_unavailable_providers) >= SERVICE_UNAVAILABLE_BYPASS_LIMIT:
                break
            continue

        if is_balance_insufficient_failure(response_data):
            failed_provider = str(getattr(api_key, "provider", "") or "").strip()
            if failed_provider:
                filter_providers = ProviderDirective(
                    [failed_provider],
                    getattr(filter_providers, "excluded_providers", None),
                    getattr(filter_providers, "excluded_key_names", None),
                )
            # 原生协议能力预选或客户端固定的 Key 余额不足时，解除 Key 名限制，
            # 保持同一 Provider 后继续选择下一把 Key。
            filter_key_name = None

        if await handle_permanent_key_failure(
            db,
            api_key,
            status_code=status_code,
            response_data=response_data,
            sticky_session_key=sticky_session_key,
        ):
            _trace_attempt(
                trace_ctx,
                api_key=api_key,
                requested_model=model,
                upstream_model=upstream_model,
                status_code=status_code,
                upstream_latency_ms=attempt_ms,
                action="disable_or_downgrade",
                response_data=response_data,
            )
            # 永久失败：禁用 Key，不消耗 retry_count，继续尝试下一个
            disable_count += 1
            continue

        if not auto_continue_used and should_continue_with_same_key(status_code, response_data, getattr(api_key, "provider", None)):
            _trace_attempt(
                trace_ctx,
                api_key=api_key,
                requested_model=model,
                upstream_model=upstream_model,
                status_code=status_code,
                upstream_latency_ms=attempt_ms,
                action="same_key_continue",
                response_data=response_data,
            )
            continue_prompt = get_provider_continue_prompt(getattr(api_key, "provider", None))
            auto_continue_body = append_continue_message(body, continue_prompt)
            auto_continue_upstream_body, _auto_continue_upstream_model = await build_upstream_body_for_key(
                db,
                api_key,
                auto_continue_body,
                model,
                filter_providers or None,
            )
            auto_continue_used = True
            logger.warning(f"[CPA SAME KEY CONTINUE] api_key_id={api_key.id} provider={getattr(api_key, 'provider', None)} model={model} path={path}")
            auto_continue_attempt_started_at = time.perf_counter()
            status_code, response_headers, response_data = await proxy_service.forward_request(
                db=db,
                api_key=api_key,
                method=method,
                path=path,
                headers=headers,
                body=auto_continue_upstream_body,
                user_id=user_id,
                original_model=original_model,
            )
            auto_continue_attempt_ms = int((time.perf_counter() - auto_continue_attempt_started_at) * 1000)
            trace_upstream_ms += auto_continue_attempt_ms
            if status_code < 400:
                _trace_attempt(
                    trace_ctx,
                    api_key=api_key,
                    requested_model=model,
                    upstream_model=_auto_continue_upstream_model,
                    status_code=status_code,
                    upstream_latency_ms=auto_continue_attempt_ms,
                    action="same_key_continue_success",
                    response_data=response_data,
                )
                pool_manager.clear_key_cooldown(api_key.id)
                if sticky_session_key:
                    pool_manager.bind_session_to_key(
                        sticky_session_key,
                        api_key.id,
                        settings.proxy_session_sticky_ttl_seconds,
                        provider=getattr(api_key, "provider", None),
                        model=model,
                    )
                await _save_trace(
                    db,
                    trace_ctx,
                    api_key=api_key,
                    status_code=status_code,
                    started_at=trace_started_at,
                    upstream_latency_ms=trace_upstream_ms,
                )
                return status_code, response_headers, response_data, api_key
            _trace_attempt(
                trace_ctx,
                api_key=api_key,
                requested_model=model,
                upstream_model=_auto_continue_upstream_model,
                status_code=status_code,
                upstream_latency_ms=auto_continue_attempt_ms,
                action="same_key_continue_failed",
                response_data=response_data,
            )
            last_status_code = status_code
            last_response_headers = response_headers
            last_response_body = response_data

        if (
            not auto_continue_used
            and is_cloudflare_524_response(status_code, response_data)
            and pool_manager.is_cloudflare_524_auto_continue_enabled(getattr(api_key, "provider", None))
        ):
            _trace_attempt(
                trace_ctx,
                api_key=api_key,
                requested_model=model,
                upstream_model=upstream_model,
                status_code=status_code,
                upstream_latency_ms=attempt_ms,
                action="auto_continue",
                response_data=response_data,
            )
            auto_continue_body = append_continue_message(body)
            auto_continue_upstream_body, _auto_continue_upstream_model = await build_upstream_body_for_key(
                db,
                api_key,
                auto_continue_body,
                model,
                filter_providers or None,
            )
            auto_continue_used = True
            logger.warning(f"[CPA CLOUDFLARE 524 AUTO CONTINUE] api_key_id={api_key.id} provider={getattr(api_key, 'provider', None)} model={model} path={path}")
            auto_continue_attempt_started_at = time.perf_counter()
            status_code, response_headers, response_data = await proxy_service.forward_request(
                db=db,
                api_key=api_key,
                method=method,
                path=path,
                headers=headers,
                body=auto_continue_upstream_body,
                user_id=user_id,
                original_model=original_model,
            )
            auto_continue_attempt_ms = int((time.perf_counter() - auto_continue_attempt_started_at) * 1000)
            trace_upstream_ms += auto_continue_attempt_ms
            if status_code < 400:
                _trace_attempt(
                    trace_ctx,
                    api_key=api_key,
                    requested_model=model,
                    upstream_model=_auto_continue_upstream_model,
                    status_code=status_code,
                    upstream_latency_ms=auto_continue_attempt_ms,
                    action="auto_continue_success",
                    response_data=response_data,
                )
                pool_manager.clear_key_cooldown(api_key.id)
                if sticky_session_key:
                    pool_manager.bind_session_to_key(
                        sticky_session_key,
                        api_key.id,
                        settings.proxy_session_sticky_ttl_seconds,
                        provider=getattr(api_key, "provider", None),
                        model=model,
                    )
                await _save_trace(
                    db,
                    trace_ctx,
                    api_key=api_key,
                    status_code=status_code,
                    started_at=trace_started_at,
                    upstream_latency_ms=trace_upstream_ms,
                )
                return status_code, response_headers, response_data, api_key
            _trace_attempt(
                trace_ctx,
                api_key=api_key,
                requested_model=model,
                upstream_model=_auto_continue_upstream_model,
                status_code=status_code,
                upstream_latency_ms=auto_continue_attempt_ms,
                action="auto_continue_failed",
                response_data=response_data,
            )
            last_status_code = status_code
            last_response_headers = response_headers
            last_response_body = response_data

        if should_cooldown_key(status_code):
            cooldown_seconds = pool_manager.get_cooldown_seconds_for_status(status_code)
            pool_manager.mark_key_cooldown(api_key.id, cooldown_seconds)
            logger.warning(f"[CPA KEY COOLDOWN] api_key_id={api_key.id} status={status_code} seconds={cooldown_seconds} path={path}")

        # 透传错误：不重试，直接返回上游响应
        if should_pass_through_error(status_code):
            _trace_attempt(
                trace_ctx,
                api_key=api_key,
                requested_model=model,
                upstream_model=upstream_model,
                status_code=status_code,
                upstream_latency_ms=attempt_ms,
                action="pass_through",
                response_data=response_data,
            )
            await _save_trace(
                db,
                trace_ctx,
                api_key=api_key,
                status_code=status_code,
                started_at=trace_started_at,
                upstream_latency_ms=trace_upstream_ms,
                error_summary=" | ".join(collect_upstream_error_texts(response_data)),
            )
            return status_code, response_headers, response_data, api_key

        if not should_retry_on_status(status_code, response_data):
            _trace_attempt(
                trace_ctx,
                api_key=api_key,
                requested_model=model,
                upstream_model=upstream_model,
                status_code=status_code,
                upstream_latency_ms=attempt_ms,
                action="return_error",
                response_data=response_data,
            )
            await _save_trace(
                db,
                trace_ctx,
                api_key=api_key,
                status_code=status_code,
                started_at=trace_started_at,
                upstream_latency_ms=trace_upstream_ms,
                error_summary=" | ".join(collect_upstream_error_texts(response_data)),
            )
            return status_code, response_headers, response_data, api_key

        _trace_attempt(
            trace_ctx,
            api_key=api_key,
            requested_model=model,
            upstream_model=upstream_model,
            status_code=status_code,
            upstream_latency_ms=attempt_ms,
            action="retry_next_key",
            response_data=response_data,
        )
        retry_count += 1

    await _save_trace(
        db,
        trace_ctx,
        api_key=trace_selected_api_key,
        status_code=last_status_code,
        started_at=trace_started_at,
        upstream_latency_ms=trace_upstream_ms,
        error_summary=" | ".join(collect_upstream_error_texts(last_response_body)),
    )
    return last_status_code, last_response_headers, last_response_body, None


async def record_external_image_call(
    db: AsyncSession,
    auth_info: dict,
    *,
    source_path: str,
    model: str,
    prompt: str,
    request_params: Optional[dict],
    status_code: int,
    response_data: Any,
    started_at: float,
    key_info: Optional[dict],
) -> None:
    """外部 API Key 调用图片模型后落库：与面板生成共用任务/结果表，source=api。

    任何记录异常都不影响主响应——记录失败只打日志。"""
    try:
        from models import ImageGenerationTask, ImageGenerationTaskResult

        images: list[dict] = []
        error_message = ""
        if isinstance(response_data, dict):
            for item in response_data.get("data") or []:
                if not isinstance(item, dict):
                    continue
                images.append({
                    "b64": item.get("b64_json") or "",
                    "url": item.get("url") or "",
                })
            error = response_data.get("error")
            if isinstance(error, dict):
                error_message = str(error.get("message") or "")
            elif error:
                error_message = str(error)
        if status_code >= 400 or not images:
            ok = False
        else:
            ok = True

        duration_ms = int((time.perf_counter() - started_at) * 1000)
        now = datetime.utcnow()
        task = ImageGenerationTask(
            provider=(key_info or {}).get("provider") or "",
            api_key_id=(key_info or {}).get("id"),
            api_key_name=(key_info or {}).get("name") or "",
            base_url=(key_info or {}).get("base_url") or "",
            model=model,
            prompt=prompt or "",
            request_params_json=json.dumps(request_params or {}, ensure_ascii=False),
            source="api",
            status="success" if ok else "failed",
            total_count=len(images) if ok else 1,
            completed_count=len(images) if ok else 1,
            success_count=len(images) if ok else 0,
            error_count=0 if ok else 1,
            duration_ms=duration_ms,
            error_summary=None if ok else (error_message or f"上游返回 {status_code}"),
            started_at=now,
            finished_at=now,
            updated_at=now,
            user_id=auth_info.get("user_id"),
        )
        db.add(task)
        await db.commit()
        await db.refresh(task)

        if ok:
            api_image_mode = "url"
            persist_output_image_file = None
            try:
                from routers.admin import load_image_storage_config

                api_image_mode = load_image_storage_config().get("api_mode") or "url"
                if api_image_mode == "local":
                    from routers.admin import (
                        persist_output_image_file,
                    )
            except Exception:
                api_image_mode = "url"

            for index, image in enumerate(images):
                # 默认只保存上游返回的在线地址，不落图片本体（b64 不入库）；
                # 配置 api_mode=local 时额外落本地文件，失败回退为只存 URL。
                if not image["url"] and api_image_mode != "local":
                    continue
                local_path = None
                file_size_bytes = None
                image_base64 = None
                if api_image_mode == "local":
                    saved = await persist_output_image_file(
                        task.id,
                        index + 1,
                        {
                            "image_url": image["url"],
                            "image_base64": image["b64"] or None,
                            "mime_type": "image/png",
                        },
                    )
                    if saved:
                        local_path = saved.get("local_path")
                        file_size_bytes = saved.get("file_size_bytes")
                    elif image["b64"]:
                        # 落盘失败时回退存 b64，保证记录可看（仅 local 模式）
                        image_base64 = image["b64"]
                result = ImageGenerationTaskResult(
                    task_id=task.id,
                    image_index=index + 1,
                    api_key_id=(key_info or {}).get("id"),
                    provider=(key_info or {}).get("provider") or "",
                    api_key_name=(key_info or {}).get("name") or "",
                    model=model,
                    status="success",
                    image_url=image["url"],
                    image_base64=image_base64,
                    local_path=local_path,
                    file_size_bytes=file_size_bytes,
                    duration_ms=duration_ms,
                )
                db.add(result)
            await db.commit()
        logger.warning(
            f"[CPA IMAGE API RECORD] task_id={task.id} model={model} ok={ok} images={len(images)} path={source_path}"
        )
    except Exception as exc:
        try:
            await db.rollback()
        except Exception:
            pass
        logger.warning(f"[CPA IMAGE API RECORD] 记录外部图片调用失败: {exc}")


async def forward_image_request_with_retry(
    db: AsyncSession,
    method: str,
    path: str,
    headers: dict,
    body: Optional[dict] = None,
    data: Optional[dict] = None,
    files: Optional[list[tuple[str, tuple[str, bytes, str]]]] = None,
    user_id: Optional[int] = None,
    key_info_out: Optional[dict] = None,
):
    """转发图片请求（带 Key 轮询重试）。

    key_info_out 传入一个 dict 时，会把最终命中的上游 Key 摘要写回
    {id, name, provider, base_url}，供调用方做外部调用记录。"""
    model = None
    if isinstance(body, dict):
        model = body.get("model")
    if model is None and isinstance(data, dict):
        model_value = data.get("model")
        if isinstance(model_value, list):
            model = model_value[0] if model_value else None
        else:
            model = model_value
    trace_ctx = proxy_trace_service.create_context(
        requested_model=model,
        actual_model=model,
        user_id=user_id,
    )
    if trace_ctx:
        trace_ctx.set_route("path", path)
        trace_ctx.set_route("method", method)
        trace_ctx.set_route("request_type", "image")
    trace_started_at = time.perf_counter()
    trace_upstream_ms = 0
    trace_selected_api_key = None

    sticky_session_key = get_sticky_session_key(headers, model, path=path, body=body)
    tried_key_ids = []
    last_status_code = 503
    last_response_headers = {}
    last_response_body = {"error": {"message": "cpa_没有可用的 API Key"}}

    for attempt in range(REQUEST_RETRY_LIMIT):
        api_key = await select_api_key(
            db,
            model=model,
            sticky_session_key=sticky_session_key,
            tried_key_ids=tried_key_ids,
            trace_ctx=trace_ctx,
        )
        if not api_key:
            break

        tried_key_ids.append(api_key.id)
        if key_info_out is not None:
            key_info_out.update({
                "id": api_key.id,
                "name": getattr(api_key, "name", ""),
                "provider": getattr(api_key, "provider", ""),
                "base_url": getattr(api_key, "base_url", ""),
            })
        logger.warning(f"[CPA IMAGE RETRY] attempt={attempt + 1} api_key_id={api_key.id} model={model} path={path}")
        attempt_started_at = time.perf_counter()
        status_code, response_headers, response_data = await proxy_service.forward_image_request(
            db=db,
            api_key=api_key,
            method=method,
            path=path,
            headers=headers,
            body=body,
            data=data,
            files=files,
            user_id=user_id,
        )
        attempt_ms = int((time.perf_counter() - attempt_started_at) * 1000)
        trace_upstream_ms += attempt_ms
        trace_selected_api_key = api_key
        if status_code < 400:
            _trace_attempt(
                trace_ctx,
                api_key=api_key,
                requested_model=model,
                upstream_model=model,
                status_code=status_code,
                upstream_latency_ms=attempt_ms,
                action="success",
                response_data=response_data,
            )
            pool_manager.clear_key_cooldown(api_key.id)
            pool_manager.record_provider_success(getattr(api_key, "provider", None))
            if sticky_session_key:
                pool_manager.bind_session_to_key(
                    sticky_session_key,
                    api_key.id,
                    settings.proxy_session_sticky_ttl_seconds,
                    provider=getattr(api_key, "provider", None),
                    model=model,
                )
            await _save_trace(
                db,
                trace_ctx,
                api_key=api_key,
                status_code=status_code,
                started_at=trace_started_at,
                upstream_latency_ms=trace_upstream_ms,
            )
            return status_code, response_headers, response_data

        last_status_code = status_code
        last_response_headers = response_headers
        last_response_body = response_data

        if await handle_permanent_key_failure(
            db,
            api_key,
            status_code=status_code,
            response_data=response_data,
            sticky_session_key=sticky_session_key,
        ):
            _trace_attempt(
                trace_ctx,
                api_key=api_key,
                requested_model=model,
                upstream_model=model,
                status_code=status_code,
                upstream_latency_ms=attempt_ms,
                action="disable_or_downgrade",
                response_data=response_data,
            )
            continue

        if should_cooldown_key(status_code):
            cooldown_seconds = pool_manager.get_cooldown_seconds_for_status(status_code)
            pool_manager.mark_key_cooldown(api_key.id, cooldown_seconds)
            logger.warning(f"[CPA KEY COOLDOWN] api_key_id={api_key.id} status={status_code} seconds={cooldown_seconds} path={path}")

        # 透传错误：不重试，直接返回上游响应
        if should_pass_through_error(status_code):
            _trace_attempt(
                trace_ctx,
                api_key=api_key,
                requested_model=model,
                upstream_model=model,
                status_code=status_code,
                upstream_latency_ms=attempt_ms,
                action="pass_through",
                response_data=response_data,
            )
            await _save_trace(
                db,
                trace_ctx,
                api_key=api_key,
                status_code=status_code,
                started_at=trace_started_at,
                upstream_latency_ms=trace_upstream_ms,
                error_summary=" | ".join(collect_upstream_error_texts(response_data)),
            )
            return status_code, response_headers, response_data

        if status_code not in {401, 403, 429} and status_code < 500:
            _trace_attempt(
                trace_ctx,
                api_key=api_key,
                requested_model=model,
                upstream_model=model,
                status_code=status_code,
                upstream_latency_ms=attempt_ms,
                action="return_error",
                response_data=response_data,
            )
            await _save_trace(
                db,
                trace_ctx,
                api_key=api_key,
                status_code=status_code,
                started_at=trace_started_at,
                upstream_latency_ms=trace_upstream_ms,
                error_summary=" | ".join(collect_upstream_error_texts(response_data)),
            )
            return status_code, response_headers, response_data

        _trace_attempt(
            trace_ctx,
            api_key=api_key,
            requested_model=model,
            upstream_model=model,
            status_code=status_code,
            upstream_latency_ms=attempt_ms,
            action="retry_next_key",
            response_data=response_data,
        )

    await _save_trace(
        db,
        trace_ctx,
        api_key=trace_selected_api_key,
        status_code=last_status_code,
        started_at=trace_started_at,
        upstream_latency_ms=trace_upstream_ms,
        error_summary=" | ".join(collect_upstream_error_texts(last_response_body)),
    )
    return last_status_code, last_response_headers, last_response_body


async def forward_audio_request_with_retry(
    db: AsyncSession,
    headers: dict,
    data: dict,
    files: list[tuple[str, tuple[str, bytes, str]]],
    user_id: Optional[int] = None,
):
    raw_model = data.get("model")
    model = raw_model[0] if isinstance(raw_model, list) and raw_model else raw_model
    model = str(model or "").strip()
    actual_model, filter_providers, filter_key_name = _parse_model_directive(model)
    if actual_model != model:
        data = {**data, "model": actual_model}
    tried_key_ids = []
    last_status_code = 503
    last_response_headers = {}
    last_response_body = {"error": {"message": "cpa_没有可用的 API Key"}}

    for _ in range(REQUEST_RETRY_LIMIT):
        api_key = await select_api_key(
            db,
            model=actual_model,
            sticky_session_key=None,
            tried_key_ids=tried_key_ids,
            filter_providers=filter_providers or None,
            filter_key_name=filter_key_name,
        )
        if not api_key:
            break
        tried_key_ids.append(api_key.id)
        status_code, response_headers, response_data, response_content_type = await proxy_service.forward_audio_request(
            db=db,
            api_key=api_key,
            method="POST",
            path="/v1/audio/transcriptions",
            headers=headers,
            data=data,
            files=files,
            user_id=user_id,
        )
        if status_code < 400:
            return status_code, response_headers, response_data, response_content_type
        last_status_code = status_code
        last_response_headers = response_headers
        last_response_body = response_data
        if await handle_permanent_key_failure(
            db,
            api_key,
            status_code=status_code,
            response_data=response_data,
            sticky_session_key=None,
        ):
            continue
        if status_code in {401, 403, 429} or status_code >= 500:
            pool_manager.mark_key_cooldown(api_key.id, pool_manager.get_cooldown_seconds_for_status(status_code))
            continue
        break

    return last_status_code, last_response_headers, last_response_body, "application/json"


async def read_multipart_audio_request(request: Request) -> tuple[dict, list[tuple[str, tuple[str, bytes, str]]]]:
    form = await request.form()
    data: dict[str, list[str] | str] = {}
    files: list[tuple[str, tuple[str, bytes, str]]] = []

    for field_name, value in form.multi_items():
        if hasattr(value, "filename") and hasattr(value, "read"):
            content = await value.read()
            files.append((field_name, (value.filename or field_name, content, value.content_type or "application/octet-stream")))
            continue
        text_value = str(value)
        existing = data.get(field_name)
        if existing is None:
            data[field_name] = text_value
        elif isinstance(existing, list):
            existing.append(text_value)
        else:
            data[field_name] = [existing, text_value]

    return data, files


async def read_multipart_image_request(request: Request) -> tuple[dict, list[tuple[str, tuple[str, bytes, str]]]]:
    form = await request.form()
    data: dict[str, list[str] | str] = {}
    files: list[tuple[str, tuple[str, bytes, str]]] = []

    for field_name, value in form.multi_items():
        if hasattr(value, "filename") and hasattr(value, "read"):
            content = await value.read()
            files.append(
                (
                    field_name,
                    (
                        value.filename or field_name,
                        content,
                        value.content_type or "application/octet-stream",
                    ),
                )
            )
            continue

        text_value = str(value)
        existing = data.get(field_name)
        if existing is None:
            data[field_name] = text_value
        elif isinstance(existing, list):
            existing.append(text_value)
        else:
            data[field_name] = [existing, text_value]

    return data, files


# ============ 认证依赖 ============

async def verify_api_key(
    authorization: str = Header(None),
    x_api_key: str = Header(None),
    db: AsyncSession = Depends(get_db),
):
    """
    验证 API Key
    支持 Bearer token 和 x-api-key 两种方式
    接受 master key 或用户专属 API Key

    返回: {"auth_type": "master"|"user", "user_id": int|None, "supported_models": list|None}
    """
    token = None

    if authorization:
        token = authorization.replace("Bearer ", "").strip()
    elif x_api_key:
        token = x_api_key

    if not token:
        raise HTTPException(status_code=401, detail="cpa_缺少认证信息")

    # 优先检查 master key
    if token and settings.master_key and hmac.compare_digest(token, settings.master_key):
        return {"auth_type": "master", "user_id": None, "supported_models": None}

    # 检查用户 API Key
    from models.admin_user import AdminUser
    result = await db.execute(
        select(AdminUser).where(AdminUser.api_key == token)
    )
    user = result.scalar_one_or_none()
    if user is None:
        raise HTTPException(status_code=403, detail="cpa_无效的 API Key")

    return {
        "auth_type": "user",
        "user_id": user.id,
        "supported_models": user.get_supported_models(),
        "daily_token_limit": getattr(user, "daily_token_limit", None),
        "weekly_token_limit": getattr(user, "weekly_token_limit", None),
        "monthly_token_limit": getattr(user, "monthly_token_limit", None),
        "quota_exceeded_mode": getattr(user, "quota_exceeded_mode", None) or "normal",
        "quota_exceeded_message": getattr(user, "quota_exceeded_message", None),
        "model_mapping": _parse_user_model_mapping(getattr(user, "model_mapping", None)),
        "quota_reset_at": getattr(user, "quota_reset_at", None),
    }


def _check_model_permission(auth_info: dict, model: str):
    """检查用户是否有权限使用指定模型。
    检查时去掉 [...] 后缀，使 gpt-5.5[1m] 能匹配 supported_models 里的 gpt-5.5。
    """
    allowed = auth_info.get("supported_models")
    if allowed is None:
        return
    # 去掉后缀后再检查
    model_base, _ = _strip_model_suffix(model)
    if model not in allowed and model_base not in allowed:
        raise HTTPException(status_code=403, detail=f"cpa_您没有权限使用模型: {model}")


def _parse_user_model_mapping(raw) -> dict:
    """解析用户模型映射 JSON"""
    if not raw:
        return {}
    import json as _json
    try:
        mapping = _json.loads(raw) if isinstance(raw, str) else raw
        if isinstance(mapping, dict):
            # value 可以是字符串（直接映射）或列表（阶梯映射），保留原始类型
            return {str(k): v for k, v in mapping.items() if k and v is not None}
    except Exception:
        pass
    return {}


def _apply_model_mapping(body: dict, auth_info: dict) -> tuple[dict, str]:
    """将请求 body 中的 model 替换为映射后的模型。
    返回 (新 body, 原始模型名)，原始模型名用于响应还原。
    注意：阶梯映射需要异步查用量，此函数只处理简单映射；阶梯映射由 _apply_model_mapping_async 处理。
    """
    original_model = body.get("model") or ""
    mapping = auth_info.get("model_mapping") or {}
    if not mapping or not original_model:
        return body, original_model
    rule = mapping.get(original_model)
    if rule is None:
        return body, original_model
    # 简单映射（字符串）
    if isinstance(rule, str):
        if rule == original_model:
            return body, original_model
        new_body = dict(body)
        new_body["model"] = rule
        return new_body, original_model
    # 阶梯映射（列表）由 _apply_model_mapping_async 处理，此处返回原始
    return body, original_model


async def _apply_model_mapping_async(body: dict, auth_info: dict, db) -> tuple[dict, str, list, Optional[str]]:
    """支持阶梯映射的异步版本，同时支持 {provider} 前缀和 [...] 后缀的智能匹配。

    返回 (新body, original_model, 映射目标的provider过滤列表, 映射目标的key_name)
    - 如果触发了映射，provider过滤来自映射目标的 {provider} 前缀
    - 如果没有触发映射，返回空列表（调用方决定是否用原始请求的 {provider} 过滤）
    """
    original_model = body.get("model") or ""
    mapping = auth_info.get("model_mapping") or {}
    if not mapping or not original_model:
        return body, original_model, [], None

    # 分离后缀
    model_base, model_suffix = _strip_model_suffix(original_model)

    # 构建大小写不敏感的查找字典
    mapping_lower = {k.lower(): k for k in mapping}

    def _get_rule(key: str):
        """大小写不敏感地查找映射规则"""
        if key in mapping:
            return mapping[key]
        orig_key = mapping_lower.get(key.lower())
        if orig_key:
            return mapping[orig_key]
        return None

    async def _get_used_tokens():
        user_id = auth_info.get("user_id")
        if not user_id:
            return 0
        from models import UsageLog
        from sqlalchemy import func, select as _sel
        from datetime import datetime
        now = datetime.utcnow()
        day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        quota_reset_at = auth_info.get("quota_reset_at")
        effective_start = day_start
        if quota_reset_at and quota_reset_at > day_start:
            effective_start = quota_reset_at
        result = await db.execute(
            _sel(func.coalesce(func.sum(UsageLog.total_tokens), 0)).where(
                UsageLog.user_id == user_id,
                UsageLog.request_time >= effective_start,
                UsageLog.status == "success",
            )
        )
        return int(result.scalar() or 0)

    async def _apply_rule(rule, inherit_suffix: bool):
        """应用映射规则，返回 新body 或 None"""
        if isinstance(rule, str):
            target = rule
            if inherit_suffix and model_suffix:
                _, target_suffix = _strip_model_suffix(target)
                if not target_suffix:
                    target = target + model_suffix
            if target == original_model:
                return None
            new_body = dict(body)
            new_body["model"] = target
            return new_body
        if isinstance(rule, list) and rule:
            used_tokens = await _get_used_tokens()
            for tier in rule:
                if not isinstance(tier, dict):
                    continue
                from_val = tier.get("from", 0) or 0
                to_val = tier.get("to")
                tier_model = tier.get("model") or original_model
                if used_tokens >= from_val and (to_val is None or used_tokens < to_val):
                    if inherit_suffix and model_suffix:
                        _, target_suffix = _strip_model_suffix(tier_model)
                        if not target_suffix:
                            tier_model = tier_model + model_suffix
                    if tier_model != original_model:
                        new_body = dict(body)
                        new_body["model"] = tier_model
                        return new_body
                    break
        return None

    # 1. 精确匹配（含后缀）
    rule = _get_rule(original_model)
    if rule is not None:
        result = await _apply_rule(rule, inherit_suffix=False)
        if result is not None:
            # 解析映射目标的 {provider} 前缀
            target_model = result.get("model") or ""
            _, target_providers, target_key = _parse_model_directive(target_model)
            if target_providers or target_key:
                # 去掉目标 body 里的 {provider} 前缀
                clean_target, _, _ = _parse_model_directive(target_model)
                result = dict(result)
                result["model"] = clean_target
            return result, model_base, target_providers, target_key

    # 2. 去掉后缀后匹配基础名
    if model_suffix and model_base != original_model:
        rule_base = _get_rule(model_base)
        if rule_base is not None:
            result = await _apply_rule(rule_base, inherit_suffix=True)
            if result is not None:
                target_model = result.get("model") or ""
                _, target_providers, target_key = _parse_model_directive(target_model)
                if target_providers or target_key:
                    clean_target, _, _ = _parse_model_directive(target_model)
                    result = dict(result)
                    result["model"] = clean_target
                return result, model_base, target_providers, target_key

    # 无映射，original_model 也用基础名
    return body, model_base, [], None


def _restore_model_in_response(response_data: Any, original_model: str) -> Any:
    """将响应体中的 model 字段还原为用户请求的原始模型（对用户透明）。"""
    if not original_model or not isinstance(response_data, dict):
        return response_data
    if response_data.get("model") and response_data["model"] != original_model:
        response_data = dict(response_data)
        response_data["model"] = original_model
    return response_data


def is_claude_family_model(model: str) -> bool:
    """自动识别 Claude 家族模型名。"""
    model_base, _ = _strip_model_suffix(model or "")
    normalized = model_base.lower()
    return any(keyword in normalized for keyword in CLAUDE_MODEL_KEYWORDS)


def is_claude_messages_native_unsupported(status_code: int, response_data: Any) -> bool:
    """判断上游是否不支持原生 Claude Messages 路径。"""
    if status_code in {404, 405, 501}:
        return True
    if status_code != 400:
        return False
    message = " ".join(collect_upstream_error_texts(response_data)).lower()
    return any(keyword in message for keyword in ("not found", "unsupported", "no route", "unknown endpoint", "invalid path"))


async def resolve_claude_messages_native_providers(
    db: AsyncSession,
    model: str,
    force_providers: Optional[list[str]] = None,
) -> list[str]:
    """根据模型协议配置和模型名自动解析可原生处理 Claude Messages 的 provider。"""
    model_base, _ = _strip_model_suffix(model or "")
    candidates = [item for item in [model, model_base] if item]
    if not candidates:
        return []

    from models import ApiKey, ModelCatalog

    providers: list[str] = []
    seen: set[str] = set()

    def add_provider(provider: Optional[str]):
        value = (provider or "").strip()
        if not value or value in seen or value in CLAUDE_MESSAGES_NATIVE_EXCLUDED_PROVIDERS:
            return
        seen.add(value)
        providers.append(value)

    if protocol_routing_service.enabled():
        from models import ApiKey, ProviderModelProtocolCapability

        capability_query = select(ProviderModelProtocolCapability).where(
            ProviderModelProtocolCapability.model_id.in_([item.lower() for item in candidates]),
            ProviderModelProtocolCapability.protocol == CLAUDE_MESSAGES_NATIVE_PROTOCOL,
            ProviderModelProtocolCapability.supported == True,
            ProviderModelProtocolCapability.expires_at > datetime.utcnow(),
        )
        if force_providers:
            capability_query = capability_query.where(ProviderModelProtocolCapability.provider.in_(force_providers))
        capability_rows = (await db.execute(capability_query)).scalars().all()
        active_key_query = select(ApiKey.provider, ApiKey.base_url).where(ApiKey.is_active == True)
        if force_providers:
            active_key_query = active_key_query.where(ApiKey.provider.in_(force_providers))
        active_keys = (await db.execute(active_key_query)).all()
        active_origins = {
            ((provider or "").strip().lower(), protocol_routing_service.normalize_base_url(base_url))
            for provider, base_url in active_keys
        }
        for row in capability_rows:
            origin = ((row.provider or "").strip().lower(), protocol_routing_service.normalize_base_url(row.base_url))
            if origin in active_origins:
                add_provider(row.provider)
        if providers:
            return providers

    catalog_query = select(ModelCatalog).where(
        ModelCatalog.is_active == True,
        ModelCatalog.protocol == CLAUDE_MESSAGES_NATIVE_PROTOCOL,
        ModelCatalog.model_id.in_(candidates),
    )
    if force_providers:
        catalog_query = catalog_query.where(ModelCatalog.provider.in_(force_providers))
    catalog_result = await db.execute(catalog_query)
    for item in catalog_result.scalars().all():
        add_provider(getattr(item, "provider", None))

    if providers:
        return providers

    if force_providers:
        for provider in force_providers:
            if provider in CLAUDE_MESSAGES_NATIVE_PROVIDERS:
                add_provider(provider)
        if providers or not is_claude_family_model(model):
            return providers

    if not is_claude_family_model(model):
        return []

    key_query = select(ApiKey.provider).where(ApiKey.is_active == True)
    if force_providers:
        key_query = key_query.where(ApiKey.provider.in_(force_providers))
    key_result = await db.execute(key_query.distinct())
    for provider in key_result.scalars().all():
        provider_value = (provider or "").strip()
        if provider_value and provider_value not in CLAUDE_MESSAGES_NATIVE_EXCLUDED_PROVIDERS:
            add_provider(provider_value)
    return providers


async def _check_user_quota(auth_info: dict, db: AsyncSession):
    """检查用户是否超出 token 用量限额"""
    user_id = auth_info.get("user_id")
    if not user_id:
        return  # master key 不限制

    daily_limit = auth_info.get("daily_token_limit")
    weekly_limit = auth_info.get("weekly_token_limit")
    monthly_limit = auth_info.get("monthly_token_limit")

    if daily_limit is None and weekly_limit is None and monthly_limit is None:
        return  # 无限制

    mode = auth_info.get("quota_exceeded_mode") or "normal"
    custom_message = (auth_info.get("quota_exceeded_message") or "").strip()

    import secrets as _secrets

    def _raise_exceeded(period: str, used: int, limit: int):
        if mode == "disguise":
            # 伪装成 New API 的 Invalid token 错误
            request_id = _secrets.token_hex(16)
            msg = custom_message or f"Invalid token (request id: {request_id})"
            raise HTTPException(
                status_code=401,
                detail={"error": {"code": "", "message": msg, "type": "new_api_error"}},
            )
        else:
            msg = custom_message or f"cpa_已超出{period}用量限额（{used:,} / {limit:,} tokens）"
            raise HTTPException(status_code=429, detail=msg)

    from models import UsageDailySummary, UsageLog
    from services import usage_rollup_service
    from sqlalchemy import func
    from datetime import datetime, timedelta

    now = datetime.utcnow()
    quota_reset_at = auth_info.get("quota_reset_at")

    async def get_usage(start: datetime) -> int:
        # 如果有重置时间点，取 max(start, quota_reset_at) 作为实际起始
        effective_start = start
        if quota_reset_at and quota_reset_at > start:
            effective_start = quota_reset_at

        window = usage_rollup_service.split_time_range(0, effective_start, now)
        total = 0
        if window.summary_start and window.summary_end:
            result = await db.execute(
                select(func.coalesce(func.sum(UsageDailySummary.total_tokens), 0)).where(
                    UsageDailySummary.user_id == user_id,
                    UsageDailySummary.summary_date >= window.summary_start.date(),
                    UsageDailySummary.summary_date <= window.summary_end.date(),
                )
            )
            total += int(result.scalar() or 0)

        if window.realtime_start and window.realtime_end:
            result = await db.execute(
                select(func.coalesce(func.sum(UsageLog.total_tokens), 0)).where(
                    UsageLog.user_id == user_id,
                    UsageLog.request_time >= window.realtime_start,
                    UsageLog.request_time <= window.realtime_end,
                    UsageLog.status == "success",
                )
            )
            total += int(result.scalar() or 0)
        return total

    if daily_limit is not None:
        day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        used = await get_usage(day_start)
        if used >= daily_limit:
            _raise_exceeded("日", used, daily_limit)

    if weekly_limit is not None:
        week_start = (now - timedelta(days=now.weekday())).replace(hour=0, minute=0, second=0, microsecond=0)
        used = await get_usage(week_start)
        if used >= weekly_limit:
            _raise_exceeded("周", used, weekly_limit)

    if monthly_limit is not None:
        month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        used = await get_usage(month_start)
        if used >= monthly_limit:
            _raise_exceeded("月", used, monthly_limit)


# ============ OpenAI 兼容接口 ============

@router.post("/v1/chat/completions")
async def openai_chat_completions(
    request: Request,
    db: AsyncSession = Depends(get_db),
    auth_info: dict = Depends(verify_api_key),
):
    """
    OpenAI Chat Completions 兼容接口
    POST /v1/chat/completions
    """
    body = await request.json()
    log_proxy_hit("/v1/chat/completions", body, request=request)
    headers = dict(request.headers)

    model = body.get("model")
    if not model:
        raise HTTPException(status_code=400, detail="cpa_缺少 model")

    _actual_model_for_check, _, _ = _parse_model_directive(model or "")
    _check_model_permission(auth_info, _actual_model_for_check)
    await _check_user_quota(auth_info, db)

    # 应用模型映射（对用户透明，实际转发不同模型）
    # 去掉 {provider} 指令前缀，确保 original_model 是干净的模型名
    _clean_model, _dir_providers, _dir_key = _parse_model_directive(body.get("model") or "")
    if _dir_providers or _dir_key:
        body = dict(body)
        body["model"] = _clean_model
    body, original_model, _mapped_providers, _mapped_key = await _apply_model_mapping_async(body, auth_info, db)

    # 确定最终的 provider/key 过滤：
    # - 映射目标显式带 {provider} 前缀 → 使用映射目标的过滤
    # - 原始请求显式带 {provider} 前缀 → 即使模型映射触发，也继续保留原始过滤
    # - 未显式指定 provider 且触发模型映射 → 清空过滤，在所有供应商里找
    if _mapped_providers or _mapped_key:
        _dir_providers = _mapped_providers
        _dir_key = _mapped_key
    elif body.get("model") != _clean_model and not (_dir_providers or _dir_key):
        _dir_providers = []
        _dir_key = None
    # 否则未触发映射，或原始请求显式指定 provider/key，保留 _dir_providers 和 _dir_key

    is_stream = body.get("stream", False)
    user_id = auth_info.get("user_id")

    if is_stream:
        status_code, response_headers, stream_response, _selected_api_key = await forward_stream_with_retry(
            db=db,
            method="POST",
            path="/v1/chat/completions",
            headers=headers,
            body=body,
            request=request,
            user_id=user_id,
            original_model=original_model,
            force_providers=_dir_providers if _dir_providers else None,
            force_key_name=_dir_key,
        )
        if status_code >= 400:
            return JSONResponse(content=stream_response, status_code=status_code)
        return StreamingResponse(
            stream_response,
            status_code=status_code,
            media_type=response_headers.get("content-type", "text/event-stream"),
            headers=response_headers,
        )
    else:
        status_code, _, response_data, _selected_api_key = await forward_request_with_retry(
            db=db,
            method="POST",
            path="/v1/chat/completions",
            headers=headers,
            body=body,
            user_id=user_id,
            original_model=original_model,
            force_providers=_dir_providers if _dir_providers else None,
            force_key_name=_dir_key,
        )
        return JSONResponse(content=_restore_model_in_response(response_data, original_model), status_code=status_code)


@router.post("/v1/completions")
async def openai_completions(
    request: Request,
    db: AsyncSession = Depends(get_db),
    auth_info: dict = Depends(verify_api_key),
):
    """
    OpenAI Completions 兼容接口
    POST /v1/completions
    """
    body = await request.json()
    headers = dict(request.headers)

    model = body.get("model")
    if not model:
        raise HTTPException(status_code=400, detail="cpa_缺少 model")

    # 解析 {provider} 指令，权限检查用实际模型名
    _actual_model_for_check, _, _ = _parse_model_directive(model)
    _check_model_permission(auth_info, _actual_model_for_check)
    await _check_user_quota(auth_info, db)

    # 去掉 {provider} 指令前缀，确保 original_model 是干净的模型名
    _clean_model, _dir_providers, _dir_key = _parse_model_directive(body.get("model") or "")
    if _dir_providers or _dir_key:
        body = dict(body)
        body["model"] = _clean_model
    body, original_model, _mapped_providers, _mapped_key = await _apply_model_mapping_async(body, auth_info, db)
    if _mapped_providers or _mapped_key:
        _dir_providers = _mapped_providers
        _dir_key = _mapped_key
    elif body.get("model") != _clean_model and not (_dir_providers or _dir_key):
        _dir_providers = []
        _dir_key = None

    is_stream = body.get("stream", False)
    user_id = auth_info.get("user_id")

    if is_stream:
        status_code, response_headers, stream_response, _selected_api_key = await forward_stream_with_retry(
            db=db,
            method="POST",
            path="/v1/completions",
            headers=headers,
            body=body,
            request=request,
            user_id=user_id,
            original_model=original_model,
            force_providers=_dir_providers if _dir_providers else None,
            force_key_name=_dir_key,
        )
        if status_code >= 400:
            return JSONResponse(content=stream_response, status_code=status_code)
        return StreamingResponse(
            stream_response,
            status_code=status_code,
            media_type=response_headers.get("content-type", "text/event-stream"),
            headers=response_headers,
        )
    else:
        status_code, _, response_data, _selected_api_key = await forward_request_with_retry(
            db=db,
            method="POST",
            path="/v1/completions",
            headers=headers,
            body=body,
            user_id=user_id,
            original_model=original_model,
            force_providers=_dir_providers if _dir_providers else None,
            force_key_name=_dir_key,
        )
        return JSONResponse(content=_restore_model_in_response(response_data, original_model), status_code=status_code)


@router.post("/v1/audio/transcriptions")
async def openai_audio_transcriptions(
    request: Request,
    db: AsyncSession = Depends(get_db),
    auth_info: dict = Depends(verify_api_key),
):
    """OpenAI 音频转写兼容接口，透传上游实际响应格式。"""
    data, files = await read_multipart_audio_request(request)
    model_value = data.get("model")
    model = model_value[0] if isinstance(model_value, list) and model_value else model_value
    model = str(model or "").strip()
    if not model:
        raise HTTPException(status_code=400, detail="cpa_缺少 model")
    if not any(field_name == "file" for field_name, _ in files):
        raise HTTPException(status_code=400, detail="cpa_缺少音频文件")

    actual_model, _, _ = _parse_model_directive(model)
    _check_model_permission(auth_info, actual_model)
    await _check_user_quota(auth_info, db)
    status_code, response_headers, response_data, response_content_type = await forward_audio_request_with_retry(
        db=db,
        headers=dict(request.headers),
        data=data,
        files=files,
        user_id=auth_info.get("user_id"),
    )
    if isinstance(response_data, bytes):
        return Response(content=response_data, status_code=status_code, media_type=response_content_type)
    if isinstance(response_data, dict):
        return JSONResponse(content=response_data, status_code=status_code)
    return Response(content=str(response_data or ""), status_code=status_code, media_type=response_content_type)


@router.post("/v1/images/generations")
async def openai_images_generations(
    request: Request,
    db: AsyncSession = Depends(get_db),
    auth_info: dict = Depends(verify_api_key),
):
    """
    OpenAI Images Generations 兼容接口
    POST /v1/images/generations
    """
    body = await request.json()
    headers = dict(request.headers)

    model = body.get("model") if isinstance(body, dict) else None
    if not model:
        raise HTTPException(status_code=400, detail="cpa_缺少 model")

    _actual_model_for_check, _, _ = _parse_model_directive(model or "")
    _check_model_permission(auth_info, _actual_model_for_check)
    await _check_user_quota(auth_info, db)

    key_info: dict = {}
    started_at = time.perf_counter()
    status_code, _, response_data = await forward_image_request_with_retry(
        db=db,
        method="POST",
        path="/v1/images/generations",
        headers=headers,
        body=body,
        user_id=auth_info.get("user_id"),
        key_info_out=key_info,
    )
    # 外部 API 调用同样落图片任务库（source=api），面板历史可见。
    # 用独立 session：请求结束原 session 即关闭，后台任务不能复用。
    async def _record_external_call():
        async with async_session_maker() as session:
            await record_external_image_call(
                session,
                auth_info,
                source_path="/v1/images/generations",
                model=model,
                prompt=str(body.get("prompt") or "") if isinstance(body, dict) else "",
                request_params={
                    key: value for key, value in (body or {}).items()
                    if key in {"model", "size", "quality", "n", "response_format", "background", "output_format"}
                },
                status_code=status_code,
                response_data=response_data,
                started_at=started_at,
                key_info=key_info,
            )

    asyncio.create_task(_record_external_call())
    return JSONResponse(content=response_data, status_code=status_code)


@router.post("/v1/images/edits")
async def openai_images_edits(
    request: Request,
    db: AsyncSession = Depends(get_db),
    auth_info: dict = Depends(verify_api_key),
):
    """
    OpenAI Images Edits 兼容接口
    POST /v1/images/edits
    """
    headers = dict(request.headers)
    data, files = await read_multipart_image_request(request)

    model = data.get("model")
    if isinstance(model, list):
        model = model[0] if model else None
    if not model:
        raise HTTPException(status_code=400, detail="cpa_缺少 model")

    _check_model_permission(auth_info, str(model))
    await _check_user_quota(auth_info, db)

    key_info: dict = {}
    started_at = time.perf_counter()
    status_code, _, response_data = await forward_image_request_with_retry(
        db=db,
        method="POST",
        path="/v1/images/edits",
        headers=headers,
        data=data,
        files=files,
        user_id=auth_info.get("user_id"),
        key_info_out=key_info,
    )
    async def _record_external_call():
        async with async_session_maker() as session:
            await record_external_image_call(
                session,
                auth_info,
                source_path="/v1/images/edits",
                model=str(model),
                prompt=str(data.get("prompt") or "") if isinstance(data, dict) else "",
                request_params={
                    key: value for key, value in (data or {}).items()
                    if key in {"model", "size", "quality", "n", "response_format", "background", "output_format", "input_image_names"}
                },
                status_code=status_code,
                response_data=response_data,
                started_at=started_at,
                key_info=key_info,
            )

    asyncio.create_task(_record_external_call())
    return JSONResponse(content=response_data, status_code=status_code)


@router.get("/v1/models")
async def openai_models(
    db: AsyncSession = Depends(get_db),
    auth_info: dict = Depends(verify_api_key),
):
    """
    OpenAI Models 兼容接口
    GET /v1/models
    返回当前真实可用模型
    """
    from models import ModelCatalog

    result = await db.execute(select(ModelCatalog).where(ModelCatalog.is_active == True).order_by(ModelCatalog.model_id.asc()))
    catalog_models = result.scalars().all()

    keys = await pool_manager.get_all_keys(db, active_only=True)
    user_allowed = auth_info.get("supported_models")
    models = []
    for item in catalog_models:
        if user_allowed is not None and item.model_id not in user_allowed:
            continue
        if not any(pool_manager.key_supports_model(key, item.model_id) for key in keys):
            continue
        models.append(
            {
                "id": item.model_id,
                "object": "model",
                "owned_by": item.provider,
                "pricing": {
                    "input": item.input_price,
                    "output": item.output_price,
                    "cache_read": float(getattr(item, "cache_read_price", 0) or 0),
                    "cache_write": float(getattr(item, "cache_write_price", 0) or 0),
                },
                "capabilities": {
                    "codex": item.supports_codex,
                    "claudecode": item.supports_claudecode,
                    "protocol": item.protocol,
                },
            }
        )

    return {"object": "list", "data": models}


@router.post("/v1/embeddings")
async def openai_embeddings(
    request: Request,
    db: AsyncSession = Depends(get_db),
    auth_info: dict = Depends(verify_api_key),
):
    """
    OpenAI Embeddings 兼容接口
    POST /v1/embeddings
    """
    body = await request.json()
    headers = dict(request.headers)

    model = body.get("model")
    if not model:
        raise HTTPException(status_code=400, detail="cpa_缺少 model")

    # 解析 {provider} 指令，权限检查用实际模型名
    _actual_model_for_check, _, _ = _parse_model_directive(model)
    _check_model_permission(auth_info, _actual_model_for_check)
    await _check_user_quota(auth_info, db)

    # 去掉 {provider} 指令前缀，确保 original_model 是干净的模型名
    _clean_model, _dir_providers, _dir_key = _parse_model_directive(body.get("model") or "")
    if _dir_providers or _dir_key:
        body = dict(body)
        body["model"] = _clean_model
    body, original_model, _mapped_providers, _mapped_key = await _apply_model_mapping_async(body, auth_info, db)
    if _mapped_providers or _mapped_key:
        _dir_providers = _mapped_providers
        _dir_key = _mapped_key
    elif body.get("model") != _clean_model and not (_dir_providers or _dir_key):
        _dir_providers = []
        _dir_key = None

    status_code, _, response_data, _selected_api_key = await forward_request_with_retry(
        db=db,
        method="POST",
        path="/v1/embeddings",
        headers=headers,
        body=body,
        user_id=auth_info.get("user_id"),
        original_model=original_model,
        force_providers=_dir_providers if _dir_providers else None,
        force_key_name=_dir_key,
    )
    return JSONResponse(content=_restore_model_in_response(response_data, original_model), status_code=status_code)


@router.post("/v1/responses")
async def openai_responses(
    request: Request,
    db: AsyncSession = Depends(get_db),
    auth_info: dict = Depends(verify_api_key),
):
    """
    OpenAI Responses 兼容接口
    POST /v1/responses
    """
    body = await request.json()
    log_proxy_hit("/v1/responses", body, request=request)
    headers = dict(request.headers)

    model = body.get("model")
    if not model:
        raise HTTPException(status_code=400, detail="cpa_缺少 model")

    # 解析 {provider} 指令，权限检查用实际模型名
    _actual_model_for_check, _, _ = _parse_model_directive(model)
    _check_model_permission(auth_info, _actual_model_for_check)
    await _check_user_quota(auth_info, db)

    # 去掉 {provider} 指令前缀，确保 original_model 是干净的模型名
    _clean_model, _dir_providers, _dir_key = _parse_model_directive(body.get("model") or "")
    if _dir_providers or _dir_key:
        body = dict(body)
        body["model"] = _clean_model
    body, original_model, _mapped_providers, _mapped_key = await _apply_model_mapping_async(body, auth_info, db)
    if _mapped_providers or _mapped_key:
        _dir_providers = _mapped_providers
        _dir_key = _mapped_key
    elif body.get("model") != _clean_model and not (_dir_providers or _dir_key):
        _dir_providers = []
        _dir_key = None

    is_stream = body.get("stream", False)
    user_id = auth_info.get("user_id")
    vision_request = protocol_routing_service.enabled() and _is_safe_responses_vision_request(body)
    vision_messages_key_name = None
    if vision_request:
        sticky_session_key = get_sticky_session_key(headers, body.get("model"), path="/v1/responses", body=body)
        vision_candidate_key = await select_api_key(
            db,
            model=body.get("model"),
            sticky_session_key=sticky_session_key,
            tried_key_ids=[],
            filter_providers=_dir_providers if _dir_providers else None,
            filter_key_name=_dir_key,
        )
        if vision_candidate_key:
            _, vision_candidate_model = await build_upstream_body_for_key(
                db, vision_candidate_key, body, body.get("model"), _dir_providers if _dir_providers else None
            )
            vision_protocols, _ = await protocol_routing_service.supported_protocols(
                db,
                provider=getattr(vision_candidate_key, "provider", ""),
                base_url=getattr(vision_candidate_key, "base_url", ""),
                model=vision_candidate_model or body.get("model"),
                request_profile="vision",
            )
            if "anthropic_messages" in vision_protocols:
                vision_messages_key_name = getattr(vision_candidate_key, "name", None)

    # 支持原生 Responses 的模型按上游 base_url 探测能力；结果 10 天内复用
    use_native_responses = False
    native_key_name = None
    gemini_native_unsupported = False
    candidate_model_name = str(body.get("model") or "").strip().lower()
    is_gemini_model = candidate_model_name.startswith(("gemini-", "gemini/", "models/gemini-", "models/gemini/"))
    if is_responses_capability_candidate(body.get("model")) or is_gemini_model:
        sticky_session_key = get_sticky_session_key(headers, body.get("model"), path="/v1/responses", body=body)
        candidate_key = await select_api_key(
            db,
            model=body.get("model"),
            sticky_session_key=sticky_session_key,
            tried_key_ids=[],
            filter_providers=_dir_providers if _dir_providers else None,
            filter_key_name=_dir_key,
        )
        if candidate_key:
            candidate_body, candidate_model = await build_upstream_body_for_key(
                db,
                candidate_key,
                body,
                body.get("model"),
                _dir_providers if _dir_providers else None,
            )
            if proxy_service._is_gemini_model(candidate_model or body.get("model")):
                probe_model = candidate_model or body.get("model")
                capability = await protocol_routing_service.capability_status(
                    db,
                    provider=getattr(candidate_key, "provider", ""),
                    base_url=getattr(candidate_key, "base_url", ""),
                    model=probe_model,
                    protocol="gemini_v1beta",
                )
                if capability is None:
                    capability_result = await proxy_service.probe_gemini_v1beta_capability(candidate_key, probe_model)
                    capability = capability_result.get("supported") if isinstance(capability_result, dict) else None
                    if isinstance(capability, bool):
                        await protocol_routing_service.record_capability(
                            db,
                            provider=getattr(candidate_key, "provider", ""),
                            base_url=getattr(candidate_key, "base_url", ""),
                            model=probe_model,
                            protocol="gemini_v1beta",
                            supported=capability,
                            status_code=capability_result.get("status_code"),
                        )
            else:
                capability = await responses_capability_service.resolve(
                    candidate_key,
                    candidate_model or body.get("model"),
                    proxy_service.probe_openai_responses_capability,
                )
            if capability is True:
                use_native_responses = True
                native_key_name = getattr(candidate_key, "name", None)
            elif proxy_service._is_gemini_model(candidate_model or body.get("model")) and capability is False:
                gemini_native_unsupported = True

    if vision_messages_key_name:
        try:
            messages_body = proxy_service.adapt_responses_request_to_claude_messages(body)
        except ValueError:
            messages_body = None
        if messages_body is not None:
            status_code, _, response_data, selected_api_key = await forward_request_with_retry(
                db=db,
                method="POST",
                path="/v1/messages",
                headers=headers,
                body=messages_body,
                user_id=user_id,
                original_model=original_model,
                force_providers=_dir_providers if _dir_providers else None,
                force_key_name=vision_messages_key_name,
            )
            if status_code < 400:
                await _record_protocol_capability(
                    db, selected_api_key, messages_body.get("model"), "/v1/messages", status_code,
                    response_data, request_profile="vision"
                )
                adapted = proxy_service.adapt_claude_messages_response_to_responses(response_data)
                return JSONResponse(content=_restore_model_in_response(adapted, original_model), status_code=status_code)

    logger.info(
        "[CPA RESPONSES ROUTE] model=%s native=%s upstream_key=%s",
        body.get("model"),
        use_native_responses,
        native_key_name or "auto",
    )
    if use_native_responses:
        if is_stream:
            status_code, response_headers, stream_response, _selected_api_key = await forward_stream_with_retry(
                db=db,
                method="POST",
                path="/v1/responses",
                headers=headers,
                body=body,
                request=request,
                user_id=user_id,
                original_model=original_model,
                force_providers=_dir_providers if _dir_providers else None,
                force_key_name=native_key_name,
            )
            if status_code >= 400:
                return JSONResponse(content=stream_response, status_code=status_code)
            return StreamingResponse(
                stream_response,
                status_code=status_code,
                media_type="text/event-stream",
                headers=response_headers,
            )

        status_code, response_headers, response_data, _selected_api_key = await forward_request_with_retry(
            db=db,
            method="POST",
            path="/v1/responses",
            headers=headers,
            body=body,
            user_id=user_id,
            original_model=original_model,
            force_providers=_dir_providers if _dir_providers else None,
            force_key_name=native_key_name,
        )
        response_data = proxy_service.normalize_responses_output_text(response_data)
        if status_code < 400 and vision_request and not _responses_vision_was_rejected(response_data):
            await _record_protocol_capability(
                db, _selected_api_key, body.get("model"), "/v1/responses", status_code,
                response_data, request_profile="vision"
            )
        if status_code < 400 and vision_request and _responses_vision_was_rejected(response_data):
            try:
                messages_body = proxy_service.adapt_responses_request_to_claude_messages(body)
            except ValueError:
                messages_body = None
            if messages_body is not None:
                fallback_status, fallback_headers, messages_response, fallback_key = await forward_request_with_retry(
                    db=db,
                    method="POST",
                    path="/v1/messages",
                    headers=headers,
                    body=messages_body,
                    user_id=user_id,
                    original_model=original_model,
                    force_providers=_dir_providers if _dir_providers else None,
                    force_key_name=_dir_key,
                )
                if fallback_status < 400:
                    await _record_protocol_capability(
                        db, fallback_key, messages_body.get("model"), "/v1/messages", fallback_status,
                        messages_response, request_profile="vision"
                    )
                    response_data = proxy_service.adapt_claude_messages_response_to_responses(messages_response)
                    return JSONResponse(
                        content=_restore_model_in_response(response_data, original_model),
                        status_code=fallback_status,
                        headers=fallback_headers,
                    )
        return JSONResponse(
            content=_restore_model_in_response(response_data, original_model),
            status_code=status_code,
            headers=response_headers,
        )

    # 不支持或暂时无法确认 Responses 时，保持原有 Chat Completions 转换
    # Gemini v1beta 已明确不支持时，仍复用同一 Key 的 OpenAI 兼容地址。
    try:
        chat_body = proxy_service.adapt_responses_request_to_chat(body)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=f"cpa_{e}") from e

    if is_stream:
        status_code, response_headers, stream_response, _selected_api_key = await forward_stream_with_retry(
            db=db,
            method="POST",
            path="/v1/chat/completions",
            headers=headers,
            body=chat_body,
            request=request,
            user_id=user_id,
            original_model=original_model,
            force_providers=_dir_providers if _dir_providers else None,
            force_key_name=_dir_key,
            skip_gemini=gemini_native_unsupported,
        )
        if status_code >= 400:
            return JSONResponse(content=stream_response, status_code=status_code)
        return StreamingResponse(
            proxy_service.adapt_chat_stream_to_responses(stream_response, original_model or model),
            status_code=status_code,
            media_type="text/event-stream",
            headers=response_headers,
        )
    else:
        status_code, _, response_data, _selected_api_key = await forward_request_with_retry(
            db=db,
            method="POST",
            path="/v1/chat/completions",
            headers=headers,
            body=chat_body,
            user_id=user_id,
            original_model=original_model,
            force_providers=_dir_providers if _dir_providers else None,
            force_key_name=_dir_key,
            skip_gemini=gemini_native_unsupported,
        )
        if status_code >= 400:
            return JSONResponse(content=response_data, status_code=status_code)
        adapted = proxy_service.adapt_chat_response_to_responses(response_data)
        if vision_request and not _responses_vision_was_rejected(adapted):
            await _record_protocol_capability(
                db, _selected_api_key, chat_body.get("model"), "/v1/chat/completions", status_code,
                response_data, request_profile="vision"
            )
        if vision_request and _responses_vision_was_rejected(adapted):
            try:
                messages_body = proxy_service.adapt_responses_request_to_claude_messages(body)
            except ValueError:
                messages_body = None
            if messages_body is not None:
                status_code, _, messages_response, selected_api_key = await forward_request_with_retry(
                    db=db,
                    method="POST",
                    path="/v1/messages",
                    headers=headers,
                    body=messages_body,
                    user_id=user_id,
                    original_model=original_model,
                    force_providers=_dir_providers if _dir_providers else None,
                    force_key_name=_dir_key,
                )
                if status_code < 400:
                    await _record_protocol_capability(
                        db, vision_candidate_key or selected_api_key, messages_body.get("model"), "/v1/messages", status_code,
                        messages_response, request_profile="vision"
                    )
                    adapted = proxy_service.adapt_claude_messages_response_to_responses(messages_response)
        return JSONResponse(content=_restore_model_in_response(adapted, original_model), status_code=status_code)


# ============ Claude 兼容接口 ============


def _is_claude_messages_request(request: Request, body: dict) -> bool:
    """依据 Claude Messages 专属请求头和字段识别根路径协议。"""
    if request.headers.get("anthropic-version"):
        return True
    return any(field in body for field in ("system", "stop_sequences", "anthropic_version"))


def _is_openai_responses_request(body: dict) -> bool:
    """依据 OpenAI Responses 专属字段识别根路径协议。"""
    return any(field in body for field in ("input", "instructions", "previous_response_id", "conversation", "background"))


def _is_safe_responses_vision_request(body: dict) -> bool:
    """仅允许无状态、非流式、无工具的图片请求参与协议自动回退。"""
    if body.get("stream") or body.get("tools"):
        return False
    if any(body.get(field) is not None for field in ("previous_response_id", "conversation", "background")):
        return False
    input_data = body.get("input")
    if not isinstance(input_data, list):
        return False
    for item in input_data:
        if not isinstance(item, dict) or item.get("type") != "message":
            continue
        for block in item.get("content") or []:
            if isinstance(block, dict) and block.get("type") == "input_image":
                return True
    return False


def _responses_vision_was_rejected(response_data: Any) -> bool:
    """判断成功响应是否表明模型没有接收到图片。"""
    if not isinstance(response_data, dict):
        return False
    text_parts = []
    for item in response_data.get("output") or []:
        if not isinstance(item, dict):
            continue
        for block in item.get("content") or []:
            if isinstance(block, dict) and block.get("type") == "output_text":
                text_parts.append(str(block.get("text") or ""))
    text = "\n".join(text_parts).lower()
    markers = (
        "cannot view", "can't view", "unable to view", "cannot see the image",
        "无法查看图片", "无法看到图片", "看不到图片", "没有看到图片", "没有看到任何图片",
        "无法识别图片", "请重新上传",
    )
    if any(marker in text for marker in markers):
        return True
    image_terms = ("图片", "图像", "image")
    missing_terms = ("没有看到", "无法看到", "看不到", "cannot see", "unable to see")
    return any(term in text for term in image_terms) and any(term in text for term in missing_terms)


@router.post("/")
async def root_chat_completions(
    request: Request,
    db: AsyncSession = Depends(get_db),
    auth_info: dict = Depends(verify_api_key),
):
    """根路径兼容入口，按请求体自动分流 OpenAI 或 Claude 协议。"""
    body = await request.json()
    if _is_claude_messages_request(request, body):
        logger.info("[CPA ROOT ROUTE] protocol=claude_messages model=%s", body.get("model"))
        return await claude_messages(request, db, auth_info)
    if _is_openai_responses_request(body):
        logger.info("[CPA ROOT ROUTE] protocol=openai_responses model=%s", body.get("model"))
        return await openai_responses(request, db, auth_info)
    logger.info("[CPA ROOT ROUTE] protocol=openai_chat_completions model=%s", body.get("model"))
    return await openai_chat_completions(request, db, auth_info)


@router.post("/v1/messages/count_tokens")
async def claude_messages_count_tokens(
    request: Request,
    _: dict = Depends(verify_api_key),
):
    """Claude count_tokens 兼容接口，仅本地估算，不访问上游或变更会话绑定。"""
    body = await request.json()
    return {"input_tokens": proxy_service._estimate_claude_compat_input_tokens(body)}


@router.post("/v1/messages")
async def claude_messages(
    request: Request,
    db: AsyncSession = Depends(get_db),
    auth_info: dict = Depends(verify_api_key),
):
    """
    Claude Messages 兼容接口
    POST /v1/messages
    """
    body = await request.json()
    log_proxy_hit("/v1/messages", body, request=request)
    headers = dict(request.headers)

    model = body.get("model")
    if not model:
        raise HTTPException(status_code=400, detail="cpa_缺少 model")

    # 解析 {provider} 指令，权限检查用实际模型名
    _actual_model_for_check, _, _ = _parse_model_directive(model)
    _check_model_permission(auth_info, _actual_model_for_check)
    await _check_user_quota(auth_info, db)

    # 去掉 {provider} 指令前缀，确保 original_model 是干净的模型名
    _clean_model, _dir_providers, _dir_key = _parse_model_directive(body.get("model") or "")
    if _dir_providers or _dir_key:
        body = dict(body)
        body["model"] = _clean_model
    body, original_model, _mapped_providers, _mapped_key = await _apply_model_mapping_async(body, auth_info, db)
    if _mapped_providers or _mapped_key:
        _dir_providers = _mapped_providers
        _dir_key = _mapped_key
    elif body.get("model") != _clean_model and not (_dir_providers or _dir_key):
        _dir_providers = []
        _dir_key = None

    is_stream = body.get("stream", False)
    user_id = auth_info.get("user_id")

    native_providers = await resolve_claude_messages_native_providers(db, body.get("model") or "", _dir_providers or None)
    if not native_providers and _dir_providers:
        native_providers = [provider for provider in _dir_providers if provider in CLAUDE_MESSAGES_NATIVE_PROVIDERS]
    should_convert_to_chat = not bool(native_providers)

    if is_stream:
        if should_convert_to_chat:
            chat_body = proxy_service.adapt_claude_messages_request_to_chat(body)
            status_code, response_headers, stream_response, selected_api_key = await forward_stream_with_retry(
                db=db,
                method="POST",
                path="/v1/chat/completions",
                headers=headers,
                body=chat_body,
                request=request,
                user_id=user_id,
                original_model=original_model,
                force_providers=_dir_providers if _dir_providers else None,
                force_key_name=_dir_key,
            )
            if status_code >= 400:
                return JSONResponse(content=stream_response, status_code=status_code)
            token_compat_provider = getattr(selected_api_key, "provider", None)
            input_tokens_estimate = (
                proxy_service._estimate_claude_compat_input_tokens(body)
                if proxy_service.is_claudecode_token_compat_enabled(token_compat_provider)
                else 0
            )
            return StreamingResponse(
                proxy_service.adapt_chat_stream_to_claude_messages(
                    stream_response,
                    original_model or model,
                    input_tokens_estimate,
                ),
                status_code=status_code,
                media_type="text/event-stream",
                headers=response_headers,
            )

        status_code, response_headers, stream_response, _selected_api_key = await forward_stream_with_retry(
            db=db,
            method="POST",
            path="/v1/messages",
            headers=headers,
            body=body,
            request=request,
            user_id=user_id,
            original_model=original_model,
            force_providers=native_providers,
            force_key_name=_dir_key,
        )
        if status_code >= 400:
            if is_claude_messages_native_unsupported(status_code, stream_response):
                chat_body = proxy_service.adapt_claude_messages_request_to_chat(body)
                status_code, response_headers, stream_response, selected_api_key = await forward_stream_with_retry(
                    db=db,
                    method="POST",
                    path="/v1/chat/completions",
                    headers=headers,
                    body=chat_body,
                    request=request,
                    user_id=user_id,
                    original_model=original_model,
                    force_providers=_dir_providers if _dir_providers else None,
                    force_key_name=_dir_key,
                )
                if status_code < 400:
                    token_compat_provider = getattr(selected_api_key, "provider", None)
                    input_tokens_estimate = (
                        proxy_service._estimate_claude_compat_input_tokens(body)
                        if proxy_service.is_claudecode_token_compat_enabled(token_compat_provider)
                        else 0
                    )
                    return StreamingResponse(
                        proxy_service.adapt_chat_stream_to_claude_messages(
                            stream_response,
                            original_model or model,
                            input_tokens_estimate,
                        ),
                        status_code=status_code,
                        media_type="text/event-stream",
                        headers=response_headers,
                    )
            return JSONResponse(content=stream_response, status_code=status_code)
        return StreamingResponse(
            stream_response,
            status_code=status_code,
            media_type=response_headers.get("content-type", "text/event-stream"),
            headers=response_headers,
        )
    else:
        if should_convert_to_chat:
            chat_body = proxy_service.adapt_claude_messages_request_to_chat(body)
            status_code, _, response_data, _selected_api_key = await forward_request_with_retry(
                db=db,
                method="POST",
                path="/v1/chat/completions",
                headers=headers,
                body=chat_body,
                user_id=user_id,
                original_model=original_model,
                force_providers=_dir_providers if _dir_providers else None,
                force_key_name=_dir_key,
            )
            if status_code < 400:
                response_data = proxy_service.adapt_chat_response_to_claude_message(response_data, original_model or model)
            return JSONResponse(content=_restore_model_in_response(response_data, original_model), status_code=status_code)

        status_code, _, response_data, _selected_api_key = await forward_request_with_retry(
            db=db,
            method="POST",
            path="/v1/messages",
            headers=headers,
            body=body,
            user_id=user_id,
            original_model=original_model,
            force_providers=native_providers,
            force_key_name=_dir_key,
        )
        if status_code >= 400 and is_claude_messages_native_unsupported(status_code, response_data):
            chat_body = proxy_service.adapt_claude_messages_request_to_chat(body)
            status_code, _, response_data, _selected_api_key = await forward_request_with_retry(
                db=db,
                method="POST",
                path="/v1/chat/completions",
                headers=headers,
                body=chat_body,
                user_id=user_id,
                original_model=original_model,
                force_providers=_dir_providers if _dir_providers else None,
                force_key_name=_dir_key,
            )
            if status_code < 400:
                response_data = proxy_service.adapt_chat_response_to_claude_message(response_data, original_model or model)
        return JSONResponse(content=_restore_model_in_response(response_data, original_model), status_code=status_code)


# ============ 通用代理接口 ============

@router.api_route("/proxy/{path:path}", methods=["GET", "POST", "PUT", "DELETE"])
async def generic_proxy(
    path: str,
    request: Request,
    provider: Optional[str] = None,
    db: AsyncSession = Depends(get_db),
    auth_info: dict = Depends(verify_api_key),
):
    """
    通用代理接口
    可以通过 provider 参数指定使用哪个提供商的 Key
    """
    body = None
    if request.method in ["POST", "PUT"]:
        body = await request.json()

    headers = dict(request.headers)

    model = body.get("model") if body else None
    if not model:
        raise HTTPException(status_code=400, detail="cpa_缺少 model")

    _actual_model_for_check, _, _ = _parse_model_directive(model or "")
    _check_model_permission(auth_info, _actual_model_for_check)
    await _check_user_quota(auth_info, db)

    status_code, _, response_data, _selected_api_key = await forward_request_with_retry(
        db=db,
        method=request.method,
        path=f"/{path}",
        headers=headers,
        body=body,
        user_id=auth_info.get("user_id"),
    )
    return JSONResponse(content=response_data, status_code=status_code)
