"""Messages from the makers of Fleet Manager Pro: written once with the seller's Send Message tool, kept on the Fleet
Manager server, and shown as a popup in every copy.

* The server is asked at start-up and then every hour. The whole list comes as one document signed with the seller's
  Ed25519 key; it's only used when the signature is genuine and it isn't older than the one already here, so neither
  the server nor anyone in between can make one up or bring an old one back.
* The document is {"kind": "messages", "product", "rev", "messages": [...], "sig"}. A message has: id, title, body,
  level (info / important), to (all / staff: Owners and Managers), build (an update channel, or "" for every copy),
  link (https only, or ""), at and until (times; until 0 = until it's taken down).
* It's plain text, shown escaped. Pages that are open get it with their next look for notifications (every 20 seconds,
  app.js), so it pops up without a reload. Each member sees it once (users.server_msgs_hidden).
* The last list is kept in the setting server_messages, so a message also shows while the PC is offline.

Nothing about the company is sent: only the program's name and version, and its update channel.
"""
import json
import logging
import threading
import time

from flask import Blueprint, render_template, request

from . import db, licensing
from .auth import can, login_required, user

log = logging.getLogger("fmpro.update")
bp = Blueprint("servermsg", __name__)

CHECK_EVERY, FIRST_CHECK_DELAY = 3600, 40
MOST, TITLE_MAX, BODY_MAX, LINK_MAX = 10, 80, 1000, 300
_started = False


def init():
    c = db.conn()
    if "server_msgs_hidden" not in {r[1] for r in c.execute("PRAGMA table_info(users)")}:
        c.execute("ALTER TABLE users ADD COLUMN server_msgs_hidden TEXT NOT NULL DEFAULT '[]'")
        c.commit()


def _clean(m):
    """One message with every field checked, or None."""
    try:
        link = str(m.get("link") or "")
        out = {"id": int(m["id"]), "title": " ".join(str(m["title"]).split())[:TITLE_MAX], "body": str(m.get("body") or "").strip()[:BODY_MAX],
               "level": "important" if m.get("level") == "important" else "info", "to": "staff" if m.get("to") == "staff" else "all",
               "build": str(m.get("build") or ""), "at": float(m.get("at") or 0), "until": float(m.get("until") or 0),
               "link": link if link.startswith("https://") and len(link) <= LINK_MAX and not any(c.isspace() for c in link) else ""}
    except (KeyError, TypeError, ValueError, AttributeError, OverflowError):
        return None
    return out if out["title"] else None


def _stored():
    try:
        d = json.loads(db.setting("server_messages", "") or "{}")
        return d if isinstance(d, dict) else {}
    except ValueError:
        return {}


def accept(doc):
    """Keep a list from the server. Returns None, or why it was refused."""
    try:
        genuine = licensing.ed25519_verify(licensing.public_key(), licensing._canonical(doc), bytes.fromhex(doc["sig"]))
        rev, rows = int(doc["rev"]), doc["messages"]
    except (KeyError, TypeError, ValueError, AttributeError):
        return "it isn't a signed list"
    if not genuine:
        return "it isn't signed by the official Fleet Manager server"
    if doc.get("kind") != "messages" or doc.get("product") != licensing.PRODUCT or not isinstance(rows, list):
        return "it isn't a list of messages for this program"
    have = _stored().get("rev") or 0
    if rev < have:
        return "it's older than the one already here"
    if rev > have:
        db.set_setting("server_messages", json.dumps({"rev": rev, "messages": [m for m in map(_clean, rows[:MOST]) if m]}))
    return None


def check():
    """Ask the server once. Never raises."""
    try:
        d = licensing._post("/v1/messages", {"product": licensing.PRODUCT, "version": _version(), "build": licensing.BUILD_TAG or ""}, timeout=10)
    except (licensing.ServerRefused, ConnectionError):
        return                                      # offline, or a server that doesn't have messages yet
    doc = d.get("doc") if isinstance(d, dict) else None
    if doc:
        why = accept(doc)
        if why:
            log.warning("messages from the server ignored: %s", why)


def _version():
    from . import VERSION
    return VERSION


def _hidden(u):
    try:
        return {int(i) for i in json.loads(u.get("server_msgs_hidden") or "[]")}
    except (TypeError, ValueError):
        return set()


def for_user(u, now=None):
    """The messages to show this member, important ones first, then the newest."""
    if not u:
        return []
    now, hidden = now or time.time(), None
    out = []
    for m in _stored().get("messages") or []:
        if (m["until"] and m["until"] <= now) or (m["build"] and m["build"] != (licensing.BUILD_TAG or "")) or (m["to"] == "staff" and not can("admin")):
            continue
        hidden = _hidden(u) if hidden is None else hidden
        if m["id"] not in hidden:
            out.append(m)
    return sorted(out, key=lambda m: (m["level"] != "important", -m["at"]))


def newest(u):
    """The id of the newest message this member hasn't closed yet, or 0."""
    return max((m["id"] for m in for_user(u)), default=0)


@bp.route("/server-message/popup")
@login_required
def popup():
    rows = for_user(user())
    return render_template("_server_msgs.html", SERVER_MSGS=rows) if rows else ("", 204)


@bp.route("/server-message/seen", methods=["POST"])
@login_required
def seen():
    """The member closed the popup: they don't get these messages again."""
    u = db.one("SELECT id, server_msgs_hidden FROM users WHERE id=?", (user()["id"],))
    here = {m["id"] for m in _stored().get("messages") or []}
    ids = {int(i) for i in request.form.getlist("id") if i.isascii() and i.isdigit() and len(i) < 19}
    db.update("users", u["id"], server_msgs_hidden=json.dumps(sorted((_hidden(u) | ids) & here)))
    return "", 204


def _loop():
    time.sleep(FIRST_CHECK_DELAY)
    while True:
        try:
            check()
        except Exception:  # noqa: BLE001  # the thread must never die
            log.exception("checking for messages failed")
        time.sleep(CHECK_EVERY)


def start():
    global _started
    if not _started:
        _started = True
        threading.Thread(target=_loop, name="server-messages", daemon=True).start()
