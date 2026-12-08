r"""OpenAI 實作（Chat Completions，REST）。

執行方式：不能單獨執行（只提供函式／類別給其他程式匯入使用）。
    使用本檔的程式：llm/__init__.py
    測試：.\.venv\Scripts\python.exe -m pytest tests\test_openai_llm.py

- 各工作的模型與推理強度由設定檔 ``[llm.openai.models]``、``[llm.openai.reasoning_effort]`` 指定，不寫死在程式中。
- 以結構化輸出（response_format = json_schema、strict）取得符合 schema 的 JSON。
- 不送 temperature；輸出上限使用 max_completion_tokens（含推理 token）。
"""

from __future__ import annotations

import json
import logging

import httpx
from pydantic import BaseModel, ValidationError

from meeting_scribe.config import get_secret
from meeting_scribe.config_types import AppConfig
from meeting_scribe.json_types import JsonObject, JsonValue
from meeting_scribe.llm.base import LLMClient, LLMError

log = logging.getLogger(__name__)


class ChatUsage(BaseModel):
    """Chat Completions 回應的 ``usage``（token 用量）。"""

    prompt_tokens: int = 0
    completion_tokens: int = 0


class ChatMessage(BaseModel):
    """回應中模型的訊息。"""

    content: str | None = None
    refusal: str | None = None


class ChatChoice(BaseModel):
    """回應 ``choices`` 的一項。"""

    message: ChatMessage = ChatMessage()
    finish_reason: str | None = None


class ChatResponse(BaseModel):
    """Chat Completions 的回應（只列出用到的欄位，其他欄位忽略）。"""

    model: str | None = None
    usage: ChatUsage | None = None
    choices: list[ChatChoice] = []


class OpenAILLM(LLMClient):
    """呼叫 OpenAI Chat Completions API。"""

    name = "openai"

    def __init__(self, cfg: AppConfig, api_key: str | None = None) -> None:
        super().__init__()
        key = api_key or get_secret("openai_api_key")
        if not key:
            raise LLMError("尚未設定 OpenAI API 金鑰：請在「API 金鑰」分頁輸入", fatal=True)
        llm_cfg = cfg.get("llm", {})
        own = llm_cfg.get("openai", {})
        self.key = key
        self.models = {k: str(v) for k, v in (own.get("models") or {}).items()}
        self.efforts = {k: str(v) for k, v in (own.get("reasoning_effort") or {}).items()}
        self.base_url = str(own.get("base_url", "https://api.openai.com/v1")).rstrip("/")
        self.timeout = float(llm_cfg.get("timeout_sec", 600))
        self.retries = int(llm_cfg.get("max_retries", 3))

    def complete_json(self, system: str, user: str, schema: JsonObject, task: str,
                      max_tokens: int = 16000) -> JsonObject:
        """送出一次請求（結構化輸出），回傳符合 schema 的 JSON 物件。"""
        model = self.model_for(task)
        if not model:
            raise LLMError(f"尚未設定「{task}」使用的 OpenAI 模型", fatal=True)
        body: JsonObject = {
            "model": model,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
            "response_format": {
                "type": "json_schema",
                "json_schema": {"name": "result", "schema": schema, "strict": True},
            },
            "max_completion_tokens": max_tokens,
        }
        if self.efforts.get(task):
            body["reasoning_effort"] = self.efforts[task]

        from meeting_scribe.stt.base import SttError, request_with_retry

        def send() -> httpx.Response:
            """送出一次（重試時重新呼叫）。"""
            return httpx.post(f"{self.base_url}/chat/completions", json=body,
                              headers={"Authorization": f"Bearer {self.key}"},
                              timeout=httpx.Timeout(self.timeout, connect=30.0))

        import time

        t0 = time.perf_counter()
        log.debug("OpenAI 呼叫開始：工作=%s 模型=%s reasoning_effort=%s 系統提示 %d 字、內容 %d 字、max_tokens=%d",
                  task, model, self.efforts.get(task, "—"), len(system), len(user), max_tokens)
        try:
            resp = request_with_retry(send, self.retries, what="OpenAI")
        except SttError as exc:
            raise LLMError("無法連線到 OpenAI，請檢查網路", fatal=True) from exc
        if resp.status_code in (401, 403):
            raise LLMError("OpenAI API 金鑰無效或沒有權限", fatal=True)
        if resp.status_code == 404:
            raise LLMError(f"找不到模型「{model}」，請確認「API 金鑰」分頁的模型選擇", fatal=True)
        if resp.status_code == 429:
            raise LLMError("OpenAI 請求過多或額度不足，請稍後再試", fatal=True)
        if resp.status_code >= 400:
            raise LLMError(f"OpenAI 回應錯誤（HTTP {resp.status_code}）：{resp.text[:300]}", fatal=True)

        log.debug("OpenAI 回應：HTTP %d、%.1f 秒", resp.status_code, time.perf_counter() - t0)
        try:
            data = ChatResponse.model_validate_json(resp.content)
        except ValidationError as exc:
            raise LLMError("OpenAI 回應的格式無法辨識") from exc
        from meeting_scribe import usage as usage_log

        used = data.usage or ChatUsage()  # 只要有回應就已計費：先記錄用量，再檢查內容能不能用
        log.info("OpenAI %s：輸入 %s、輸出 %s tokens", data.model or model, used.prompt_tokens, used.completion_tokens)
        usage_log.record_llm("OpenAI", model, task, used.prompt_tokens, used.completion_tokens)
        choice = data.choices[0] if data.choices else ChatChoice()
        if choice.message.refusal:
            raise LLMError("模型拒絕處理這段內容")
        if choice.finish_reason == "length":
            raise LLMError("模型輸出超過長度上限，請調小設定中的批次大小")
        if choice.finish_reason == "content_filter":
            raise LLMError("內容被 OpenAI 的內容過濾擋下")
        try:
            result: JsonValue = json.loads(choice.message.content or "")
        except json.JSONDecodeError as exc:
            raise LLMError("模型回傳的內容不是有效的 JSON") from exc
        if not isinstance(result, dict):
            raise LLMError("模型回傳的 JSON 不是物件")
        return result
