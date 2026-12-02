"""Move to a new PC: one file that carries the whole company, and Restore on the new PC's first screen.

System > Move to a new PC downloads "Fleet Manager Pro move ... .zip": a consistent copy of the company database
(members, jobs, money, settings, the company's online ID, linked saves) and a move.json describing it. On the new PC,
install Fleet Manager Pro and choose "Restore a move file" on the first screen instead of setting up a new company.

Restoring checks the file (a real Fleet Manager Pro company, database intact), keeps the new PC's empty start-up
database as data/before-move-<time>.db, puts the company in place and brings it up to this version. Links to save
games are pointed at the same game profile on this PC when it is there (Documents folders differ between PCs).
Things that belong to the old PC stay behind: logs, backups, Auto start and Windows Firewall rules.
"""
import io
import json
import logging
import os
import re
import shutil
import sqlite3
import tempfile
import time
import zipfile

from flask import Blueprint, abort, flash, redirect, render_template, request, send_file, session, url_for

from . import VERSION, db
from .auth import login_required, user

log = logging.getLogger(__name__)
bp = Blueprint("move", __name__)

MAX_FILE = 1024 * 1024 * 1024        # a move file can be large: a company with years of jobs and map points
NEEDED = ("users", "settings", "jobs", "ledger")


def make_file():
    """(bytes of the move file, file name)."""
    tmp = tempfile.mkdtemp(prefix="fmp-move-")
    try:
        path = os.path.join(tmp, "fleet.db")
        dst = sqlite3.connect(path)
        db.conn().backup(dst)
        dst.close()
        info = {"kind": "Fleet Manager Pro move", "version": VERSION, "made": time.time(),
                "company": db.setting("company_name", "") or "",
                "members": db.val("SELECT COUNT(*) FROM users WHERE status!='removed'", (), 0),
                "jobs": db.val("SELECT COUNT(*) FROM jobs", (), 0)}
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
            z.write(path, "fleet.db")
            z.writestr("move.json", json.dumps(info, indent=2))
        safe = re.sub(r"[^A-Za-z0-9 _.-]+", "", info["company"]).strip()[:40] or "company"
        return buf.getvalue(), f"Fleet Manager Pro move - {safe} - {time.strftime('%Y-%m-%d')}.zip"
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def check_file(stream):
    """Read a move file. Returns (path of the extracted database in a temp folder, move.json dict); raises ValueError
    with a reason the user can act on."""
    try:
        z = zipfile.ZipFile(stream)
    except zipfile.BadZipFile:
        raise ValueError("That isn't a move file (not a .zip). Use the file from System > Move to a new PC on the old PC.")
    names = set(z.namelist())
    if "fleet.db" not in names or "move.json" not in names:
        raise ValueError("That .zip isn't a Fleet Manager Pro move file: it has no company database in it.")
    try:
        info = json.loads(z.read("move.json"))
    except ValueError:
        raise ValueError("The move file is damaged (its description can't be read).")
    if info.get("kind") != "Fleet Manager Pro move":
        raise ValueError("That .zip isn't a Fleet Manager Pro move file.")
    if z.getinfo("fleet.db").file_size > MAX_FILE * 4:
        raise ValueError("The company database in that file is too large.")
    tmp = tempfile.mkdtemp(prefix="fmp-restore-")
    path = os.path.join(tmp, "fleet.db")
    with z.open("fleet.db") as src, open(path, "wb") as out:
        shutil.copyfileobj(src, out)
    try:
        c = sqlite3.connect(path)
        ok = c.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        tables = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        code = c.execute("SELECT COUNT(*) FROM sqlite_master WHERE type IN ('trigger','view')").fetchone()[0]
        init = c.execute("SELECT value FROM settings WHERE key='initialized'").fetchone() if "settings" in tables else None
        owners = c.execute("SELECT COUNT(*) FROM users WHERE role='owner'").fetchone()[0] if "users" in tables else 0
        c.close()
    except sqlite3.Error:
        ok, tables, init, owners, code = False, set(), None, 0, 0
    if code:        # Fleet Manager Pro makes no triggers or views: SQL that would run by itself isn't from a move file
        shutil.rmtree(tmp, ignore_errors=True)
        raise ValueError("That move file wasn't made by Fleet Manager Pro (its database has extra code in it).")
    if not ok or not set(NEEDED) <= tables:
        shutil.rmtree(tmp, ignore_errors=True)
        raise ValueError("The company database in the move file is damaged. Make a new move file on the old PC.")
    if not init or init[0] != "1" or not owners:
        shutil.rmtree(tmp, ignore_errors=True)
        raise ValueError("The move file holds no company (it was made before the company was set up).")
    return path, info


def _relink_saves(base_dirs=None):
    """Point linked save-game profiles at the same profile on this PC (same game and profile folder name).
    Returns how many links were moved."""
    from . import savegame
    found = {}
    for game in ("ats", "ets2"):
        try:
            for p in savegame.list_profiles(game, base_dirs):
                found.setdefault((game, os.path.basename(p["dir"]).lower()), p["dir"])
        except OSError:
            continue

    def here(game, path):
        if not path or os.path.isdir(path):
            return None
        return found.get((game, os.path.basename(os.path.normpath(path)).lower()))

    moved = 0
    for r in db.q("SELECT user_id, game, profile_dir FROM save_links"):
        new = here(r["game"], r["profile_dir"])
        if new:
            db.ex("UPDATE save_links SET profile_dir=? WHERE user_id=?", (new, r["user_id"]))
            moved += 1
    new = here(db.setting("save_company_game", ""), db.setting("save_company_profile", ""))
    if new:
        db.set_setting("save_company_profile", new)
        moved += 1
    return moved


def restore(src_db, base_dirs=None):
    """Put a checked company database in place of this (new, empty) copy's. Returns where the empty one was kept."""
    here = db.DB_PATH
    kept = os.path.join(os.path.dirname(here), f"before-move-{time.strftime('%Y%m%d-%H%M%S')}.db")
    db.close_all()
    for ext in ("", "-wal", "-shm"):
        if os.path.exists(here + ext):
            if ext:
                os.remove(here + ext)       # the empty database's journal; the database itself is kept below
            else:
                shutil.move(here, kept)
    shutil.copyfile(src_db, here)
    db.init(here)                            # brings an older company up to this version
    db.set_setting("moved_in_at", time.time())
    moved = _relink_saves(base_dirs)
    log.info("company restored from a move file (%s); save links moved: %s; empty start-up database kept as %s",
             db.setting("company_name", ""), moved, os.path.basename(kept))
    return kept


# ------------------------------------------------------------------------------------------- routes
@bp.route("/system/move-file")
@login_required(role="owner")
def download():
    data, name = make_file()
    db.audit(user()["id"], "move file made", f"{len(data):,} bytes")
    return send_file(io.BytesIO(data), as_attachment=True, download_name=name, mimetype="application/zip")


@bp.route("/setup/restore", methods=["POST"])
def restore_view():
    import hmac
    if db.setting("initialized") == "1":
        return redirect(url_for("pages.dashboard"))      # only on a new copy, never over a company
    request.max_content_length = MAX_FILE
    sent = request.form.get("csrf", "")
    if not sent or not hmac.compare_digest(sent, session.get("csrf", "")):
        abort(400)
    f = request.files.get("move")
    error = None
    if not f or not f.filename:
        error = "Choose the move file first."
    else:
        try:
            path, info = check_file(f.stream)
        except ValueError as e:
            error = str(e)
    if error:
        return render_template("setup.html", error=error, restore_error=True), 400
    try:
        restore(path, current_base_dirs())
    finally:
        shutil.rmtree(os.path.dirname(path), ignore_errors=True)
    session.clear()
    flash(f"{info.get('company') or 'Your company'} moved to this PC: {info.get('jobs', 0):,} jobs and "
          f"{info.get('members', 0)} members. Sign in as before.", "success")
    return redirect(url_for("auth.login"))


def current_base_dirs():
    from flask import current_app
    return current_app.config.get("SAVE_DIRS")
