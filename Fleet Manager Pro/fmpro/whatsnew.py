"""What's new: after an update, each member sees once what changed.

fmpro/changelog.json holds each version's release notes ({"2.1.1": "..."}, or a list with one line per feature,
shown as bullet points: {"2.1.9": ["...", "..."]}); Ship Update writes the new version's notes
into it before it builds, so every copy carries the notes of every version up to its own, whether it was updated in the
app or by running a new Setup. At start-up, note_start() spots that the version changed since the last run and
remembers what it was; for_user() then lists the notes of every version since then, and the page shows them in a window
until the member closes it (seen(): kept per member, so the Owner and each driver each see it once). A new company, or a
member who joined after the update, isn't shown anything: nothing has changed for them.
"""
import functools
import json
import os
import time

from . import VERSION, db

HERE = os.path.dirname(os.path.abspath(__file__))
SHOW_MAX = 6                     # versions in the window at most (someone who skipped many updates): the rest on /whats-new
UPDATED = False                  # this run is the first since an update: the browser opens on the release notes page


def vtuple(s):
    out = []
    for part in str(s or "").split("."):
        digits = "".join(c for c in part if c.isdigit())
        out.append(int(digits) if digits else 0)
    return tuple(out) or (0,)


@functools.lru_cache(maxsize=1)
def changelog():
    """[(version, notes)], newest first: notes is a string (one paragraph) or a tuple of strings (one bullet point each).
    A missing or broken file is just an empty list."""
    try:
        with open(os.path.join(HERE, "changelog.json"), encoding="utf-8") as fh:
            d = json.load(fh)
    except (OSError, ValueError):
        return []
    if not isinstance(d, dict):
        return []
    out = []
    for v, n in d.items():
        if isinstance(n, str) and n.strip():
            out.append((str(v), " ".join(n.split())))
        elif isinstance(n, list):
            items = tuple(" ".join(i.split()) for i in n if isinstance(i, str) and i.strip())
            if items:
                out.append((str(v), items))
    return sorted(out, key=lambda e: vtuple(e[0]), reverse=True)


def items(notes):
    """Release notes as a list of points: a list stays a list, and text gives a point per line (a leading "- " or "* "
    taken off), so notes from the update server written one feature per line show as bullet points too.
    One paragraph is a list of one."""
    if isinstance(notes, (list, tuple)):
        lines = [str(i) for i in notes]
    else:
        lines = str(notes or "").splitlines()
    out = []
    for line in lines:
        line = " ".join(line.split())
        if line[:2] in ("- ", "* ", "• "):
            line = line[2:].strip()
        if line:
            out.append(line)
    return out


def released():
    """[(version, notes)] of this version and older, newest first: notes written ahead for the next release stay hidden."""
    cur = vtuple(VERSION)
    return [e for e in changelog() if vtuple(e[0]) <= cur]


def note_start():
    """At start-up: when this copy runs a newer version than last time (an update), remember the version it came from.
    A brand-new company (no members yet) has nothing new to see."""
    prev = db.setting("app_version")
    if prev == VERSION:
        return
    db.set_setting("app_version", VERSION)
    if prev is None and not db.val("SELECT 1 FROM users LIMIT 1"):
        return
    if prev is not None and vtuple(prev) >= vtuple(VERSION):
        return                    # an older version put back: nothing new
    db.set_setting("whats_new_from", prev or "")      # '' = from a version before this window existed
    db.set_setting("whats_new_at", time.time())
    global UPDATED
    UPDATED = True


def for_user(u):
    """The (version, notes) this member hasn't seen yet, newest first ([] = no window)."""
    if not u:
        return []
    seen = u["seen_version"] or ""
    if seen and vtuple(seen) >= vtuple(VERSION):
        return []                 # the usual case: no settings read on every page
    s = db.all_settings()
    if s.get("app_version") != VERSION or not s.get("whats_new_at"):
        return []
    try:
        since_at = float(s["whats_new_at"])
    except (TypeError, ValueError):
        return []
    if (u["created_at"] or 0) >= since_at:
        return []                 # joined after the update
    since = seen or s.get("whats_new_from") or ""
    cur = vtuple(VERSION)
    return [e for e in changelog()
            if vtuple(e[0]) <= cur and (vtuple(e[0]) > vtuple(since) if since else e[0] == VERSION)][:SHOW_MAX]


def seen(uid):
    db.ex("UPDATE users SET seen_version=? WHERE id=?", (VERSION, uid))
