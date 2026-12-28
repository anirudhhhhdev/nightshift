"""Every database operation. The queue rules live in SQL, so that they hold with any number of workers."""
import datetime as dt

from cryptography.fernet import Fernet, InvalidToken
from psycopg.errors import UniqueViolation
from psycopg.types.json import Jsonb

ACTIVE = ("RUNNING", "RECOVERING")
OPEN = ("PENDING", "QUEUED", "RUNNING", "PAUSED", "WAITING_FOR_APPROVAL", "BLOCKED", "RECOVERING")
MEMORY_KINDS = (
    "architecture", "decision", "requirement", "completed_feature", "pending_feature",
    "code_structure", "build", "test_result", "error", "next_action",
)  # fmt: skip
DEFAULTS = {"milestone_alerts": True, "agent_paused": False, "monthly_budget_cents": 1000, "restart_after": None}


class LeaseLost(Exception):
    """Another worker owns the task now, so this one must stop touching it."""


class Store:
    def __init__(self, pool, config):
        self.pool, self.config = pool, config
        self.fernet = Fernet(config.fernet_key)

    def all(self, sql, *args):
        with self.pool.connection() as c:
            return c.execute(sql, args).fetchall()

    def one(self, sql, *args):
        with self.pool.connection() as c:
            return c.execute(sql, args).fetchone()

    def run(self, sql, *args):
        with self.pool.connection() as c:
            return c.execute(sql, args).rowcount

    # settings and credentials
    def get(self, key):
        row = self.one("SELECT value FROM settings WHERE key=%s", key)
        return row["value"] if row else DEFAULTS.get(key)

    def set(self, key, value):
        self.run("INSERT INTO settings VALUES (%s,%s) ON CONFLICT (key) DO UPDATE SET value=excluded.value", key, Jsonb(value))

    def seal(self, secret):
        return self.fernet.encrypt(secret.encode()).decode()

    def unseal(self, sealed):
        try:
            return self.fernet.decrypt(sealed.encode()).decode()
        except InvalidToken:
            raise RuntimeError("A stored secret cannot be decrypted: APP_SECRET has changed") from None

    def put_credential(self, name, secret):
        self.run(
            "INSERT INTO credentials(name,ciphertext) VALUES (%s,%s) ON CONFLICT (name) DO UPDATE SET ciphertext=excluded.ciphertext, updated_at=now()",
            name, self.seal(secret),
        )  # fmt: skip

    def credential(self, name):
        row = self.one("SELECT ciphertext FROM credentials WHERE name=%s", name)
        return self.unseal(row["ciphertext"]) if row else None

    # logs
    def log(self, task_id, message, level="info"):
        self.run("INSERT INTO task_events(task_id,level,message) VALUES (%s,%s,%s)", task_id, level, message[:4000])

    def audit(self, actor, action, target=""):
        self.run("INSERT INTO audit_log(actor,action,target) VALUES (%s,%s,%s)", actor, action, str(target)[:500])

    def notify(self, kind, message, dedupe_key):
        if kind == "milestone" and not self.get("milestone_alerts"):
            return
        self.run(
            "INSERT INTO notifications(kind,message,dedupe_key) VALUES (%s,%s,%s) ON CONFLICT DO NOTHING",
            kind, message[:1500], dedupe_key,
        )  # fmt: skip

    # tasks
    def add_task(self, project_id, title, description, *, priority=2, budget_cents=200, max_minutes=90, hold=False,
                 created_by="owner", dedupe_key=None, parent=None):  # fmt: skip
        """Returns the new task's id, or None when a task with this dedupe_key exists."""
        row = self.one(
            """INSERT INTO tasks(project_id,title,description,priority,budget_cents,max_minutes,status,created_by,dedupe_key,parent_task_id)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT (dedupe_key) DO NOTHING RETURNING id""",
            project_id, title, description, priority, budget_cents, max_minutes, "PENDING" if hold else "QUEUED", created_by, dedupe_key, parent,
        )  # fmt: skip
        return row and row["id"]

    def task(self, task_id):
        return self.one("SELECT * FROM tasks WHERE id=%s", task_id)

    def project(self, project_id):
        return self.one("SELECT * FROM projects WHERE id=%s", project_id)

    def claim(self, worker):
        """Take the most urgent due task. Work already started goes before new work."""
        paused = bool(self.get("agent_paused"))
        try:
            with self.pool.connection() as c:
                return c.execute(CLAIM, {"w": worker, "s": self.config.lease_seconds, "paused": paused}).fetchone()
        except UniqueViolation:  # another worker started a task of the same project in the same instant
            return None

    def extend_lease(self, task):
        return self.run(
            "UPDATE tasks SET lease_expires_at=now()+%s*interval '1 second' WHERE id=%s AND lease_token=%s AND lease_expires_at IS NOT NULL",
            self.config.lease_seconds, task["id"], task["lease_token"],
        ) == 1  # fmt: skip

    def save(self, task, **fields):
        """Write to a task this worker holds. The lease token stops a worker that was presumed dead."""
        columns = ", ".join(f"{name}=%s" for name in fields)
        values = [Jsonb(v) if isinstance(v, dict) else v for v in fields.values()]
        row = self.one(f"UPDATE tasks SET {columns} WHERE id=%s AND lease_token=%s RETURNING *", *values, task["id"], task["lease_token"])
        if not row:
            raise LeaseLost(f"task {task['id']}")
        task.update(row)

    def release(self, task, delay=0, **fields):
        due = dt.datetime.now(dt.UTC) + dt.timedelta(seconds=delay)
        self.save(task, lease_owner=None, lease_expires_at=None, next_check_at=due, **fields)

    # outside actions
    def once(self, task, key, operation, do, find=None):
        """Run an outside action once. After a crash part-way, `find` looks at the real world before anything is repeated."""
        row = self.one(
            "INSERT INTO execution_records(key,task_id,operation,state) VALUES (%s,%s,%s,'started') ON CONFLICT (key) DO UPDATE SET attempts=execution_records.attempts+1 RETURNING *",
            key, task["id"], operation,
        )  # fmt: skip
        if row["state"] == "succeeded":
            return row["result"]
        result = None
        if row["attempts"] > 1 and find:
            result = find()
            if result is not None:
                self.recovery(task, f"{operation} was interrupted", "It had taken effect, so it was not repeated.")
        if result is None:
            if not self.extend_lease(task):
                raise LeaseLost(f"task {task['id']}")
            result = do()
        self.run("UPDATE execution_records SET state='succeeded', result=%s, finished_at=now() WHERE key=%s", Jsonb(result), key)
        return result

    def recovery(self, task, reason, finding):
        self.run(
            "INSERT INTO recovery_log(task_id,worker,reason,finding) VALUES (%s,%s,%s,%s)",
            task["id"], task.get("lease_owner") or "-", reason, finding,
        )  # fmt: skip

    def recover_expired(self, worker):
        """Mark tasks whose worker stopped renewing its lease. The next claim checks the outside world and resumes."""
        rows = self.all(
            """UPDATE tasks SET status='RECOVERING', next_check_at=now(), lease_owner=NULL, lease_expires_at=NULL, lease_token=lease_token+1
               WHERE status IN ('RUNNING','RECOVERING') AND lease_expires_at < now() RETURNING id, stage"""
        )
        for r in rows:
            self.run(
                "INSERT INTO recovery_log(task_id,worker,reason,finding) VALUES (%s,%s,%s,%s)",
                r["id"], worker, "The worker holding this task stopped responding", f"Lock released. Resuming from stage {r['stage']}.",
            )  # fmt: skip
            self.log(r["id"], f"Recovering: the previous worker stopped during {r['stage']}", "warning")
        return [r["id"] for r in rows]

    # approvals
    def request_approval(self, task, key, category, action, reason="", event_id=None, reply_kind=None):
        row = self.one(
            """INSERT INTO approvals(task_id,dedupe_key,category,action,reason,event_id,reply_kind) VALUES (%s,%s,%s,%s,%s,%s,%s)
               ON CONFLICT (dedupe_key) DO UPDATE SET dedupe_key=excluded.dedupe_key RETURNING *""",
            task["id"], key, category, action[:2000], reason[:2000], event_id, reply_kind,
        )  # fmt: skip
        if row["status"] == "pending":
            self.notify("approval_needed", f"Approval needed for task #{task['id']} ({task['title']}): {action[:300]}", f"approval:{row['id']}")
        return row

    def decide(self, approval_id, approved, actor):
        with self.pool.connection() as c, c.transaction():
            row = c.execute(
                "UPDATE approvals SET status=%s, decided_at=now(), decided_by=%s WHERE id=%s AND status='pending' RETURNING task_id",
                ("approved" if approved else "rejected", actor, approval_id),
            ).fetchone()
            if row:
                c.execute(
                    """UPDATE tasks SET status='QUEUED', next_check_at=now() WHERE id=%s AND status='WAITING_FOR_APPROVAL'
                       AND NOT EXISTS (SELECT 1 FROM approvals WHERE task_id=%s AND status='pending')""",
                    (row["task_id"], row["task_id"]),
                )
        return row

    # changes on Render and Vercel
    def ask_host(self, project_id, host, operation, summary, *, approved=False, by="worker", reason="", params=None, secret=None, task_id=None, dedupe_key=None):
        """Write down a host change. The worker carries it out once it is approved. Returns None when it was already written down."""
        row = self.one(
            """INSERT INTO host_actions(project_id,task_id,host,operation,summary,reason,params,secret,status,requested_by,decided_by,dedupe_key)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT (dedupe_key) DO NOTHING RETURNING *""",
            project_id, task_id, host, operation, summary, reason[:2000], Jsonb(params or {}), self.seal(secret) if secret else None,
            "approved" if approved else "waiting", by, by if approved else None, dedupe_key,
        )  # fmt: skip
        if row and not approved:
            self.notify("approval_needed", f"Approval needed: {summary}", f"host-approval:{row['id']}")
        return row

    def rolled_back(self, project_id, host):
        """Whether Nightshift ever took this project back a version there. Hosts then stop publishing new versions by themselves."""
        return bool(self.one("SELECT 1 AS x FROM host_actions WHERE project_id=%s AND host=%s AND operation='rollback' AND status IN ('following','done') LIMIT 1", project_id, host))

    # money
    def month_spent(self):
        return self.one("SELECT coalesce(sum(cost_cents),0)::int AS c FROM usage_records WHERE created_at >= date_trunc('month', now())")["c"]

    def reserved(self, but_task):
        """What sessions already open could still spend."""
        return self.one(
            """SELECT coalesce(sum(greatest(t.budget_cents - coalesce(u.c,0), 0)),0)::int AS c FROM tasks t
               LEFT JOIN (SELECT task_id, sum(cost_cents) AS c FROM usage_records GROUP BY 1) u ON u.task_id=t.id
               WHERE t.id<>%s AND t.checkpoint ? 'session_id' AND t.stage='AGENT' AND t.status IN ('RUNNING','RECOVERING','QUEUED','WAITING_FOR_APPROVAL')""",
            but_task,
        )["c"]

    def record_usage(self, task, session_id, usage):
        self.run(
            """INSERT INTO usage_records(session_id,task_id,cost_cents,input_tokens,output_tokens,active_seconds) VALUES (%s,%s,%s,%s,%s,%s)
               ON CONFLICT (session_id) DO UPDATE SET cost_cents=excluded.cost_cents, input_tokens=excluded.input_tokens,
                 output_tokens=excluded.output_tokens, active_seconds=excluded.active_seconds, updated_at=now()""",
            session_id, task["id"], usage["cost_cents"], usage["input_tokens"], usage["output_tokens"], usage["active_seconds"],
        )  # fmt: skip

    # memory
    def remember(self, project_id, kind, title, content):
        self.run(
            """INSERT INTO project_memory VALUES (%s,%s,%s,%s,now()) ON CONFLICT (project_id,kind,title)
               DO UPDATE SET content=excluded.content, updated_at=now()""",
            project_id, kind, title[:200], content[:4000],
        )  # fmt: skip

    def memory(self, project_id, limit=60):
        return self.all("SELECT * FROM project_memory WHERE project_id=%s ORDER BY updated_at DESC LIMIT %s", project_id, limit)

    # workers
    def beat(self, worker, current_task=None):
        self.run(
            """INSERT INTO workers(id,current_task) VALUES (%s,%s) ON CONFLICT (id)
               DO UPDATE SET heartbeat_at=now(), current_task=excluded.current_task""",
            worker, current_task,
        )  # fmt: skip

    def stop_worker(self, worker):
        self.run("UPDATE workers SET stopped_at=now(), current_task=NULL WHERE id=%s", worker)

    def crashed_workers(self):
        """Workers that went silent without saying goodbye. Each is reported once."""
        return self.all(
            """UPDATE workers SET alerted=true WHERE stopped_at IS NULL AND NOT alerted
               AND heartbeat_at < now() - interval '2 minutes' RETURNING id, heartbeat_at, current_task"""
        )


CLAIM = """
WITH pick AS (
  SELECT t.id FROM tasks t JOIN projects p ON p.id=t.project_id
  WHERE (t.lease_expires_at IS NULL OR t.lease_expires_at < now())
    AND t.status IN ('QUEUED','RUNNING','RECOVERING')
    AND (t.control IS NOT NULL OR (t.next_check_at <= now() AND NOT p.paused AND NOT %(paused)s))
    AND (t.status <> 'QUEUED' OR NOT EXISTS (
         SELECT 1 FROM tasks o WHERE o.project_id=t.project_id AND o.status IN ('RUNNING','RECOVERING')))
  ORDER BY t.control IS NULL, t.status='QUEUED', t.priority, t.next_check_at, t.id
  FOR UPDATE OF t SKIP LOCKED LIMIT 1)
UPDATE tasks t SET status=CASE WHEN t.status='QUEUED' THEN 'RUNNING' ELSE t.status END,
  lease_owner=%(w)s, lease_token=t.lease_token+1, lease_expires_at=now()+%(s)s*interval '1 second',
  last_execution_at=now(), started_at=coalesce(t.started_at,now())
FROM pick WHERE t.id=pick.id RETURNING t.*
"""
