"""Additive Activity / Automations routes (Feature 4).

A lightweight, read-mostly surface over data the app already persists:

  GET /api/activity/feed?limit=40&kind=all
      Unified chronological feed of recent task runs, background tool jobs
      and persisted notifications. Each item:
      {"kind": "task"|"job"|"notification", "id": str, "title": str,
       "status": str, "detail": str, "timestamp": str|None}
      Newest first; `limit` clamped to 1..100; `kind` is one of
      all|task|job|notification.

  GET /api/activity/summary
      {"active_jobs", "scheduled_tasks", "enabled_tasks",
       "recent_failures", "unread_notifications"} — all owner-scoped.

  GET /api/activity/tasks
      The caller's ScheduledTask rows (id, name, task_type, schedule, cron,
      enabled, status, last_run_at, last_status, next_run).

  POST /api/activity/tasks/{task_id}/toggle
      Flip `enabled` on the caller's ScheduledTask. ScheduledTask has no
      boolean `enabled` column — the real schema models enablement via
      `status` ("active" | "paused" | "completed"), so toggling maps
      active -> paused and anything else -> active (re-enabling a schedule
      task recomputes `next_run`, mirroring /api/tasks/{id}/resume).

Owner isolation
---------------
Every endpoint resolves `owner = require_authenticated_request(request)`
and scopes strictly:

  * ScheduledTask / TaskRun / NotificationLog rows are shown only when they
    belong to the caller (empty caller = single-user / auth-disabled mode,
    where everything is the local operator's own data — same convention as
    routes/task/task_routes.py).
  * BackgroundToolJob rows are owner-scoped too, with one exception:
    server-wide (i.e. not caller-owned) background jobs are only visible
    when the caller is an admin or the deployment is single-user mode
    (src.tool_security.owner_is_admin_or_single_user). Non-admin callers
    only ever see their own jobs.

Derived counters (documented because the schema has no dedicated columns):

  * recent_failures: TaskRun rows with status "error" started within the
    last 7 days.
  * unread_notifications: NotificationLog has no read/unread flag, so
    "unread" means notifications logged within the last 24 hours.
"""

import logging
from datetime import datetime, timedelta
from typing import Any, Optional

from fastapi import APIRouter, HTTPException, Request
from sqlalchemy import and_, func

from core.database import (
    SessionLocal,
    ScheduledTask,
    TaskRun,
    BackgroundToolJob,
    NotificationLog,
    utcnow_naive,
)
from src.auth_helpers import require_authenticated_request
from src.task_action_policy import (
    is_admin_only_task_action,
    owner_has_admin_task_privileges,
)
from src.task_scheduler import compute_next_run
from src.tool_security import owner_is_admin_or_single_user

logger = logging.getLogger(__name__)

FEED_SCAN_CAP = 200        # per-source scan cap before the merge/sort
TASKS_LIST_CAP = 200       # max automations rows returned
FAIL_WINDOW_DAYS = 7       # "recent failures" window
UNREAD_WINDOW_HOURS = 24   # "unread notifications" proxy window
DETAIL_CHARS = 300         # feed detail clip
FEED_KINDS = ("all", "task", "job", "notification")


def _iso(dt: Optional[datetime]) -> Optional[str]:
    """Naive UTC datetimes are stored/serialized with an explicit Z suffix,
    matching routes/task/task_routes.py."""
    return dt.isoformat() + "Z" if dt else None


def _clip(text: Optional[str], cap: int = DETAIL_CHARS) -> str:
    text = (text or "").strip()
    if len(text) <= cap:
        return text
    return text[: cap - 1] + "…"


def _clamp_limit(limit: Any) -> int:
    try:
        value = int(limit)
    except (TypeError, ValueError):
        value = 40
    return max(1, min(value, 100))


def _task_brief(task: ScheduledTask, last_status: Optional[str]) -> dict:
    """Serialize a ScheduledTask for the Automations tab.

    `enabled` is derived from the real `status` column (only "active" tasks
    run); `last_status` is the newest TaskRun status for this task (None when
    it has never run)."""
    return {
        "id": task.id,
        "name": task.name or "Untitled task",
        "task_type": task.task_type or "llm",
        "schedule": task.schedule,
        "cron": task.cron_expression,
        "enabled": (task.status or "") == "active",
        "status": task.status or "active",
        "last_run_at": _iso(task.last_run),
        "last_status": last_status,
        "next_run": _iso(task.next_run),
    }


def setup_activity_routes() -> APIRouter:
    """Build the /api/activity router. Stateless factory — no scheduler or
    manager wiring required."""
    router = APIRouter(prefix="/api/activity", tags=["activity"])

    # ── Owner-scoped query builders ──

    def _tasks_query(db, owner: str):
        q = db.query(ScheduledTask)
        if owner:
            # Strict isolation, same convention as the task list route.
            q = q.filter(ScheduledTask.owner == owner)
        return q

    def _jobs_query(db, owner: str):
        q = db.query(BackgroundToolJob)
        if owner and not owner_is_admin_or_single_user(owner):
            # Non-admin callers only see their own jobs. Admins / single-user
            # deployments additionally see server-wide (non-caller-owned)
            # background jobs.
            q = q.filter(BackgroundToolJob.owner == owner)
        return q

    def _notifications_query(db, owner: str):
        q = db.query(NotificationLog)
        if owner:
            q = q.filter(NotificationLog.owner == owner)
        return q

    def _owned_runs_query(db, owner: str):
        """TaskRun query owner-scoped through the parent ScheduledTask
        (TaskRun itself has no owner column)."""
        q = db.query(TaskRun)
        if owner:
            q = q.join(ScheduledTask, TaskRun.task_id == ScheduledTask.id).filter(
                ScheduledTask.owner == owner
            )
        return q

    # ── Endpoints ──

    @router.get("/feed")
    async def get_activity_feed(request: Request, limit: int = 40, kind: str = "all"):
        """Unified chronological feed of task runs, background jobs and
        notifications for the caller. Newest first, `limit` clamped 1..100."""
        owner = require_authenticated_request(request)
        limit = _clamp_limit(limit)
        kind = (kind or "all").strip().lower()
        if kind not in FEED_KINDS:
            raise HTTPException(400, "kind must be one of: all, task, job, notification")

        items: list[dict] = []
        db = SessionLocal()
        try:
            if kind in ("all", "task"):
                # Explicit join: TaskRun has no owner column, and the feed
                # item title is the parent task's name.
                q = db.query(TaskRun, ScheduledTask.name).join(
                    ScheduledTask, TaskRun.task_id == ScheduledTask.id
                )
                if owner:
                    q = q.filter(ScheduledTask.owner == owner)
                rows = (
                    q.order_by(TaskRun.started_at.desc())
                    .limit(FEED_SCAN_CAP)
                    .all()
                )
                for run, task_name in rows:
                    items.append({
                        "kind": "task",
                        "id": str(run.id),
                        "title": task_name or "Task run",
                        "status": run.status or "running",
                        "detail": _clip(run.error or run.result),
                        "timestamp": _iso(run.started_at),
                        "_sort": run.started_at,
                    })

            if kind in ("all", "job"):
                rows = (
                    _jobs_query(db, owner)
                    .order_by(BackgroundToolJob.created_at.desc())
                    .limit(FEED_SCAN_CAP)
                    .all()
                )
                for job in rows:
                    items.append({
                        "kind": "job",
                        "id": str(job.id),
                        "title": f"Background {job.tool or 'job'}",
                        "status": job.status or "running",
                        "detail": _clip(job.summary or job.query),
                        "timestamp": _iso(job.created_at),
                        "_sort": job.created_at,
                    })

            if kind in ("all", "notification"):
                rows = (
                    _notifications_query(db, owner)
                    .order_by(NotificationLog.timestamp.desc())
                    .limit(FEED_SCAN_CAP)
                    .all()
                )
                for note in rows:
                    items.append({
                        "kind": "notification",
                        "id": str(note.id),
                        "title": note.task_name or "Notification",
                        "status": note.status or "success",
                        "detail": _clip(note.body),
                        "timestamp": _iso(note.timestamp),
                        "_sort": note.timestamp,
                    })
        finally:
            db.close()

        items.sort(key=lambda item: item["_sort"] or datetime.min, reverse=True)
        for item in items[:limit]:
            item.pop("_sort", None)
        return {"items": items[:limit]}

    @router.get("/summary")
    async def get_activity_summary(request: Request):
        """Owner-scoped counters for the Activity modal summary cards."""
        owner = require_authenticated_request(request)
        now = utcnow_naive()
        db = SessionLocal()
        try:
            active_jobs = (
                _jobs_query(db, owner)
                .filter(BackgroundToolJob.status == "running")
                .count()
            )
            scheduled_tasks = _tasks_query(db, owner).count()
            enabled_tasks = (
                _tasks_query(db, owner)
                .filter(ScheduledTask.status == "active")
                .count()
            )
            recent_failures = (
                _owned_runs_query(db, owner)
                .filter(
                    TaskRun.status == "error",
                    TaskRun.started_at >= now - timedelta(days=FAIL_WINDOW_DAYS),
                )
                .count()
            )
            # NotificationLog has no read/unread column — treat notifications
            # logged within the last 24h as "unread".
            unread_notifications = (
                _notifications_query(db, owner)
                .filter(NotificationLog.timestamp >= now - timedelta(hours=UNREAD_WINDOW_HOURS))
                .count()
            )
            return {
                "active_jobs": active_jobs,
                "scheduled_tasks": scheduled_tasks,
                "enabled_tasks": enabled_tasks,
                "recent_failures": recent_failures,
                "unread_notifications": unread_notifications,
            }
        finally:
            db.close()

    @router.get("/tasks")
    async def list_scheduled_tasks(request: Request):
        """The caller's scheduled tasks (Automations tab rows)."""
        owner = require_authenticated_request(request)
        db = SessionLocal()
        try:
            tasks = (
                _tasks_query(db, owner)
                .order_by(ScheduledTask.created_at.desc())
                .limit(TASKS_LIST_CAP)
                .all()
            )
            task_ids = [task.id for task in tasks]
            latest_status: dict[str, str] = {}
            if task_ids:
                # Newest TaskRun status per task in one grouped query.
                newest = (
                    db.query(
                        TaskRun.task_id.label("task_id"),
                        func.max(TaskRun.started_at).label("newest_started"),
                    )
                    .filter(TaskRun.task_id.in_(task_ids))
                    .group_by(TaskRun.task_id)
                    .subquery()
                )
                rows = (
                    db.query(TaskRun.task_id, TaskRun.status)
                    .join(
                        newest,
                        and_(
                            TaskRun.task_id == newest.c.task_id,
                            TaskRun.started_at == newest.c.newest_started,
                        ),
                    )
                    .all()
                )
                for task_id, status in rows:
                    latest_status.setdefault(task_id, status)
            return {"tasks": [_task_brief(task, latest_status.get(task.id)) for task in tasks]}
        finally:
            db.close()

    @router.post("/tasks/{task_id}/toggle")
    async def toggle_scheduled_task(request: Request, task_id: str):
        """Flip `enabled` (real schema: status active <-> paused) on the
        caller's task. 404 when the task is missing or owned by someone
        else, so task ids of other owners are not disclosed."""
        owner = require_authenticated_request(request)
        db = SessionLocal()
        try:
            task = db.query(ScheduledTask).filter(ScheduledTask.id == task_id).first()
            if not task or (owner and task.owner != owner):
                raise HTTPException(404, "Task not found")

            if (task.status or "") == "active":
                task.status = "paused"
                enabled = False
            else:
                # Re-enabling an admin-only housekeeping action needs the
                # same gate as /api/tasks/{id}/resume.
                if is_admin_only_task_action(task.task_type, task.action) and not owner_has_admin_task_privileges(owner):
                    raise HTTPException(403, f"Action '{task.action}' requires admin privileges")
                task.status = "active"
                enabled = True
                if (task.trigger_type or "schedule") == "schedule":
                    task.next_run = compute_next_run(
                        task.schedule,
                        task.scheduled_time,
                        task.scheduled_day,
                        task.scheduled_date,
                        cron_expression=task.cron_expression,
                    )
            db.commit()
            return {
                "ok": True,
                "id": task.id,
                "enabled": enabled,
                "status": task.status,
                "next_run": _iso(task.next_run),
            }
        finally:
            db.close()

    return router