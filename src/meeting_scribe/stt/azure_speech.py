r"""Azure AI Speech 快速轉錄（Fast Transcription）引擎。

執行方式：不能單獨執行（只提供函式／類別給其他程式匯入使用）。
    使用本檔的程式：stt/__init__.py
    測試：.\.venv\Scripts\python.exe -m pytest tests\test_benchmark.py tests\test_stt_engines.py

API：POST {endpoint}/speechtotext/transcriptions:transcribe?api-version=...
以 multipart/form-data 上傳 ``audio`` 與 ``definition``（JSON）。
長度或大小超過設定上限時自動切段，並以重疊區域串接講者（SPEC 5.2）。
"""

from __future__ import annotations

import json
import logging
import tempfile
import time
from pathlib import Path

import httpx
from pydantic import BaseModel

from meeting_scribe.audio.preprocess import probe_duration
from meeting_scribe.config import get_secret
from meeting_scribe.config_types import AzureConfig, SttConfig
from meeting_scribe.json_types import JsonObject, JsonValue, as_object
from meeting_scribe.models import RawSegment, SttResult
from meeting_scribe.stt.base import (
    ProgressCallback,
    SttEngine,
    SttError,
    raise_for_status,
    renumber_speakers,
    request_with_retry,
)

log = logging.getLogger(__name__)


class AzurePhrase(BaseModel):
    """快速轉錄回應 ``phrases`` 的一項（只列出用到的欄位，其他欄位忽略）。"""

    text: str | None = None
    offsetMilliseconds: float = 0
    durationMilliseconds: float = 0
    speaker: int | str = 0
    confidence: float | None = None
    locale: str | None = None


class AzureResponse(BaseModel):
    """快速轉錄的回應。"""

    phrases: list[AzurePhrase] = []


def parse_azure_response(data: JsonObject) -> list[RawSegment]:
    """把快速轉錄的回應轉成片段清單（時間為該次請求的相對時間）。

    先用 AzureResponse 檢查結構（相當於 Rust 的 serde 反序列化），欄位型別不對時丟出 ValidationError。
    """
    segments: list[RawSegment] = []
    for phrase in AzureResponse.model_validate(data).phrases:
        text = (phrase.text or "").strip()
        if not text:
            continue
        start = phrase.offsetMilliseconds / 1000.0
        dur = phrase.durationMilliseconds / 1000.0
        segments.append(
            RawSegment(
                start=round(start, 2),
                end=round(start + dur, 2),
                speaker=str(phrase.speaker),
                text=text,
                confidence=phrase.confidence,
                lang=phrase.locale,
            )
        )
    return segments


class AzureSpeechEngine(SttEngine[AzureConfig]):
    """Azure AI Speech（zh-TW、語者辨識、詞彙清單）。"""

    name = "azure"
    display_name = "Azure AI Speech 快速轉錄"

    def _section(self, stt: SttConfig) -> AzureConfig:
        """``[stt.azure]``。"""
        return stt.get("azure", {})

    def version(self) -> str:
        """引擎名稱與 API 版本。"""
        return f"Azure AI Speech Fast Transcription（api-version {self.engine_cfg.get('api_version', '')}）"

    def _url(self) -> str:
        """快速轉錄的網址：有 endpoint 就用 endpoint，否則依 region 組成。"""
        endpoint = (self.engine_cfg.get("endpoint") or "").rstrip("/")
        region = self.engine_cfg.get("region") or ""
        if not endpoint:
            if not region:
                raise SttError("尚未設定 Azure 區域：請在設定檔 [stt.azure] 填寫 region 或 endpoint")
            endpoint = f"https://{region}.api.cognitive.microsoft.com"
        return f"{endpoint}/speechtotext/transcriptions:transcribe"

    def _definition(self, locales: list[str], phrases: list[str], num_speakers: int | None) -> JsonObject:
        """送給 Azure 的 definition（語言、語者辨識、詞彙清單）。"""
        definition: JsonObject = {
            "locales": list[JsonValue](locales),
            "profanityFilterMode": "None",
            "diarization": {
                "enabled": True,
                "maxSpeakers": int(num_speakers or self.engine_cfg.get("max_speakers", 15)),
            },
        }
        if phrases and self.engine_cfg.get("send_phrase_list", True):
            definition["phraseList"] = {"phrases": list[JsonValue](phrases[: int(self.engine_cfg.get("max_phrases", 500))])}
        return definition

    def _transcribe_file(self, path: Path, key: str, definition: JsonObject) -> tuple[list[RawSegment], JsonObject]:
        """送出一個檔案並解析回應。"""
        url = self._url()
        timeout = self._http_timeout()

        def send() -> httpx.Response:
            with open(path, "rb") as fh:
                return httpx.post(
                    url,
                    params={"api-version": self.engine_cfg.get("api_version", "2024-11-15")},
                    headers={"Ocp-Apim-Subscription-Key": key},
                    files={
                        "audio": (path.name, fh, "application/octet-stream"),
                        "definition": (None, json.dumps(definition, ensure_ascii=False), "application/json"),
                    },
                    timeout=httpx.Timeout(timeout, connect=30.0),
                )

        resp = request_with_retry(send, self._retries(), what="Azure Speech")
        raise_for_status(resp, "Azure Speech")
        data = as_object(resp.json())
        return parse_azure_response(data), data

    def transcribe(
        self,
        audio_path: Path,
        locales: list[str],
        phrases: list[str],
        num_speakers: int | None = None,
        progress: ProgressCallback | None = None,
        work_dir: Path | None = None,
    ) -> SttResult:
        key = get_secret("azure_speech_key")
        if not key:
            raise SttError("尚未設定 Azure Speech 金鑰：請執行 python -m meeting_scribe set-key azure_speech_key")
        report = self._progress(progress)
        t0 = time.perf_counter()
        duration = probe_duration(audio_path, self.ffmpeg)
        size_mb = audio_path.stat().st_size / 1024 / 1024
        too_long = duration > float(self.engine_cfg.get("max_duration_sec", 7200))
        too_big = size_mb > float(self.engine_cfg.get("max_file_mb", 300))
        chunk_sec = float(self.engine_cfg.get("chunk_sec", 3600)) if (too_long or too_big) else duration + 1
        definition = self._definition(locales, phrases, num_speakers)
        log.info("Azure 開始：長度 %.0f 秒、%.1f MB、語言 %s", duration, size_mb, ",".join(locales))

        with tempfile.TemporaryDirectory(dir=work_dir) as tmp:
            segs, raws = self._run_chunked(
                audio_path, duration, chunk_sec, float(self.engine_cfg.get("overlap_sec", 30)),
                Path(tmp), ".flac", lambda p: self._transcribe_file(p, key, definition), report,
                checkpoint_dir=work_dir,
            )
        return SttResult(
            engine=self.name,
            engine_version=self.version(),
            audio_duration=duration,
            elapsed_sec=time.perf_counter() - t0,
            locales=locales,
            segments=renumber_speakers(segs),
            raw_responses=raws,
        )
