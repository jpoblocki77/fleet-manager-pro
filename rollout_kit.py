r"""Keep the two rollout kits in the release folder up to date. Part of both ship routines (Ship Update.py, with or without --beta):

    Fleet Manager Pro - Beta Rollout Kit.md    for testers: the public version, and everything new in the beta since it
    Fleet Manager Pro - Rollout Kit.md         for everyone: the public version and what was new in it

Only the version line and the "what's new" part are written here, from the notes each version was shipped with. The rest (the
posts, the list of features) is written by hand and stays as it is, so add a big new feature to that list yourself.

    python "...\Development\rollout_kit.py"
"""
import glob
import os
import re
import sys

DEV = os.path.dirname(os.path.abspath(__file__))
BETA_KIT, PUBLIC_KIT = "Fleet Manager Pro - Beta Rollout Kit.md", "Fleet Manager Pro - Rollout Kit.md"
LINE = re.compile(r"^_Current version: .*_$", re.M)
NEWS = re.compile(r"^### (?:New in|What's new in) .*?(?=^### How to get it)", re.M | re.S)


class Problem(RuntimeError):
    """Why a kit wasn't updated; the text is for the user."""


def key(ver):
    return tuple(int(p) for p in ver.split("."))


def shipped(channel):
    """{version: its notes} of an update channel's folder."""
    out = {}
    for path in glob.glob(os.path.join(glob.escape(channel), "notes-*.txt")):
        ver = os.path.basename(path)[6:-4]
        if re.fullmatch(r"\d+(\.\d+)+", ver):
            with open(path, encoding="utf-8-sig") as fh:
                out[ver] = fh.read().strip()
    return out


def points(notes):
    """A version's notes as a list, one line for each point."""
    lines = [re.sub(r"^[-*•]\s*", "", x.strip()) for x in notes.splitlines() if x.strip()]
    return "\n".join(f"- {x}" for x in lines)


def news(beta, public, for_beta):
    """(the version line, the what's new part)"""
    if not public:
        raise Problem("there are no notes of a public version")
    last = max(public, key=key)
    newer = sorted((v for v in beta if key(v) > key(last)), key=key, reverse=True) if for_beta else []
    line = f"_Current version: {last} (latest on GitHub)." + (f" Beta {newer[0]} is out to testers._" if newer else "_")
    part = ""
    if newer:
        part = f"### New in the beta ({newer[0]})\n\n{points(beta[newer[0]])}\n\n"
        part += "".join(f"### New in beta {v}\n\n{points(beta[v])}\n\n" for v in newer[1:])
        part += "These come to everyone in the next public release.\n\n"
    return line, part + f"### What's new in {last}\n\n{points(public[last])}\n\n"


def fill(text, line, part):
    """A kit's text with its version line and what's new part replaced."""
    for what, found in (("version line", LINE), ("what's new part", NEWS)):
        if len(found.findall(text)) != 1:
            raise Problem(f"its {what} wasn't found once")
    return NEWS.sub(lambda _m: part, LINE.sub(lambda _m: line, text))


def update(beta_channel, public_channel, folder=None):
    """Bring both kits up to date. Returns [(kit, "updated", "already up to date" or what went wrong)]."""
    folder, out = folder or os.path.dirname(DEV), []
    beta, public = shipped(beta_channel), shipped(public_channel)
    for name, for_beta in ((BETA_KIT, True), (PUBLIC_KIT, False)):
        path = os.path.join(folder, name)
        try:
            with open(path, encoding="utf-8", newline="") as fh:
                was = fh.read()
            text = fill(was.replace("\r\n", "\n"), *news(beta, public, for_beta))
            text = text.replace("\n", "\r\n") if "\r\n" in was else text
            if text != was:
                with open(path + ".new", "w", encoding="utf-8", newline="") as fh:
                    fh.write(text)
                os.replace(path + ".new", path)
            out.append((name, "updated" if text != was else "already up to date"))
        except (OSError, Problem) as e:
            out.append((name, f"NOT updated: {e}"))
    return out


if __name__ == "__main__":
    sys.path.insert(0, DEV)
    import importlib.util
    spec = importlib.util.spec_from_file_location("ship_update", os.path.join(DEV, "Ship Update.py"))
    ship = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(ship)
    sys.exit(1 if ship.update_kits() else 0)
