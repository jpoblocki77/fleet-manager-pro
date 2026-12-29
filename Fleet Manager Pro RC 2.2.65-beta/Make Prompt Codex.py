r"""Add the prompts typed since the last time to the Markdown codex of every prompt in the Fleet Manager transcripts.
Part of both ship routines (Ship Update.py). Claude Code deletes old transcripts, so what the codex already has is kept
word for word and only newer prompts are added at its end; without a codex it's made from every transcript there is.

    python "Make Prompt Codex.py"                    updates the codex next to this file
    python "Make Prompt Codex.py" other.md           or another one

The codex is private: it must not be committed to the public GitHub repository."""
import datetime
import glob
import json
import os
import re
import sys

OUT = sys.argv[1] if len(sys.argv) > 1 else os.path.join(os.path.dirname(os.path.abspath(__file__)), "Fleet Manager Pro - Prompt Codex.md")
ROOT = os.path.expanduser(r"~\.claude\projects")
SRCS = sorted(p for p in glob.glob(os.path.join(ROOT, "*", "*.jsonl"))
              if "leet" in os.path.basename(os.path.dirname(p)))

SKIP_START = ("<task-notification>", "<local-command-stdout>", "<local-command-caveat>", "<system-reminder>",
              "[Request interrupted", "This session is being continued", "Base directory for this skill",
              "<side-sessions-event>", "<ci-monitor-event>", "Task (from the session that started this one)",
              "The app was quit while you were working", "[SYSTEM NOTIFICATION", "Caveat: The messages below were generated")


def text_of(content):
    if isinstance(content, str):
        return content
    parts = [x for x in (content or []) if isinstance(x, dict)]
    t = "\n".join(x.get("text", "") for x in parts if x.get("type") == "text")
    imgs = sum(1 for x in parts if x.get("type") == "image")
    if imgs and not t.lstrip().startswith("<"):
        t = (t + "\n" if t.strip() else "") + "[" + (f"{imgs} images" if imgs > 1 else "image") + " attached]"
    return t


def clean(t):
    return re.sub(r"<system-reminder>.*?</system-reminder>", "", t, flags=re.S).strip()


def local(ts):
    return datetime.datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone()


items = []          # (datetime, kind, text, folder)
for src in SRCS:
    place = None
    for line in open(src, encoding="utf-8"):
        try:
            d = json.loads(line)
        except ValueError:
            continue
        if not isinstance(d, dict) or d.get("isSidechain"):
            continue
        place = d.get("cwd") or place
        ts = d.get("timestamp")
        if not ts:
            continue
        if d.get("type") == "user":
            c = (d.get("message") or {}).get("content")
            if d.get("isCompactSummary"):
                continue
            if isinstance(c, list):                   # answers to questions come back as tool results
                for x in c:
                    if isinstance(x, dict) and x.get("type") == "tool_result":
                        r = x.get("content")
                        r = r if isinstance(r, str) else text_of(r)
                        if r.startswith("Your questions have been answered"):
                            for q, a in re.findall(r'"(.*?)"="(.*?)"(?=, "|\. You can now|\s*$)', r, re.S):
                                items.append((local(ts), "answer", f"Q: {q}\nA: {a}", place))
            if d.get("isMeta"):
                continue
            t = clean(text_of(c))
            if not t or t.startswith(SKIP_START):
                continue
            m = re.match(r"<command-name>(.*?)</command-name>.*?<command-args>(.*?)</command-args>", t, re.S)
            if m:
                items.append((local(ts), "command", (m.group(1) + " " + m.group(2)).strip(), place))
                continue
            if t.startswith("<"):
                continue
            items.append((local(ts), "prompt", t, place))
        elif d.get("type") == "attachment":
            a = d.get("attachment") or {}
            if a.get("type") == "queued_command" and (a.get("origin") or {}).get("kind") == "human":
                t = clean(text_of(a.get("prompt") or ""))
                if t:
                    items.append((local(a.get("timestamp") or ts), "midturn", t, place))

# a resumed session copies its history into a new file, and a queued prompt can be logged twice: keep one
items.sort(key=lambda x: x[0])
dedup, seen = [], set()
for it in items:
    key = (it[2], it[0].replace(microsecond=0))
    if key in seen or any(o[2] == it[2] and abs((o[0] - it[0]).total_seconds()) < 600 for o in dedup[-8:]):
        continue
    seen.add(key)
    dedup.append(it)
items = dedup

LABEL = {"prompt": "Prompt", "midturn": "While working", "command": "Command", "answer": "Answer"}


def read_old(path):
    """The codex as it is: (its entries' text, their count by kind, first time, last time, texts of the last minute,
    the folder last named). None when there's no codex yet. Stops with an error when it can't be understood."""
    if not os.path.exists(path):
        return None
    with open(path, encoding="utf-8") as fh:
        text = fh.read()
    start = re.search(r"^## \w+ \d\d \w+ \d{4}$", text, re.M)
    if not start:
        sys.exit(f"{path} isn't a codex this script made: nothing was changed.")
    body = text[start.start():].rstrip("\n") + "\n"
    kinds = {v: k for k, v in LABEL.items()}
    counts, times, day, where, mark, block = dict.fromkeys(LABEL, 0), [], None, None, None, []
    texts = []
    for line in body.split("\n"):
        if mark:                                       # inside a prompt: its text can look like anything
            if line == mark:
                mark = None
                texts.append("\n".join(block))
            else:
                block.append(line)
        elif line in ("```text", "~~~~text"):
            mark, block = line[:-4], []
        elif m := re.match(r"## \w+ (\d\d \w+ \d{4})$", line):
            day = m[1]
        elif m := re.match(r"### (\d+)\. (.+) · (\d\d:\d\d)$", line):
            if int(m[1]) != len(times) + 1 or m[2] not in kinds or not day:
                sys.exit(f"{path}: entry {m[1]} is out of order: nothing was changed.")
            counts[kinds[m[2]]] += 1
            times.append(datetime.datetime.strptime(f"{day} {m[3]}", "%d %B %Y %H:%M").astimezone())
        elif m := re.match(r"\*Working in `(.*)`\*$", line):
            where = m[1]
    if mark or not times or len(texts) != len(times):
        sys.exit(f"{path} is damaged ({len(times)} entries, {len(texts)} texts): nothing was changed.")
    return body, counts, times[0], times[-1], {t for t, w in zip(texts, times) if w == times[-1]}, where


old = read_old(OUT)
if old:
    body, had, first, last, lately, where = old
    items = [i for i in items if (m := i[0].replace(second=0, microsecond=0)) > last or m == last and i[2] not in lately]
    if not items:
        print(f"{OUT}: nothing new since {last:%d %b %Y %H:%M} ({sum(had.values())} entries)")
        sys.exit()
    day = last.date()
else:
    if not items:
        sys.exit("No transcripts found: nothing was written.")
    body, had, first, day, where = "", dict.fromkeys(LABEL, 0), items[0][0], None, None
number = sum(had.values())
last = items[-1][0]
counts = {k: had[k] + sum(1 for i in items if i[1] == k) for k in LABEL}
total = sum(counts.values())

out = ["**Jeffery Poblocki**\n", "# Fleet Manager Pro: prompt codex\n",
       "Every prompt the user typed to Claude Code while building **Fleet Manager Pro** (a virtual trucking company "
       "manager for American Truck Simulator and Euro Truck Simulator 2: Flask + Waitress + SQLite, compiled with "
       "Nuitka, Inno Setup installer, a separate update/licence server), from the first session to now.\n",
       f"- Period: {first:%d %b %Y %H:%M} to {last:%d %b %Y %H:%M} (local time)",
       f"- {total} entries: {counts['prompt']} prompts, {counts['midturn']} sent while the assistant was still "
       f"working, {counts['command']} slash commands, {counts['answer']} answers to the assistant's questions",
       "- Taken from the saved Claude Code transcripts of the project, and added to with every version shipped. The folder "
       "being worked in is shown whenever it changes. Chats on claude.ai, and sessions whose transcript was deleted "
       "before they were added, are not included.",
       "- Text is exactly as typed (typos included). Assistant replies and tool output are not included.\n",
       "Legend: **Prompt** = a new message · **While working** = sent mid-task · **Command** = a Claude Code "
       "slash command · **Answer** = the user's pick when the assistant asked a question.\n",
       "> Note: some prompts mention file paths, server names, keys and product details. This file is private: "
       "don't commit it to the public GitHub repository.\n"]


new = []
for n, (dt, kind, t, place) in enumerate(items, number + 1):
    if dt.date() != day:
        day, where = dt.date(), None
        new.append(f"\n## {dt:%A %d %B %Y}\n")
    if place and place != where:
        where = place
        new.append(f"*Working in `{place}`*\n")
    f = "~~~~" if "```" in t else "```"
    new.append(f"### {n}. {LABEL[kind]} · {dt:%H:%M}\n")
    new.append(f"{f}text\n{t}\n{f}\n")

with open(OUT + ".tmp", "w", encoding="utf-8", newline="\n") as fh:      # whole or not at all
    fh.write("\n".join(out) + "\n" + body + ("\n" if body else "") + "\n".join(new) + "\n")
os.replace(OUT + ".tmp", OUT)
print(f"{OUT}: {len(items)} new, {total} entries, to {last:%d %b %Y %H:%M}")
