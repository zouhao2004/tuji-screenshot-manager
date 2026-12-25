"""后台任务注册与取消框架（P04 基础；P05 扫描与缩略图任务将复用）。"""

import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Any

from .errors import NotFoundError


@dataclass
class TaskRecord:
    task_id: str
    kind: str
    state: str = "queued"
    processed: int = 0
    total_hint: int | None = None
    message: str = ""
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)
    cancel_flag: bool = False
    counters: dict[str, int] = field(default_factory=dict)
    finished_seq: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "kind": self.kind,
            "state": self.state,
            "processed": self.processed,
            "total_hint": self.total_hint,
            "message": self.message,
            "counters": dict(self.counters),
            "finished_seq": self.finished_seq,
        }


class TaskRegistry:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._tasks: dict[str, TaskRecord] = {}
        self._finish_seq = 0

    def create(self, kind: str, total_hint: int | None = None) -> str:
        task_id = uuid.uuid4().hex
        with self._lock:
            self._tasks[task_id] = TaskRecord(task_id=task_id, kind=kind, total_hint=total_hint)
        return task_id

    def _get_locked(self, task_id: str) -> TaskRecord:
        rec = self._tasks.get(task_id)
        if rec is None:
            raise NotFoundError("任务不存在或已清理")
        return rec

    def mark_running(self, task_id: str) -> None:
        with self._lock:
            rec = self._get_locked(task_id)
            rec.state = "running"
            rec.updated_at = time.time()

    def report(self, task_id: str, processed: int, total_hint: int | None = None, message: str = "") -> None:
        with self._lock:
            rec = self._get_locked(task_id)
            rec.processed = processed
            if total_hint is not None:
                rec.total_hint = total_hint
            rec.message = message
            rec.updated_at = time.time()

    def request_cancel(self, task_id: str) -> str:
        with self._lock:
            rec = self._get_locked(task_id)
            if rec.state in {"queued", "running"}:
                rec.cancel_flag = True
                rec.state = "cancelling"
            rec.updated_at = time.time()
            return rec.state

    def should_cancel(self, task_id: str) -> bool:
        with self._lock:
            return self._get_locked(task_id).cancel_flag

    def finish(self, task_id: str, state: str = "done", message: str = "") -> None:
        with self._lock:
            rec = self._get_locked(task_id)
            rec.state = "cancelled" if rec.cancel_flag and state == "done" else state
            rec.message = message
            rec.updated_at = time.time()
            if rec.finished_seq == 0:
                self._finish_seq += 1
                rec.finished_seq = self._finish_seq

    def update_counters(self, task_id: str, **counters: int) -> None:
        with self._lock:
            rec = self._get_locked(task_id)
            rec.counters.update(counters)
            rec.updated_at = time.time()

    def list_active(self) -> list[dict[str, Any]]:
        with self._lock:
            return [
                r.to_dict() for r in self._tasks.values() if r.state in {"queued", "running", "cancelling"}
            ]

    def list_recent_finished(self, limit: int = 20) -> list[dict[str, Any]]:
        """按完成序号倒序返回最近完成任务，避免秒级任务在轮询间隔内漏检。"""
        with self._lock:
            done = [r for r in self._tasks.values() if r.finished_seq > 0]
            done.sort(key=lambda r: r.finished_seq, reverse=True)
            return [r.to_dict() for r in done[: max(1, limit)]]

    def get(self, task_id: str) -> dict[str, Any]:
        with self._lock:
            return self._get_locked(task_id).to_dict()
