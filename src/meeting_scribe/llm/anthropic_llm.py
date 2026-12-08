r"""Anthropic Claude 實作（官方 SDK）。

執行方式：不能單獨執行（只提供函式／類別給其他程式匯入使用）。
    使用本檔的程式：llm/__init__.py
    測試：很多測試檔都會用到（4 個），請執行全部測試：.\.venv\Scripts\python.exe -m pytest

- 各工作的模型與 effort 由設定檔 ``[llm.anthropic.models]``、``[llm.anthropic.effort]`` 指定，不寫死在程式中。
- 以結構化輸出（output_config.format = json_schema）取得保證可解析的 JSON。
- 啟用伺服器端備援（server-side fallback）：主要模型拒絕回答時，API 會自動改用備援模型完成同一個請求。
- 目前的模型不接受 temperature 等取樣參數，因此不送出。
"""

from __future__ import annotations

import json
import logging
from typing import Literal

import anthropic
from anthropic.types import Message, MessageParam, OutputConfigParam
from anthropic.types.beta import BetaMessage, BetaMessageParam, BetaOutputConfigParam

from meeting_scribe.config import get_secret
from meeting_scribe.config_types import AppConfig
from meeting_scribe.json_types import JsonObject, JsonValue
from meeting_scribe.llm.base import LLMClient, LLMError

log = logging.getLogger(__name__)

FALLBACK_BETA = "server-side-fallback-2026-07-01"

#: 推理強度（SDK 只接受這幾個值）
Effort = Literal["low", "medium", "high", "xhigh", "max"]


def _effort(value: str | None) -> Effort | None:
    """設定檔的文字 → SDK 接受的推理強度；不認得的值當作沒設定（使用模型預設）。"""
    match value:
        case "low" | "medium" | "high" | "xhigh" | "max":
            return value
    return None


class AnthropicLLM(LLMClient):
    """呼叫 Anthropic Messages API。"""

    name = "anthropic"

    def __init__(self, cfg: AppConfig, api_key: str | None = None) -> None:
        super().__init__()
        key = api_key or get_secret("anthropic_api_key")
        if not key:
            raise LLMError("尚未設定 Anthropic API 金鑰：請在「API 金鑰」分頁輸入", fatal=True)
        llm_cfg = cfg.get("llm", {})
        own = llm_cfg.get("anthropic", {})
        self.models = {k: str(v) for k, v in (own.get("models") or {}).items()}
        self.efforts = {k: str(v) for k, v in (own.get("effort") or {}).items()}
        self.use_fallbacks = bool(own.get("server_side_fallback", True))
        self.client = anthropic.Anthropic(
            api_key=key,
            max_retries=int(llm_cfg.get("max_retries", 3)),
            timeout=float(llm_cfg.get("timeout_sec", 600)),
        )

    def complete_json(self, system: str, user: str, schema: JsonObject, task: str,
                      max_tokens: int = 16000) -> JsonObject:
        """送出一次請求（結構化輸出），回傳符合 schema 的 JSON 物件。"""
        model = self.model_for(task)
        if not model:
            raise LLMError(f"尚未設定「{task}」使用的 Anthropic 模型", fatal=True)
        effort = _effort(self.efforts.get(task))
        json_schema = dict[str, object](schema)
        import time

        t0 = time.perf_counter()
        log.debug("Anthropic 呼叫開始：工作=%s 模型=%s effort=%s 系統提示 %d 字、內容 %d 字、max_tokens=%d、備援=%s",
                  task, model, self.efforts.get(task, "—"), len(system), len(user), max_tokens, self.use_fallbacks)
        response: Message | BetaMessage
        try:
            stream = max_tokens > 16000  # 輸出很長時用串流，避免 HTTP 逾時
            if self.use_fallbacks:  # 伺服器端備援要用 beta 版 API（參數型別是 Beta 開頭的）
                beta_messages: list[BetaMessageParam] = [{"role": "user", "content": user}]
                beta_config: BetaOutputConfigParam = {"format": {"type": "json_schema", "schema": json_schema}}
                if effort:
                    beta_config["effort"] = effort
                if stream:
                    with self.client.beta.messages.stream(
                        betas=[FALLBACK_BETA], fallbacks="default", model=model, max_tokens=max_tokens,
                        system=system, messages=beta_messages, output_config=beta_config,
                    ) as beta_stream:
                        response = beta_stream.get_final_message()
                else:
                    response = self.client.beta.messages.create(
                        betas=[FALLBACK_BETA], fallbacks="default", model=model, max_tokens=max_tokens,
                        system=system, messages=beta_messages, output_config=beta_config,
                    )
            else:
                messages: list[MessageParam] = [{"role": "user", "content": user}]
                config: OutputConfigParam = {"format": {"type": "json_schema", "schema": json_schema}}
                if effort:
                    config["effort"] = effort
                if stream:
                    with self.client.messages.stream(
                        model=model, max_tokens=max_tokens, system=system, messages=messages, output_config=config,
                    ) as plain_stream:
                        response = plain_stream.get_final_message()
                else:
                    response = self.client.messages.create(
                        model=model, max_tokens=max_tokens, system=system, messages=messages, output_config=config,
                    )
        except anthropic.AuthenticationError as exc:
            raise LLMError("Anthropic API 金鑰無效", fatal=True) from exc
        except anthropic.PermissionDeniedError as exc:
            raise LLMError(f"Anthropic API 金鑰沒有權限：{exc.message}", fatal=True) from exc
        except anthropic.NotFoundError as exc:
            raise LLMError(f"找不到模型「{model}」，請確認「API 金鑰」分頁的模型選擇", fatal=True) from exc
        except anthropic.RateLimitError as exc:
            raise LLMError("Anthropic 請求過多或額度不足，請稍後再試", fatal=True) from exc
        except anthropic.BadRequestError as exc:
            raise LLMError(f"Anthropic 請求格式錯誤：{exc.message}", fatal=True) from exc
        except anthropic.APIStatusError as exc:
            raise LLMError(f"Anthropic 服務錯誤（HTTP {exc.status_code}）", fatal=True) from exc
        except anthropic.APIConnectionError as exc:
            raise LLMError("無法連線到 Anthropic，請檢查網路", fatal=True) from exc

        log.debug("Anthropic 呼叫完成：工作=%s 實際模型=%s %.1f 秒 stop_reason=%s", task, response.model,
                  time.perf_counter() - t0, response.stop_reason)
        self._record(response, task)  # 只要有回應就已計費：先記錄用量，再檢查內容能不能用
        if response.stop_reason == "refusal":
            category = getattr(getattr(response, "stop_details", None), "category", None)
            raise LLMError(f"模型拒絕處理這段內容（{category or '未說明原因'}）")
        if response.stop_reason == "max_tokens":
            raise LLMError("模型輸出超過長度上限，請調小設定中的批次大小")
        text = next((b.text for b in response.content if b.type == "text"), "")
        try:
            data: JsonValue = json.loads(text)
        except json.JSONDecodeError as exc:
            raise LLMError("模型回傳的內容不是有效的 JSON") from exc
        if not isinstance(data, dict):
            raise LLMError("模型回傳的 JSON 不是物件")
        return data

    @staticmethod
    def _record(response: Message | BetaMessage, task: str) -> None:
        """記錄用量（快取讀寫的 token 也算入輸入，費用估算偏保守）。"""
        from meeting_scribe import usage as usage_log

        u = response.usage
        tokens_in = sum(int(getattr(u, k, 0) or 0) for k in
                        ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens"))
        tokens_out = int(getattr(u, "output_tokens", 0) or 0)
        log.info("Anthropic %s：輸入 %s、輸出 %s tokens", response.model, tokens_in, tokens_out)
        usage_log.record_llm("Anthropic", str(response.model), task, tokens_in, tokens_out)
