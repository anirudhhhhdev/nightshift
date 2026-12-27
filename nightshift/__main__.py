"""python -m nightshift worker | web | all"""
import logging
import os
import signal
import subprocess
import sys
import threading
import time

from .config import Config
from .db import connect, migrate
from .store import Store

log = logging.getLogger("nightshift")


def build(config, size=5):
    pool = connect(config.database_url, size)
    migrate(pool)
    return Store(pool, config)


def run_worker(config):
    from .engine import ManagedAgents
    from .github import GitHub
    from .hosts import Hosts
    from .worker import Worker

    store = build(config)
    try:
        Worker(config, store, ManagedAgents(config, store), GitHub(config, store), Hosts(config)).run()
    finally:
        store.pool.close()


def run_web(config):
    import uvicorn

    from .web import create_app

    store = build(config)
    uvicorn.run(create_app(config, store), host="0.0.0.0", port=int(os.environ.get("PORT", "8000")), proxy_headers=False, access_log=False)
    store.pool.close()


def supervise():
    """Keep one worker process alive beside the web server. A quick crash loop waits longer each time."""
    delay, child, stopping = 1, None, threading.Event()

    def stop(*_):
        stopping.set()
        if child and child.poll() is None:
            child.send_signal(signal.SIGTERM)
            try:
                child.wait(25)
            except subprocess.TimeoutExpired:
                pass  # the lease expires, and the next worker recovers the task

    def loop():
        nonlocal delay, child
        while not stopping.is_set():
            started = time.time()
            child = subprocess.Popen([sys.executable, "-m", "nightshift", "worker"])
            code = child.wait()
            delay = 1 if time.time() - started > 60 else min(60, delay * 2)
            if not stopping.is_set():
                log.warning("worker exited with %s, starting it again in %ss", code, delay)
                stopping.wait(delay)

    threading.Thread(target=loop, daemon=True).start()
    return stop


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)  # its request lines would include the webhook address
    logging.getLogger("httpx2").setLevel(logging.WARNING)
    mode = sys.argv[1] if len(sys.argv) > 1 else "all"
    config = Config()
    config.validate()
    if mode == "worker":
        run_worker(config)
    elif mode == "web":
        run_web(config)
    elif mode == "all":
        stop = supervise()
        try:
            run_web(config)
        finally:
            stop()
    else:
        raise SystemExit(__doc__)


if __name__ == "__main__":
    main()
