r"""設定檔的型別（assets/default_config.toml ＋ 使用者設定檔合併後的結構）。

執行方式：不能單獨執行（只提供函式／類別給其他程式匯入使用）。
    使用本檔的程式：audio/preprocess.py、benchmark.py、checkpoint.py、cli.py 等 27 個檔案
    測試：.\.venv\Scripts\python.exe -m pytest tests\test_resume.py

每個 TypedDict 對應 TOML 的一個區段，例如 ``[stt.soniox]`` → :class:`SonioxConfig`。

``total=False``＝每個鍵都可以不寫（使用者設定檔只寫要覆寫的項目），所以程式讀取時一律用
``.get("鍵", 預設值)``。

轉 Rust 時：每個 TypedDict 直接改成 ``#[derive(Deserialize)] struct``，``total=False`` 的欄位
改成 ``Option<T>`` 或加上 ``#[serde(default)]``；``dict[str, X]`` 改成 ``HashMap<String, X>``。
"""

from __future__ import annotations

from typing import TypedDict

# ── [general] ───────────────────────────────────────────────────────


class GeneralConfig(TypedDict, total=False):
    """``[general]``：一般設定。"""

    output_dir: str  # 空白＝文件\MeetingScribe\輸出
    ffmpeg_path: str  # 空白＝依序尋找 assets\ffmpeg\ffmpeg.exe、系統 PATH
    keep_trace_comments: bool
    log_transcript: bool
    debug: bool


class LanguagesConfig(TypedDict, total=False):
    """``[languages]``：預設會議語言。"""

    default: list[str]


# ── [stt]：語音轉錄 ──────────────────────────────────────────────────


class SttEngineCommon(TypedDict, total=False):
    """每個轉錄引擎都有的設定（各引擎的區段都繼承這個）。"""

    price_per_hour: float  # 美元／音訊小時
    chunk_sec: float
    overlap_sec: float
    max_duration_sec: float
    max_file_mb: float


class AzureConfig(SttEngineCommon, total=False):
    """``[stt.azure]``：Azure AI Speech 快速轉錄。"""

    region: str
    endpoint: str
    api_version: str
    max_speakers: int
    send_phrase_list: bool
    max_phrases: int


class OpenAISttConfig(SttEngineCommon, total=False):
    """``[stt.openai]``：OpenAI 語音轉錄。"""

    base_url: str
    model: str
    response_format: str
    send_prompt: bool
    chunk_bitrate: str


class ContextItem(TypedDict, total=False):
    """``[stt.soniox] context_general`` 的一項：``{ key = "domain", value = "..." }``。"""

    key: str
    value: str


class SonioxConfig(SttEngineCommon, total=False):
    """``[stt.soniox]``：Soniox 非同步轉錄。"""

    base_url: str
    model: str
    language_hints_strict: bool
    context_general: list[ContextItem]
    context_max_chars: int
    segment_gap_sec: float
    poll_interval_sec: float
    max_wait_sec: float
    delete_after: bool
    convert_zh_tw: bool  # 中文片段先以 OpenCC s2twp 轉成臺灣繁體
    llm_localize_zh_tw: bool  # 轉錄完成後由 LLM 做臺灣繁體在地化


class LocalSttConfig(SttEngineCommon, total=False):
    """``[stt.local]``：本機 faster-whisper（未啟用）。"""

    whisper_model: str
    diarization_model: str


class SttConfig(TypedDict, total=False):
    """``[stt]``：語音轉錄。"""

    default_engine: str
    http_timeout_sec: float
    retries: int
    azure: AzureConfig
    openai: OpenAISttConfig
    soniox: SonioxConfig
    local: LocalSttConfig


# ── [llm]：文字整理處理 ───────────────────────────────────────────────


class AnthropicConfig(TypedDict, total=False):
    """``[llm.anthropic]``：models、effort 的鍵是工作代碼（localize、filler、correct、translate、summary）。"""

    server_side_fallback: bool
    models: dict[str, str]  # 工作代碼 → 模型名稱
    effort: dict[str, str]  # 工作代碼 → 推理強度


class OpenAILlmConfig(TypedDict, total=False):
    """``[llm.openai]``：models、reasoning_effort 的鍵是工作代碼。"""

    base_url: str
    models: dict[str, str]  # 工作代碼 → 模型名稱
    reasoning_effort: dict[str, str]  # 工作代碼 → 推理強度


class LlmConfig(TypedDict, total=False):
    """``[llm]``：文字整理處理。"""

    provider: str  # anthropic 或 openai
    localize_batch_chars: int
    filler_batch_chars: int
    correct_batch_chars: int
    speaker_check_chars: int
    max_retries: int
    timeout_sec: float
    concurrency: int  # AI 批次同時送出的數量
    summary_model: str
    translate_model: str
    filler_model: str
    max_chars_single_pass: int
    summary_max_tokens: int
    anthropic: AnthropicConfig
    openai: OpenAILlmConfig


# ── 其他區段 ─────────────────────────────────────────────────────────


class BudgetConfig(TypedDict, total=False):
    """``[budget]``：每月費用上限。"""

    monthly_limit_usd: float  # 0＝不限制
    warn_ratio: float


class UpdateConfig(TypedDict, total=False):
    """``[update]``：「版本」分頁（GitHub Releases）。"""

    repo: str
    min_version: str
    self_update_since: str
    check_on_startup: bool
    include_prerelease: bool
    last_check: str  # 上次自動檢查的日期（程式自動記錄）


class BenchmarkConfig(TypedDict, total=False):
    """``[benchmark]``：引擎評估的及格門檻。"""

    cer_threshold: float
    speaker_error_threshold: float
    glossary_hit_threshold: float
    lang_accuracy_threshold: float
    zh_misjudge_threshold: float
    target_minutes_for_2h: float


class MinutesConfig(TypedDict, total=False):
    """``[minutes]``（只在使用者設定檔）：會議紀錄 .docx 的版面。"""

    template_path: str
    title_pt: float
    conclusion_numbered: bool


class FetchedModel(TypedDict, total=False):
    """``[models.fetched]`` 的一項：從服務「列出模型」API 取得的模型。"""

    id: str
    label: str


class ModelsConfig(TypedDict, total=False):
    """``[models]``（只在使用者設定檔）：下拉選單「＋」新增與「↻」查到的模型，鍵是類別（anthropic、openai…）。"""

    custom: dict[str, list[str]]
    fetched: dict[str, list[FetchedModel | str]]  # 舊版存的是字串


class UiConfig(TypedDict, total=False):
    """``[ui]``（只在使用者設定檔）：介面記住的上次選擇。"""

    last_languages: list[str]
    recent_locations: list[str]
    recent_chairs: list[str]
    last_recorder: str


# ── 整份設定 ─────────────────────────────────────────────────────────


class AppConfig(TypedDict, total=False):
    """整份設定（load_config 的回傳值）。"""

    general: GeneralConfig
    languages: LanguagesConfig
    stt: SttConfig
    llm: LlmConfig
    budget: BudgetConfig
    update: UpdateConfig
    benchmark: BenchmarkConfig
    minutes: MinutesConfig
    models: ModelsConfig
    ui: UiConfig
