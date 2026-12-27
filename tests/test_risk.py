import pytest

from nightshift import risk


def diff(line, path="app.py"):
    return f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n@@ -0,0 +1 @@\n+{line}\n"


@pytest.mark.parametrize("line", [
    "k = 'sk-ant-" + "a" * 30 + "'", "ghp_" + "a" * 36, "AKIA" + "A" * 16, "-----BEGIN RSA PRIVATE KEY-----",
    "mongodb+srv://me:Tr0ub4dor@cluster0.abc.mongodb.net/x", "postgresql://u:hunter2hunter2@db.example.com/x",
])  # fmt: skip
def test_secrets_are_found(line):
    assert risk.find_secrets(diff(line))


@pytest.mark.parametrize("line", [
    "DATABASE_URL=postgresql://postgres:postgres@localhost:5432/test", "mongodb+srv://<user>:<password>@cluster/x", "url = f'postgres://{user}:{pw}@{host}'",
    "sk-ant-...", "MONGO_URI: ${{ secrets.MONGO_URI }}",
])  # fmt: skip
def test_placeholders_are_not_secrets(line):
    assert not risk.find_secrets(diff(line))


def test_removed_lines_do_not_count():
    assert not risk.find_secrets(diff("x").replace("+x", "-ghp_" + "a" * 36))


def test_risky_changes_are_flagged():
    assert risk.find_flags(["m.sql"], diff("DROP TABLE users;", "m.sql"))
    assert risk.find_flags(["render.yaml", "CNAME", ".github/workflows/ci.yml"], "") != []
    assert not risk.find_flags(["app.py"], diff("print('hello')"))
