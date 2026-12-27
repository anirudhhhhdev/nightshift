"""Checks on the agent's commits before anything leaves the worker. Plain rules, so the agent cannot argue with them."""
import re

SECRETS = {
    "private key": r"-----BEGIN (?:RSA |EC |OPENSSH |DSA |PGP )?PRIVATE KEY",
    "Anthropic key": r"sk-ant-[A-Za-z0-9_-]{20,}",
    "GitHub token": r"\b(?:gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{30,})",
    "AWS key": r"\bAKIA[0-9A-Z]{16}\b",
    "Google API key": r"\bAIza[0-9A-Za-z_-]{35}\b",
    "Slack token": r"\bxox[abprs]-[A-Za-z0-9-]{10,}",
    "Render key": r"\brnd_[A-Za-z0-9]{20,}",
    "Stripe live key": r"\b[rs]k_live_[A-Za-z0-9]{16,}",
    "database password": r"\b(?:postgres(?:ql)?|mysql|mongodb(?:\+srv)?|rediss?)://[^\s:/@\"'<>{}$]+:(?!(?:password|pass|postgres|secret|changeme|example|user|x+|\*+)@)[^\s@\"'<>{}$]{6,}@(?!localhost|127\.0\.0\.1|db[:/])",
}  # fmt: skip
FLAGS = [
    ("destructive migration", r".*", r"(?i)\b(?:drop\s+(?:table|database|schema|column)|truncate\s+table|delete\s+from\s+\w+\s*;|\.drop_(?:table|column|collection|database)\(|dropDatabase\()"),
    ("infrastructure change", r"(?:^|/)(?:render\.ya?ml|vercel\.json|fly\.toml|docker-compose[^/]*\.ya?ml)$|\.tf$", None),
    ("domain change", r"(?:^|/)CNAME$", None),
    ("CI change", r"^\.github/", None),
]  # fmt: skip


def added_lines(diff):
    """(path, text) of each added line of a unified diff."""
    path, in_hunk = None, False
    for line in diff.splitlines():
        if line.startswith("diff --git "):
            in_hunk = False
        elif line.startswith("+++ ") and not in_hunk:
            path = line[6:] if line.startswith("+++ b/") else path
        elif line.startswith("@@"):
            in_hunk = True
        elif in_hunk and line.startswith("+"):
            yield path, line[1:]


def find_secrets(diff):
    return sorted({f"{kind} in {path}" for path, text in added_lines(diff) for kind, rx in SECRETS.items() if re.search(rx, text)})


def find_flags(paths, diff):
    """Changes that always need the owner, whatever the project's merge setting."""
    lines = list(added_lines(diff))
    found = set()
    for label, path_rx, text_rx in FLAGS:
        if text_rx is None:
            found |= {f"{label}: {p}" for p in paths if re.search(path_rx, p)}
        else:
            found |= {f"{label}: {p}" for p, text in lines if p and re.search(text_rx, text)}
    return sorted(found)
