import pytest

from tuji.errors import NotFoundError
from tuji.tasks import TaskRegistry


def test_task_lifecycle_and_cancel() -> None:
    reg = TaskRegistry()
    tid = reg.create("test_scan", total_hint=100)
    reg.mark_running(tid)
    reg.report(tid, processed=40, message="扫描中")
    assert reg.get(tid)["processed"] == 40
    assert reg.get(tid)["state"] == "running"

    assert reg.request_cancel(tid) == "cancelling"
    assert reg.should_cancel(tid) is True
    reg.finish(tid, "done")
    assert reg.get(tid)["state"] == "cancelled"

    with pytest.raises(NotFoundError):
        reg.get("nonexistent-task")


def test_recent_finished_tracks_short_tasks_without_duplicates() -> None:
    """在两次 active 轮询之间秒级完成的任务必须能通过 recent_finished 被观测到。"""
    reg = TaskRegistry()
    t1 = reg.create("scan_fast")
    reg.mark_running(t1)
    reg.finish(t1, "done", "完成：新增 1")
    reg.finish(t1, "done", "重复调用不应重复递增序号")  # 幂等保护

    # 中途无任何 active 任务
    assert reg.list_active() == []
    recent = reg.list_recent_finished()
    assert len(recent) == 1
    assert recent[0]["task_id"] == t1
    assert recent[0]["state"] == "done"
    first_seq = int(recent[0]["finished_seq"])
    assert first_seq >= 1

    t2 = reg.create("scan_fast2")
    reg.finish(t2, "failed", "样例失败")
    recent2 = reg.list_recent_finished()
    assert [r["task_id"] for r in recent2] == [t2, t1]
    assert int(recent2[0]["finished_seq"]) > first_seq
