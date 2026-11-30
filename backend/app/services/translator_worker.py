"""Worker that runs BabelDOC translation in a background thread."""

import asyncio
import inspect
import logging
import os
import shutil
import threading
import time
import uuid
from datetime import datetime, timezone

from sqlalchemy import select, update
from sqlalchemy.orm import selectinload

from app.core.config import settings
from app.core.database import async_session_factory
from app.core.security import decrypt_secret
from app.models.models import TranslationTask, TaskStatus, CustomModel, GlossarySet
from app.services.babeldoc_assets import ensure_offline_assets_ready

logger = logging.getLogger(__name__)

# Stage name → Chinese display name
_STAGE_NAMES = {
    "ILCreater": "解析 PDF",
    "DetectScannedFile": "扫描检测",
    "LayoutParser": "版面分析",
    "TableParser": "表格解析",
    "ParagraphFinder": "段落识别",
    "StylesAndFormulas": "公式与样式",
    "AutomaticTermExtractor": "术语提取",
    "ILTranslator": "翻译段落",
    "Typesetting": "排版",
    "FontMapper": "字体处理",
    "PDFCreater": "生成指令",
    "SubsetFont": "字体子集化",
    "SavePDF": "保存 PDF",
}


class _ProgressState:
    """Thread-safe container for progress data, throttled and flushed to DB by async loop."""

    def __init__(self, task_id: int, loop: asyncio.AbstractEventLoop, min_interval: float = 0.5):
        self.task_id = task_id
        self.loop = loop
        self.min_interval = min_interval
        self.lock = threading.Lock()
        self._progress: float = 0.0
        self._message: str = ""
        self._dirty = False
        self._closed = False
        self._last_flush = 0.0

    def close(self) -> None:
        with self.lock:
            self._closed = True

    def update(self, progress: float, message: str):
        with self.lock:
            if self._closed:
                return
            self._progress = min(progress, 99.9)
            self._message = message
            now = time.monotonic()
            if not self._dirty and (now - self._last_flush) >= self.min_interval:
                self._dirty = True
                self._last_flush = now
                try:
                    self.loop.call_soon_threadsafe(self._schedule_flush)
                except RuntimeError:
                    self._dirty = False

    def _schedule_flush(self) -> None:
        asyncio.create_task(self._flush())

    async def _flush(self):
        with self.lock:
            if self._closed:
                self._dirty = False
                return
            progress = self._progress
            message = self._message
            self._dirty = False
        try:
            async with async_session_factory() as db:
                await db.execute(
                    update(TranslationTask)
                    .where(
                        TranslationTask.id == self.task_id,
                        TranslationTask.status == TaskStatus.running,
                    )
                    .values(progress=progress, progress_message=message)
                )
                await db.commit()
        except Exception:
            logger.debug("Failed to flush progress for task %d", self.task_id, exc_info=True)


async def run_translation_task(task_id: int, cancel_event: threading.Event | None = None):
    """Execute a translation task using BabelDOC core."""
    async with async_session_factory() as db:
        result = await db.execute(
            select(TranslationTask).where(TranslationTask.id == task_id)
        )
        task = result.scalar_one_or_none()
        if not task:
            logger.error("Task %d not found", task_id)
            return

        if task.status == TaskStatus.cancelled or (cancel_event and cancel_event.is_set()):
            return

        task.status = TaskStatus.running
        task.queue_position = None
        task.started_at = datetime.now(timezone.utc)
        await db.commit()

        # Load related model config
        model_config = None
        if task.model_id:
            m_result = await db.execute(
                select(CustomModel).where(CustomModel.id == task.model_id)
            )
            model_config = m_result.scalar_one_or_none()

        # Load glossary entries
        glossary_entries = []
        if task.glossary_id:
            g_result = await db.execute(
                select(GlossarySet)
                .options(selectinload(GlossarySet.entries))
                .where(GlossarySet.id == task.glossary_id)
            )
            gs = g_result.scalar_one_or_none()
            if gs:
                glossary_entries = gs.entries

    loop = asyncio.get_running_loop()
    progress_state = _ProgressState(task_id, loop)

    # Run translation in thread pool
    try:
        result_files = await loop.run_in_executor(
            None,
            _do_translation,
            task_id,
            task.stored_filename,
            task.lang_in,
            task.lang_out,
            task.pages,
            task.extra_body,
            task.no_dual,
            task.no_mono,
            task.use_alternating_pages_dual,
            task.enhance_compatibility,
            task.ocr_workaround,
            task.skip_translation,
            task.custom_system_prompt,
            model_config,
            glossary_entries,
            task.auto_extract_glossary,
            progress_state,
            cancel_event,
        )
        progress_state.close()

        async with async_session_factory() as db:
            result = await db.execute(
                select(TranslationTask).where(TranslationTask.id == task_id)
            )
            task = result.scalar_one_or_none()
            if task and task.status != TaskStatus.cancelled:
                completed_at = datetime.now(timezone.utc)
                task.status = TaskStatus.completed
                task.queue_position = None
                task.progress = 100.0
                task.progress_message = "翻译完成"
                task.completed_at = completed_at
                if result_files.get("mono"):
                    task.output_mono_filename = result_files["mono"]
                if result_files.get("dual"):
                    task.output_dual_filename = result_files["dual"]
                task.token_usage = result_files.get("token_usage")
                if task.started_at:
                    task.duration_seconds = max((completed_at - task.started_at).total_seconds(), 0.0)
                if result_files.get("extracted_glossary"):
                    task.extracted_glossary_data = result_files["extracted_glossary"]
                await db.commit()

    except asyncio.CancelledError:
        progress_state.close()
        logger.info("Translation task %d stopped due to cancellation", task_id)
        async with async_session_factory() as db:
            result = await db.execute(
                select(TranslationTask).where(TranslationTask.id == task_id)
            )
            task = result.scalar_one_or_none()
            if task:
                completed_at = datetime.now(timezone.utc)
                task.status = TaskStatus.cancelled
                task.queue_position = None
                task.progress_message = "已取消"
                task.completed_at = completed_at
                if task.started_at:
                    task.duration_seconds = max((completed_at - task.started_at).total_seconds(), 0.0)
                await db.commit()

    except Exception as e:
        progress_state.close()
        logger.exception("Translation task %d failed", task_id)
        async with async_session_factory() as db:
            result = await db.execute(
                select(TranslationTask).where(TranslationTask.id == task_id)
            )
            task = result.scalar_one_or_none()
            if task and task.status != TaskStatus.cancelled:
                completed_at = datetime.now(timezone.utc)
                task.status = TaskStatus.failed
                task.queue_position = None
                task.error_message = str(e)[:2000]
                task.completed_at = completed_at
                if task.started_at:
                    task.duration_seconds = max((completed_at - task.started_at).total_seconds(), 0.0)
                await db.commit()


def _do_translation(
    task_id,
    stored_filename,
    lang_in,
    lang_out,
    pages,
    extra_body,
    no_dual,
    no_mono,
    use_alternating_pages_dual,
    enhance_compatibility,
    ocr_workaround,
    skip_translation,
    custom_system_prompt,
    model_config,
    glossary_entries,
    auto_extract_glossary: bool,
    progress_state: _ProgressState,
    cancel_event: threading.Event | None = None,
):
    """Synchronous translation using BabelDOC core, runs in thread pool."""
    if cancel_event and cancel_event.is_set():
        raise asyncio.CancelledError

    if settings.BABELDOC_OFFLINE_MODE:
        ensure_offline_assets_ready()

    from babeldoc.translator.translator import OpenAITranslator
    from babeldoc.glossary import Glossary as BabelGlossary, GlossaryEntry as BabelGlossaryEntry

    if model_config is None:
        raise RuntimeError("当前任务未绑定可用模型，请在页面中选择已配置模型后重试")

    # Build translator
    model_name = model_config.model_name
    base_url = model_config.base_url
    api_key = decrypt_secret(model_config.api_key)
    translator_extra_body = {}
    send_temperature = model_config.send_temperature
    temperature = model_config.temperature
    reasoning = model_config.reasoning
    disable_thinking = model_config.disable_thinking
    enable_json_mode = model_config.enable_json_mode
    if model_config.extra_body:
        translator_extra_body.update(model_config.extra_body)

    # Merge task-level extra_body (overrides model-level)
    if extra_body:
        translator_extra_body.update(extra_body)

    translator_kwargs = {
        "lang_in": lang_in,
        "lang_out": lang_out,
        "model": model_name,
        "base_url": base_url,
        "api_key": api_key,
        "send_temperature": send_temperature,
        "reasoning": reasoning,
        "enable_json_mode_if_requested": enable_json_mode,
    }

    supported_translator_args = set(inspect.signature(OpenAITranslator.__init__).parameters)
    if "disable_thinking" in supported_translator_args:
        translator_kwargs["disable_thinking"] = disable_thinking
    elif disable_thinking:
        translator_extra_body.setdefault("chat_template_kwargs", {})["enable_thinking"] = False

    translator = OpenAITranslator(**translator_kwargs)

    # Apply configured temperature when enabled
    if send_temperature and temperature is not None:
        translator.options["temperature"] = temperature
        if hasattr(translator, "add_cache_impact_parameters"):
            translator.add_cache_impact_parameters("temperature", temperature)

    # Apply extra_body to translator
    if translator_extra_body:
        translator.extra_body.update(translator_extra_body)

    # Build glossary
    glossaries = []
    if glossary_entries:
        entries = [
            BabelGlossaryEntry(source=e.source, target=e.target, target_language=e.target_language)
            for e in glossary_entries
        ]
        glossaries.append(BabelGlossary(name="user_glossary", entries=entries))

    # Input / output paths
    input_path = os.path.join(settings.UPLOAD_DIR, stored_filename)
    os.makedirs(settings.OUTPUT_DIR, exist_ok=True)
    output_id = uuid.uuid4().hex

    from babeldoc.format.pdf.high_level import do_translate, get_translation_stage
    from babeldoc.format.pdf.translation_config import TranslationConfig, WatermarkOutputMode
    from babeldoc.progress_monitor import ProgressMonitor

    def _progress_callback(**kwargs):
        event_type = kwargs.get("type")
        if event_type not in ("progress_update", "progress_end", "progress_start"):
            return
        stage = str(kwargs.get("stage") or "")
        overall = float(kwargs.get("overall_progress") or 0.0)
        display = _STAGE_NAMES.get(stage, stage) or "处理中"
        part_index = int(kwargs.get("part_index") or 1)
        total_parts = int(kwargs.get("total_parts") or 1)
        stage_current = int(kwargs.get("stage_current") or 0)
        stage_total = int(kwargs.get("stage_total") or 0)

        if total_parts > 1:
            msg = f"[{part_index}/{total_parts}] {display}"
        else:
            msg = display
        if stage_total > 0:
            msg += f" ({stage_current}/{stage_total})"
        progress_state.update(overall, msg)

    config = TranslationConfig(
        translator=translator,
        input_file=input_path,
        lang_in=lang_in,
        lang_out=lang_out,
        doc_layout_model=None,
        pages=pages,
        output_dir=settings.OUTPUT_DIR,
        no_dual=no_dual,
        no_mono=no_mono,
        use_alternating_pages_dual=use_alternating_pages_dual,
        enhance_compatibility=enhance_compatibility,
        ocr_workaround=ocr_workaround,
        skip_translation=skip_translation,
        custom_system_prompt=custom_system_prompt,
        glossaries=glossaries if glossaries else None,
        qps=settings.DEFAULT_QPS,
        use_rich_pbar=False,
        auto_extract_glossary=auto_extract_glossary,
        watermark_output_mode=WatermarkOutputMode.NoWatermark,
    )

    with ProgressMonitor(
        get_translation_stage(config),
        progress_change_callback=_progress_callback,
        cancel_event=cancel_event,
    ) as pm:
        result = do_translate(pm, config)

    # Collect auto-extracted glossary terms
    extracted_glossary = None
    if auto_extract_glossary:
        shared_ctx = getattr(config, "shared_context_cross_split_part", None)
        if shared_ctx and getattr(shared_ctx, "auto_extracted_glossary", None):
            gl = shared_ctx.auto_extracted_glossary
            extracted_glossary = [
                {"source": e.source, "target": e.target}
                for e in gl.entries
            ] or None

    output_files = {}
    if result.mono_pdf_path and os.path.isfile(result.mono_pdf_path):
        mono_name = f"{output_id}_mono.pdf"
        dest = os.path.join(settings.OUTPUT_DIR, mono_name)
        shutil.move(str(result.mono_pdf_path), dest)
        output_files["mono"] = mono_name

    if result.dual_pdf_path and os.path.isfile(result.dual_pdf_path):
        dual_name = f"{output_id}_dual.pdf"
        dest = os.path.join(settings.OUTPUT_DIR, dual_name)
        shutil.move(str(result.dual_pdf_path), dest)
        output_files["dual"] = dual_name

    # Collect token usage
    output_files["token_usage"] = {
        "total_tokens": translator.token_count.value,
        "prompt_tokens": translator.prompt_token_count.value,
        "completion_tokens": translator.completion_token_count.value,
    }

    if extracted_glossary:
        output_files["extracted_glossary"] = extracted_glossary

    return output_files
