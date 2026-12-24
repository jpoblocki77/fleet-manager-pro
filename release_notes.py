"""Publish a version's release notes. The last step of both ship routines (Ship Update.py, with or without --beta).

  beta    the notes file goes on GitHub (main). No GitHub release, no Discord post.
  public  the notes file and changelog.json go on GitHub (main), then a GitHub release v<version> is made with the notes,
          the Setup and the zip. The website's Download button takes the newest release, and publishing one posts the
          notes to Discord (.github/workflows/discord-release.yml).

Only the files in ALLOWED are ever sent, as one commit on top of GitHub's main: nothing else on this PC (unpushed work,
private files) goes along, and this folder's own branch isn't touched. Running it again is safe."""
import hashlib
import json
import os
import re
import shutil
import subprocess  # nosec B404  # git and gh, fixed arguments
import tempfile
import zipfile

REPO = "jpoblocki77/fleet-manager-pro"
APP = "Fleet Manager Pro"
VERSION_FILE, CHANGELOG_FILE = f"{APP}/VERSION", f"{APP}/fmpro/changelog.json"
ALLOWED = re.compile(r"^(Fleet Manager Pro/VERSION|Fleet Manager Pro/fmpro/changelog\.json|"
                     r"Fleet Manager License Host/updates/FMPB(-[A-Z2-7]{4}){4}/notes-[\w.-]+\.txt)$")
SETUP_ASSET, ZIP_ASSET = "Fleet-Manager-Pro-Setup.exe", "Fleet-Manager-Pro-Windows.zip"     # the website links to these
AGAIN = 'python "Ship Update.py" {}--notes-only'


class Problem(RuntimeError):
    """Why the notes weren't published; the text is for the user."""


def _git(dev, *args, env=None, check=True):
    r = subprocess.run(["git", *args], cwd=dev, capture_output=True, text=True, encoding="utf-8", errors="replace",  # nosec B603 B607
                       timeout=180, env={**os.environ, "GIT_TERMINAL_PROMPT": "0", **(env or {})})
    if check and r.returncode:
        raise Problem(f"git {args[0]} failed: {(r.stderr or r.stdout).strip()[-300:]}")
    return r.stdout.strip() if check else r


def _gh(*args, check=True):
    r = subprocess.run(["gh", *args], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=900)  # nosec B603 B607
    if check and r.returncode:
        raise Problem(f"gh {' '.join(args[:2])} failed: {(r.stderr or r.stdout).strip()[-300:]}")
    return r


def notes_path(tag, ver):
    return f"Fleet Manager License Host/updates/{tag}/notes-{ver}.txt"


def points(text):
    """The notes one per entry, without the bullet in front."""
    lines = (" ".join(x.split()) for x in str(text or "").splitlines())
    return [re.sub(r"^[-*\u2022] ", "", x).strip() for x in lines if x]


def body(ver, notes, setup_sha):
    """The text of the GitHub release (the Discord post is made from it)."""
    out = [f"## What's new in {ver}"]
    for n in notes:
        title, sep, rest = n.partition(": ")
        out.append(f"- **{title}**: {rest}" if sep and 0 < len(title) <= 60 else f"- {n}")
    return "\n\n".join(out + [f"Setup SHA-256: `{setup_sha}`"]) + "\n"


def fetch(dev):
    _git(dev, "fetch", "-q", "origin", "+refs/heads/main:refs/remotes/origin/main")
    return _git(dev, "rev-parse", "refs/remotes/origin/main")


def unpushed(dev, base):
    """The app's files here that differ from GitHub's main, apart from the ones published with the notes."""
    changed = _git(dev, "-c", "core.quotepath=off", "diff", "--name-only", base, "--", APP).splitlines()
    new = _git(dev, "-c", "core.quotepath=off", "ls-files", "-o", "--exclude-standard", "--", f"{APP}/fmpro").splitlines()
    return [f for f in changed + new if f not in (VERSION_FILE, CHANGELOG_FILE)]


def ready(dev, beta):
    """What would stop the notes from being published, checked before the build. [] when it's fine."""
    try:
        missing = unpushed(dev, fetch(dev))
        if beta:
            return []
        if not shutil.which("gh"):
            raise Problem("the GitHub command line (gh) isn't installed")
        _gh("auth", "status", "--hostname", "github.com")
        if missing:
            raise Problem(f"GitHub doesn't have this version's source yet ({len(missing)} files differ, like {missing[0]}). "
                          "Commit and push it to main first")
    except (Problem, OSError, subprocess.SubprocessError) as e:
        return [f"The release notes can't be published: {e}. (Or add --no-publish-notes to ship without them.)"]
    return []


def push_files(dev, files, message, tries=3):
    """Put these files, as they are here, on GitHub's main in one commit. Returns the commit GitHub's main is at."""
    bad = [f for f in files if not ALLOWED.match(f)]
    if bad:
        raise Problem(f"not a release notes file: {bad[0]}")
    for turn in range(tries):
        base = fetch(dev)
        with tempfile.TemporaryDirectory() as tmp:
            env = {"GIT_INDEX_FILE": os.path.join(tmp, "index")}        # a scratch index: the real one stays as it is
            _git(dev, "read-tree", base, env=env)
            for f in files:
                blob = _git(dev, "hash-object", "-w", "--path", f, "--", os.path.join(dev, *f.split("/")))
                _git(dev, "update-index", "--add", "--cacheinfo", f"100644,{blob},{f}", env=env)
            tree = _git(dev, "write-tree", env=env)
        if tree == _git(dev, "rev-parse", base + "^{tree}"):
            return base                                                 # already there
        commit = _git(dev, "commit-tree", tree, "-p", base, "-m", message)
        r = _git(dev, "push", "origin", f"{commit}:refs/heads/main", check=False)
        if r.returncode == 0:
            if fetch(dev) != commit:
                raise Problem("GitHub's main isn't at the commit that was just pushed")
            return commit
        if turn == tries - 1 or "rejected" not in r.stderr:             # rejected: someone pushed meanwhile, so redo it
            raise Problem(f"git push failed: {r.stderr.strip()[-300:]}")


def _sha(fh):
    h = hashlib.sha256()
    for chunk in iter(lambda: fh.read(1 << 20), b""):
        h.update(chunk)
    return h.hexdigest()


def check_downloads(ver, setup, app_zip, package):
    """The Setup's SHA-256, once it's sure that the Setup and the zip are this version's: the Setup must be the one
    inside the package the update channel serves."""
    for p in (setup, app_zip, package):
        if not os.path.isfile(p):
            raise Problem(f"{p} is missing")
    with zipfile.ZipFile(app_zip) as z:
        found = [z.read(n).decode("utf-8", "replace").strip() for n in z.namelist() if n.count("/") <= 1 and n.endswith("VERSION")]
    if found != [ver]:
        raise Problem(f"{os.path.basename(app_zip)} is version {found[0] if found else 'unknown'}, not {ver}")
    with open(setup, "rb") as fh:
        sha = _sha(fh)
    with zipfile.ZipFile(package) as z:
        name = os.path.basename(setup)
        if name not in z.namelist():
            raise Problem("the published update has no Setup in it")
        with z.open(name) as fh:
            if _sha(fh) != sha:
                raise Problem("the Setup isn't the one in the published update: ship again")
    return sha


def github_release(ver, notes, commit, setup, app_zip, sha):
    """Make the release (or bring an existing one up to date) and check it. Returns its address."""
    tag, name = "v" + ver, f"Fleet Manager Pro {ver}"
    with tempfile.TemporaryDirectory() as tmp:
        text, s, z = (os.path.join(tmp, n) for n in ("notes.md", SETUP_ASSET, ZIP_ASSET))
        with open(text, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(body(ver, notes, sha))
        shutil.copyfile(setup, s)
        shutil.copyfile(app_zip, z)
        there = _gh("release", "view", tag, "-R", REPO, "--json", "isDraft", check=False)
        if there.returncode == 0:
            _gh("release", "upload", tag, s, z, "-R", REPO, "--clobber")
            _gh("release", "edit", tag, "-R", REPO, "--title", name, "--notes-file", text, "--draft=false")
        elif "not found" in there.stderr.lower():
            _gh("release", "create", tag, s, z, "-R", REPO, "--target", commit, "--title", name, "--notes-file", text, "--latest")
        else:
            raise Problem(f"couldn't ask GitHub for its releases: {there.stderr.strip()[-200:]}")
    got = json.loads(_gh("release", "view", tag, "-R", REPO, "--json", "url,isDraft,assets").stdout)
    digest = {a["name"]: a.get("digest") for a in got["assets"]}
    if got["isDraft"] or ZIP_ASSET not in digest or digest.get(SETUP_ASSET) != "sha256:" + sha:
        raise Problem(f"the GitHub release {tag} isn't complete: look at {got['url']}")
    return got["url"]


def catch_up(folder):
    """Bring the main project folder up to date when that's a plain fast-forward. Returns what to do when it isn't."""
    if not os.path.exists(os.path.join(folder, ".git")):
        return ""
    try:
        base = fetch(folder)
        if _git(folder, "merge-base", "--is-ancestor", base, "HEAD", check=False).returncode == 0:
            return ""
        if _git(folder, "merge", "-q", "--ff-only", base, check=False).returncode == 0:
            return ""
    except (Problem, OSError, subprocess.SubprocessError):
        pass
    return f"{folder} doesn't have the notes commit yet: run  git merge origin/main  there before the next push."


def publish(dev, ver, tag, beta, setup=None, app_zip=None, package=None, main_folder=None):
    """Publish this version's notes. Returns lines to show. Raises Problem when it can't."""
    path = notes_path(tag, ver)
    with open(os.path.join(dev, *CHANGELOG_FILE.split("/")), encoding="utf-8") as fh:
        entry = json.load(fh).get(ver) or []
    try:
        with open(os.path.join(dev, *path.split("/")), encoding="utf-8") as fh:
            notes = points(fh.read())
    except OSError:
        notes = []
    if not beta:
        notes = points(entry) if isinstance(entry, str) else [str(n) for n in entry] or notes       # the file is cut at 2000 letters
    if not notes:
        raise Problem(f"there are no release notes for {ver}")
    files = [path] if os.path.isfile(os.path.join(dev, *path.split("/"))) else []
    missing = unpushed(dev, fetch(dev))
    if not beta and missing:
        raise Problem(f"GitHub doesn't have this version's source yet (like {missing[0]}): commit and push it first")
    if not missing:
        files.append(VERSION_FILE)                 # only when GitHub has that version's source
    if not beta:
        files.append(CHANGELOG_FILE)
    if not files:
        raise Problem(f"{path} is missing")
    sha = None if beta else check_downloads(ver, setup, app_zip, package)     # before anything is sent
    commit = push_files(dev, files, f"{ver} beta notes" if beta else f"Release {ver}")
    out = [f"Notes on GitHub: https://github.com/{REPO}/blob/main/{path.replace(' ', '%20')}"]
    if not beta:
        out.append(f"GitHub release: {github_release(ver, notes, commit, setup, app_zip, sha)}")
        out.append(f"Discord post: it follows by itself within a minute (https://github.com/{REPO}/actions)")
    hint = catch_up(main_folder) if main_folder else ""
    return out + ([hint] if hint else [])


def step(beta, **kw):
    """publish() for the ship routines: prints what happened and returns what went wrong, or None. The version is already
    shipped by now, so a failure here never undoes anything."""
    try:
        for line in publish(beta=beta, **kw):
            print("    " + line)
        return None
    except (Problem, OSError, ValueError, KeyError, zipfile.BadZipFile, subprocess.SubprocessError) as e:
        return f"{e}\n        Then run  {AGAIN.format('--beta ' if beta else '')}"
