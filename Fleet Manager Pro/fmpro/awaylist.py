"""Dashboard: "While you were away" (2.2.72). What came in from drivers' PCs after this PC had been off: loads they finished
(offloads.py) and requests they made in the offline copy (offasks.py). For the Owner and Managers, each with their own Clear."""
import time

from . import db

KEEP = 14 * 86400                      # older ones drop off by themselves
MOST = 40


def rows(u):
    """{"items": [...], "loads", "asks", "more", "upto"}, newest first, or None when there is nothing new for this member."""
    now = time.time()
    since = max(u["away_seen"] or 0, now - KEEP)
    jobs = db.q("SELECT j.id, j.user_id, j.came_in at, j.finished_at made, j.cargo, j.source_city, j.destination_city, j.status, j.revenue, u.display_name who "
                "FROM jobs j JOIN users u ON u.id=j.user_id WHERE j.came_in>? ORDER BY j.came_in DESC", (since,))
    asks = db.q("SELECT a.id, u.id user_id, a.done_at at, a.created_at made, a.kind, a.about, a.state, a.result, u.display_name who FROM link_asks a "
                "JOIN users u ON u.id=CAST(a.link_id AS INTEGER) WHERE a.side='done' AND a.kind!='message' AND a.done_at>? ORDER BY a.done_at DESC", (since,))
    items = sorted([dict(r, kind="load") for r in jobs] + [dict(r) for r in asks], key=lambda r: -r["at"])      # messages are private
    if not items:
        return None
    return {"items": items[:MOST], "loads": len(jobs), "asks": len(asks), "more": max(0, len(items) - MOST), "upto": now}


def clear(uid, upto):
    """Only what was on the page is cleared: something that came in since stays."""
    db.ex("UPDATE users SET away_seen=MAX(COALESCE(away_seen, 0), ?) WHERE id=?", (min(float(upto), time.time()), uid))
