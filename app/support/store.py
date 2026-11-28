# 文件说明：持久保存会话、人工工单、事件和操作，提供事务及权限校验。
"""Transactional support store. PostgreSQL in deployment, SQLite for local tests.

Every conversation mutation locks its control row. Messages and lifecycle events
share a durable, per-conversation sequence, allocated under that same lock.
No network/LLM call is performed while a transaction is open.
"""
from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4
from app.tasks.service import SCHEMA as TASK_SCHEMA, TaskService
from app.runtime.outbox import SCHEMA as JOB_SCHEMA, DurableJobs
from app.runtime.notifications import SCHEMA as NOTIFICATION_SCHEMA, enqueue as enqueue_notification
from app.runtime.maintenance import SCHEMA as MAINTENANCE_SCHEMA
from app.session.short_term import SCHEMA as CONTEXT_SCHEMA
from app.memory.runtime import SCHEMA as MEMORY_RUNTIME_SCHEMA
from app.memory.v3.schema import SCHEMA as MEMORY_V3_SCHEMA
from app.media.schema import SCHEMA as MEDIA_SCHEMA


class SupportError(Exception):
    def __init__(self, message, status=409):
        super().__init__(message)
        self.status = status


class BotInterrupted(SupportError):
    def __init__(self):
        super().__init__("会话控制状态已变化，旧 AI 任务已停止")


def now():
    return datetime.now(timezone.utc).isoformat()


def session_title(content, limit=60):
    """会话标题暂取用户第一句话；纯图片等无文字消息给出占位标题。"""
    lines = str(content or '').strip().splitlines()
    text = ' '.join(lines[0].split()) if lines else ''
    for index, char in enumerate(text):
        if char in '。！？!?；;':
            text = text[: index + 1]
            break
    if not text:
        return '未命名咨询'
    return text[:limit] + ('…' if len(text) > limit else '')


SCHEMA = (
    """CREATE TABLE IF NOT EXISTS support_staff (
        user_id TEXT PRIMARY KEY, role TEXT NOT NULL, enabled INTEGER NOT NULL DEFAULT 1)""",
    """CREATE TABLE IF NOT EXISTS support_staff_audit (
        audit_id TEXT PRIMARY KEY, actor TEXT NOT NULL, user_id TEXT NOT NULL,
        role TEXT NOT NULL, enabled INTEGER NOT NULL, created_at TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS support_conversations (
        session_id TEXT PRIMARY KEY, user_id TEXT NOT NULL,
        mode TEXT NOT NULL DEFAULT 'bot', control_version INTEGER NOT NULL DEFAULT 0,
        sequence INTEGER NOT NULL DEFAULT 0, ticket_id TEXT, bot_job_id TEXT, created_at TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS support_tickets (
        ticket_id TEXT PRIMARY KEY, session_id TEXT NOT NULL,
        status TEXT NOT NULL, assignee TEXT, reason TEXT NOT NULL,
        summary TEXT NOT NULL, version INTEGER NOT NULL DEFAULT 1,
        created_at TEXT NOT NULL, assigned_at TEXT, first_reply_at TEXT, resolved_at TEXT)""",
    """CREATE UNIQUE INDEX IF NOT EXISTS support_one_active_ticket
        ON support_tickets(session_id) WHERE status IN ('queued','in_progress','waiting_customer')""",
    """CREATE INDEX IF NOT EXISTS support_ticket_queue
        ON support_tickets(status, created_at)""",
    """CREATE TABLE IF NOT EXISTS support_events (
        session_id TEXT NOT NULL, sequence INTEGER NOT NULL,
        event_key TEXT NOT NULL, kind TEXT NOT NULL, actor TEXT NOT NULL,
        visibility TEXT NOT NULL, payload TEXT NOT NULL, created_at TEXT NOT NULL,
        PRIMARY KEY(session_id, sequence), UNIQUE(session_id, event_key))""",
    """CREATE TABLE IF NOT EXISTS support_operations (
        operation_id TEXT PRIMARY KEY, session_id TEXT NOT NULL,
        control_version INTEGER NOT NULL, tool TEXT NOT NULL, status TEXT NOT NULL,
        created_at TEXT NOT NULL, result TEXT)""",
    """CREATE INDEX IF NOT EXISTS support_message_history ON support_events(session_id,sequence DESC)
        WHERE kind='message'""",
    """CREATE INDEX IF NOT EXISTS support_operation_session ON support_operations(session_id)""",
    """CREATE TABLE IF NOT EXISTS support_bot_results (
        job_id TEXT PRIMARY KEY, session_id TEXT NOT NULL, response TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS support_bot_runs (
        job_id TEXT PRIMARY KEY, session_id TEXT NOT NULL, created_at TEXT NOT NULL)""",
) + TASK_SCHEMA + JOB_SCHEMA + NOTIFICATION_SCHEMA + MAINTENANCE_SCHEMA + CONTEXT_SCHEMA + MEMORY_RUNTIME_SCHEMA + MEMORY_V3_SCHEMA + MEDIA_SCHEMA
SCHEMA_VERSION = 26


class Tx:
    def __init__(self, connection, postgres, read_only=False):
        self.connection, self.postgres, self.read_only = connection, postgres, read_only

    def execute(self, sql, args=()):
        return self.connection.execute(sql.replace("?", "%s") if self.postgres else sql, args)

    def one(self, sql, args=()):
        row = self.execute(sql, args).fetchone()
        return dict(row) if row is not None else None

    def all(self, sql, args=()):
        return [dict(row) for row in self.execute(sql, args).fetchall()]


class SupportStore:
    def __init__(self, dsn):
        self.dsn = dsn
        self.postgres = not dsn.startswith("sqlite:///")
        self._initialized = False
        self._schema_lock = threading.Lock()
        self.tasks = TaskService(self)
        self.jobs = DurableJobs(self)

    @contextmanager
    def _connection(self, read_only=False):
        if self.postgres:
            from app.db import get_connection_pool
            from psycopg.rows import dict_row
            with get_connection_pool(self.dsn).connection() as conn:
                previous = conn.row_factory
                conn.row_factory = dict_row
                try:
                    if read_only:
                        conn.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY')
                    yield Tx(conn, True, read_only)
                finally:
                    conn.row_factory = previous
        else:
            path = self.dsn[len("sqlite:///"):]
            Path(path).parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(path, timeout=10)
            conn.row_factory = sqlite3.Row
            try:
                conn.execute('BEGIN' if read_only else 'BEGIN IMMEDIATE')
                yield Tx(conn, False, read_only)
                conn.commit()
            except BaseException:
                conn.rollback()
                raise
            finally:
                conn.close()

    def initialize(self):
        with self._schema_lock:
            if not self._initialized:
                with self._connection() as tx:
                    if self.postgres:
                        tx.execute("SELECT pg_advisory_xact_lock(82344710)")
                        exists = tx.one("SELECT to_regclass('support_schema_versions') AS name")['name']
                    else:
                        exists = tx.one("SELECT name FROM sqlite_master WHERE type='table' AND name='support_schema_versions'")
                    applied = tx.one('SELECT MAX(version) AS version FROM support_schema_versions')['version'] if exists else 0
                    if not applied or applied < SCHEMA_VERSION:
                        for sql in SCHEMA:
                            tx.execute(sql)
                        if applied and applied < 4:
                            field = "payload::jsonb->>'task_id'" if tx.postgres else "json_extract(payload,'$.task_id')"
                            tx.execute(f"""INSERT INTO support_task_messages(task_id,session_id,sequence)
                                SELECT {field},session_id,sequence FROM support_events
                                WHERE kind='message' AND {field} IS NOT NULL ON CONFLICT DO NOTHING""")
                        from app.tasks.migrations import migrate_task_storage
                        if (applied or 0) < 10:
                            migrate_task_storage(tx)
                        if (applied or 0) < 11:
                            from app.tasks.migrations import migrate_message_intake
                            migrate_message_intake(tx)
                        if (applied or 0) < 12:
                            from app.tasks.migrations import migrate_association
                            migrate_association(tx)
                        if (applied or 0) < 13:
                            from app.tasks.migrations import migrate_corrections
                            migrate_corrections(tx)
                        if (applied or 0) < 14:
                            from app.tasks.migrations import migrate_task_execution
                            migrate_task_execution(tx)
                        if (applied or 0) < 15:
                            from app.tasks.migrations import migrate_task_scheduling
                            migrate_task_scheduling(tx)
                        if (applied or 0) < 16:
                            from app.tasks.migrations import migrate_coordinated_replies
                            migrate_coordinated_replies(tx)
                        if (applied or 0) < 17:
                            from app.tasks.migrations import migrate_task_operations
                            migrate_task_operations(tx)
                        if (applied or 0) < 18:
                            from app.tasks.migrations import migrate_task_handoffs
                            migrate_task_handoffs(tx)
                        if (applied or 0) < 19:
                            from app.tasks.migrations import migrate_external_progress
                            migrate_external_progress(tx)
                        if (applied or 0) < 20:
                            from app.tasks.migrations import migrate_pipeline_rollout
                            migrate_pipeline_rollout(tx)
                        from app.observability.interactions import SCHEMA as TRACE_SCHEMA
                        for sql in TRACE_SCHEMA:
                            tx.execute(sql)
                        tx.execute('CREATE TABLE IF NOT EXISTS support_schema_versions (version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL)')
                        # Legacy Case data is deliberately discarded; task events remain authoritative.
                        tx.execute('DROP TABLE IF EXISTS case_archives')
                        tx.execute('DROP TABLE IF EXISTS case_snapshots')
                        # Retire old queue reservations; preserve receipts for audit.
                        tx.execute("""UPDATE support_conversations SET bot_job_id=NULL,
                            control_version=control_version+1 WHERE bot_job_id IN
                            (SELECT job_id FROM runtime_jobs WHERE kind='conversation')""")
                        tx.execute("""UPDATE runtime_jobs SET status=CASE WHEN status='running'
                            THEN 'interrupted' ELSE 'superseded' END,error='retired_pipeline',
                            finished_at=COALESCE(finished_at,0) WHERE kind='conversation'
                            AND status IN ('pending','dispatched','running')""")
                        tx.execute('INSERT INTO support_schema_versions VALUES (?,?) ON CONFLICT(version) DO NOTHING', (SCHEMA_VERSION, now()))
                self._initialized = True

    @contextmanager
    def transaction(self, read_only=False):
        self.initialize()
        with self._connection(read_only=read_only) as tx:
            if self.postgres:
                from app.tasks.rollout import DEPLOYMENT_LOCK
                tx.execute('SELECT pg_advisory_xact_lock_shared(?)', (DEPLOYMENT_LOCK,))
            yield tx

        # Export only committed observations; rollback must never create a reply log.
        for sid in getattr(tx, "trace_sessions", ()):
            from app.observability.interactions import export_session
            export_session(self, sid)

    def _control(self, tx, sid, user=None):
        row = tx.one("SELECT * FROM support_conversations WHERE session_id=?" +
                     (" FOR UPDATE" if self.postgres and not tx.read_only else ""), (sid,))
        if not row or (user is not None and row["user_id"] != user):
            raise SupportError("会话不存在", 404)
        return row

    def _event(self, tx, control, kind, actor, payload, *, private=False, key=None):
        key = key or str(uuid4())
        old = tx.one("SELECT * FROM support_events WHERE session_id=? AND event_key=?",
                     (control["session_id"], key))
        encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True)
        if old:
            if old["payload"] != encoded or old["actor"] != actor or old["kind"] != kind:
                raise SupportError("消息 ID 已用于不同内容")
            return old["sequence"]
        control["sequence"] += 1
        tx.execute("UPDATE support_conversations SET sequence=? WHERE session_id=?",
                   (control["sequence"], control["session_id"]))
        tx.execute("INSERT INTO support_events VALUES (?,?,?,?,?,?,?,?)",
                   (control["session_id"], control["sequence"], key, kind, actor,
                    "internal" if private else "public", encoded, now()))
        enqueue_notification(tx, control['session_id'], control['sequence'])
        from app.observability.interactions import support_event
        support_event(tx, control, kind, payload, private)
        if kind == 'message' and payload.get('task_id'):
            tx.execute('INSERT INTO support_task_messages VALUES (?,?,?) ON CONFLICT DO NOTHING',
                       (payload['task_id'], control['session_id'], control['sequence']))
        if kind == 'message' and not private:
            from app.config.settings import settings
            if settings.short_term_memory_enabled:
                from app.session.short_term import enqueue_context_job
                enqueue_context_job(tx, control, payload.get('task_id'))
            if settings.memory_enabled and payload.get('role') == 'user':
                from app.memory.runtime import enqueue_memory_job
                enqueue_memory_job(tx, control, payload)
        return control["sequence"]

    def ensure(self, sid, user, history=()):
        with self.transaction() as tx:
            inserted = tx.execute("""INSERT INTO support_conversations
                (session_id,user_id,created_at) VALUES (?,?,?) ON CONFLICT(session_id) DO NOTHING""",
                (sid, user, now())).rowcount
            c = self._control(tx, sid, user)
            if inserted:
                for index, message in enumerate(history):
                    if message.get("role") in {"user", "assistant"}:
                        self._event(tx, c, "message", user if message["role"] == "user" else "bot",
                                    {"role": message["role"], "content": message["content"]},
                                    key=f"legacy:{index}")
            return c

    def role(self, user):
        with self.transaction(read_only=True) as tx:
            return self._role(tx, user)

    def _role(self, tx, user):
        row = tx.one("SELECT role FROM support_staff WHERE user_id=? AND enabled=1", (user,))
        return row["role"] if row else "customer"

    def seed_staff(self, user, role):
        if role not in {"agent", "admin"}:
            raise ValueError("role must be agent or admin")
        with self.transaction() as tx:
            tx.execute("""INSERT INTO support_staff(user_id,role) VALUES (?,?)
                ON CONFLICT(user_id) DO UPDATE SET role=excluded.role,enabled=1""", (user, role))
            tx.execute("INSERT INTO support_staff_audit VALUES (?,?,?,?,?,?)", (str(uuid4()), "local_cli", user, role, 1, now()))

    def staff(self, actor):
        with self.transaction(read_only=True) as tx:
            if self._role(tx, actor) == "customer":
                raise SupportError("需要客服权限", 403)
            return tx.all("SELECT user_id,role,enabled FROM support_staff ORDER BY user_id")

    def update_staff(self, actor, user, role, enabled):
        with self.transaction() as tx:
            if self._role(tx, actor) != "admin":
                raise SupportError("需要管理员权限", 403)
            if user == actor and (not enabled or role != "admin"):
                raise SupportError("不能移除自己的管理员权限")
            tx.execute("""INSERT INTO support_staff VALUES (?,?,?) ON CONFLICT(user_id)
                DO UPDATE SET role=excluded.role,enabled=excluded.enabled""", (user, role, int(enabled)))
            tx.execute("INSERT INTO support_staff_audit VALUES (?,?,?,?,?,?)", (str(uuid4()), actor, user, role, int(enabled), now()))

    def _ticket(self, tx, c):
        return tx.one("SELECT * FROM support_tickets WHERE ticket_id=?", (c["ticket_id"],)) if c["ticket_id"] else None

    def _handoff(self, tx, c, reason, actor):
        # Serialize task progress commits against cross-session handoff without
        # taking other conversations' locks after a task lock.
        from app.tasks.provenance import revision
        revision(tx, c["user_id"], lock=True)
        ticket = self._ticket(tx, c)
        if ticket and c["mode"] != "bot":
            from app.tasks.handoffs import TaskHandoffs
            TaskHandoffs(self, c['user_id']).acquire(tx, c, ticket['ticket_id'])
            return ticket
        tid, timestamp = str(uuid4()), now()
        recent = tx.all("""SELECT payload FROM support_events WHERE session_id=? AND kind='message'
            AND visibility='public' ORDER BY sequence DESC LIMIT 12""", (c["session_id"],))
        summary = "\n".join(json.loads(r["payload"])["content"][:400] for r in reversed(recent))
        tx.execute("""INSERT INTO support_tickets
            (ticket_id,session_id,status,reason,summary,created_at) VALUES (?,?,'queued',?,?,?)""",
            (tid, c["session_id"], reason, summary or "用户请求人工协助", timestamp))
        tx.execute("""UPDATE support_conversations SET mode='handoff_pending',
            control_version=control_version+1,ticket_id=?,bot_job_id=NULL WHERE session_id=?""", (tid, c["session_id"]))
        c.update(mode="handoff_pending", ticket_id=tid, control_version=c["control_version"] + 1)
        self.jobs.supersede(tx, c)
        self.tasks.freeze(tx, c, actor)
        from app.tasks.handoffs import TaskHandoffs
        TaskHandoffs(self, c['user_id']).acquire(tx, c, tid)
        self._event(tx, c, "support_state", actor,
                    {"mode": c["mode"], "ticket_id": tid, "status": "queued", "reason": reason})
        return self._ticket(tx, c)

    def handoff(self, sid, user, reason="customer_requested"):
        with self.transaction() as tx:
            c = self._control(tx, sid, user)
            self._handoff(tx, c, reason, user)
            return self._state(tx, c)

    def _state(self, tx, c):
        ticket = self._ticket(tx, c)
        public_ticket = {k: ticket[k] for k in ("ticket_id", "status", "assignee", "created_at", "version")} if ticket else None
        return {"session_id": c["session_id"], "mode": c["mode"], "control_version": c["control_version"],
                "cursor": c["sequence"], "ticket": public_ticket}

    def state(self, sid, user):
        with self.transaction(read_only=True) as tx:
            return self._state(tx, self._control(tx, sid, user))

    def operation_status(self, sid, user, operation_id):
        """Read a receipt only within the authenticated conversation."""
        with self.transaction(read_only=True) as tx:
            self._control(tx, sid, user)
            op = tx.one('SELECT tool,status,result FROM support_operations '
                        'WHERE session_id=? AND operation_id=?', (sid, operation_id))
            if not op:
                return {'status': 'unknown', 'note': '未找到当前会话的操作记录，不能据此重试'}
            return {'action': op['tool'], 'status': op['status'],
                    'result': json.loads(op['result']) if op['result'] else None}

    def resume(self, sid, user):
        with self.transaction() as tx:
            c = self._control(tx, sid, user)
            if c["mode"] == "bot":
                return self._state(tx, c)
            from app.tasks.provenance import revision
            from app.tasks.handoffs import TaskHandoffs
            revision(tx, user, lock=True)
            handoffs = TaskHandoffs(self, user)
            handoffs.require_resumable(tx, c['ticket_id'])
            # Unknown or in-flight effects must be reconciled before enabling new bot mutations.
            if tx.one("SELECT operation_id FROM support_operations WHERE session_id=? AND status IN ('running','unknown') LIMIT 1", (sid,)):
                raise SupportError("仍有执行中或结果待核实的业务操作，请先由客服核实")
            ticket = self._ticket(tx, c)
            target = "cancelled" if ticket["status"] == "queued" else "resolved"
            tx.execute("UPDATE support_tickets SET status=?,resolved_at=?,version=version+1 WHERE ticket_id=?",
                       (target, now(), ticket["ticket_id"]))
            tx.execute("UPDATE support_conversations SET mode='bot',control_version=control_version+1,ticket_id=NULL WHERE session_id=?", (sid,))
            c.update(mode="bot", ticket_id=None, control_version=c["control_version"] + 1)
            self._event(tx, c, "support_state", user, {"mode": "bot", "status": target},
                        key=f"ticket-closed:{ticket['ticket_id']}")
            self.tasks.archive_ticket(tx, c, ticket['ticket_id'], c['sequence'])
            handoffs.release(tx, c, ticket['ticket_id'])
            return self._state(tx, c)


    def _ticket_view(self, tx, c, actor, tid):
        ticket = tx.one("SELECT * FROM support_tickets WHERE ticket_id=? AND session_id=?", (tid, c["session_id"]))
        role = self._role(tx, actor)
        if not ticket or role == "customer" or (role != "admin" and ticket["assignee"] != actor):
            raise SupportError("请先领取工单", 403)
        if c["ticket_id"] == tid:
            return ticket, c["sequence"], self._state(tx, c), None
        closed = tx.one("SELECT sequence,created_at FROM support_events WHERE session_id=? AND event_key=?",
                        (c["session_id"], f"ticket-closed:{tid}"))
        if not closed:
            raise SupportError("工单历史边界缺失，请联系管理员", 409)
        state = {"session_id": c["session_id"], "mode": "archived", "cursor": closed["sequence"],
                 "ticket": {k: ticket[k] for k in ("ticket_id", "status", "assignee", "created_at", "version")}}
        return ticket, closed["sequence"], state, closed["created_at"]

    def events(self, sid, user, after=0, limit=100, *, staff=False, ticket_id=None):
        with self.transaction(read_only=True) as tx:
            c = self._control(tx, sid, None if staff else user)
            ceiling, state = c["sequence"], self._state(tx, c)
            if staff:
                if ticket_id:
                    _, ceiling, state, _ = self._ticket_view(tx, c, user, ticket_id)
                else:
                    self._authorize_ticket(tx, c, user)
            rows = tx.all("""SELECT * FROM support_events WHERE session_id=? AND sequence>? AND sequence<=?
                """ + ("" if staff else "AND visibility='public' ") + "ORDER BY sequence LIMIT ?", (sid, after, ceiling, limit))
            for row in rows:
                row["payload"] = json.loads(row["payload"])
            # Advance only through returned events. Internal trailing events can be skipped safely.
            cursor = rows[-1]["sequence"] if len(rows) == limit else ceiling
            return {"events": rows, "cursor": cursor, "state": state}

    def context(self, sid, user, *, query=''):
        from app.config.settings import settings
        if settings.short_term_memory_enabled:
            from app.session.short_term import ContextService
            return ContextService(self).build(sid, user, query=query)
        with self.transaction(read_only=True) as tx:
            self._control(tx, sid, user)
            rows = tx.all("""SELECT payload FROM support_events WHERE session_id=? AND kind='message'
                AND visibility='public' ORDER BY sequence DESC LIMIT 40""", (sid,))
            messages = [{"role": p["role"] if p["role"] == "user" else "assistant", "content": p["content"]}
                        for p in (json.loads(r["payload"]) for r in reversed(rows))]
            return messages

    def transcript(self, sid, user, before=None, limit=50, *, staff=False, ticket_id=None):
        """Bootstrap from a bounded snapshot, then seek backwards through messages.

        Snapshot state, tasks and the SSE cursor share one read transaction;
        changes committed afterwards are recovered by incremental event delivery.
        """
        if not 1 <= limit <= 100 or before is not None and before < 1:
            raise SupportError('历史分页参数不合法', 422)
        with self.transaction(read_only=True) as tx:
            c = self._control(tx, sid, None if staff else user)
            ceiling, state = c['sequence'], self._state(tx, c)
            if staff:
                if ticket_id:
                    _, ceiling, state, _ = self._ticket_view(tx, c, user, ticket_id)
                else:
                    self._authorize_ticket(tx, c, user)
            upper = min(before, ceiling + 1) if before is not None else ceiling + 1
            rows = tx.all("SELECT * FROM support_events WHERE session_id=? AND sequence<? AND kind='message' " +
                          ('' if staff else "AND visibility='public' ") + 'ORDER BY sequence DESC LIMIT ?',
                          (sid, upper, limit + 1))
            page = rows[:limit]
            next_before = page[-1]['sequence'] if len(rows) > limit else None
            for row in page:
                row['payload'] = json.loads(row['payload'])
            snapshot = {}
            if before is None:
                snapshot = self.tasks.ticket_snapshot(tx, c, ticket_id, ceiling) if state['mode'] == 'archived' else self.tasks.snapshot(tx, c)
            return {'events': list(reversed(page)), 'cursor': ceiling, 'state': state,
                    'next_before': next_before, **snapshot}

    def public_history(self, sid, user):
        """Compatibility endpoint returns full history, not the bounded LLM context."""
        with self.transaction(read_only=True) as tx:
            self._control(tx, sid, user)
            rows = tx.all("SELECT payload FROM support_events WHERE session_id=? AND kind='message' AND visibility='public' ORDER BY sequence", (sid,))
            return [{"role": p["role"], "content": p["content"]} for p in (json.loads(r["payload"]) for r in rows)]

    def list_sessions(self, user, limit=50, offset=0):
        """Summarize the authenticated user's conversations for the sidebar.

        Only conversations with at least one public user message are listed: opening
        the chat creates a control row, but an empty session has no history to show.
        Internal notes never contribute to the title, count or activity timestamp.
        """
        if not 1 <= limit <= 100 or offset < 0:
            raise SupportError('历史分页参数不合法', 422)
        # Public user messages are the only events whose actor is the session owner.
        # Avoiding JSON operators keeps the query identical on SQLite and PostgreSQL.
        with self.transaction(read_only=True) as tx:
            rows = tx.all("""SELECT c.session_id,c.created_at,c.mode,
                (SELECT e.payload FROM support_events e WHERE e.session_id=c.session_id
                    AND e.kind='message' AND e.visibility='public' AND e.actor=c.user_id
                    ORDER BY e.sequence ASC LIMIT 1) AS first_message,
                (SELECT e.created_at FROM support_events e WHERE e.session_id=c.session_id
                    AND e.kind='message' AND e.visibility='public'
                    ORDER BY e.sequence DESC LIMIT 1) AS last_activity,
                (SELECT COUNT(*) FROM support_events e WHERE e.session_id=c.session_id
                    AND e.kind='message' AND e.visibility='public') AS message_count
                FROM support_conversations c WHERE c.user_id=? AND EXISTS (
                    SELECT 1 FROM support_events e WHERE e.session_id=c.session_id
                    AND e.kind='message' AND e.visibility='public' AND e.actor=c.user_id)
                ORDER BY c.created_at DESC""", (user,))
        sessions = []
        for row in rows:
            first = json.loads(row['first_message']) if row['first_message'] else {}
            activity = row['last_activity'] or row['created_at']
            content = first.get('content') if first.get('role') == 'user' else ''
            sessions.append({'session_id': row['session_id'], 'title': session_title(content),
                             'created_at': row['created_at'], 'last_activity': activity,
                             'message_count': row['message_count'], 'mode': row['mode']})
        sessions.sort(key=lambda item: item['last_activity'], reverse=True)
        end = offset + limit
        return {'sessions': sessions[offset:end], 'next_offset': end if len(sessions) > end else None}

    def _authorize_ticket(self, tx, c, actor, *, queue_ok=False):
        role = self._role(tx, actor)
        ticket = self._ticket(tx, c)
        if not ticket or role == "customer" or (role != "admin" and ticket["assignee"] != actor and not (queue_ok and ticket["status"] == "queued")):
            raise SupportError("无权处理该工单", 403)
        return ticket

    def list_tickets(self, actor, view="queue", offset=0, limit=30):
        with self.transaction(read_only=True) as tx:
            role = self._role(tx, actor)
            if role == "customer" or (view == "all" and role != "admin"):
                raise SupportError("无权查看工单", 403)
            where, args = ("t.status='queued'", []) if view == "queue" else (("t.assignee=?", [actor]) if view == "mine" else ("1=1", []))
            # Queue preview deliberately excludes transcript, summary and user identity.
            return tx.all("SELECT t.ticket_id,t.status,t.reason,t.assignee,t.version,t.created_at,t.assigned_at,t.first_reply_at,t.resolved_at FROM support_tickets t WHERE " + where +
                          " ORDER BY t.created_at DESC LIMIT ? OFFSET ?", (*args, limit, offset))

    def detail(self, tid, actor):
        with self.transaction(read_only=True) as tx:
            t = tx.one("SELECT session_id FROM support_tickets WHERE ticket_id=?", (tid,))
            if not t:
                raise SupportError("工单不存在", 404)
            c = self._control(tx, t["session_id"])
            ticket, ceiling, state, closed_at = self._ticket_view(tx, c, actor, tid)
            operations = tx.all("SELECT * FROM support_operations WHERE session_id=? AND created_at<=? ORDER BY created_at",
                                (c["session_id"], closed_at or now()))
            evidence = tx.all("SELECT payload,created_at FROM support_events WHERE session_id=? AND sequence<=? AND kind='tool_evidence' ORDER BY sequence DESC LIMIT 20", (c["session_id"], ceiling))
            from app.tasks.handoffs import TaskHandoffs
            return {"ticket": ticket, "state": state, "operations": operations,
                    "task_handovers": TaskHandoffs(self, c['user_id']).ticket_view(tx, tid),
                    "tasks": self.tasks.ticket_snapshot(tx, c, tid, ceiling)["tasks"],
                    "evidence": [{**json.loads(e["payload"]), "created_at": e["created_at"]} for e in evidence]}

    def change(self, tid, actor, version, action, assignee=None):
        with self.transaction() as tx:
            ticket = tx.one("SELECT * FROM support_tickets WHERE ticket_id=?", (tid,))
            if not ticket:
                raise SupportError("工单不存在", 404)
            c = self._control(tx, ticket["session_id"])
            if c["ticket_id"] != tid or c["mode"] == "bot":
                raise SupportError("工单已退出人工处理")
            ticket = self._authorize_ticket(tx, c, actor, queue_ok=action == "claim")
            if ticket["version"] != version:
                raise SupportError("工单已更新，请刷新后重试")
            timestamp = now()
            target, owner = ticket["status"], ticket["assignee"]
            if action == "claim":
                if target != "queued":
                    raise SupportError("工单已被领取")
                target, owner = "in_progress", actor
            elif action == "assign":
                if self._role(tx, actor) != "admin":
                    raise SupportError("需要管理员权限", 403)
                if self._role(tx, assignee) == "customer":
                    raise SupportError("目标客服不存在或已停用", 422)
                target, owner = "in_progress", assignee
            elif action in {"waiting_customer", "resolved"}:
                if target not in {"in_progress", "waiting_customer"}:
                    raise SupportError("当前状态不能执行该操作")
                target = action
            elif action == "requeue":
                if target not in {"in_progress", "waiting_customer"}:
                    raise SupportError("当前状态不能退回队列")
                target, owner = "queued", None
            else:
                raise SupportError("不支持的工单操作", 422)
            tx.execute("""UPDATE support_tickets SET status=?,assignee=?,version=version+1,
                assigned_at=?,resolved_at=? WHERE ticket_id=?""",
                (target, owner, (timestamp if owner else None) if action in {"claim", "assign", "requeue"} else ticket["assigned_at"],
                 timestamp if target == "resolved" else None, tid))
            c["mode"] = "handoff_pending" if target == "queued" else "human"
            tx.execute("UPDATE support_conversations SET mode=? WHERE session_id=?", (c["mode"], c["session_id"]))
            self._event(tx, c, "support_state", actor, {"mode": c["mode"], "status": target, "assignee": owner, "action": action})
            return self._state(tx, c)

    def reply(self, tid, actor, content, message_id, private=False):
        with self.transaction() as tx:
            t = tx.one("SELECT session_id FROM support_tickets WHERE ticket_id=?", (tid,))
            if not t:
                raise SupportError("工单不存在", 404)
            c = self._control(tx, t["session_id"])
            ticket = self._authorize_ticket(tx, c, actor)
            if c["ticket_id"] != tid or c["mode"] != "human" or ticket["status"] not in {"in_progress", "waiting_customer"}:
                raise SupportError("工单当前不能回复")
            seq = self._event(tx, c, "message", actor,
                              {"role": "agent", "content": content, "ticket_id": tid, "internal": private},
                              private=private, key=f"staff:{actor}:{message_id}")
            if not private:
                tx.execute("UPDATE support_tickets SET first_reply_at=COALESCE(first_reply_at,?) WHERE ticket_id=?", (now(), tid))
            return {"sequence": seq}

    def check_bot(self, sid, user, version):
        with self.transaction(read_only=True) as tx:
            self._check(tx, sid, user, version)

    def _check(self, tx, sid, user, version):
        c = self._control(tx, sid, user)
        if c["mode"] != "bot" or c["control_version"] != version:
            raise BotInterrupted()
        return c


    def mark_unknown(self, oid, actor, evidence):
        """Operator attests the old executor stopped; never automatically retry it."""
        with self.transaction() as tx:
            if self._role(tx, actor) != "admin":
                raise SupportError("需要管理员权限", 403)
            op = tx.one("SELECT * FROM support_operations WHERE operation_id=?", (oid,))
            if not op:
                raise SupportError("操作不存在", 404)
            c = self._control(tx, op["session_id"])
            if c["mode"] == "bot":
                raise SupportError("请先转人工，停止该会话机器人执行")
            changed = tx.execute("UPDATE support_operations SET status='unknown' WHERE operation_id=? AND status='running'", (oid,)).rowcount
            if not changed:
                raise SupportError("操作状态已变化，请刷新")
            self._event(tx, c, "executor_stopped", actor, {"operation_id": oid, "evidence": evidence}, private=True)

    def reconcile(self, oid, actor, status, evidence):
        with self.transaction() as tx:
            if self._role(tx, actor) != "admin":
                raise SupportError("需要管理员核实", 403)
            op = tx.one("SELECT * FROM support_operations WHERE operation_id=?", (oid,))
            if not op or op["status"] != "unknown":
                raise SupportError("只能核实结果未知的操作；执行中的任务须先确认已终止")
            c = self._control(tx, op["session_id"])
            changed = tx.execute("UPDATE support_operations SET status=?,result=? WHERE operation_id=? AND status='unknown'",
                                 (status, json.dumps({"manual_evidence": evidence, "actor": actor}), oid)).rowcount
            if not changed:
                raise SupportError("操作状态已变化，请刷新")
            self._event(tx, c, "operation_reconciled", actor, {"operation_id": oid, "status": status, "evidence": evidence}, private=True)
            tx.execute("DELETE FROM task_operation_resources WHERE operation_id=?", (oid,))
