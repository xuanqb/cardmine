"""OpenAI 兼容的 Chat / Embedding 客户端，带指数退避重试。"""

import asyncio
import json
import logging
import time
import urllib.error
import urllib.request

import httpx

logger = logging.getLogger(__name__)


class AIError(Exception):
    pass


THINKING_PARAM_MODES = (
    "chat_template_kwargs",
    "reasoning_effort_none",
    "thinking_disabled",
    "none",
)
_JSON_MODE_HINTS = ("response_format", "json_object", "json mode")
_THINKING_HINTS = (
    "chat_template_kwargs",
    "enable_thinking",
    "reasoning_effort",
    "thinking",
)


def _field_unsupported(exc: AIError, hints: tuple[str, ...]) -> bool:
    """供应商不认识某个字段时会以 400/422 拒绝，识别后降级重试。"""
    message = str(exc).lower()
    if "http 400" not in message and "http 422" not in message:
        return False
    return any(hint in message for hint in hints)


def parse_json(text: str) -> dict:
    """解析模型输出，容忍 ```json 围栏与前后多余文本。"""
    text = (text or "").strip()
    if text.startswith("```"):
        text = text.split("\n", 1)[-1]
        if text.rstrip().endswith("```"):
            text = text.rstrip()[:-3]
    start = text.find("{")
    end = text.rfind("}")
    if start == -1 or end == -1 or end <= start:
        raise AIError("模型未返回 JSON 对象")
    try:
        return json.loads(text[start : end + 1])
    except json.JSONDecodeError as exc:
        raise AIError(f"模型 JSON 解析失败: {exc}") from exc


def _extract_reasoning_tokens(usage: dict) -> int | None:
    if not isinstance(usage, dict):
        return None
    details = usage.get("completion_tokens_details")
    if isinstance(details, dict) and isinstance(details.get("reasoning_tokens"), int):
        return details["reasoning_tokens"]
    if isinstance(usage.get("reasoning_tokens"), int):
        return usage["reasoning_tokens"]
    return None


def _format_mode_name(fmt: dict | None) -> str:
    if not fmt:
        return "none"
    return str(fmt.get("type") or "unknown")


class AIClient:
    def __init__(
        self,
        base_url: str,
        api_key: str,
        chat_model: str,
        embedding_model: str = "",
        embedding_base_url: str = "",
        embedding_api_key: str = "",
        reasoning_effort: str = "",
        disable_thinking: bool = False,
        thinking_param_mode: str = "chat_template_kwargs",
    ):
        self.base_url = (base_url or "").rstrip("/")
        self.api_key = api_key or ""
        self.chat_model = chat_model or ""
        self.embedding_model = embedding_model or ""
        self.embedding_base_url = (embedding_base_url or self.base_url).rstrip("/")
        self.embedding_api_key = embedding_api_key or self.api_key
        self.reasoning_effort = (reasoning_effort or "").strip()
        # chat_json 的约束级别：2=json_schema，1=json_object，0=不约束；不支持时自动降级
        self.json_level = 2
        # 结构化输出关闭思考：推理模型的思考会耗尽输出预算，导致 content 为空
        self.disable_thinking = disable_thinking
        mode = (thinking_param_mode or "chat_template_kwargs").strip()
        self.thinking_param_mode = (
            mode if mode in THINKING_PARAM_MODES else "chat_template_kwargs"
        )
        self.thinking_supported = True
        self.usage = {
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "total_tokens": 0,
        }

    def _record_usage(self, data: dict) -> None:
        usage = data.get("usage") or {}
        for key in self.usage:
            value = usage.get(key)
            if isinstance(value, int):
                self.usage[key] += value

    @property
    def configured(self) -> bool:
        return bool(self.base_url and self.chat_model)

    @property
    def embeddings_configured(self) -> bool:
        return bool(self.embedding_base_url and self.embedding_model)

    def _get(
        self,
        path: str,
        timeout: int = 30,
        base_url: str | None = None,
        api_key: str | None = None,
    ):
        headers = {}
        token = self.api_key if api_key is None else api_key
        if token:
            headers["Authorization"] = f"Bearer {token}"
        request = urllib.request.Request(
            f"{(base_url or self.base_url)}{path}",
            headers=headers,
            method="GET",
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return json.load(response)
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", "replace")
            raise AIError(f"AI 服务返回 HTTP {exc.code}: {body[:300]}") from exc
        except urllib.error.URLError as exc:
            raise AIError(f"无法连接 AI 服务: {exc.reason}") from exc
        except TimeoutError as exc:
            raise AIError("AI 服务响应超时") from exc
        except json.JSONDecodeError as exc:
            raise AIError("AI 服务返回了非 JSON 响应") from exc

    def list_models(self, timeout: int = 30) -> list[dict]:
        """调用 OpenAI 兼容的 GET /models，返回去重排序后的模型列表。"""
        data = self._get("/models", timeout=timeout)
        raw_items = data.get("data") if isinstance(data, dict) else None
        if not isinstance(raw_items, list):
            raise AIError("AI 服务 /models 响应缺少 data 列表")
        seen: set[str] = set()
        models: list[dict] = []
        for item in raw_items:
            if not isinstance(item, dict):
                continue
            model_id = str(item.get("id") or "").strip()
            if not model_id or model_id in seen:
                continue
            seen.add(model_id)
            models.append(
                {
                    "id": model_id,
                    "owned_by": str(item.get("owned_by") or "").strip(),
                }
            )
        models.sort(key=lambda item: item["id"].lower())
        return models

    def _post(
        self,
        path: str,
        payload: dict,
        timeout: int = 180,
        base_url: str | None = None,
        api_key: str | None = None,
    ):
        headers = {"Content-Type": "application/json"}
        token = self.api_key if api_key is None else api_key
        if token:
            headers["Authorization"] = f"Bearer {token}"
        request = urllib.request.Request(
            f"{(base_url or self.base_url)}{path}",
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return json.load(response)
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", "replace")
            raise AIError(f"AI 服务返回 HTTP {exc.code}: {body[:300]}") from exc
        except urllib.error.URLError as exc:
            raise AIError(f"无法连接 AI 服务: {exc.reason}") from exc
        except TimeoutError as exc:
            raise AIError("AI 服务响应超时") from exc
        except json.JSONDecodeError as exc:
            raise AIError("AI 服务返回了非 JSON 响应") from exc

    def _apply_thinking_param(self, payload: dict) -> None:
        payload.pop("chat_template_kwargs", None)
        payload.pop("reasoning_effort", None)
        payload.pop("thinking", None)
        if not (
            self.disable_thinking
            and self.thinking_supported
            and self.thinking_param_mode != "none"
        ):
            return
        if self.thinking_param_mode == "chat_template_kwargs":
            payload["chat_template_kwargs"] = {"enable_thinking": False}
        elif self.thinking_param_mode == "reasoning_effort_none":
            payload["reasoning_effort"] = "none"
        elif self.thinking_param_mode == "thinking_disabled":
            payload["thinking"] = {"type": "disabled"}

    def _has_thinking_param(self, payload: dict) -> bool:
        return any(
            key in payload
            for key in ("chat_template_kwargs", "reasoning_effort", "thinking")
        )

    def _log_chat_diag(
        self,
        level: int,
        *,
        finish_reason: str | None,
        max_tokens: int | None,
        fmt_mode: str,
        elapsed_ms: int,
        usage: dict,
        reasoning_len: int,
        content_len: int,
        note: str = "",
    ) -> None:
        reasoning_tokens = _extract_reasoning_tokens(usage)
        logger.log(
            level,
            "AI chat_json%s: model=%s finish_reason=%s max_tokens=%s "
            "response_format=%s elapsed_ms=%d prompt_tokens=%s "
            "completion_tokens=%s reasoning_tokens=%s reasoning_len=%d content_len=%d",
            f" ({note})" if note else "",
            self.chat_model,
            finish_reason,
            max_tokens,
            fmt_mode,
            elapsed_ms,
            usage.get("prompt_tokens"),
            usage.get("completion_tokens"),
            reasoning_tokens,
            reasoning_len,
            content_len,
        )
        if (
            self.disable_thinking
            and self.thinking_param_mode != "none"
            and (reasoning_len > 0 or (reasoning_tokens or 0) > 0)
        ):
            logger.warning(
                "已启用关闭思考（mode=%s），但模型 %s 仍产生思考内容"
                "（reasoning_len=%d, reasoning_tokens=%s），网关可能未识别该字段",
                self.thinking_param_mode,
                self.chat_model,
                reasoning_len,
                reasoning_tokens,
            )

    def chat_json(
        self,
        system: str,
        user: str,
        retries: int = 3,
        schema: dict | None = None,
        schema_name: str = "result",
        timeout: int = 180,
        max_tokens: int | None = None,
    ) -> dict:
        payload = {
            "model": self.chat_model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "temperature": 0.1,
        }
        if max_tokens is not None:
            payload["max_tokens"] = max_tokens
        last: Exception | None = None
        attempt = 0
        while attempt < retries:
            fmt = self._response_format(schema, schema_name)
            fmt_mode = _format_mode_name(fmt)
            used_schema = bool(fmt and fmt.get("type") == "json_schema")
            if fmt:
                payload["response_format"] = fmt
            else:
                payload.pop("response_format", None)
            self._apply_thinking_param(payload)
            started = time.monotonic()
            try:
                data = self._post("/chat/completions", payload, timeout=timeout)
                elapsed_ms = int((time.monotonic() - started) * 1000)
                self._record_usage(data)
                choice = data["choices"][0]
                message = choice.get("message") or {}
                finish_reason = choice.get("finish_reason")
                usage = data.get("usage") or {}
                reasoning_text = (
                    message.get("reasoning_content")
                    or message.get("reasoning")
                    or ""
                )
                reasoning_len = len(reasoning_text) if isinstance(reasoning_text, str) else 0
                content = (message.get("content") or "").strip()
                if not content:
                    self._log_chat_diag(
                        logging.WARNING,
                        finish_reason=finish_reason,
                        max_tokens=max_tokens,
                        fmt_mode=fmt_mode,
                        elapsed_ms=elapsed_ms,
                        usage=usage,
                        reasoning_len=reasoning_len,
                        content_len=0,
                        note="空内容",
                    )
                    if finish_reason == "length":
                        raise AIError(
                            "模型返回空内容"
                            f"（finish_reason=length，max_tokens={max_tokens}，"
                            f"reasoning_tokens={_extract_reasoning_tokens(usage)}，"
                            "推理模型的思考可能已耗尽输出预算）"
                        )
                    # 有些网关收到 response_format 不报错，直接返回空内容
                    if payload.get("response_format"):
                        self._degrade_json_mode(used_schema)
                        continue
                    raise AIError(
                        "模型返回空内容"
                        f"（finish_reason={finish_reason}，"
                        "推理模型的思考可能已耗尽输出预算）"
                    )
                self._log_chat_diag(
                    logging.DEBUG,
                    finish_reason=finish_reason,
                    max_tokens=max_tokens,
                    fmt_mode=fmt_mode,
                    elapsed_ms=elapsed_ms,
                    usage=usage,
                    reasoning_len=reasoning_len,
                    content_len=len(content),
                )
                return parse_json(content)
            except AIError as exc:
                elapsed_ms = int((time.monotonic() - started) * 1000)
                if "模型返回空内容（finish_reason=length" in str(exc):
                    raise
                if payload.get("response_format") and _field_unsupported(
                    exc, _JSON_MODE_HINTS
                ):
                    self._degrade_json_mode(used_schema)
                    continue
                if self._has_thinking_param(payload) and _field_unsupported(
                    exc, _THINKING_HINTS
                ):
                    self.thinking_supported = False
                    continue
                logger.warning(
                    "AI chat_json 失败: model=%s response_format=%s max_tokens=%s "
                    "elapsed_ms=%d attempt=%d/%d error=%s",
                    self.chat_model,
                    fmt_mode,
                    max_tokens,
                    elapsed_ms,
                    attempt + 1,
                    retries,
                    exc,
                )
                last = exc
            except (KeyError, IndexError, TypeError) as exc:
                elapsed_ms = int((time.monotonic() - started) * 1000)
                logger.warning(
                    "AI chat_json 响应结构异常: model=%s response_format=%s "
                    "elapsed_ms=%d attempt=%d/%d error=%s",
                    self.chat_model,
                    fmt_mode,
                    elapsed_ms,
                    attempt + 1,
                    retries,
                    exc,
                )
                last = exc
            attempt += 1
            if attempt < retries:
                time.sleep(2 ** (attempt - 1))
        raise AIError(f"AI 调用失败（重试 {retries} 次）: {last}")

    def _response_format(self, schema: dict | None, schema_name: str) -> dict | None:
        """按当前严格级别构造 response_format：2=json_schema，1=json_object，0=不带。"""
        if self.json_level >= 2 and schema:
            return {
                "type": "json_schema",
                "json_schema": {
                    "name": schema_name,
                    "strict": True,
                    "schema": schema,
                },
            }
        if self.json_level >= 1:
            return {"type": "json_object"}
        return None

    def _degrade_json_mode(self, used_schema: bool) -> None:
        """供应商不支持当前约束时降一级：json_schema → json_object → 不约束。"""
        self.json_level = 1 if used_schema and self.json_level >= 2 else 0

    def _text_payload(self, system: str, user: str, temperature: float) -> dict:
        payload = {
            "model": self.chat_model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "temperature": temperature,
        }
        if self.reasoning_effort:
            payload["reasoning_effort"] = self.reasoning_effort
        return payload

    def chat_text(
        self, system: str, user: str, retries: int = 3, temperature: float = 0.3
    ) -> str:
        payload = self._text_payload(system, user, temperature)
        last: Exception | None = None
        for attempt in range(retries):
            try:
                data = self._post("/chat/completions", payload)
                self._record_usage(data)
                content = data["choices"][0]["message"]["content"]
                if not (content or "").strip():
                    raise AIError("模型返回空内容")
                return content
            except (AIError, KeyError, IndexError, TypeError) as exc:
                last = exc
                if attempt + 1 < retries:
                    time.sleep(2**attempt)
        raise AIError(f"AI 调用失败（重试 {retries} 次）: {last}")

    async def chat_text_async(
        self, system: str, user: str, retries: int = 3, temperature: float = 0.3
    ) -> str:
        """异步版本，任务被取消时立即中断在途 HTTP 请求。"""
        payload = self._text_payload(system, user, temperature)
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"

        last: Exception | None = None
        async with httpx.AsyncClient(timeout=180) as http:
            for attempt in range(retries):
                try:
                    response = await http.post(
                        f"{self.base_url}/chat/completions",
                        json=payload,
                        headers=headers,
                    )
                    response.raise_for_status()
                    data = response.json()
                    self._record_usage(data)
                    content = data["choices"][0]["message"]["content"]
                    if not (content or "").strip():
                        raise AIError("模型返回空内容")
                    return content
                except httpx.HTTPStatusError as exc:
                    body = exc.response.text[:300]
                    last = AIError(
                        f"AI 服务返回 HTTP {exc.response.status_code}: {body}"
                    )
                except httpx.TimeoutException:
                    last = AIError("AI 服务响应超时")
                except httpx.HTTPError as exc:
                    last = AIError(f"无法连接 AI 服务: {exc}")
                except (AIError, KeyError, IndexError, TypeError, ValueError) as exc:
                    last = exc
                if attempt + 1 < retries:
                    await asyncio.sleep(2**attempt)
        raise AIError(f"AI 调用失败（重试 {retries} 次）: {last}")

    async def chat_text_stream(self, messages: list[dict], temperature: float = 0.3):
        """流式返回文本增量；调用方取消时 httpx 请求随生成器一起中断。"""
        payload = {
            "model": self.chat_model,
            "messages": messages,
            "temperature": temperature,
            "stream": True,
        }
        if self.reasoning_effort:
            payload["reasoning_effort"] = self.reasoning_effort
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"

        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(300)) as http:
                async with http.stream(
                    "POST",
                    f"{self.base_url}/chat/completions",
                    json=payload,
                    headers=headers,
                ) as response:
                    if response.status_code >= 400:
                        body = (await response.aread()).decode("utf-8", "replace")
                        raise AIError(
                            f"AI 服务返回 HTTP {response.status_code}: {body[:300]}"
                        )
                    async for line in response.aiter_lines():
                        line = line.strip()
                        if not line.startswith("data:"):
                            continue
                        data = line[5:].strip()
                        if data == "[DONE]":
                            break
                        try:
                            chunk = json.loads(data)
                        except json.JSONDecodeError:
                            continue
                        if chunk.get("usage"):
                            self._record_usage(chunk)
                        choices = chunk.get("choices") or []
                        if not choices:
                            continue
                        text = (choices[0].get("delta") or {}).get("content")
                        if text:
                            yield text
        except httpx.TimeoutException as exc:
            raise AIError("AI 服务响应超时") from exc
        except httpx.HTTPError as exc:
            raise AIError(f"无法连接 AI 服务: {exc}") from exc

    def embed(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []
        data = self._post(
            "/embeddings",
            {"model": self.embedding_model, "input": texts},
            base_url=self.embedding_base_url,
            api_key=self.embedding_api_key,
        )
        items = sorted(data.get("data") or [], key=lambda item: item.get("index", 0))
        vectors = [item.get("embedding") for item in items]
        if len(vectors) != len(texts) or any(vector is None for vector in vectors):
            raise AIError("Embedding 返回数量与请求不一致")
        return vectors
