"""The names of the model are the ones of the spec (section 16): ``Tasks.DeletedAt`` and the table ``Mentions`` with ``ById``."""

from __future__ import annotations

from .tasks_helpers import open_store


async def test_tasks_has_deleted_at_and_mentions_holds_id_task_id_comment_id_user_id_by_id_at_and_read_at():
    ts = await open_store("sqlite")
    try:
        def columns(table: str) -> list[str]:
            return [r[1] for r in ts.db.execute(f"PRAGMA table_info({table})")]

        assert "DeletedAt" in columns("QdTasksTasks")
        assert {"Id", "TaskId", "CommentId", "UserId", "ById", "At", "ReadAt"} <= set(columns("QdTasksMentions"))
        assert "ActorId" not in columns("QdTasksMentions")
    finally:
        await ts.close()
