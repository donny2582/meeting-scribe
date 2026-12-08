r"""Soniox 非同步（檔案）語音轉文字引擎。

執行方式：不能單獨執行（只提供函式／類別給其他程式匯入使用）。
    使用本檔的程式：stt/__init__.py
    測試：.\.venv\Scripts\python.exe -m pytest tests\test_review_fixes.py tests\test_soniox.py

流程（REST，``https://api.soniox.com/v1``，``Authorization: Bearer``）：
1. ``POST /files`` 上傳音訊（multipart 欄位 ``file``）→ file_id
2. ``POST /transcriptions`` 建立轉錄（model、file_id、language_hints、語者辨識、語言辨識、context）
3. ``GET /transcriptions/{id}`` 輪詢狀態：queued → processing → completed／error
4. ``GET /transcriptions/{id}/transcript`` 取得逐字（token）結果
5. 刪除轉錄與檔案（不在 Soniox 保留資料；未刪除者 30 天後自動刪除）

單檔上限 300 分鐘，一般會議不需切段，講者代號全場一致。
Soniox 的中文只有 ``zh``，輸出不保證是臺灣繁體，因此中文片段一律先以 OpenCC 轉成臺灣繁體，
並標記 ``needs_zh_tw_localization``，讓第 1 階段的 LLM 先做臺灣在地化校潤。
"""

from __future__ import annotations

import logging
import re
import tempfile
import time
from collections.abc import Sequence
from pathlib import Path

import httpx
from pydantic import BaseModel, TypeAdapter

from meeting_scribe.audio.preprocess import probe_duration
from meeting_scribe.config import get_secret
from meeting_scribe.config_types import SonioxConfig, SttConfig
from meeting_scribe.json_types import JsonObject, JsonValue, as_object
from meeting_scribe.models import RawSegment, SttResult
from meeting_scribe.postprocess.zh_tw import CONVERSION, to_zh_tw
from meeting_scribe.stt.base import (
    ProgressCallback,
    SttEngine,
    SttError,
    raise_for_status,
    renumber_speakers,
    request_with_retry,
)

log = logging.getLogger(__name__)

_SENTENCE_END = re.compile(r"[。！？!?.]\s*$")


class _JobFailed(SttError):
    """Soniox 伺服器回報這個轉錄工作失敗（無法續跑）。"""


class _JobGone(SttError):
    """Soniox 伺服器上已經沒有這個轉錄工作（HTTP 404，例如超過保存期限被刪除），需要重新送出。"""


class SonioxToken(BaseModel):
    """Soniox 逐字結果的一個 token（只列出用到的欄位，其他欄位忽略）。"""

    text: str = ""
    start_ms: float
    end_ms: float
    speaker: str | int | None = None
    language: str | None = None
    confidence: float | None = None
    is_audio_event: bool | None = None
    translation_status: str | None = None

    def speaker_code(self) -> str:
        """講者代號；沒有時當作 "0"。"""
        return str(self.speaker or "0")


class SonioxJob(BaseModel):
    """已送出的 Soniox 工作（``soniox_job_*.json``），下次執行時先查它是否已完成。"""

    file_id: str | None = None
    transcription_id: str


_TOKENS = TypeAdapter(list[SonioxToken])


def tokens_to_segments(
    tokens: Sequence[JsonValue], max_gap_sec: float = 1.0, soft_max_sec: float = 15.0
) -> list[RawSegment]:
    """把 Soniox 的逐字 token 組成片段。

    tokens 是 API 回應的原始 JSON，先檢查成 SonioxToken（相當於 Rust 的 serde 反序列化）。
    換講者、換語言、停頓超過 max_gap_sec 時分段；片段超過 soft_max_sec 後遇到句尾標點也分段。
    token 文字直接串接（英文單字開頭的 token 本身帶空白）。
    """
    segments: list[RawSegment] = []
    cur: list[SonioxToken] = []

    def flush() -> None:
        """把目前累積的 token 組成一個片段。"""
        if not cur:
            return
        text = "".join(t.text for t in cur).strip()
        if text:
            langs = [t.language for t in cur if t.language]
            confs = [t.confidence for t in cur if t.confidence is not None]
            segments.append(RawSegment(
                start=round(cur[0].start_ms / 1000, 2),
                end=round(cur[-1].end_ms / 1000, 2),
                speaker=cur[0].speaker_code(),
                text=text,
                confidence=round(sum(confs) / len(confs), 3) if confs else None,
                lang=max(set(langs), key=langs.count) if langs else None,
            ))
        cur.clear()

    for tok in _TOKENS.validate_python(list(tokens)):
        if tok.is_audio_event or tok.translation_status == "translation":
            continue
        if cur:
            prev = cur[-1]
            seg_start = cur[0].start_ms / 1000
            new_speaker = tok.speaker_code() != prev.speaker_code()
            new_lang = bool(tok.language and prev.language and tok.language != prev.language)
            gap = (tok.start_ms - prev.end_ms) / 1000 > max_gap_sec
            long_sentence = (prev.end_ms / 1000 - seg_start) >= soft_max_sec and bool(
                _SENTENCE_END.search(prev.text))
            if new_speaker or new_lang or gap or long_sentence:
                flush()
        cur.append(tok)
    flush()
    return segments


def convert_chinese_segments(segments: list[RawSegment]) -> list[RawSegment]:
    """中文片段轉成臺灣繁體；日文、韓文、英文片段不轉換（避免日文漢字被改錯）。"""
    from meeting_scribe.postprocess.lang_detect import detect_language

    out = []
    for s in segments:
        engine_lang = (s.lang or "").split("-")[0].lower()
        rule_lang = detect_language(s.text, engine_locale=s.lang)
        if engine_lang not in ("ja", "ko") and rule_lang not in ("ja", "ko"):
            s = s.model_copy(update={"text": to_zh_tw(s.text)})  # OpenCC 不會改動英文
        out.append(s)
    return out


class SonioxSttEngine(SttEngine[SonioxConfig]):
    """Soniox 非同步轉錄（語者辨識、語言辨識、context 詞彙）。"""

    name = "soniox"
    display_name = "Soniox 語音轉文字"
    _job_dir: Path | None = None  # 存放 soniox_job_*.json 的資料夾（transcribe 時設定）

    def _section(self, stt: SttConfig) -> SonioxConfig:
        """``[stt.soniox]``。"""
        return stt.get("soniox", {})

    def version(self) -> str:
        """引擎名稱與模型。"""
        return f"Soniox {self.engine_cfg.get('model', '')}"

    # ---- HTTP ----
    def _base(self) -> str:
        """API 網址（``[stt.soniox] base_url``）。"""
        return str(self.engine_cfg.get("base_url", "https://api.soniox.com/v1")).rstrip("/")

    def _request(self, method: str, path: str, key: str, what: str, upload: Path | None = None,
                 json: JsonObject | None = None) -> httpx.Response:
        """送出一個 HTTP 請求（網路錯誤自動重試），並把常見錯誤轉成中文訊息。

        upload：要上傳的檔案（multipart）；json：要送出的 JSON 內容。
        """
        timeout = self._http_timeout()

        def send() -> httpx.Response:
            """送出一次（每次重試都重新呼叫）。"""
            if upload is not None:  # 每次重試都重新開檔
                with open(upload, "rb") as fh:
                    return httpx.request(method, f"{self._base()}{path}",
                                         headers={"Authorization": f"Bearer {key}"},
                                         files={"file": (upload.name, fh, "application/octet-stream")},
                                         timeout=httpx.Timeout(timeout, connect=30.0))
            return httpx.request(method, f"{self._base()}{path}", headers={"Authorization": f"Bearer {key}"},
                                 timeout=httpx.Timeout(60.0, connect=30.0), json=json)

        resp = request_with_retry(send, self._retries(), what=f"Soniox {what}")
        if resp.status_code == 402:
            raise SttError("Soniox 帳戶餘額不足（HTTP 402），請到 console.soniox.com 儲值")
        raise_for_status(resp, f"Soniox {what}")
        return resp

    def _json(self, method: str, path: str, key: str, what: str, upload: Path | None = None,
              json: JsonObject | None = None) -> JsonObject:
        """送出請求並取回 JSON 物件。"""
        data: JsonValue = self._request(method, path, key, what, upload, json).json()
        return as_object(data)

    def _upload(self, path: Path, key: str) -> str:
        """上傳音訊，回傳 file_id。"""
        return str(self._json("POST", "/files", key, "上傳", upload=path)["id"])

    def _payload(self, file_id: str, locales: list[str], phrases: list[str]) -> JsonObject:
        """建立轉錄的請求內容（模型、語言提示、語者與語言辨識、context 詞彙）。"""
        hints: list[JsonValue] = list(dict.fromkeys(loc.split("-")[0].lower() for loc in locales))
        payload: JsonObject = {
            "model": self.engine_cfg.get("model"),
            "file_id": file_id,
            "language_hints": hints,
            "enable_speaker_diarization": True,
            "enable_language_identification": True,
        }
        if self.engine_cfg.get("language_hints_strict"):
            payload["language_hints_strict"] = True
        context: JsonObject = {}
        general = self.engine_cfg.get("context_general") or []
        if general:
            items: list[JsonValue] = [{"key": g.get("key", ""), "value": g.get("value", "")} for g in general]
            context["general"] = items
        if phrases:
            max_chars = int(self.engine_cfg.get("context_max_chars", 8000))
            terms: list[JsonValue] = []
            used = 0
            for p in phrases:
                if used + len(p) + 1 > max_chars:
                    break
                terms.append(p)
                used += len(p) + 1
            context["terms"] = terms
        if context:
            payload["context"] = context
        return payload

    def _wait(self, tid: str, key: str, report: ProgressCallback) -> None:
        """輪詢轉錄狀態直到完成；伺服器回報失敗丟出 _JobFailed，工作已不存在丟出 _JobGone。"""
        interval = float(self.engine_cfg.get("poll_interval_sec", 3))
        deadline = time.monotonic() + float(self.engine_cfg.get("max_wait_sec", 7200))
        labels = {"queued": "排隊中", "processing": "辨識中"}
        while True:
            try:
                data = self._json("GET", f"/transcriptions/{tid}", key, "查詢狀態")
            except SttError as exc:
                if "HTTP 404" in str(exc):
                    raise _JobGone(str(exc)) from exc
                raise  # 網路中斷、逾時等：工作可能還在伺服器上，保留工作紀錄，下次再取回
            status = str(data.get("status") or "")
            if status == "completed":
                return
            if status == "error":
                raise _JobFailed(f"Soniox 轉錄失敗：{data.get('error_type')}：{data.get('error_message')}")
            if time.monotonic() > deadline:
                raise SttError("Soniox 等候逾時，請稍後再試或調高設定中的 max_wait_sec")
            report(50 if status == "processing" else 10, f"Soniox {labels.get(status, status)}…")
            time.sleep(interval)

    def _cleanup(self, key: str, tid: str | None, file_id: str | None) -> None:
        """刪除 Soniox 上的轉錄與檔案；失敗只記錄（30 天後會自動刪除）。"""
        for path in ([f"/transcriptions/{tid}"] if tid else []) + ([f"/files/{file_id}"] if file_id else []):
            try:
                httpx.delete(f"{self._base()}{path}", headers={"Authorization": f"Bearer {key}"}, timeout=30)
            except httpx.HTTPError as exc:
                log.warning("Soniox 清除失敗（%s）：%s", path.split("/")[1], type(exc).__name__)

    # ---- 介面 ----
    def _transcribe_file(self, path: Path, key: str, locales: list[str], phrases: list[str],
                         report: ProgressCallback) -> tuple[list[RawSegment], JsonObject]:
        """上傳 → 建立轉錄 → 等候 → 取回。

        送出後立刻把工作編號存到 ``soniox_job_*.json``：如果之後網路中斷、取消或程式關閉，
        下次執行會先查這個工作——伺服器已完成就直接取回結果，不會重新上傳、重複計費。
        只有在取回成功、或伺服器回報工作失敗時，才刪除 Soniox 上的資料與工作紀錄。
        """
        from meeting_scribe import checkpoint

        if not self.engine_cfg.get("model"):
            raise SttError("尚未設定 Soniox 模型名稱：請在「API 金鑰」分頁選擇")
        job_file = self._job_dir / f"soniox_job_{path.stem}.json" if self._job_dir else None
        job = checkpoint.read_as(job_file, SonioxJob) if job_file else None
        file_id: str | None = None
        tid: str | None = None
        done = False
        try:
            if job and job.transcription_id:
                tid, file_id = job.transcription_id, job.file_id
                report(5, "找到先前送出的 Soniox 工作，確認是否已完成（不重新上傳）…")
                try:
                    self._wait(tid, key, report)
                except _JobGone:  # 只有伺服器確認工作已不存在時才重新送出；連線失敗不可重送（會重複計費）
                    log.info("先前的 Soniox 工作已不存在，重新送出")
                    tid = file_id = None
                    if job_file:
                        job_file.unlink(missing_ok=True)
            if tid is None:
                report(5, "上傳音訊到 Soniox…")
                file_id = self._upload(path, key)
                created = self._json("POST", "/transcriptions", key, "建立轉錄",
                                     json=self._payload(file_id, locales, phrases))
                tid = str(created["id"])
                if job_file:
                    checkpoint.write_json(job_file, SonioxJob(file_id=file_id, transcription_id=tid))
                self._wait(tid, key, report)
            data = self._json("GET", f"/transcriptions/{tid}/transcript", key, "取得結果")
            done = True
        except _JobFailed:
            done = True  # 伺服器端失敗，無法續跑：清除後重新送出
            raise
        finally:
            submitted = job_file is not None and job_file.exists()
            if done or not submitted:  # 尚未成功送出（例如上傳時餘額不足）也要清掉已上傳的檔案
                if self.engine_cfg.get("delete_after", True):
                    self._cleanup(key, tid, file_id)
                if job_file:
                    job_file.unlink(missing_ok=True)
        tokens = data.get("tokens")
        token_list = tokens if isinstance(tokens, list) else []
        segs = tokens_to_segments(token_list, float(self.engine_cfg.get("segment_gap_sec", 1.0)))
        if self.engine_cfg.get("convert_zh_tw", True):
            segs = convert_chinese_segments(segs)
        return segs, {"id": data.get("id"), "tokens": token_list}

    def transcribe(
        self,
        audio_path: Path,
        locales: list[str],
        phrases: list[str],
        num_speakers: int | None = None,
        progress: ProgressCallback | None = None,
        work_dir: Path | None = None,
    ) -> SttResult:
        key = get_secret("soniox_api_key")
        if not key:
            raise SttError("尚未設定 Soniox API 金鑰：請在「API 金鑰」分頁輸入")
        report = self._progress(progress)
        self._job_dir = work_dir
        t0 = time.perf_counter()
        duration = probe_duration(audio_path, self.ffmpeg)
        max_dur = float(self.engine_cfg.get("max_duration_sec", 18000))
        chunk_sec = float(self.engine_cfg.get("chunk_sec", 14400)) if duration > max_dur else duration + 1
        log.info("Soniox 開始：長度 %.0f 秒、語言 %s", duration, ",".join(locales))
        with tempfile.TemporaryDirectory(dir=work_dir) as tmp:
            segs, raws = self._run_chunked(
                audio_path, duration, chunk_sec, float(self.engine_cfg.get("overlap_sec", 30)), Path(tmp),
                ".flac", lambda p: self._transcribe_file(p, key, locales, phrases, report), report,
                checkpoint_dir=work_dir,
            )
        convert = bool(self.engine_cfg.get("convert_zh_tw", True))
        return SttResult(
            engine=self.name,
            engine_version=self.version(),
            audio_duration=duration,
            elapsed_sec=time.perf_counter() - t0,
            locales=locales,
            segments=renumber_speakers(segs),
            raw_responses=raws,
            script_conversion=CONVERSION if convert else None,
            needs_zh_tw_localization=bool(self.engine_cfg.get("llm_localize_zh_tw", True)),
        )
