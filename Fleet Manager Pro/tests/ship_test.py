"""Tests both ship routines (Ship Update.py, with and without --beta) from start to end, and the release notes they publish.
Everything happens in a temp folder: GitHub is a bare repo there, gh, the build and the installer are pretend ones.

    python tests\\ship_test.py"""
import glob
import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import types
import zipfile
from contextlib import redirect_stdout

sys.dont_write_bytecode = True
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
TMP = tempfile.mkdtemp(prefix="fmp-ship-")
os.environ.update(GIT_CONFIG_GLOBAL=os.path.join(TMP, "gitconfig"), GIT_CONFIG_NOSYSTEM="1")
with open(os.environ["GIT_CONFIG_GLOBAL"], "w") as fh:
    fh.write("[user]\n name = Test\n email = test@example.com\n[core]\n autocrlf = true\n[init]\n defaultBranch = main\n")
failed, count = [], 0


def check(ok, what):
    global count
    count += 1
    print(("  ok   " if ok else "  FAIL ") + what)
    if not ok:
        failed.append(what)


def git(folder, *args):
    r = subprocess.run(["git", *args], cwd=folder, capture_output=True, text=True, encoding="utf-8")
    if r.returncode:
        raise RuntimeError(f"git {args}: {r.stderr}")
    return r.stdout.strip()


def put(folder, name, text):
    p = os.path.join(folder, *name.split("/"))
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(text)


GITHUB, MAIN = os.path.join(TMP, "github.git"), os.path.join(TMP, "Project")
DEV = os.path.join(MAIN, "RC", "Development")
VER, LOG = "Fleet Manager Pro/VERSION", "Fleet Manager Pro/fmpro/changelog.json"
BETA, PUBLIC = "FMPB-6OA2-DTZC-2A25-NE4E", "FMPB-ARM3-W2HW-T3FS-TGY3"


def on_github(path, ref="main"):
    r = subprocess.run(["git", "show", f"{ref}:{path}"], cwd=GITHUB, capture_output=True, text=True, encoding="utf-8")
    return r.stdout if r.returncode == 0 else None


def tip():
    return git(GITHUB, "rev-parse", "main")


def sent(a, b="main"):
    return sorted(git(GITHUB, "diff", "--name-only", a, b).replace('"', "").splitlines())


git(TMP, "init", "-q", "--bare", GITHUB)
git(TMP, "clone", "-q", GITHUB, MAIN)
put(MAIN, VER, "1.0.0\n")
put(MAIN, LOG, '{\n "1.0.0": "First."\n}\n')
put(MAIN, "Fleet Manager Pro/fmpro/app.py", "print(1)\n")
put(MAIN, ".gitignore", "RC/\n")
git(MAIN, "add", "-A")
git(MAIN, "commit", "-q", "-m", "start")
git(MAIN, "push", "-q", "origin", "HEAD:main")
git(TMP, "clone", "-q", GITHUB, DEV)
for f in ("Ship Update.py", "release_notes.py", "rename_folder.py", "rollout_kit.py"):
    shutil.copy(os.path.join(ROOT, f), DEV)
KITS = ("Fleet Manager Pro - Beta Rollout Kit.md", "Fleet Manager Pro - Rollout Kit.md")
for f in KITS:
    put(os.path.dirname(DEV), f, "# Kit\n\n_Current version: 0.9._\n\nMy own words.\n\n### What's new in 0.9\n\n- Old\n\n### How to get it\nHere.\n")


def kits(folder=None):
    """What both rollout kits say: [the testers' one, the one for everyone]."""
    out = []
    for name in KITS:
        with open(os.path.join(folder or os.path.dirname(DEV), name), encoding="utf-8") as kit:
            out.append(kit.read())
    return out


MAKER = "Make Prompt Codex.py"
shutil.copy(next(p for p in (os.path.join(os.path.dirname(ROOT), MAKER), *glob.glob(os.path.join(ROOT, "Fleet Manager Pro RC *", MAKER)))
                 if os.path.isfile(p)), os.path.dirname(DEV))
CODEX = "Fleet Manager Pro - Prompt Codex.md"
TALK = os.path.join(TMP, "home", ".claude", "projects", "D--Fleet-Manager-Pro")


def typed(name, *prompts):
    """A transcript with these (time, text) prompts."""
    put(TALK, name, "".join(json.dumps({"type": "user", "timestamp": t, "cwd": "D:/x", "message": {"content": text}}) + "\n" for t, text in prompts))


def codex(folder=None):
    with open(os.path.join(folder or os.path.dirname(DEV), CODEX), encoding="utf-8") as fh:
        return fh.read()


typed("a.jsonl", ("2026-11-07T18:00:00Z", "first prompt"), ("2026-11-08T18:00:00Z", "```\n## Friday 01 January 2027\n```"))
put(DEV, "Fleet Manager License Host/host_key.json", "SECRET")            # private files that must never leave this PC
put(DEV, "Buyer Builds (PRIVATE).csv", "SECRET")

spec = importlib.util.spec_from_file_location("ship_update", os.path.join(DEV, "Ship Update.py"))
ship = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ship)
rn = ship.release_notes
ran, releases, calls = [], {}, []
gh_down = [False]


def zipped(path, **files):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with zipfile.ZipFile(path, "w") as z:
        for n, text in files.items():
            z.writestr(n.replace("__", "/"), text)


def fake_run(cmd, cwd):
    """The build, the installer and publish_update.py."""
    ran.append(os.path.basename(cmd[1]))
    if ran[-1] == MAKER:                               # the real one, on made-up transcripts
        home = os.path.join(TMP, "home")
        return subprocess.run(cmd, cwd=cwd, env=dict(os.environ, USERPROFILE=home, HOME=home), capture_output=True).returncode
    beta = "--beta" in cmd
    if cmd[1] == ship.BUILD_SCRIPT:
        zipped(os.path.join(ship.BUILD_OUTPUT, ship.BETA_ZIP if beta else ship.PUBLIC_ZIP), Fleet__VERSION=ship.version())
    elif cmd[1] == ship.INSTALLER_SCRIPT:
        p = ship.BETA_SETUP if beta else ship.SETUP
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w") as fh:
            fh.write("setup " + ship.version())
    else:
        folder = os.path.join(ship.UPDATES, BETA if "--tag" in cmd else PUBLIC)
        os.makedirs(folder, exist_ok=True)
        shutil.copy(cmd[cmd.index("--zip") + 1], os.path.join(folder, f"Fleet Manager Pro {ship.version()}.zip"))
        with open(os.path.join(folder, f"notes-{ship.version()}.txt"), "w", encoding="utf-8") as fh:
            fh.write(cmd[cmd.index("--notes") + 1][:2000])
    return 0


def fake_gh(*a, check=True):
    calls.append(a[:3])
    if gh_down[0]:
        raise rn.Problem("GitHub can't be reached")
    out, code, err = "", 0, ""
    if a[0] == "release":
        tag = a[2]
        if a[1] == "view" and tag not in releases:
            code, err = 1, "release not found"
        elif a[1] == "view":
            out = json.dumps(dict(releases[tag], url="https://github.test/" + tag, isDraft=False))
        else:
            r = releases.setdefault(tag, {"assets": []})
            if a[1] in ("create", "upload"):
                r["assets"] = [{"name": os.path.basename(p), "digest": "sha256:" + ship.sha256(p)} for p in a[3:5]]
            if "--notes-file" in a:
                with open(a[a.index("--notes-file") + 1], encoding="utf-8") as fh:
                    r["body"] = fh.read()
                r["title"] = a[a.index("--title") + 1]
            if "--target" in a:
                r["target"] = a[a.index("--target") + 1]
    return types.SimpleNamespace(stdout=out, stderr=err, returncode=code)


ship.run, rn._gh = fake_run, fake_gh
ship.channel_tag = lambda t: {"--beta": BETA, "--public": PUBLIC}[t]
rn.shutil = types.SimpleNamespace(**{k: getattr(shutil, k) for k in ("copyfile",)}, which=lambda n: n)


def go(*args):
    """Run the ship script. Returns (its output, exit code)."""
    ran.clear()
    calls.clear()
    out, code = io.StringIO(), 0
    sys.argv = ["Ship Update.py", *args]
    with redirect_stdout(out):
        try:
            ship.main()
        except SystemExit as e:
            code = e.code if isinstance(e.code, int) else 1
            print(e.code)
    return out.getvalue(), code


try:
    print("Beta")
    put(DEV, VER, "1.0.1\n")
    before = tip()
    out, code = go("--beta", "--dry-run", "--notes", "Map: fixed")
    check(code == 0 and "release notes on GitHub" in out and not ran and tip() == before, "a dry run says the notes will be published, and does nothing")
    os.makedirs(os.path.join(ship.WEBSITE, "guides"))
    zipped(os.path.join(ship.WEBSITE, "Website.zip"), **{"faq.html": "old", "gone.html": "old"})
    for n, text in (("faq.html", "new"), ("guides/new.pdf", "pdf"), ("big.zip", "no")):
        with open(os.path.join(ship.WEBSITE, n), "w") as fh:
            fh.write(text)
    out, code = go("--beta", "--yes", "--notes", "Map: fixed\nCafé: added")
    with zipfile.ZipFile(os.path.join(ship.WEBSITE, "Website.zip")) as z:
        check(sorted(z.namelist()) == ["faq.html", "guides/new.pdf"] and z.read("faq.html") == b"new", "a beta rebuilds Website.zip from the website's pages")
    shutil.rmtree(ship.WEBSITE)
    was = codex()
    check(ran[-1] == MAKER and "first prompt" in was and "- 2 entries" in was, "and makes the prompt codex")
    note = f"Fleet Manager License Host/updates/{BETA}/notes-1.0.1.txt"
    check(code == 0 and "Café: added" in (on_github(note) or ""), "shipping a beta puts its notes on GitHub")
    check(sent(before) == sorted([note, VER]) and on_github(VER) == "1.0.1\n", "with the version number and nothing else")
    check(not releases and "1.0.1" not in on_github(LOG), "no GitHub release or Discord post, and the public What's new stays as it was")
    check(git(MAIN, "rev-parse", "HEAD") == tip(), "the main project folder has the notes too")
    check("The notes are on GitHub" in out, "and it says so")
    check("[7] Rollout kits" in out and out.count("NOT updated: there are no notes of a public version") == 2 and "- Old" in kits()[0], "a rollout kit that can't be updated is left alone, and it says so")
    now = tip()
    out, code = go("--beta", "--notes-only", "--yes")
    check(code == 0 and tip() == now and not ran, "publishing the same notes again changes and builds nothing")

    print("Beta with work that isn't on GitHub")
    put(DEV, VER, "1.0.2\n")
    put(DEV, "Fleet Manager Pro/fmpro/app.py", "print(2)\n")
    git(DEV, "commit", "-q", "-am", "unpushed feature")
    put(MAIN, "Fleet Manager Pro/fmpro/other.py", "x = 1\n")
    git(MAIN, "add", "-A")
    git(MAIN, "commit", "-q", "-m", "own work")
    mine = git(MAIN, "rev-parse", "HEAD")
    out, code = go("--beta", "--yes", "--notes", "Speed: faster")
    check(codex() == was, "nothing typed since: the codex stays the same")
    check(code == 0 and sent(now) == [note.replace("1.0.1", "1.0.2")], "only the notes are sent, not the unpushed work or a version number without its source")
    check(git(MAIN, "rev-parse", "HEAD") == mine and "git merge origin/main" in out, "a project folder with its own commits is left alone, with a hint")
    git(MAIN, "merge", "-q", "--no-edit", "origin/main")
    now = tip()
    go("--beta", "--yes", "--no-publish-notes", "--notes", "Speed: faster still")
    check(tip() == now, "--no-publish-notes ships without publishing them")

    print("Public")
    put(DEV, VER, "1.1.0\n")
    out, code = go("--yes", "--notes", "New map: every city")
    check(code == 1 and not ran and "doesn't have this version's source yet" in out, "a public version whose source isn't on GitHub stops before the build")
    put(MAIN, "Fleet Manager Pro/fmpro/app.py", "print(2)\n")
    os.remove(os.path.join(MAIN, "Fleet Manager Pro", "fmpro", "other.py"))
    git(MAIN, "add", "-A")
    git(MAIN, "commit", "-q", "-m", "feature")
    git(MAIN, "push", "-q", "origin", "HEAD:main")
    before = tip()
    os.remove(os.path.join(TALK, "a.jsonl"))           # Claude Code deletes old transcripts
    typed("b.jsonl", ("2026-11-08T18:00:20Z", "same minute"), ("2026-12-01T18:00:00Z", "ship it"), ("2026-12-01T18:01:00Z", "[SYSTEM NOTIFICATION - x"))
    long = "\n".join(["New map: every city"] + [f"Point {i}: {'words ' * 12}" for i in range(40)])
    out, code = go("--yes", "--notes", long)
    r = releases.get("v1.1.0", {})
    note = f"Fleet Manager License Host/updates/{PUBLIC}/notes-1.1.0.txt"
    check(code == 0 and sent(before) == sorted([note, VER, LOG]), "shipping publicly puts the notes, What's new and version on GitHub")
    check(r.get("title") == "Fleet Manager Pro 1.1.0" and r.get("target") == tip(), "and makes the GitHub release from that commit")
    check(r["body"].startswith("## What's new in 1.1.0\n\n- **New map**: every city\n\n") and "**Point 39**" in r["body"]
          and f"Setup SHA-256: `{ship.sha256(ship.SETUP)}`" in r["body"], "with all the notes, however long, and the Setup's SHA-256")
    check([x["name"] for x in r["assets"]] == ["Fleet-Manager-Pro-Setup.exe", "Fleet-Manager-Pro-Windows.zip"], "and both downloads, named as the website links them")
    check("Discord post" in out and "are done" in out and git(MAIN, "rev-parse", "HEAD") == tip(), "it says what was published")
    k = kits()
    check(all("_Current version: 1.1.0 (latest on GitHub)._" in x and "### What's new in 1.1.0\n\n- New map: every city\n" in x and "My own words." in x
              and "### How to get it\nHere." in x and "- Old" not in x and "Speed" not in x for x in k), "both rollout kits get the version and its notes, and the rest of them stays")
    now = tip()
    out, code = go("--notes-only", "--yes")
    check(code == 0 and tip() == now and not ran and ("release", "create", "v1.1.0") not in calls and len(releases) == 1, "doing it again updates the same release")

    new = codex()
    check(was[was.index("\n## "):].rstrip() in new and "- 4 entries" in new and new.index("### 3.") < new.index("same minute") < new.index("### 4.")
          and "SYSTEM" not in new, "a public version adds the new prompts to the codex and keeps the old ones, though their transcript is gone")

    print("When something goes wrong")
    put(os.path.dirname(DEV), CODEX, new.replace("### 2.", "### 7."))
    typed("c.jsonl", ("2026-12-02T18:00:00Z", "later"))
    put(DEV, VER, "1.1.1\n")
    real_ready, rn.ready = rn.ready, lambda *a, **k: []
    gh_down[0] = True
    out, code = go("--yes", "--notes", "Fix: one")
    check(code == 1 and "1 of 1 channels published" in out and "can't be reached" in out and "--notes-only" in out, "GitHub down: the version still ships, and it says how to publish the notes later")
    check("[6] Prompt codex" in out and "NOT updated" in out and codex() == new.replace("### 2.", "### 7."), "a damaged codex is left alone, and it says so")
    put(os.path.dirname(DEV), CODEX, new)
    gh_down[0] = False
    out, code = go("--notes-only", "--yes")
    check(code == 0 and "v1.1.1" in releases, "which then works")
    put(DEV, VER, "1.1.2\n")
    out, code = go("--notes-only", "--yes")
    check(code == 1 and "no release notes for 1.1.2" in out and "v1.1.2" not in releases, "a version that was never shipped can't be published")
    put(DEV, LOG, json.dumps({"1.1.2": ["Fix: two"]}))
    now = tip()
    out, code = go("--notes-only", "--yes")
    check(code == 1 and "v1.1.2" not in releases and tip() == now, "nor with the downloads of an older version")
    rn.ready = real_ready
    gh_down[0] = True
    check("can't be reached" in rn.ready(DEV, beta=False)[0], "no GitHub sign-in is noticed before the build")
    gh_down[0] = False
    for name in ("Fleet Manager License Host/host_key.json", "Buyer Builds (PRIVATE).csv", "Fleet Manager Pro/fmpro/app.py",
                 f"Fleet Manager License Host/updates/{BETA}/../../notes-1.txt"):
        try:
            rn.push_files(DEV, [name], "x")
            check(False, f"{name} is refused")
        except rn.Problem:
            check(tip() == now, f"{name} is refused")

    print("Someone else pushes at the same moment")
    real_git, raced = rn._git, []

    def racing(dev, *args, **kw):
        if args[0] == "push" and not raced:
            raced.append(1)
            git(MAIN, "fetch", "-q")
            git(MAIN, "reset", "-q", "--hard", "origin/main")
            put(MAIN, "other.txt", "theirs\n")
            git(MAIN, "add", "-A")
            git(MAIN, "commit", "-q", "-m", "theirs")
            git(MAIN, "push", "-q", "origin", "HEAD:main")
        return real_git(dev, *args, **kw)
    rn._git = racing
    rn.push_files(DEV, [LOG], "race")
    check(on_github("other.txt") == "theirs\n" and "Fix: two" in on_github(LOG), "both changes are kept")
    rn._git = real_git

    print("The release folder's name")
    RC1, RC2 = "Fleet Manager Pro RC 1.0.0-beta", "Fleet Manager Pro RC 1.2.0-beta"
    git(MAIN, "fetch", "-q")
    git(MAIN, "reset", "-q", "--hard", "origin/main")
    os.rename(os.path.join(MAIN, "RC"), os.path.join(MAIN, RC1))
    DEV = os.path.join(MAIN, RC1, "Development")
    put(MAIN, f"{RC1}/Notes.txt", "one\n")
    put(MAIN, f"{RC1}/License Host (PRIVATE - never share)/key.txt", "SECRET")
    put(MAIN, ".gitignore", f"RC/\n{RC1}/License Host (PRIVATE - never share)/\n")
    git(MAIN, "add", ".gitignore", f"{RC1}/Notes.txt")
    git(MAIN, "update-index", "--add", "--cacheinfo", f"160000,{git(DEV, 'rev-parse', 'HEAD')},{RC1}/Development")
    git(MAIN, "commit", "-q", "-m", "release folder")
    git(MAIN, "push", "-q", "origin", "HEAD:main")
    put(MAIN, f"{RC1}/Notes.txt", "changed, not committed\n")
    spec = importlib.util.spec_from_file_location("ship_update2", os.path.join(DEV, "Ship Update.py"))
    ship = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(ship)
    ship.run, ship.channel_tag, rename = fake_run, (lambda t: {"--beta": BETA, "--public": PUBLIC}[t]), ship.rename_folder
    put(DEV, VER, "1.2.0\n")
    out, code = go("--beta", "--yes", "--notes", "Name: new")
    check(code == 0 and "NOT renamed" in out and ".gitignore" in out and os.path.isdir(DEV), "a .gitignore that would let the private folder into git stops the rename, and the beta still ships")
    put(MAIN, ".gitignore", "RC/\n" + rename.IGNORE + "\n")
    git(MAIN, "commit", "-q", "-m", "ignore", "--", ".gitignore")
    git(MAIN, "push", "-q", "origin", "HEAD:main")
    held = open(os.path.join(DEV, VER))
    try:
        rename.rename("1.2.0", DEV, tries=1)
        check(os.name != "nt", "a folder in use isn't renamed")
    except rename.Problem as e:
        check("still using" in str(e) and os.path.isdir(DEV), "a folder in use isn't renamed, and it says what to do")
    held.close()
    home = os.getcwd()
    os.chdir(DEV)
    out, code = go("--beta", "--yes", "--notes", "Name: new")
    os.chdir(home)
    NEW = os.path.join(MAIN, RC2)
    check(code == 0 and f"now {NEW}" in out and os.path.isdir(NEW) and not os.path.exists(os.path.dirname(DEV)), "shipping a beta renames the folder to its version")
    check(ship.BUILD_OUTPUT == os.path.join(NEW, "Build Output"), "and what comes after uses the new name")
    files = git(MAIN, "ls-files", "-s")
    check(RC1 not in files and f"{RC2}/Notes.txt" in files and "160000" in files, "git follows the new name, the Development link too")
    k = kits(NEW)
    check("Beta 1.2.0 is out to testers._" in k[0] and "### New in the beta (1.2.0)\n\n- Name: new\n" in k[0] and "### What's new in 1.1" in k[0]
          and "1.2.0" not in k[1] and "Name: new" not in k[1], "a beta goes into the testers' rollout kit, not into the one for everyone")
    check("later" in codex(NEW) and CODEX not in files, "the codex moves along with the newest prompts, and isn't put into git")
    check(git(MAIN, "show", f"HEAD:{RC2}/Notes.txt") == "one" and "Notes.txt" in git(MAIN, "diff", "--name-only"), "a change that wasn't committed stays that way")
    check("key.txt" not in git(MAIN, "status", "--short", "-uall") + files, "and the private folder stays out of git")
    check(rename.rename("1.2.0", os.path.join(NEW, "Development")) == (NEW, NEW), "the same version again changes nothing")
    os.mkdir(os.path.join(MAIN, "Fleet Manager Pro RC 1.3.0-beta"))
    try:
        rename.rename("1.3.0", os.path.join(NEW, "Development"))
        check(False, "a folder that's already there is never overwritten")
    except rename.Problem:
        check(os.path.isdir(NEW), "a folder that's already there is never overwritten")
    os.rmdir(os.path.join(MAIN, "Fleet Manager Pro RC 1.3.0-beta"))
    put(os.path.join(NEW, "Development"), VER, "1.3.0\n")
    git(MAIN, "push", "-q", "origin", "HEAD:main")
    rn2, real = ship.release_notes, ship.release_notes.ready
    rn2.ready = lambda *a, **k: []
    out, code = go("--yes", "--no-publish-notes", "--notes", "Public: too")
    rn2.ready = real
    check(code == 0 and os.path.isdir(os.path.join(MAIN, "Fleet Manager Pro RC 1.3.0-beta")) and "RC 1.3.0-beta" in out.split("=====")[-1], "a public version renames it too, and its last lines give the new path")
    everything = git(GITHUB, "log", "--all", "--name-only", "--format=")
    check("host_key" not in everything and "PRIVATE" not in everything and "Codex" not in everything, "no private file was ever sent, the codex neither")
finally:
    def writable(fn, path, _e):
        os.chmod(path, 0o700)
        fn(path)
    shutil.rmtree(TMP, onerror=writable)

print("\n" + (f"{len(failed)} FAILED: {failed}" if failed else f"ALL PASSED ({count})"))
sys.exit(bool(failed))
