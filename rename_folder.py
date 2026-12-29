r"""Give the release folder the version that was just shipped: "Fleet Manager Pro RC 2.2.31-beta" becomes
"Fleet Manager Pro RC 2.2.65-beta". The last step of both ship routines (Ship Update.py, with or without --beta).

Windows can't rename a folder while a program is using it, so nothing may be open in it: start the ship script from
outside the folder. When it can't be renamed the version is still shipped; close what's using it and run

    python "...\Development\rename_folder.py"

The main project folder's git tracks files under this name, so they're moved there too, in a commit of their own that
goes to GitHub with the next push. Changes that weren't committed stay that way."""
import os
import re
import subprocess  # nosec B404  # runs git
import sys
import time

DEV = os.path.dirname(os.path.abspath(__file__))
NAME = re.compile(r"^(Fleet Manager Pro RC )\d[\d.]*(-beta)?$")
IGNORE = "Fleet Manager Pro RC */License Host (PRIVATE - never share)/"


class Problem(RuntimeError):
    """Why the folder wasn't renamed; the text is for the user."""


def _git(folder, *args):
    return subprocess.run(["git", *args], cwd=folder, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=300)  # nosec B603 B607


def new_name(old, ver):
    """The folder's name for this version, or None when it isn't a release folder. "-beta" stays when it's there."""
    m = NAME.match(old)
    return f"{m.group(1)}{ver}{m.group(2) or ''}" if m else None


def rename(ver, dev=DEV, tries=5, wait=2):
    """Returns (old path, new path), the same twice when there's nothing to do. Raises Problem when it can't."""
    old = os.path.dirname(os.path.abspath(dev))
    main, name = os.path.split(old)
    if not re.match(r"^\d[\d.]*$", ver):
        raise Problem(f"{ver!r} isn't a version number")
    new = new_name(name, ver)
    if not new or new == name:
        return old, old
    path = os.path.join(main, new)
    if os.path.exists(path):
        raise Problem(f"there's already a folder named {new}")
    tracked = os.path.exists(os.path.join(main, ".git")) and bool(_git(main, "ls-files", "--", name).stdout)
    if tracked:                                     # the private folder must stay out of git under every name
        private = f"{new}/License Host (PRIVATE - never share)/x"
        if _git(main, "check-ignore", "-q", private).returncode:
            raise Problem(f"the main folder's .gitignore doesn't leave out the private folder under its new name. Add the line  {IGNORE}")
    staged = tracked and _git(main, "diff", "--cached", "--quiet").returncode != 0
    if os.path.normcase(os.getcwd() + os.sep).startswith(os.path.normcase(old + os.sep)):
        os.chdir(main)                              # this program must not be the one using it
    for turn in range(tries):
        try:
            os.rename(old, path)
            break
        except OSError as e:
            if turn == tries - 1:
                raise Problem(f"something is still using the folder ({e.strerror}). Close the programs, windows and terminals open "
                              f"in it, then run:  python \"{os.path.join(old, 'Development', 'rename_folder.py')}\"") from e
            time.sleep(wait)
    if tracked:
        _track(main, name, new, commit=not staged)
    return old, path


def _track(main, name, new, commit):
    """Move git's own list of files to the new name exactly as it was, so no uncommitted change slips in."""
    listed = subprocess.run(["git", "ls-files", "-s", "-z", "--", name], cwd=main, capture_output=True, timeout=300).stdout  # nosec B603 B607
    lines = []
    for entry in filter(None, listed.split(b"\0")):
        meta, path = entry.split(b"\t", 1)
        lines.append(b"0 " + b"0" * 40 + b"\t" + path)
        lines.append(meta + b"\t" + new.encode() + path[len(name.encode()):])
    r = subprocess.run(["git", "update-index", "-z", "--index-info"], cwd=main, input=b"\0".join(lines) + b"\0", capture_output=True, timeout=300)  # nosec B603 B607
    if r.returncode:
        raise Problem(f"the folder is renamed, but git's list of files isn't: {r.stderr.decode('utf-8', 'replace').strip()[-200:]}")
    if commit:
        r = _git(main, "commit", "-q", "-m", f"Release folder renamed to {new}")
        if r.returncode:
            raise Problem(f"the folder is renamed, but not committed: {(r.stderr or r.stdout).strip()[-200:]}")


if __name__ == "__main__":
    with open(os.path.join(DEV, "Fleet Manager Pro", "VERSION"), encoding="utf-8") as fh:
        version = fh.read().strip()
    try:
        was, now = rename(version)
    except Problem as e:
        sys.exit(f"Not renamed: {e}")
    print(f"Renamed to {now}" if was != now else f"Nothing to rename: {now}")
