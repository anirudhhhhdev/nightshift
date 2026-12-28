-- Applied at every start inside one transaction, under an advisory lock. Every statement is safe to repeat.
CREATE TABLE IF NOT EXISTS users (
  id bigserial PRIMARY KEY,
  username text NOT NULL UNIQUE,
  password_hash text NOT NULL,
  role text NOT NULL CHECK (role IN ('owner','viewer')),
  created_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS web_sessions (
  token_hash text PRIMARY KEY,
  user_id bigint NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  csrf text NOT NULL,
  expires_at timestamptz NOT NULL
);
CREATE TABLE IF NOT EXISTS login_attempts (ip text NOT NULL, at timestamptz NOT NULL DEFAULT now());
CREATE INDEX IF NOT EXISTS login_attempts_ip ON login_attempts(ip, at);

CREATE TABLE IF NOT EXISTS settings (key text PRIMARY KEY, value jsonb NOT NULL);
CREATE TABLE IF NOT EXISTS credentials (name text PRIMARY KEY, ciphertext text NOT NULL, updated_at timestamptz NOT NULL DEFAULT now());

CREATE TABLE IF NOT EXISTS projects (
  id bigserial PRIMARY KEY,
  name text NOT NULL,
  repo text NOT NULL UNIQUE,
  default_branch text NOT NULL DEFAULT 'main',
  is_private boolean NOT NULL DEFAULT false,
  goal text NOT NULL DEFAULT '',
  paused boolean NOT NULL DEFAULT false,
  auto_merge boolean NOT NULL DEFAULT false,
  health_urls text[] NOT NULL DEFAULT '{}',
  render_service_id text,
  vercel_project_id text,
  env_var_names text[] NOT NULL DEFAULT '{}',
  database_kind text,
  created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS tasks (
  id bigserial PRIMARY KEY,
  project_id bigint NOT NULL REFERENCES projects(id),
  title text NOT NULL,
  description text NOT NULL,
  priority int NOT NULL DEFAULT 2 CHECK (priority BETWEEN 0 AND 5),
  status text NOT NULL DEFAULT 'QUEUED' CHECK (status IN
    ('PENDING','QUEUED','RUNNING','PAUSED','WAITING_FOR_APPROVAL','BLOCKED','FAILED','RECOVERING','COMPLETED')),
  created_at timestamptz NOT NULL DEFAULT now(),
  started_at timestamptz,
  last_execution_at timestamptz,
  completed_at timestamptz,
  stage text NOT NULL DEFAULT 'PREPARE',
  progress int NOT NULL DEFAULT 0 CHECK (progress BETWEEN 0 AND 100),
  checkpoint jsonb NOT NULL DEFAULT '{}',
  error text,
  blocked_on text,
  retry_count int NOT NULL DEFAULT 0,
  max_retries int NOT NULL DEFAULT 5,
  required_permissions text[] NOT NULL DEFAULT '{}',
  budget_cents int NOT NULL CHECK (budget_cents > 0),
  max_minutes int NOT NULL DEFAULT 90 CHECK (max_minutes > 0),
  next_check_at timestamptz NOT NULL DEFAULT now(),
  control text CHECK (control IN ('pause','stop')),
  lease_owner text,
  lease_token bigint NOT NULL DEFAULT 0,
  lease_expires_at timestamptz,
  branch text,
  parent_task_id bigint REFERENCES tasks(id),
  dedupe_key text UNIQUE,
  dead_lettered_at timestamptz,
  created_by text NOT NULL DEFAULT 'owner'
);
CREATE INDEX IF NOT EXISTS tasks_due ON tasks(status, next_check_at);
-- The database itself refuses a second active task in one project.
CREATE UNIQUE INDEX IF NOT EXISTS one_active_task_per_project ON tasks(project_id) WHERE status IN ('RUNNING','RECOVERING');
CREATE UNIQUE INDEX IF NOT EXISTS one_task_per_branch ON tasks(project_id, branch) WHERE branch IS NOT NULL;

CREATE TABLE IF NOT EXISTS project_memory (
  project_id bigint NOT NULL REFERENCES projects(id),
  kind text NOT NULL,
  title text NOT NULL,
  content text NOT NULL,
  updated_at timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (project_id, kind, title)
);
-- One row per outside action, so that a restart can tell "done", "not done" and "unknown" apart.
CREATE TABLE IF NOT EXISTS execution_records (
  key text PRIMARY KEY,
  task_id bigint REFERENCES tasks(id),
  operation text NOT NULL,
  state text NOT NULL CHECK (state IN ('started','succeeded')),
  result jsonb,
  attempts int NOT NULL DEFAULT 1,
  started_at timestamptz NOT NULL DEFAULT now(),
  finished_at timestamptz
);
CREATE TABLE IF NOT EXISTS approvals (
  id bigserial PRIMARY KEY,
  task_id bigint NOT NULL REFERENCES tasks(id),
  dedupe_key text NOT NULL UNIQUE,
  category text NOT NULL,
  action text NOT NULL,
  reason text NOT NULL DEFAULT '',
  status text NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','approved','rejected')),
  event_id text,
  reply_kind text,
  created_at timestamptz NOT NULL DEFAULT now(),
  decided_at timestamptz,
  decided_by text
);
CREATE TABLE IF NOT EXISTS usage_records (
  session_id text PRIMARY KEY,
  task_id bigint NOT NULL REFERENCES tasks(id),
  cost_cents int NOT NULL DEFAULT 0,
  input_tokens bigint NOT NULL DEFAULT 0,
  output_tokens bigint NOT NULL DEFAULT 0,
  active_seconds double precision NOT NULL DEFAULT 0,
  created_at timestamptz NOT NULL DEFAULT now(),
  updated_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS workers (
  id text PRIMARY KEY,
  started_at timestamptz NOT NULL DEFAULT now(),
  heartbeat_at timestamptz NOT NULL DEFAULT now(),
  stopped_at timestamptz,
  current_task bigint,
  alerted boolean NOT NULL DEFAULT false
);
CREATE TABLE IF NOT EXISTS schedules (
  id bigserial PRIMARY KEY,
  project_id bigint NOT NULL REFERENCES projects(id),
  title text NOT NULL,
  description text NOT NULL,
  every_hours int NOT NULL CHECK (every_hours >= 1),
  budget_cents int NOT NULL CHECK (budget_cents > 0),
  next_run_at timestamptz NOT NULL,
  enabled boolean NOT NULL DEFAULT true
);
CREATE TABLE IF NOT EXISTS task_events (
  id bigserial PRIMARY KEY, task_id bigint REFERENCES tasks(id), at timestamptz NOT NULL DEFAULT now(),
  level text NOT NULL DEFAULT 'info', message text NOT NULL
);
CREATE INDEX IF NOT EXISTS task_events_task ON task_events(task_id, id);
CREATE TABLE IF NOT EXISTS recovery_log (
  id bigserial PRIMARY KEY, task_id bigint REFERENCES tasks(id), at timestamptz NOT NULL DEFAULT now(),
  worker text NOT NULL, reason text NOT NULL, finding text NOT NULL
);
CREATE TABLE IF NOT EXISTS audit_log (
  id bigserial PRIMARY KEY, at timestamptz NOT NULL DEFAULT now(), actor text NOT NULL, action text NOT NULL, target text NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS notifications (
  id bigserial PRIMARY KEY, dedupe_key text NOT NULL UNIQUE, kind text NOT NULL, message text NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now(), sent_at timestamptz, attempts int NOT NULL DEFAULT 0
);

-- What Nightshift does on Render and Vercel. A new setting's value is encrypted in `secret` and erased once it is applied.
CREATE TABLE IF NOT EXISTS host_actions (
  id bigserial PRIMARY KEY,
  project_id bigint NOT NULL REFERENCES projects(id),
  task_id bigint REFERENCES tasks(id),
  host text NOT NULL CHECK (host IN ('render','vercel')),
  operation text NOT NULL CHECK (operation IN ('deploy','rollback','set_env')),
  summary text NOT NULL,
  reason text NOT NULL DEFAULT '',
  params jsonb NOT NULL DEFAULT '{}',
  secret text,
  status text NOT NULL DEFAULT 'waiting' CHECK (status IN ('waiting','approved','running','following','done','failed','rejected')),
  external_id text,
  result text,
  attempts int NOT NULL DEFAULT 0,
  dedupe_key text UNIQUE,
  requested_by text NOT NULL,
  decided_by text,
  created_at timestamptz NOT NULL DEFAULT now(),
  started_at timestamptz,
  finished_at timestamptz,
  next_check_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS project_databases (
  project_id bigint PRIMARY KEY REFERENCES projects(id),
  kind text NOT NULL CHECK (kind IN ('postgresql','mongodb','supabase','firebase')),
  status text NOT NULL DEFAULT 'new' CHECK (status IN ('new','ok','failing')),
  detail text NOT NULL DEFAULT '',
  failures int NOT NULL DEFAULT 0,
  checked_at timestamptz,
  next_check_at timestamptz NOT NULL DEFAULT now()
);
ALTER TABLE projects ADD COLUMN IF NOT EXISTS watch_github boolean NOT NULL DEFAULT true;
ALTER TABLE projects ADD COLUMN IF NOT EXISTS auto_start boolean NOT NULL DEFAULT false;
ALTER TABLE projects ADD COLUMN IF NOT EXISTS watch_since timestamptz NOT NULL DEFAULT now();
ALTER TABLE projects ADD COLUMN IF NOT EXISTS next_watch_at timestamptz NOT NULL DEFAULT now();
