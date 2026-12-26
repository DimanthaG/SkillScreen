#!/usr/bin/env python3
"""Fail if a tracked file looks like it holds a credential.

Usage: python3 scripts/check_secrets.py [repo_dir]
Prints path:line and the rule name, never the matched text.
"""
import re
import subprocess
import sys
from pathlib import Path

TOKEN_RULES = [
    ("Azure SAS signature", r"\bsig=[A-Za-z0-9%+/=]{20,}"),
    ("Azure account key", r"AccountKey=[A-Za-z0-9+/=]{20,}"),
    ("RapidAPI key", r"\b[0-9a-f]{10}msh[0-9a-z]{10,}jsn[0-9a-f]{8,}"),
    ("LLM API key", r"\b(?:sk-(?:ant-|proj-)?[A-Za-z0-9_-]{20,}|gsk_[A-Za-z0-9]{20,}|AIza[A-Za-z0-9_-]{35}|hf_[A-Za-z0-9]{30,})"),
    ("Resend key", r"\bre_[A-Za-z0-9]{8}_[A-Za-z0-9]{20,}"),
    ("GitHub token", r"\b(?:gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{40,})"),
    ("AWS access key", r"\bAKIA[0-9A-Z]{16}\b"),
    ("Slack token", r"\bxox[baprs]-[0-9A-Za-z-]{10,}"),
    ("JWT", r"\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"),
    ("private key", r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
]
TOKEN_RULES = [(name, re.compile(rx)) for name, rx in TOKEN_RULES]

URL_PASSWORD = re.compile(r"\b[a-z][a-z0-9+.-]*://[^\s/:@\"'`]*:([^\s/@\"'`]+)@")

# UPPER_CASE setting names, e.g. SECRET_KEY=..., API_KEY: str = "...", getenv("X_TOKEN", "...")
NAME = r"\b[A-Z0-9_]*(?:SECRET|PASSWORD|API_?KEY|SERPAPI_KEY|ACCESS_KEY|SAS_TOKEN|AUTH_TOKEN|ADMIN_TOKEN)(?:_KEY)?\b"
QUOTED = re.compile(NAME + r"""(?:\s*:\s*[\w\[\]]+)?["']?\s*(?:[:=,]|\|\|)\s*["']([^"'\s]{6,})["']""")
BARE = re.compile(NAME + r"""\s*[:=]\s*([^\s"'#(),]{6,})""")
# A fallback inside an env reference (NAME:-value) is still a committed value
DEFAULT = re.compile(NAME + r""":?-([^\s"'}$]{6,})}""")
# Unquoted values are only literals outside source code
CONFIG_FILE = re.compile(r"(\.(ya?ml|env|example|sh|md|txt|ini|cfg|toml|config)$|(^|/)(\.env|Dockerfile)[^/]*$)")

PLACEHOLDER = re.compile(
    r"^(\$|<|\{|%|\*|\.\.\.|x{3,}|your|change|replace|example|dummy|test|secure[_-]|set[_-]|pass(word)?$|\?)"
    r"|your[_-]|[_-]here$|change[_-]?(me|this)",
    re.IGNORECASE,
)

# Dev-only JWT fallbacks still in service code. Remove each entry with the fallback.
KNOWN = {
    ("backend/api-gateway/gateway.py", "supersecret"),
    ("backend/sso-service/sso.py", "supersecret"),
    ("backend/user-service/utils/jwt_utils.py", "supersecret"),
}

SKIP = re.compile(r"(package-lock\.json|\.lock|\.(png|jpe?g|gif|ico|pdf|docx?|woff2?|ttf))$")


def scan_line(path, line):
    """Return the names of the rules this line trips."""
    found = [name for name, rx in TOKEN_RULES if rx.search(line)]
    if any(not PLACEHOLDER.search(m.group(1)) for m in URL_PASSWORD.finditer(line)):
        found.append("password in URL")
    patterns = [QUOTED, BARE] if CONFIG_FILE.search(path) else [QUOTED]
    values = [m.group(1) for rx in patterns + [DEFAULT] for m in rx.finditer(line)]
    if any(not PLACEHOLDER.search(v) and (path, v) not in KNOWN for v in values):
        found.append("literal secret setting")
    return found


def scan(root):
    listing = subprocess.run(
        ["git", "-C", str(root), "ls-files", "-z"], check=True, capture_output=True
    ).stdout.decode()
    for path in filter(None, listing.split("\0")):
        file = Path(root, path)
        if SKIP.search(path) or not file.is_file():
            continue
        text = file.read_text(encoding="utf-8", errors="ignore")
        for number, line in enumerate(text.splitlines(), 1):
            for rule in scan_line(path, line):
                yield path, number, rule


def main(argv):
    root = argv[1] if len(argv) > 1 else Path(__file__).resolve().parent.parent
    findings = list(scan(root))
    for path, number, rule in findings:
        print(f"{path}:{number}: {rule}")
    if findings:
        print(f"{len(findings)} possible secret(s). Move them to .env (see .env.example).")
        return 1
    print("No secrets found.")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
