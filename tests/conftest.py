import json
import os
import pathlib
import signal
import socket
import subprocess
import sys
import time
import uuid

import httpx
import psycopg
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from nightshift.config import Config
from nightshift.db import connect, migrate
from nightshift.engine import ManagedAgents
from nightshift.github import GitHub
from nightshift.hosts import Hosts
from nightshift.operations import Operations
from nightshift.store import Store
from nightshift.worker import Worker

ADMIN = os.environ.get("TEST_DATABASE_URL", "postgresql://postgres:test@localhost:55432/postgres")
HERE = pathlib.Path(__file__).parent


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture(scope="session")
def pem():
    key = rsa.generate_private_key(65537, 2048)
    return key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()).decode()


class World:
    """A fresh database, fake APIs in their own process, and helpers to run real worker processes."""

    def __init__(self, tmp, pem):
        self.name = f"t_{uuid.uuid4().hex[:10]}"
        with psycopg.connect(ADMIN, autocommit=True) as c:
            c.execute(f'CREATE DATABASE "{self.name}"')
        self.root, port = tmp / "git", free_port()
        self.root.mkdir()
        self.env = {
            "DATABASE_URL": ADMIN.rsplit("/", 1)[0] + "/" + self.name, "APP_SECRET": "x" * 40, "SETUP_TOKEN": "setup-code", "ANTHROPIC_API_KEY": "test-key",
            "ANTHROPIC_BASE_URL": f"http://127.0.0.1:{port}", "GITHUB_API_URL": f"http://127.0.0.1:{port}", "GITHUB_WEB_URL": f"file://{self.root}", "LEASE_SECONDS": "2", "POLL_SECONDS": "0.1",
            "RENDER_API_URL": f"http://127.0.0.1:{port}", "VERCEL_API_URL": f"http://127.0.0.1:{port}", "RENDER_API_KEY": "rk", "VERCEL_TOKEN": "vt",
        }  # fmt: skip
        os.environ.update(self.env)
        self.fake = subprocess.Popen([sys.executable, str(HERE / "fakes.py"), str(port)], env={**os.environ, "FAKE_ROOT": str(self.root)})
        self.http = httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=30)
        for _ in range(100):
            try:
                self.http.get("/_state")
                break
            except httpx.HTTPError:
                time.sleep(0.05)
        self.config = Config()
        self.pool = connect(self.config.database_url)
        migrate(self.pool)
        self.store = Store(self.pool, self.config)
        self.store.put_credential("github_app", json.dumps({"id": 1, "slug": "nightshift-test", "pem": pem, "webhook_secret": "hook"}))
        self.workers = []

    def repo(self, name="acme/shop"):
        path = self.root / f"{name}.git"
        path.mkdir(parents=True)

        def git(*a):
            subprocess.run(["git", "-c", "user.name=T", "-c", "user.email=t@example.com", *a], cwd=path, check=True, capture_output=True)

        git("init", "-q", "--bare", "-b", "main")
        tree = subprocess.run(["git", "mktree"], input="", cwd=path, check=True, capture_output=True, text=True).stdout.strip()
        sha = subprocess.run(["git", "-c", "user.name=T", "-c", "user.email=t@example.com", "commit-tree", tree, "-m", "start"], cwd=path, check=True, capture_output=True, text=True).stdout.strip()
        git("update-ref", "refs/heads/main", sha)
        return name

    def project(self, name="acme/shop", auto_merge=True, private=True):
        self.flags(private=private)
        return self.store.one("INSERT INTO projects(name,repo,auto_merge) VALUES (%s,%s,%s) RETURNING id", name.split("/")[1], self.repo(name), auto_merge)["id"]

    def hosted(self, host, **kw):
        """A project that is already live on a host, with a website to look at."""
        pid = self.project(**kw)
        column = {"render": "render_service_id", "vercel": "vercel_project_id"}[host]
        self.store.run(f"UPDATE projects SET {column}='x1', health_urls=%s WHERE id=%s", [f"{self.env['RENDER_API_URL']}/site/{host}"], pid)
        self.flags(deploys=[host])
        first = self.http.post("/_push", json={}).json()["sha"]
        hosts = Hosts(self.config)
        self.until(lambda: hosts.versions(self.store.project(pid), host)[0])
        return pid, first

    @property
    def operations(self):
        return Operations(self.config, self.store, GitHub(self.config, self.store), Hosts(self.config))

    def settle(self, action_id, *statuses):
        """Let the operations thread's work happen until a host change is finished."""
        o = self.operations

        def step():
            o.host_actions()
            return (a := self.store.one("SELECT * FROM host_actions WHERE id=%s", action_id))["status"] in statuses and a

        return self.until(step, 30, f"host change {statuses}")

    def flags(self, **kw):
        self.http.post("/_flags", json=kw)

    @property
    def state(self):
        return self.http.get("/_state").json()

    def worker(self):
        return Worker(self.config, self.store, ManagedAgents(self.config, self.store), GitHub(self.config, self.store), Hosts(self.config))

    def spawn(self):
        p = subprocess.Popen([sys.executable, "-m", "nightshift", "worker"], cwd=HERE.parent, env=os.environ | self.env)
        self.workers.append(p)
        return p

    def until(self, test, seconds=30, message=""):
        end = time.time() + seconds
        while time.time() < end:
            found = test()
            if found:
                return found
            time.sleep(0.03)
        rows = self.store.all("SELECT id,status,stage,error,checkpoint FROM tasks") + self.store.all("SELECT * FROM host_actions")
        raise AssertionError(f"timed out {message}: {rows} {[e['message'] for e in self.store.all('SELECT message FROM task_events ORDER BY id')]}")

    def reach(self, task_id, *statuses, seconds=30):
        return self.until(lambda: (t := self.store.task(task_id))["status"] in statuses and t, seconds, f"waiting for {statuses}")

    def drive(self, task_id, *statuses, seconds=30):
        """Run a worker inside this process until the task reaches one of the statuses."""
        w = self.worker()

        def step():
            w.turn()
            return (t := self.store.task(task_id))["status"] in statuses and t

        return self.until(step, seconds, f"waiting for {statuses}")

    def close(self):
        for p in self.workers:
            if p.poll() is None:
                p.send_signal(signal.SIGKILL)
                p.wait()
        self.fake.kill()
        self.fake.wait()
        self.pool.close()
        with psycopg.connect(ADMIN, autocommit=True) as c:
            c.execute(f'DROP DATABASE "{self.name}" WITH (FORCE)')


@pytest.fixture
def world(tmp_path, pem):
    w = World(tmp_path, pem)
    yield w
    w.close()
