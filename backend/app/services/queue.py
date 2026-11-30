"""Translation task queue with concurrency control, cancellation, and restart recovery."""

import asyncio
import logging
import threading
from datetime import datetime, timezone

from sqlalchemy import select, update

from app.core.config import settings
from app.core.database import async_session_factory
from app.models.models import TaskStatus, TranslationTask

logger = logging.getLogger(__name__)


class TranslationQueue:
    def __init__(self):
        self._queue: asyncio.Queue[int] = asyncio.Queue(maxsize=settings.MAX_QUEUE_SIZE)
        self._semaphore = asyncio.Semaphore(settings.MAX_CONCURRENT_TRANSLATIONS)
        self._worker_task: asyncio.Task | None = None
        self._active_tasks: set[asyncio.Task] = set()
        self._cancel_events: dict[int, threading.Event] = {}
        self._queued_order: list[int] = []
        self._state_lock = asyncio.Lock()

    async def start(self):
        if self._worker_task is None or self._worker_task.done():
            self._worker_task = asyncio.create_task(self._worker_loop())
            logger.info(
                "Translation queue started: max_concurrent=%s",
                settings.MAX_CONCURRENT_TRANSLATIONS,
            )

    async def stop(self):
        if self._worker_task:
            self._worker_task.cancel()
            try:
                await self._worker_task
            except asyncio.CancelledError:
                pass
            self._worker_task = None

        for cancel_event in list(self._cancel_events.values()):
            cancel_event.set()

        if self._active_tasks:
            for task in list(self._active_tasks):
                task.cancel()
            await asyncio.gather(*self._active_tasks, return_exceptions=True)
            self._active_tasks.clear()

    async def recover_unfinished_tasks(self) -> None:
        """Recover tasks left in non-terminal states from a previous process crash/restart."""
        now = datetime.now(timezone.utc)
        async with async_session_factory() as db:
            running_result = await db.execute(
                select(TranslationTask).where(TranslationTask.status == TaskStatus.running)
            )
            interrupted_tasks = list(running_result.scalars().all())
            for task in interrupted_tasks:
                task.status = TaskStatus.failed
                task.error_message = "服务重启导致翻译中断，请重新提交"
                task.queue_position = None
                task.completed_at = now
                if task.started_at:
                    task.duration_seconds = max((now - task.started_at).total_seconds(), 0.0)

            pending_result = await db.execute(
                select(TranslationTask.id)
                .where(TranslationTask.status.in_([TaskStatus.pending, TaskStatus.queued]))
                .order_by(TranslationTask.created_at.asc(), TranslationTask.id.asc())
            )
            pending_ids = list(pending_result.scalars().all())

            if interrupted_tasks:
                await db.commit()
                logger.warning("Marked %d interrupted running tasks as failed", len(interrupted_tasks))

        for task_id in pending_ids:
            try:
                await self.enqueue(task_id)
            except asyncio.QueueFull:
                logger.warning("Queue full while recovering task %d", task_id)
                break

        if pending_ids:
            logger.info("Re-enqueued %d pending/queued tasks on startup", len(pending_ids))

    async def _refresh_queue_positions(self) -> None:
        async with self._state_lock:
            snapshot = list(self._queued_order)
        if not snapshot:
            return
        try:
            async with async_session_factory() as db:
                for idx, tid in enumerate(snapshot, start=1):
                    await db.execute(
                        update(TranslationTask)
                        .where(
                            TranslationTask.id == tid,
                            TranslationTask.status.in_([TaskStatus.pending, TaskStatus.queued]),
                        )
                        .values(status=TaskStatus.queued, queue_position=idx)
                    )
                await db.commit()
        except Exception:
            logger.exception("Failed to refresh queue positions")

    async def enqueue(self, task_id: int):
        async with self._state_lock:
            if task_id not in self._queued_order:
                self._queued_order.append(task_id)
        await self._queue.put(task_id)
        await self._refresh_queue_positions()
        logger.info("Task %d enqueued, queue size: %d", task_id, self._queue.qsize())

    def cancel(self, task_id: int) -> bool:
        """Signal cancellation for an active or queued task."""
        if task_id in self._queued_order:
            try:
                self._queued_order.remove(task_id)
            except ValueError:
                pass
        cancel_event = self._cancel_events.get(task_id)
        if cancel_event is not None:
            cancel_event.set()
            logger.info("Cancellation signalled for running task %d", task_id)
            return True
        return False

    async def _worker_loop(self):
        while True:
            task_id = await self._queue.get()
            async with self._state_lock:
                if task_id in self._queued_order:
                    self._queued_order.remove(task_id)
            await self._refresh_queue_positions()

            runner = asyncio.create_task(self._process_with_semaphore(task_id))
            self._active_tasks.add(runner)
            runner.add_done_callback(self._active_tasks.discard)

    async def _process_with_semaphore(self, task_id: int):
        cancel_event = threading.Event()
        try:
            async with self._semaphore:
                self._cancel_events[task_id] = cancel_event
                try:
                    await self._run_translation(task_id, cancel_event)
                except asyncio.CancelledError:
                    cancel_event.set()
                    logger.info("Translation task %d cancelled", task_id)
                except Exception:
                    logger.exception("Translation task %d failed", task_id)
                finally:
                    self._cancel_events.pop(task_id, None)
        finally:
            self._queue.task_done()

    async def _run_translation(self, task_id: int, cancel_event: threading.Event | None = None):
        from app.services.translator_worker import run_translation_task

        await run_translation_task(task_id, cancel_event=cancel_event)


translation_queue = TranslationQueue()
