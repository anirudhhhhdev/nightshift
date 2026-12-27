"""Rehearsal of the independence test on one machine: the real container, limited like Render's smallest plan, against
SIMULATED Claude and GitHub APIs. It is not the independence test itself, which needs the deployed system and a real key.

    docker build -t nightshift . && PYTHONPATH=. python tests/rehearsal.py nightshift
"""
import os
import pathlib
import re
import subprocess
import sys
import tempfile
import time

import httpx
from conftest import World, free_port
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

image, name, port = sys.argv[1], "nightshift-rehearsal", free_port()
pem = rsa.generate_private_key(65537, 2048).private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()).decode()


def docker(*args, check=True):
    return subprocess.run(["docker", *args], check=check, capture_output=True, text=True).stdout.strip()


def step(text):
    print(f"{time.strftime('%H:%M:%S')} {text}", flush=True)


with tempfile.TemporaryDirectory() as tmp:
    pathlib.Path(tmp).chmod(0o755)
    world = World(pathlib.Path(tmp), pem)
    try:
        world.repo()
        env = [x for k, v in {**world.env, "PORT": port, "LEASE_SECONDS": 5, "POLL_SECONDS": 1}.items() for x in ("-e", f"{k}={v}")]
        docker("rm", "-f", name, check=False)
        # The simulated GitHub is a local folder, and git only reads folders owned by the user it runs as.
        docker("run", "-d", "--name", name, "--network", "host", "--user", str(os.getuid()), "--memory", "512m", "--memory-swap", "512m", "--cpus", "0.5", "-v", f"{world.root}:{world.root}", *env, image)
        web = httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=30)

        def health():
            try:
                return web.get("/healthz").json()
            except httpx.HTTPError:
                return {}

        world.until(lambda: health().get("worker") == "online", 60)
        step("container is up, worker online")
        web.post("/setup", data={"username": "me", "password": "rehearsal password", "token": "setup-code"})
        token = re.search(r'name="csrf" value="([^"]+)"', web.get("/settings").text)[1]
        web.post("/projects", data={"csrf": token, "repo": "acme/shop"})
        web.post("/tasks", data={"csrf": token, "project_id": 1, "title": "Rehearsal", "description": "SCENARIO=ok WORK=6"})
        web.close()
        web = httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=30)
        step("task submitted from the dashboard, submitting client closed")
        world.until(lambda: world.store.task(1)["progress"] > 5, 40)
        step(f"agent is working, memory {docker('stats', '--no-stream', '--format', '{{.MemUsage}}', name)}")
        docker("kill", "--signal", "KILL", name)
        step("container killed in the middle of the task")
        world.until(lambda: any(e.get("name") == "remember" for e in world.state["sessions"][0]["events"]), 30)
        step("the agent carried on without it")
        docker("start", name)
        world.until(lambda: health().get("worker") == "online", 60)
        step("container restarted by the host")
        world.reach(1, "WAITING_FOR_APPROVAL", "FAILED", seconds=60)
        assert world.store.task(1)["status"] == "WAITING_FOR_APPROVAL", world.store.task(1)["error"]
        web.post("/login", data={"username": "me", "password": "rehearsal password"})
        token = re.search(r'name="csrf" value="([^"]+)"', web.get("/").text)[1]
        step("work is on GitHub (simulated), merge approval asked and given from a second client")
        web.post("/approvals/1/approve", data={"csrf": token})
        world.reach(1, "COMPLETED", seconds=60)
        state = world.state
        assert len(state["sessions"]) == 1 and len(state["prs"]) == 1
        step(f"completed once: 1 session, 1 pull request, memory {docker('stats', '--no-stream', '--format', '{{.MemUsage}}', name)}")
        for r in world.store.all("SELECT reason, finding FROM recovery_log ORDER BY id"):
            step(f"recovery log: {r['reason']}. {r['finding']}")
        began = time.time()
        docker("stop", "-t", "40", name)
        step(f"clean stop took {time.time() - began:.1f} s, exit code {docker('inspect', '-f', '{{.State.ExitCode}}', name)}")
        print("REHEARSAL PASSED (simulated APIs)")
    except BaseException:
        print(subprocess.run(["docker", "logs", "--tail", "40", name], capture_output=True, text=True).stderr)
        raise
    finally:
        docker("rm", "-f", name, check=False)
        world.close()
