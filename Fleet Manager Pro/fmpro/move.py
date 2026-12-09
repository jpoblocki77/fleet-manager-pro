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
        check_db(path, "move file")
    except ValueError:
        shutil.rmtree(tmp, ignore_errors=True)
        raise
    return path, info


def check_db(path, what="move file"):
    """Check a company database copied out of a move file or another copy. Raises ValueError with a reason."""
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
        raise ValueError(f"That {what} wasn't made by Fleet Manager Pro (its database has extra code in it).")
    if not ok or not set(NEEDED) <= tables:
        raise ValueError(f"The company database in the {what} is damaged."
                         + (" Make a new move file on the old PC." if what == "move file" else ""))
    if not init or init[0] != "1" or not owners:
        raise ValueError(f"The {what} holds no company (it was made before the company was set up).")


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


# ------------------------------------------------------------------------------------------- other copies on this PC
# A customer who unzips a new download (or installs to a new folder) gets a new, empty company, because each copy keeps
# its company in the data folder next to its own program. The first screen looks for the older copies on this PC and
# offers to bring one's company in, so nobody has to find a data folder by hand.
EXE = "Fleet Manager Pro.exe"
SKIP_DIRS = {"node_modules", ".git", "$recycle.bin", "windows", "appdata", "__pycache__", "site-packages", "steamapps",
             "system volume information", "staged"}
MAX_DIRS = 6000            # a bound on the folders looked at, so the first screen stays quick on a full disk


def search_dirs():
    """(folder, depth) pairs where copies are usually put: the Setup's folder, Program Files, Downloads, Desktop,
    Documents (OneDrive too), the user folder, and the folders around this copy."""
    from . import ROOT
    home, local = os.path.expanduser("~"), os.environ.get("LOCALAPPDATA", "")
    out = [(os.path.join(local, "Programs"), 2) if local else None,
           (os.environ.get("ProgramFiles", ""), 2), (os.environ.get("ProgramFiles(x86)", ""), 2)]
    for sub in ("Downloads", "Desktop", "Documents", os.path.join("OneDrive", "Desktop"),
                os.path.join("OneDrive", "Documents")):
        out.append((os.path.join(home, sub), 4))
    out += [(home, 2), (os.path.dirname(os.path.dirname(os.path.abspath(ROOT))), 3)]
    return [d for d in out if d and d[0] and os.path.isdir(d[0])]


def _same_file(a, b):
    try:
        return os.path.samefile(a, b)
    except OSError:
        return os.path.normcase(os.path.abspath(a)) == os.path.normcase(os.path.abspath(b))


def _peek(path):
    """What a found copy's database holds, read without changing it. None when it holds no company."""
    try:
        c = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=2)
        try:
            st = dict(c.execute("SELECT key, value FROM settings WHERE key IN "
                                "('initialized','company_name','app_version')").fetchall())
            if st.get("initialized") != "1":
                return None
            members = c.execute("SELECT COUNT(*) FROM users WHERE status!='removed'").fetchone()[0]
            jobs = c.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]
        finally:
            c.close()
    except sqlite3.Error:
        return None
    used = max((os.path.getmtime(path + ext) for ext in ("", "-wal") if os.path.exists(path + ext)), default=0)
    return {"company": st.get("company_name") or "", "version": st.get("app_version") or "", "members": members,
            "jobs": jobs, "used": used}


def find_other_copies(dirs=None):
    """Other Fleet Manager Pro copies on this PC that hold a company: a list of dicts (folder, db, company, members,
    jobs, version, used, newer), most recently used first. This copy is never listed."""
    from .whatsnew import vtuple
    here = db.DB_PATH
    seen, found, budget = set(), [], [MAX_DIRS]

    def walk(folder, depth):
        if budget[0] <= 0:
            return
        budget[0] -= 1
        key = os.path.normcase(os.path.abspath(folder))
        if key in seen:
            return
        seen.add(key)
        try:
            entries = list(os.scandir(folder))
        except OSError:
            return
        names = {e.name.lower() for e in entries}
        dbp = os.path.join(folder, "data", "fleet.db")
        if EXE.lower() in names and os.path.isfile(dbp) and not (here and _same_file(dbp, here)):
            info = _peek(dbp)
            if info:
                info.update(folder=folder, db=dbp, newer=vtuple(info["version"]) > vtuple(VERSION))
                found.append(info)
            return                       # a program folder: nothing more to find inside it
        if depth <= 0:
            return
        for e in entries:
            try:
                if e.is_dir(follow_symlinks=False) and e.name.lower() not in SKIP_DIRS and not e.name.startswith("."):
                    walk(e.path, depth - 1)
            except OSError:
                continue

    for folder, depth in (dirs if dirs is not None else search_dirs()):
        walk(folder, depth)
    found.sort(key=lambda x: -x["used"])
    return found[:8]


def copy_out(src_db):
    """A consistent copy of another copy's database in a temp folder (safe while that copy is running).
    Returns the temp path; the source is only read."""
    tmp = tempfile.mkdtemp(prefix="fmp-import-")
    path = os.path.join(tmp, "fleet.db")
    try:
        src = sqlite3.connect(f"file:{src_db}?mode=ro", uri=True, timeout=10)
        dst = sqlite3.connect(path)
        try:
            src.backup(dst)
        finally:
            dst.close()
            src.close()
    except sqlite3.Error:
        shutil.rmtree(tmp, ignore_errors=True)
        raise ValueError("That copy's company couldn't be read. Close the other copy of Fleet Manager Pro "
                         "(right-click its tray icon, Stop) and try again.")
    return path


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


@bp.route("/setup/import-copy", methods=["POST"])
def import_copy_view():
    import hmac
    if db.setting("initialized") == "1":
        return redirect(url_for("pages.dashboard"))      # only on a new copy, never over a company
    sent = request.form.get("csrf", "")
    if not sent or not hmac.compare_digest(sent, session.get("csrf", "")):
        abort(400)
    offered = session.get("other_copies") or []
    pick = request.form.get("copy", "")
    chosen = offered[int(pick)] if pick.isdigit() and int(pick) < len(offered) else None
    # only a folder the first screen listed, and still a copy with a company now (never a path sent by the browser)
    match = next((c for c in find_other_copies(current_copy_dirs()) if chosen and _same_file(c["db"], chosen)), None)
    error = None
    if not match:
        error = "That copy isn't there any more. Pick one from the list again."
    elif match["newer"]:
        error = (f"That copy is a newer version ({match['version']}) than this one ({VERSION}). "
                 "Update this copy first (or keep using the other one).")
    path = None
    if not error:
        try:
            path = copy_out(match["db"])
            check_db(path, "copy")
        except ValueError as e:
            error = str(e)
            if path:
                shutil.rmtree(os.path.dirname(path), ignore_errors=True)
    if error:
        return render_template("setup.html", error=error, import_error=True,
                               others=_offer(find_other_copies(current_copy_dirs()))), 400
    try:
        restore(path, current_base_dirs())
    finally:
        shutil.rmtree(os.path.dirname(path), ignore_errors=True)
    log.info("company brought in from another copy on this PC: %s (%s); that copy was left as it was",
             match["company"], match["folder"])
    session.clear()
    flash(f"{match['company'] or 'Your company'} is in this copy now: {match['jobs']:,} jobs and {match['members']} "
          f"members. The other copy was left as it was; use only this one from now on. Sign in as before.", "success")
    return redirect(url_for("auth.login"))


def _offer(copies):
    """Remember what the first screen listed, so the import can only pick one of those."""
    session["other_copies"] = [c["db"] for c in copies]
    return copies


def offer_other_copies():
    """For the first screen: other copies with a company, and remembers them for the import."""
    try:
        return _offer(find_other_copies(current_copy_dirs()))
    except Exception:            # looking around the disk must never stop a first run
        log.exception("looking for other copies failed")
        return []


def current_copy_dirs():
    from flask import current_app
    return current_app.config.get("COPY_SEARCH_DIRS")


def current_base_dirs():
    from flask import current_app
    return current_app.config.get("SAVE_DIRS")
