r"""Ship a new version of Fleet Manager Pro to everyone, in one run (or double-click  Ship Update.bat ).

Fleet Manager Pro is free, so there is one build: the public copy. This
  1. builds it once at the current Fleet Manager Pro\VERSION,
  2. makes the installer (Build Output\Installers\Public\Fleet Manager Pro Setup.exe),
  3. publishes the copy with that Setup inside to the public update channel (installed copies update by running
     the Setup, so their uninstaller stays current; older buyer copies moved to it with 1.5.29 or newer), puts a copy in the
     website's downloads folder (..\..\Website\downloads) when that folder is there, writes the new version,
     size and SHA-256 fingerprint into the website's index.html, and rebuilds Website.zip,
  4. packs  Build Output\updates-for-cloud-<version>-<date>.zip  - everything the cloud server needs,
  5. publishes the release notes (release_notes.py): the notes on GitHub, and a GitHub release with the Setup and the
     zip, which also posts the notes to Discord. With --beta only the notes file goes on GitHub,
  6. adds the prompts typed since the last version to the prompt codex in the release folder (Make Prompt Codex.py).
     The codex is private: it stays on this PC and is never sent to GitHub,
  7. brings both rollout kits in the release folder up to date (rollout_kit.py): the version and what's new,
  8. renames the release folder this is in to the new version (rename_folder.py). Start this from outside that folder, or
     Windows won't let it be renamed.
Website.zip is rebuilt with --beta too, from the website's pages as they are.
Then upload that zip's updates\ folder to the server's License Host folder (and the website, for the new download),
and send the new Setup to Microsoft (microsoft.com/wdsi/filesubmission) so Defender stops flagging it.

    python "Ship Update.py" --notes "Fixes the map."          everything above
    python "Ship Update.py" --notes-file notes.txt             the same, notes one feature per line (bullet points)
    python "Ship Update.py" --dry-run                          just show what it would do
    python "Ship Update.py" --keys FMP-AAAA-...                public + an older copy's channel, by hand
    python "Ship Update.py" --no-installer                     skip step 3
    python "Ship Update.py" --no-publish-notes                 skip step 5
    python "Ship Update.py" --notes-only                       only step 5, for the version already shipped
                                                               (add --beta for the beta's notes)

Bump Fleet Manager Pro\VERSION FIRST, or nobody is offered the update. For a public version, push its source to GitHub
first too: the release is made from it, and shipping stops before the build when it isn't there.
"""
import argparse
import csv
import datetime
import glob
import hashlib
import os
import re
import shutil
import subprocess  # nosec B404  # runs our own build/publish scripts
import sys
import zipfile

DEV = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, DEV)
import release_notes  # noqa: E402  # next to this file
import rename_folder  # noqa: E402
import rollout_kit  # noqa: E402

BUILD_OUTPUT = os.path.join(os.path.dirname(DEV), "Build Output")
BUILD_SCRIPT = os.path.join(DEV, "Build Public Copy.py")
INSTALLER_SCRIPT = os.path.join(DEV, "Build Installer.py")
PUBLIC_ZIP = "For Everyone.zip"
BETA_ZIP = "For Beta Testers.zip"          # --beta: the beta testers' copy (its own update channel)
HOST = os.path.join(DEV, "Fleet Manager License Host")
UPDATES = os.path.join(HOST, "updates")
PUBLISH = os.path.join(HOST, "publish_update.py")
CSV_PATH = os.path.join(DEV, "Buyer Builds (PRIVATE).csv")
SETUP = os.path.join(BUILD_OUTPUT, "Installers", "Public", "Fleet Manager Pro Setup.exe")
BETA_SETUP = os.path.join(BUILD_OUTPUT, "Installers", "Beta", "Fleet Manager Pro Beta Setup.exe")
WEBSITE = os.path.join(os.path.dirname(os.path.dirname(DEV)), "Website")
WEBSITE_DOWNLOAD = os.path.join(WEBSITE, "downloads")
WDSI = "https://www.microsoft.com/en-us/wdsi/filesubmission"
CODEX_SCRIPT = os.path.join(os.path.dirname(DEV), "Make Prompt Codex.py")   # updates the codex next to it
KEY_RX = re.compile(r"^FMP-[A-Z2-7]{4}(-[A-Z2-7]{4}){3}$")


def version():
    with open(os.path.join(DEV, "Fleet Manager Pro", "VERSION"), encoding="utf-8") as fh:
        return fh.read().strip()


CHANGELOG = os.path.join(DEV, "Fleet Manager Pro", "fmpro", "changelog.json")


def note_lines(text):
    """Release notes as one point per feature: a line each ("- " or "* " in front is fine), blank lines skipped."""
    out = []
    for line in str(text or "").splitlines():
        line = " ".join(line.split())
        if line[:2] in ("- ", "* ", "• "):
            line = line[2:].strip()
        if line:
            out.append(line)
    return out


def write_changelog(ver, notes):
    """Put this version's notes into fmpro/changelog.json before the build, so the app's What's new window (shown
    once after an update) has them: one feature per line becomes a list, shown as bullet points. Commit the file
    with the release notes."""
    import json
    try:
        with open(CHANGELOG, encoding="utf-8") as fh:
            log = json.load(fh)
    except (OSError, ValueError):
        log = {}
    lines = note_lines(notes)
    log[ver] = lines if len(lines) > 1 else " ".join(notes.split())

    def key(v):
        return tuple(int("".join(c for c in p if c.isdigit()) or 0) for p in v.split("."))
    with open(CHANGELOG, "w", encoding="utf-8", newline="\n") as fh:
        json.dump({v: log[v] for v in sorted(log, key=key, reverse=True)}, fh, ensure_ascii=False, indent=1)
        fh.write("\n")


GUIDES = os.path.join(DEV, "Guides")
SYNCED_PAGES = ("features.html", "faq.html")      # kept the same in Guides and on the website


def preflight(ver, notes, guides=GUIDES, site=WEBSITE, changelog=CHANGELOG):
    """What's wrong before building: Guides and website pages that differ, or no release notes for this version
    (neither --notes nor an entry in changelog.json). [] when it's fine to ship."""
    import json
    problems = []
    for name in SYNCED_PAGES:
        g, w = os.path.join(guides, name), os.path.join(site, name)
        if os.path.isfile(g) and os.path.isfile(w):
            with open(g, "rb") as a, open(w, "rb") as b:
                if a.read() != b.read():
                    problems.append(f"{name} in Guides and on the website differ: copy the newer one over the other.")
    if not note_lines(notes):
        try:
            with open(changelog, encoding="utf-8") as fh:
                has = bool(json.load(fh).get(ver))
        except (OSError, ValueError):
            has = False
        if not has:
            problems.append(f"No release notes for {ver}: give --notes or --notes-file (one feature per line), "
                            "or add it to fmpro/changelog.json.")
    return problems


def buyers_from_csv():
    """Unique purchase keys of the older buyer copies (the private ledger of copies built before 1.5.29)."""
    keys = []
    if not os.path.isfile(CSV_PATH):
        return keys
    with open(CSV_PATH, newline="", encoding="utf-8") as fh:
        for row in csv.reader(fh):
            key = (row[1] if len(row) > 1 else "").strip().upper()
            if KEY_RX.match(key) and key not in keys:
                keys.append(key)
    return keys


def buyers_from_server():
    """Active Fleet Manager Pro purchase keys from the server's database (needs License Manager to reach it)."""
    sys.path.insert(0, HOST)
    import license_tool  # noqa: E402  # lives in the License Host folder
    keys = []
    for p in license_tool.Admin(HOST).purchases():
        key = (p.get("key") or "").strip().upper()
        if p.get("revoked") or (p.get("product") or "Fleet Manager Pro") != "Fleet Manager Pro":
            continue
        if KEY_RX.match(key) and key not in keys:
            keys.append(key)
    return keys


def channel_tag(target):
    """The updates\\<folder> a target publishes into: "--public", "--beta" or an older buyer's key."""
    sys.path.insert(0, HOST)
    import publish_update  # noqa: E402
    return publish_update.tag_for_key({"--public": "PUBLIC", "--beta": "BETA"}.get(target, target))


def run(cmd, cwd):
    print("    $", " ".join(f'"{c}"' if " " in c else c for c in cmd))
    return subprocess.run(cmd, cwd=cwd).returncode  # nosec B603  # fixed argument list, no shell


def publish(zip_path, target, notes):
    cmd = [sys.executable, PUBLISH, "--zip", zip_path, "--flavor", "exe"]
    if target == "--beta":                       # publish_update has no --beta: give it the beta channel's tag
        cmd += ["--tag", channel_tag(target)]
    else:
        cmd += [target] if target.startswith("--") else ["--key", target]
    if notes:
        cmd += ["--notes", notes]
    return None if run(cmd, HOST) == 0 else "publish failed"


UPDATE_SETUP = "Fleet Manager Pro Setup.exe"   # the name the app looks for at the top of an update package


def with_setup(zip_path, setup):
    """The package the update channel serves: the built copy plus the Setup at the top of the zip, so an installed
    copy updates by running the Setup (which also brings its uninstaller up to date). The original zip is left as
    it is (it is the GitHub download). Without a Setup the plain copy is served and the app copies the files."""
    if not setup or not os.path.isfile(setup):
        return zip_path
    out = os.path.splitext(zip_path)[0] + " (update package).zip"
    shutil.copy2(zip_path, out)
    with zipfile.ZipFile(out, "a", zipfile.ZIP_STORED) as z:    # the Setup is already compressed
        z.write(setup, UPDATE_SETUP)
    return out


def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _shipped_on(ver):
    """The day this version's notes first went into changelog.json in git, or None (not committed yet)."""
    try:
        out = subprocess.run(["git", "log", "--reverse", "--format=%as", "-S", f'"{ver}":', "--",  # nosec B603 B607
                              os.path.relpath(CHANGELOG, DEV)], cwd=DEV, capture_output=True, text=True, timeout=30)
        day = out.stdout.split()
        return datetime.date.fromisoformat(day[0]) if day else None
    except Exception:
        return None


WHATS_NEW_HEAD = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>What's new - Fleet Manager Pro</title>
<meta name="description" content="Every Fleet Manager Pro update and what it added or fixed, newest first.">
<style>
:root{--bg:#f4f7fb;--card:#fff;--ink:#1b2a41;--muted:#4c6283;--line:#d3dcea;--accent:#c8102e}
@media (prefers-color-scheme:dark){:root{--bg:#071327;--card:#0d203d;--ink:#e8eef8;--muted:#93a7c6;--line:#1d3a66;--accent:#f0556d}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);font:16px/1.6 "Segoe UI",system-ui,sans-serif}a{color:var(--accent)}
header{background:linear-gradient(135deg,#050e1c,#15325e);border-bottom:5px solid #c8102e;color:#fff;padding:44px 20px;text-align:center}
header h1{margin:0;font-size:clamp(28px,5vw,42px);line-height:1.15}header p{margin:8px auto 0;color:#b9cbe6;max-width:62ch}header a{color:#fff}
main{max-width:860px;margin:0 auto;padding:24px 20px}
article{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:18px 26px;margin:0 0 14px}
article h2{margin:0;font-size:22px;color:var(--accent)}.meta{margin:2px 0 10px;color:var(--muted);font-size:14px}
article ul{margin:0;padding-left:22px}article li{margin:4px 0}
footer{text-align:center;color:var(--muted);font-size:13px;padding:10px 20px 40px}
.site-links{margin:16px auto 0!important;max-width:none!important;font-size:14.5px;line-height:2}.site-links a,.site-links b{margin:0 9px;white-space:nowrap}header .site-links a,header .site-links b{color:#fff}.site-links a{text-decoration:none;border-bottom:1px solid currentColor}.site-links a:hover,.site-links a:focus-visible{border-bottom-width:2px}footer .site-links{margin:0 auto 8px!important}footer .site-links a{color:var(--accent)}footer .site-links b{color:var(--ink)}
</style>
</head>
<body>
<header><h1>What's new</h1>
<p>Every update, newest first. Fleet Manager Pro checks for updates by itself and shows these notes when one arrives.</p>
<p class="site-links"><a href="index.html">Home</a> <a href="features.html">Features guide</a> <a href="install.html">Installation guide</a> <a href="dispatch-setup.html">Setting up Dispatch</a> <a href="faq.html">FAQ &amp; troubleshooting</a> <b aria-current="page">What's new</b> <a href="downloads/">Downloads</a></p>
<p><a href="https://discord.gg/uZF8HbfyUD" target="_blank" rel="noopener">Join our Discord</a></p></header>
<main>
"""

WHATS_NEW_FOOT = """</main>
<footer><p class="site-links"><a href="index.html">Home</a> <a href="features.html">Features guide</a> <a href="install.html">Installation guide</a> <a href="dispatch-setup.html">Setting up Dispatch</a> <a href="faq.html">FAQ &amp; troubleshooting</a> <b aria-current="page">What's new</b> <a href="downloads/">Downloads</a></p>
<a href="https://discord.gg/uZF8HbfyUD" target="_blank" rel="noopener">Join our Discord</a> &middot; Fleet Manager Pro is (c) 2026 Jeff Poblocki. American Truck Simulator and Euro Truck Simulator 2 are trademarks of SCS Software, which is not affiliated with Fleet Manager Pro.</footer>
</body>
</html>
"""


def write_whats_new(site=WEBSITE, changelog=CHANGELOG, dated=True):
    """Build the website's whats-new.html from fmpro/changelog.json: one card per version, newest first, one
    bullet per note ("Title: what it does" gets a bold title). Plain ASCII (other characters as HTML entities)."""
    import html
    import json
    with open(changelog, encoding="utf-8") as fh:
        log = json.load(fh)
    today = datetime.date.today()
    parts = [WHATS_NEW_HEAD]
    for i, (ver, notes) in enumerate(log.items()):
        notes = [notes] if isinstance(notes, str) else list(notes or [])
        day = (_shipped_on(ver) or (today if i == 0 else None)) if dated else None
        when = f'<p class="meta">{day:%B} {day.day}, {day.year}</p>' if day else ""
        items = []
        for n in notes:
            title, sep, rest = str(n).partition(": ")
            if sep and 0 < len(title) <= 60:
                items.append(f"<li><b>{html.escape(title)}</b>: {html.escape(rest)}</li>")
            else:
                items.append(f"<li>{html.escape(str(n))}</li>")
        anchor = "v" + re.sub(r"[^0-9A-Za-z]+", "-", ver)
        parts.append(f'<article id="{anchor}"><h2>{html.escape(ver)}</h2>{when}\n<ul>\n' + "\n".join(items) + "\n</ul></article>\n")
    parts.append(WHATS_NEW_FOOT)
    page = "".join(parts).encode("ascii", "xmlcharrefreplace").decode("ascii")
    out = os.path.join(site, "whats-new.html")
    with open(out, "w", encoding="ascii", newline="\n") as fh:
        fh.write(page)
    return out


def rebuild_website_zip(site=WEBSITE):
    """Pack the website as it is now into Website.zip, when that zip is there: the files it already holds, plus anything
    new in the folder (never a zip). Returns the number of files, or None without a zip."""
    zpath = os.path.join(site, "Website.zip")
    if not os.path.isfile(zpath):
        return None
    with zipfile.ZipFile(zpath) as z:
        names = [i.filename for i in z.infolist() if not i.is_dir()]
    for folder, _dirs, files in os.walk(site):
        for f in sorted(files):
            n = os.path.relpath(os.path.join(folder, f), site).replace(os.sep, "/")
            if n not in names and not n.startswith(".") and not f.lower().endswith((".zip", ".tmp")):
                names.append(n)
    names = [n for n in names if os.path.isfile(os.path.join(site, *n.split("/")))]
    tmp = zpath + ".tmp"
    with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as z:
        for n in names:
            z.write(os.path.join(site, *n.split("/")), n)
    os.replace(tmp, zpath)
    return len(names)


def update_website(ver, setup, site=WEBSITE):
    """Write the version, download size and SHA-256 into the <!--fmp:ver/mb/sha--> markers of the website's
    index.html, then rebuild Website.zip when it's there. Returns the SHA-256."""
    digest = sha256(setup)
    mb = f"{os.path.getsize(setup) / 1e6:.1f}"
    index = os.path.join(site, "index.html")
    with open(index, encoding="utf-8", newline="") as fh:
        s = fh.read()
    for name, value in (("ver", ver), ("mb", mb), ("sha", digest)):
        s, n = re.subn(r"(<!--fmp:%s-->).*?(<!--/fmp:%s-->)" % (name, name),
                       lambda m, v=value: m.group(1) + v + m.group(2), s)
        if not n:
            raise RuntimeError(f"index.html has no <!--fmp:{name}--> marker")
    with open(index, "w", encoding="utf-8", newline="") as fh:
        fh.write(s)
    rebuild_website_zip(site)
    return digest


def pack_cloud(ver, tags, label=""):
    """updates-for-cloud-<v>-<date>.zip: each channel's package and notes, and the "please update" notices.
    label="beta" names it updates-for-cloud-beta-<v>-<date>.zip."""
    num = re.match(r"[\d.]+", ver).group(0).rstrip(".")
    out = os.path.join(BUILD_OUTPUT, f"updates-for-cloud-{label + '-' if label else ''}{ver}-{datetime.date.today():%Y%m%d}.zip")
    with zipfile.ZipFile(out, "w", zipfile.ZIP_STORED) as z:
        for t in tags:
            pkg = os.path.join(UPDATES, t, f"Fleet Manager Pro {ver}.zip")
            if not os.path.isfile(pkg):
                raise FileNotFoundError(pkg)
            z.write(pkg, f"updates/{t}/Fleet Manager Pro {ver}.zip")
            for n in glob.glob(os.path.join(UPDATES, t, "notes-*.txt")):
                z.write(n, f"updates/{t}/{os.path.basename(n)}")
        notices = os.path.join(UPDATES, "notices.json")
        if os.path.isfile(notices):
            z.write(notices, "updates/notices.json")
    print(f"    {out}  ({os.path.getsize(out) / 1e6:.1f} MB, {len(tags)} channels, version {num})")
    return out


def publish_notes(ver, beta):
    """The last step of both ship routines. Returns what went wrong, or None."""
    tag = channel_tag("--beta" if beta else "--public")
    return release_notes.step(beta, dev=DEV, ver=ver, tag=tag, setup=SETUP, app_zip=os.path.join(BUILD_OUTPUT, PUBLIC_ZIP),
                              package=os.path.join(UPDATES, tag, f"Fleet Manager Pro {ver}.zip"),
                              main_folder=os.path.dirname(os.path.dirname(DEV)))


def update_codex():
    """Part of both ship routines: the prompts typed since the last version join the private prompt codex. The version is
    already shipped, so a problem here is only reported."""
    if not os.path.isfile(CODEX_SCRIPT):
        print(f"    NOT updated: {CODEX_SCRIPT} is missing")
    elif run([sys.executable, CODEX_SCRIPT], os.path.dirname(CODEX_SCRIPT)) != 0:
        print("    NOT updated: see above. The codex is as it was.")


def update_kits():
    """Part of both ship routines: the rollout kits get the version and its notes. The version is already shipped, so a
    problem here is only reported. Returns how many weren't updated."""
    done = rollout_kit.update(os.path.join(UPDATES, channel_tag("--beta")), os.path.join(UPDATES, channel_tag("--public")), os.path.dirname(DEV))
    for name, what in done:
        print(f"    {name}: {what}")
    return sum(what.startswith("NOT") for _name, what in done)


def rename_release_folder(ver):
    """The last step of both ship routines: the release folder gets the new version's name, and the paths used after
    this follow it. The version is already shipped, so a folder that can't be renamed is only reported."""
    try:
        old, new = rename_folder.rename(ver, DEV)
    except (rename_folder.Problem, OSError, subprocess.SubprocessError) as e:
        print(f"    NOT renamed: {e}")
        return
    if old == new:
        print("    nothing to rename")
        return
    for k, v in list(globals().items()):
        if isinstance(v, str) and v.startswith(old + os.sep):
            globals()[k] = new + v[len(old):]
    print(f"    now {new}")


def notes_only(a, ver):
    """--notes-only: publish the notes of the version that was already shipped, without building anything."""
    what = "beta notes on GitHub" if a.beta else "GitHub release and Discord post"
    print(f"Publish the release notes of Fleet Manager Pro {ver}: {what}")
    if a.dry_run:
        print("\n(dry run - nothing done)")
        return
    if not a.yes and input("\nPublish them? Everyone can see them. [y/N] ").strip().lower() not in ("y", "yes"):
        print("Cancelled.")
        return
    err = publish_notes(ver, a.beta)
    if err:
        sys.exit(f"  FAIL  release notes  - {err}")


def ship_beta(a, ver):
    """--beta: build the beta testers' copy (the BETA build tag, its own update channel), publish it to that channel
    only, make the beta Setup and a beta cloud zip, rebuild Website.zip from the website's pages, and put the notes file on
    GitHub. The public channel, the website's pages and its download are left alone, there is no GitHub release, and fmpro/changelog.json is put back afterwards so beta notes don't reach the public What's new."""
    tag = channel_tag("--beta")
    print(f"Ship Fleet Manager Pro {ver} to the BETA TESTERS")
    print(f"  Channel: beta only ({tag[:9]}...)  - the public channel and the website's download are not touched")
    print("  Then: " + ("the beta Setup, " if not a.no_installer else "") + "the beta cloud upload zip, Website.zip"
          + ("" if a.no_publish_notes else ", the release notes on GitHub") + ", the prompt codex, the rollout kits")
    problems = [p for p in preflight(ver, a.notes) if "website differ" not in p]   # the website isn't touched
    if not a.no_publish_notes:
        problems += release_notes.ready(DEV, beta=True)
    if problems:
        print("\nPre-ship check:")
        for p in problems:
            print(f"  - {p}")
        if not a.force:
            sys.exit("Fix these first, or add --force to ship anyway. Nothing was built.")
        print("  (--force: shipping anyway)")
    if a.dry_run:
        print("\n(dry run - nothing done)")
        return
    if not a.yes and input("\nBuild the beta and ship it to the beta testers? It takes about 10 minutes. [y/N] ").strip().lower() not in ("y", "yes"):
        print("Cancelled.")
        return

    with open(CHANGELOG, "rb") as fh:
        saved = fh.read()
    try:
        if a.notes:
            write_changelog(ver, a.notes)          # the beta app's What's new window shows them
        print("\n[1] Build the beta copy")
        if run([sys.executable, BUILD_SCRIPT, "--beta"], DEV) != 0 or not os.path.isfile(os.path.join(BUILD_OUTPUT, BETA_ZIP)):
            sys.exit("Nothing was published: the beta build failed (see above).")
    finally:
        with open(CHANGELOG, "wb") as fh:
            fh.write(saved)
    zip_path = os.path.join(BUILD_OUTPUT, BETA_ZIP)

    setup_ok = None
    if not a.no_installer:                  # before publishing: the update package carries the Setup
        print("\n[2] Beta Setup")
        setup_ok = run([sys.executable, INSTALLER_SCRIPT, "--beta"], DEV) == 0 and os.path.isfile(BETA_SETUP)
        if setup_ok:
            print(f"    {BETA_SETUP}\n    SHA-256 {sha256(BETA_SETUP)}")

    print("\n[3] Publish to the beta channel")
    failed = []
    err = publish(with_setup(zip_path, BETA_SETUP if setup_ok else None), "--beta", a.notes)
    if err:
        failed.append(("beta channel", err))

    print("\n[4] Beta cloud upload zip")
    cloud = None
    if not err:
        try:
            cloud = pack_cloud(ver, [tag], "beta")
        except Exception as e:
            failed.append(("cloud zip", f"error: {e}"))

    if not err:
        try:
            n = rebuild_website_zip()
            if n:
                print(f"    {os.path.join(WEBSITE, 'Website.zip')} rebuilt ({n} files)")
        except Exception as e:
            failed.append(("Website.zip", f"error: {e}"))

    notes_done = False
    if not a.no_publish_notes and not err:
        print("\n[5] Release notes")
        e = publish_notes(ver, beta=True)
        notes_done = not e
        if e:
            failed.append(("release notes", e))

    if not err:
        print("\n[6] Prompt codex")
        update_codex()
        print("\n[7] Rollout kits")
        update_kits()
        print("\n[8] Release folder")
        rename_release_folder(ver)

    print("\n" + "=" * 60)
    print(f"  Fleet Manager Pro {ver} beta: " + ("published to the beta channel." if not err else "NOT published."))
    for who, e in failed:
        print(f"  FAIL  {who}  - {e}")
    if setup_ok is False:
        print("  FAIL  beta Setup - see [2] above")
    print("\n  Next:")
    if cloud:
        print(f"   1. Upload {os.path.basename(cloud)} to the cloud server and unzip it into the")
        print("      License Host folder there (it only adds files under updates\\).")
    if setup_ok:
        print("   2. New testers: send them the beta Setup (installing it over the public copy keeps their data).")
        print("      Testers already on the beta get this version as an ordinary update.")
    print("   " + ("The notes are on GitHub. " if notes_done else "") + "A beta gets no GitHub release or Discord post.")
    if failed or setup_ok is False:
        sys.exit(1)


def main():
    ap = argparse.ArgumentParser(description="Build Fleet Manager Pro once and ship it to everyone")
    ap.add_argument("--keys", nargs="*", help="only these older buyer copies (default: all of them)")
    ap.add_argument("--from-csv", action="store_true", help="take the older buyer copies from Buyer Builds (PRIVATE).csv")
    ap.add_argument("--only-public", action="store_true", help="publish only to the public channel")
    ap.add_argument("--stock", action="store_true", help="also publish to the stock channel")
    ap.add_argument("--public", action="store_true", help="(always on - kept so older commands still work)")
    ap.add_argument("--notes", default="", help="release notes everyone sees (one line, or one feature per line)")
    ap.add_argument("--notes-file", default="", help="a text file of release notes, one feature per line (bullet points)")
    ap.add_argument("--no-installer", action="store_true", help="don't make the installer")
    ap.add_argument("--dry-run", action="store_true", help="show what would happen, do nothing")
    ap.add_argument("--yes", action="store_true", help="don't ask before starting")
    ap.add_argument("--force", action="store_true", help="ship even when the pre-ship check finds a problem")
    ap.add_argument("--beta", action="store_true",
                    help="ship to the beta testers only: their own channel and Setup, and the notes file on GitHub; no "
                         "public channel, website or GitHub release")
    ap.add_argument("--no-publish-notes", action="store_true",
                    help="don't publish the release notes (GitHub, and Discord for a public version)")
    ap.add_argument("--notes-only", action="store_true",
                    help="only publish the release notes of the version already shipped; builds nothing")
    a = ap.parse_args()
    if a.beta and (a.keys or a.stock):
        sys.exit("--beta ships to the beta testers only: leave out --keys and --stock.")
    if a.notes_only and (a.no_publish_notes or a.notes or a.notes_file):
        sys.exit("--notes-only publishes the notes the version was shipped with: leave out the other notes options.")
    if a.notes_file:
        with open(a.notes_file, "rb") as fh:
            raw = fh.read()
        try:
            a.notes = raw.decode("utf-8-sig")
        except UnicodeDecodeError:                # typed into Ship Update.bat: the console's own code page
            a.notes = raw.decode("oem" if sys.platform == "win32" else "latin-1", errors="replace")
    if len(note_lines(a.notes)) > 1:              # the update server shows them one feature per line too, spaced out
        a.notes = "\n\n".join("- " + line for line in note_lines(a.notes))   # a blank line between features

    ver = version()
    if a.notes_only:
        return notes_only(a, ver)
    if a.beta:
        return ship_beta(a, ver)
    # The public channel only. Older buyer copies moved to it when they installed 1.5.29 or newer, so their old
    # channels are no longer published to (their folders are left as they are). --keys still adds one by hand.
    if a.keys:
        keys, source = [k.strip().upper() for k in a.keys], "--keys"
    else:
        keys, source = [], "public channel only"
        if a.from_csv:
            print("Note: --from-csv is no longer used - Ship Update publishes to the public channel only.")
    bad = [k for k in keys if not KEY_RX.match(k)]
    if bad:
        sys.exit(f"Not purchase keys: {bad}")

    todo = ["--public"] + (["--stock"] if a.stock else []) + keys
    print(f"Ship Fleet Manager Pro {ver}")
    print(("  Channels: public only" if not keys else f"  Channels: public + {len(keys)} older buyer copies (from {source})")
          + ("  + stock" if a.stock else ""))
    for k in keys:
        print(f"    - {k[:8]}...")
    if a.no_installer:
        a.no_publish_notes = True           # a GitHub release needs the Setup
    print("  Then: " + ("the installer, " if not a.no_installer else "") + "the cloud upload zip"
          + ("" if a.no_publish_notes else ", the release notes (GitHub release and Discord)") + ", the prompt codex, the rollout kits")
    problems = preflight(ver, a.notes)
    if not a.no_publish_notes:
        problems += release_notes.ready(DEV, beta=False)
    if problems:
        print("\nPre-ship check:")
        for p in problems:
            print(f"  - {p}")
        if not a.force:
            sys.exit("Fix these first, or add --force to ship anyway. Nothing was built.")
        print("  (--force: shipping anyway)")
    if a.dry_run:
        print("\n(dry run - nothing done)")
        return
    if not a.yes and input(f"\nBuild once and ship to {len(todo)} channels? It takes about 10 minutes. [y/N] ").strip().lower() not in ("y", "yes"):
        print("Cancelled.")
        return

    if a.notes:
        write_changelog(ver, a.notes)
        print(f"  What's new for {ver} written to fmpro/changelog.json")
    else:
        print(f"  No --notes: the app's What's new window won't show anything new for {ver}")

    print("\n[1] Build the public copy")
    if run([sys.executable, BUILD_SCRIPT], DEV) != 0 or not os.path.isfile(os.path.join(BUILD_OUTPUT, PUBLIC_ZIP)):
        sys.exit("Nothing was published: the build failed (see above).")
    zip_path = os.path.join(BUILD_OUTPUT, PUBLIC_ZIP)

    setup_ok = None
    if not a.no_installer:                  # before publishing: the update package carries the Setup
        print("\n[2] Installer")
        setup_ok = run([sys.executable, INSTALLER_SCRIPT], DEV) == 0 and os.path.isfile(SETUP)
    package = with_setup(zip_path, SETUP if setup_ok else None)

    print("\n[3] Publish")
    done, failed = [], []
    for i, target in enumerate(todo, 1):
        who = {"--public": "public channel", "--stock": "stock channel"}.get(target, target[:8] + "...")
        print(f"  [{i}/{len(todo)}] {who}")
        try:
            err = publish(package, target, a.notes)
        except Exception as e:  # keep going for the other channels
            err = f"error: {e}"
        if err:
            failed.append((who, err))
        else:
            done.append(target)

    if not a.no_installer:
        print("\n[3b] Website")
        if setup_ok and os.path.isdir(WEBSITE_DOWNLOAD):
            shutil.copy2(SETUP, os.path.join(WEBSITE_DOWNLOAD, os.path.basename(SETUP)))
            print(f"    copied to the website: {WEBSITE_DOWNLOAD}")
            try:
                print(f"    website What's new page written: {write_whats_new()}")
            except Exception as e:
                failed.append(("website whats-new.html", f"error: {e}"))
            try:
                update_website(ver, SETUP)
                print(f"    website index.html updated (version {ver}, size, SHA-256) and Website.zip rebuilt")
            except Exception as e:
                failed.append(("website index.html", f"error: {e}"))
        if setup_ok:
            print(f"    SHA-256 {sha256(SETUP)}")

    print("\n[4] Cloud upload zip")
    cloud = None
    try:
        cloud = pack_cloud(ver, [channel_tag(t) for t in done if t != "--stock"])
    except Exception as e:
        failed.append(("cloud zip", f"error: {e}"))

    notes_done = False
    if not a.no_publish_notes:
        print("\n[5] Release notes")
        e = publish_notes(ver, beta=False) if setup_ok and "--public" in done else "not published: see the failure above."
        notes_done = not e
        if e:
            failed.append(("release notes", e))

    if "--public" in done:
        print("\n[6] Prompt codex")
        update_codex()
        print("\n[7] Rollout kits")
        update_kits()
        print("\n[8] Release folder")
        rename_release_folder(ver)

    print("\n" + "=" * 60)
    print(f"  Fleet Manager Pro {ver}: {len(done)} of {len(todo)} channels published.")
    for who, err in failed:
        print(f"  FAIL  {who}  - {err}")
    if setup_ok is False:
        print("  FAIL  installer - see [2] above")
    print("\n  Next:")
    if cloud:
        print(f"   1. Upload {os.path.basename(cloud)} to the cloud server and unzip it into the")
        print("      License Host folder there (it only adds files under updates\\).")
    if setup_ok and os.path.isdir(WEBSITE_DOWNLOAD):
        print("   2. Upload the website's index.html (new version, size and SHA-256), features.html and whats-new.html.")
        print("      The download itself is the GitHub release: no need to upload the Setup.")
    if setup_ok:
        print(f"   *. Send the new Setup to Microsoft so Defender doesn't flag it: {WDSI}")
        print(f"      (choose 'Software developer', then 'Incorrectly detected'; file: {SETUP})")
    if notes_done:
        print("   The release notes, the GitHub release and the Discord post are done.")
    else:
        print("   3. The release notes aren't published. When that's sorted out:  " + release_notes.AGAIN.format(""))
    if failed or setup_ok is False:
        sys.exit(1)


if __name__ == "__main__":
    main()
