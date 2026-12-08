r"""文字整理處理（LLM）服務：以設定 ``[llm] provider`` 選擇 Anthropic 或 OpenAI。

執行方式：不能單獨執行。這是「llm」套件的開頭檔，其他程式匯入這個套件時會自動執行本檔。
    使用本檔的程式：gui/main_window.py、tasks.py
    測試：很多測試檔都會用到（4 個），請執行全部測試：.\.venv\Scripts\python.exe -m pytest
"""

from __future__ import annotations

from meeting_scribe.config_types import AppConfig
from meeting_scribe.llm.base import LLMClient, LLMError

#: 服務代碼 → （顯示名稱, 金鑰名稱）
LLM_PROVIDERS: dict[str, tuple[str, str]] = {
    "anthropic": ("Anthropic Claude", "anthropic_api_key"),
    "openai": ("OpenAI", "openai_api_key"),
}


def provider_of(cfg: AppConfig) -> str:
    """目前選用的文字整理服務代碼。"""
    provider = str(cfg.get("llm", {}).get("provider", "anthropic"))
    return provider if provider in LLM_PROVIDERS else "anthropic"


def create_llm(cfg: AppConfig) -> LLMClient:
    """依設定建立文字整理服務的用戶端。"""
    if provider_of(cfg) == "openai":
        from meeting_scribe.llm.openai_llm import OpenAILLM

        return OpenAILLM(cfg)
    from meeting_scribe.llm.anthropic_llm import AnthropicLLM

    return AnthropicLLM(cfg)


__all__ = ["LLM_PROVIDERS", "LLMClient", "LLMError", "create_llm", "provider_of"]
