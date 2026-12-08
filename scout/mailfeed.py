"""Read hackathon announcements from Gmail, only from the listed senders (and one label), and hand them to the dashboard.

    .venv/bin/python -m scout.mailfeed auth      # once: opens Google's consent page in a browser; you click Allow
    .venv/bin/python -m scout.mailfeed pull      # read matching mail, send it to the dashboard's /api/ingest-mail
    .venv/bin/python -m scout.mailfeed pull --dry-run   # print what would be sent, send nothing

What it will and won't touch: the search is `from:(sender OR sender ...)` plus the label named in
config/hackathons.yaml, newer than 120 days, and only those messages are fetched. It never lists, searches, or
opens anything else in the mailbox, and it only reads (scope gmail.readonly; Google has no narrower read scope, so
this limit is enforced here in code, which is one file you can read). Pulling is also the only thing it does: no
sending, deleting, or labeling.

Setup you do once (nothing here is entered by Scout or Claude):
  1. Google Cloud Console, a project, "Gmail API" enabled, OAuth consent screen, then an OAuth client of type
     "Desktop app". Download its JSON to me/gmail-client.json (me/ is gitignored).
  2. Run `auth`. It prints a Google URL and also opens it; sign in as the NJIT account and click Allow.
     It receives the one-time code on localhost, trades it for a refresh token, and saves it to
     me/gmail-token.json (gitignored, mode 600). The token never goes in chat, git, or the dashboard.
The mail text goes to the dashboard (KV, owner-only) so the card can link back to it; Gmail permalinks are stored too.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import http.server
import json
import os
import secrets
import socketserver
import sys
import threading
import urllib.parse
import urllib.request
import webbrowser
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

import yaml

from scout import sync

ROOT = Path(__file__).resolve().parent.parent
CLIENT_PATH = ROOT / "me" / "gmail-client.json"
TOKEN_PATH = ROOT / "me" / "gmail-token.json"
SCOPE = "https://www.googleapis.com/auth/gmail.readonly"
AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
API = "https://gmail.googleapis.com/gmail/v1/users/me"
MAX_MESSAGES = 60


def build_query(config: dict, days: int = 120) -> str:
    """The only search this module ever runs: the listed senders, or the label, and nothing else."""
    senders = [s.strip() for s in config.get("mail_senders") or [] if "@" in s]
    parts = [f"from:({' OR '.join(senders)})"] if senders else []
    if config.get("gmail_label"):
        parts.append(f"label:{config['gmail_label']}")
    if not parts:
        raise SystemExit("config/hackathons.yaml names no mail_senders and no gmail_label; nothing to read")
    return f"({' OR '.join(parts)}) newer_than:{days}d"


def _post_form(url: str, fields: dict) -> dict:
    data = urllib.parse.urlencode(fields).encode()
    with urllib.request.urlopen(urllib.request.Request(url, data=data), timeout=30) as r:
        return json.load(r)


def _client() -> dict:
    try:
        raw = json.loads(CLIENT_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise SystemExit(f"missing {CLIENT_PATH}: see the setup steps at the top of scout/mailfeed.py")
    return raw.get("installed") or raw.get("web") or raw


def auth() -> None:
    """Loopback OAuth with PKCE. The user clicks Allow in their own browser; this only receives the code."""
    client = _client()
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    state = secrets.token_urlsafe(16)
    box: dict = {}

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            if q.get("state", [""])[0] == state and "code" in q:
                box["code"] = q["code"][0]
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.end_headers()
            self.wfile.write(b"Scout got the code. You can close this tab." if "code" in box else b"Nothing received.")

        def log_message(self, *a):  # keep the code out of the terminal
            pass

    with socketserver.TCPServer(("127.0.0.1", 0), Handler) as server:
        redirect = f"http://127.0.0.1:{server.server_address[1]}"
        url = AUTH_URL + "?" + urllib.parse.urlencode({
            "client_id": client["client_id"], "redirect_uri": redirect, "response_type": "code", "scope": SCOPE,
            "access_type": "offline", "prompt": "consent", "state": state,
            "code_challenge": challenge, "code_challenge_method": "S256"})
        print("Open this page, sign in as your NJIT account, and click Allow:\n" + url)
        webbrowser.open(url)
        thread = threading.Thread(target=server.handle_request)
        thread.start()
        thread.join(timeout=300)
    if "code" not in box:
        raise SystemExit("no code received; run auth again")
    tokens = _post_form(TOKEN_URL, {"code": box["code"], "client_id": client["client_id"],
                                    "client_secret": client.get("client_secret", ""), "redirect_uri": redirect,
                                    "grant_type": "authorization_code", "code_verifier": verifier})
    if not tokens.get("refresh_token"):
        raise SystemExit("Google sent no refresh token; remove Scout at myaccount.google.com/permissions and run auth again")
    TOKEN_PATH.write_text(json.dumps({"refresh_token": tokens["refresh_token"]}), encoding="utf-8")
    os.chmod(TOKEN_PATH, 0o600)
    print(f"saved {TOKEN_PATH}. Now run: .venv/bin/python -m scout.mailfeed pull")


def _access_token() -> str:
    try:
        refresh = json.loads(TOKEN_PATH.read_text(encoding="utf-8"))["refresh_token"]
    except (OSError, ValueError, KeyError):
        raise SystemExit("not signed in yet: run `.venv/bin/python -m scout.mailfeed auth` first")
    client = _client()
    return _post_form(TOKEN_URL, {"client_id": client["client_id"], "client_secret": client.get("client_secret", ""),
                                  "refresh_token": refresh, "grant_type": "refresh_token"})["access_token"]


def _api(path: str, token: str) -> dict:
    request = urllib.request.Request(API + path, headers={"Authorization": f"Bearer {token}"})
    with urllib.request.urlopen(request, timeout=30) as r:
        return json.load(r)


def message_text(payload: dict) -> str:
    """Plain text of a Gmail message payload (text/plain parts; HTML parts with tags dropped if that's all there is)."""
    plain, rich = [], []

    def walk(part: dict) -> None:
        data = (part.get("body") or {}).get("data")
        mime = part.get("mimeType", "")
        if data and mime in ("text/plain", "text/html"):
            text = base64.urlsafe_b64decode(data + "=" * (-len(data) % 4)).decode("utf-8", errors="replace")
            (plain if mime == "text/plain" else rich).append(text)
        for sub in part.get("parts") or []:
            walk(sub)

    walk(payload)
    if plain:
        return "\n".join(plain)
    import re
    return re.sub(r"[ \t]+", " ", re.sub(r"(?s)<(script|style).*?</\1>|<[^>]+>", "\n", "\n".join(rich)))


def to_message(raw: dict) -> dict:
    """A Gmail API message as the dashboard's /api/ingest-mail wants it."""
    headers = {h["name"].lower(): h["value"] for h in raw["payload"].get("headers", [])}
    try:
        date = parsedate_to_datetime(headers.get("date", "")).astimezone(timezone.utc).isoformat(timespec="seconds")
    except (TypeError, ValueError):
        date = datetime.fromtimestamp(int(raw.get("internalDate", "0")) / 1000, timezone.utc).isoformat(timespec="seconds")
    return {"id": raw["id"], "from": headers.get("from", ""), "subject": headers.get("subject", ""), "date": date,
            "text": message_text(raw["payload"]), "link": f"https://mail.google.com/mail/u/0/#all/{raw.get('threadId', raw['id'])}"}


def pull(dry_run: bool = False) -> None:
    config = yaml.safe_load((ROOT / "config" / "hackathons.yaml").read_text(encoding="utf-8")) or {}
    query = build_query(config)
    token = _access_token()
    ids = [m["id"] for m in _api("/messages?" + urllib.parse.urlencode({"q": query, "maxResults": MAX_MESSAGES}), token).get("messages", [])]
    messages = [to_message(_api(f"/messages/{i}?format=full", token)) for i in ids]
    print(f"{len(messages)} message(s) match: {query}")
    if dry_run:
        for m in messages:
            print(f"  {m['date'][:10]}  {m['from'][:40]:40}  {m['subject'][:60]}")
        return
    cfg = sync.settings()
    if not cfg:
        raise SystemExit("set SCOUT_URL and SCOUT_INGEST_SECRET (me/dashboard.env) to send them")
    print(sync._call(cfg[0] + "/api/ingest-mail", cfg[1], "POST", {"messages": messages}))


def main() -> int:
    ap = argparse.ArgumentParser(description="Read hackathon announcements from Gmail.")
    ap.add_argument("command", choices=["auth", "pull"])
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    auth() if args.command == "auth" else pull(args.dry_run)
    return 0


if __name__ == "__main__":
    sys.exit(main())
