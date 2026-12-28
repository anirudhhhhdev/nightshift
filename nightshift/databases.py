"""Asks a project's database one harmless question. Every check only reads, and an error never repeats the connection string."""
import json
import re
import time
from urllib.parse import urlsplit

import httpx
import jwt
import psycopg

KINDS = {"postgresql": "PostgreSQL", "mongodb": "MongoDB", "supabase": "Supabase", "firebase": "Firebase"}
GOOGLE_TOKEN = "https://oauth2.googleapis.com/token"
FIRESTORE = "https://firestore.googleapis.com/v1"
SECONDS = 10


class Unhealthy(Exception):
    """The database did not answer as it should. The text is safe to show."""


def clean(kind, connection, key=""):
    """What to store for a connection, or ValueError with a sentence for the owner."""
    connection, key = connection.strip(), key.strip()
    postgres = connection.startswith(("postgres://", "postgresql://"))
    if kind == "postgresql" and not postgres:
        raise ValueError("A PostgreSQL connection string starts with postgresql://")
    if kind == "mongodb" and not connection.startswith(("mongodb://", "mongodb+srv://")):
        raise ValueError("A MongoDB connection string starts with mongodb:// or mongodb+srv://")
    if kind == "supabase" and not postgres:
        if not re.fullmatch(r"https://[a-z0-9]+\.supabase\.co/?", connection) or not key:
            raise ValueError("For Supabase, give its PostgreSQL connection string, or its address (https://....supabase.co) and a key")
    if kind == "firebase":
        try:
            account = json.loads(connection)
            if not all(isinstance(account.get(k), str) for k in ("project_id", "client_email", "private_key")) or not re.fullmatch(r"[a-z0-9-]+", account["project_id"]):
                raise ValueError
        except (ValueError, AttributeError):
            raise ValueError("For Firebase, paste the whole service account file (JSON)") from None
        connection = json.dumps({k: account[k] for k in ("project_id", "client_email", "private_key")})
    if kind not in KINDS:
        raise ValueError("Choose a kind of database")
    return {"connection": connection, "key": key}


def check(kind, saved):
    """One sentence about a healthy database. Raises Unhealthy."""
    connection = saved["connection"]
    if kind == "mongodb":
        return _mongodb(connection)
    if kind == "firebase":
        return _firebase(json.loads(connection))
    if kind == "supabase" and connection.startswith("https://"):
        return _supabase(connection.rstrip("/"), saved["key"])
    return _postgresql(connection)


def size(n):
    return f"{n / 1024**2:.0f} MB" if n >= 1024**2 else f"{n / 1024:.0f} kB"


def _postgresql(url):
    extra, host = {}, urlsplit(url).hostname or ""
    if "." in host and "sslmode=" not in url and host != "127.0.0.1":
        extra["sslmode"] = "require"  # never send a password over the internet in the clear
    try:
        with psycopg.connect(url, connect_timeout=SECONDS, prepare_threshold=None, **extra) as c:
            c.read_only = True
            c.execute("SET LOCAL statement_timeout = 10000")
            version, used = c.execute("SELECT current_setting('server_version'), pg_database_size(current_database())").fetchone()
    except psycopg.Error as e:
        said = str(e).lower()
        for sign, meaning in (
            ("password authentication failed", "it refused the username or password"), ("does not exist", "the user or database name does not exist"), ("too many", "it has no free connections"),
            ("timeout", "it did not answer in time"), ("resolve", "its address was not found"), ("translate host", "its address was not found"), ("refused", "nothing answers at that address"), ("ssl", "a secure connection was not possible"),
        ):  # fmt: skip
            if sign in said:
                raise Unhealthy(f"PostgreSQL: {meaning}") from None
        raise Unhealthy(f"PostgreSQL: {type(e).__name__}") from None
    return f"PostgreSQL {version.split()[0]} answers, {size(used)} used"


def _mongodb(url):
    import pymongo  # only loaded where it is used, to save memory
    from pymongo import errors

    try:
        with pymongo.MongoClient(url, serverSelectionTimeoutMS=SECONDS * 1000, connectTimeoutMS=SECONDS * 1000, socketTimeoutMS=SECONDS * 1000) as client:
            client.admin.command("ping")
            text = f"MongoDB {client.server_info()['version']} answers"
            try:
                text += f", {size(client.get_default_database().command('dbStats')['dataSize'])} used"
            except errors.PyMongoError:
                pass  # no database in the address, or no right to read its size
            return text
    except errors.OperationFailure as e:
        raise Unhealthy("MongoDB: it refused the username or password" if e.code in (18, 8000) else f"MongoDB: refused (code {e.code})") from None
    except errors.ServerSelectionTimeoutError:
        raise Unhealthy("MongoDB: not reached. On Atlas, check that Network Access allows this server") from None
    except (errors.PyMongoError, ValueError) as e:
        raise Unhealthy(f"MongoDB: {type(e).__name__}. Check the connection string") from None


def _http(name, method, url, **kw):
    try:
        r = httpx.request(method, url, timeout=SECONDS, **kw)
    except httpx.HTTPError as e:
        raise Unhealthy(f"{name}: {type(e).__name__}") from None
    if r.status_code in (400, 401, 403):
        raise Unhealthy(f"{name}: it refused the key ({r.status_code})")
    if not r.is_success:
        raise Unhealthy(f"{name}: answered {r.status_code}")
    return r.json()


def _supabase(address, key):
    _http("Supabase", "GET", f"{address}/auth/v1/health", headers={"apikey": key})
    return "The Supabase service answers. Its tables were not checked; use the PostgreSQL connection string for that"


def _firebase(account):
    now = int(time.time())
    claims = {"iss": account["client_email"], "scope": "https://www.googleapis.com/auth/datastore", "aud": "https://oauth2.googleapis.com/token", "iat": now, "exp": now + 600}
    try:
        assertion = jwt.encode(claims, account["private_key"], algorithm="RS256")
    except (ValueError, TypeError, jwt.PyJWTError):
        raise Unhealthy("Firebase: the private key in the service account file cannot be read") from None
    token = _http("Firebase", "POST", GOOGLE_TOKEN, data={"grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer", "assertion": assertion})["access_token"]
    url = f"{FIRESTORE}/projects/{account['project_id']}/databases/(default)/documents:listCollectionIds"
    found = _http("Firebase", "POST", url, json={"pageSize": 100}, headers={"Authorization": f"Bearer {token}"})
    return f"Firestore answers, {len(found.get('collectionIds', []))} collections"
