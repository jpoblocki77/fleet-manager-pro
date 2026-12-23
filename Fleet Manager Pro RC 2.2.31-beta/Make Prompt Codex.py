"""Collect every prompt the user typed in all saved Fleet Manager transcripts into one Markdown codex."""
import datetime
import glob
import json
import os
import re
import sys

OUT = sys.argv[1]
ROOT = os.path.expanduser(r"~\.claude\projects")
SRCS = sorted(p for p in glob.glob(os.path.join(ROOT, "*", "*.jsonl"))
              if "leet" in os.path.basename(os.path.dirname(p)))

SKIP_START = ("<task-notification>", "<local-command-stdout>", "<local-command-caveat>", "<system-reminder>",
              "[Request interrupted", "This session is being continued", "Base directory for this skill",
              "<side-sessions-event>", "<ci-monitor-event>", "Task (from the session that started this one)",
              "The app was quit while you were working", "Caveat: The messages below were generated")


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

fence = lambda t: "~~~~" if "```" in t else "```"
first, last = items[0][0], items[-1][0]
counts = {k: sum(1 for i in items if i[1] == k) for k in ("prompt", "midturn", "command", "answer")}
out = ["**Jeffery Poblocki**\n", "# Fleet Manager Pro: prompt codex\n",
       "Every prompt the user typed to Claude Code while building **Fleet Manager Pro** (a virtual trucking company "
       "manager for American Truck Simulator and Euro Truck Simulator 2: Flask + Waitress + SQLite, compiled with "
       "Nuitka, Inno Setup installer, a separate update/licence server), from the first session to now.\n",
       f"- Period: {first:%d %b %Y %H:%M} to {last:%d %b %Y %H:%M} (local time)",
       f"- {len(items)} entries: {counts['prompt']} prompts, {counts['midturn']} sent while the assistant was still "
       f"working, {counts['command']} slash commands, {counts['answer']} answers to the assistant's questions",
       f"- Taken from all {len(SRCS)} saved Claude Code transcripts of the project. The folder being worked in is "
       "shown whenever it changes. Chats on claude.ai, and sessions whose transcript was deleted, are not included.",
       "- Text is exactly as typed (typos included). Assistant replies and tool output are not included.\n",
       "Legend: **Prompt** = a new message · **While working** = sent mid-task · **Command** = a Claude Code "
       "slash command · **Answer** = the user's pick when the assistant asked a question.\n",
       "> Note: some prompts mention file paths, server names, keys and product details. This file is private: "
       "don't commit it to the public GitHub repository.\n"]

label = {"prompt": "Prompt", "midturn": "While working", "command": "Command", "answer": "Answer"}
day = where = None
for n, (dt, kind, t, place) in enumerate(items, 1):
    if dt.date() != day:
        day, where = dt.date(), None
        out.append(f"\n## {dt:%A %d %B %Y}\n")
    if place and place != where:
        where = place
        out.append(f"*Working in `{place}`*\n")
    f = fence(t)
    out.append(f"### {n}. {label[kind]} · {dt:%H:%M}\n")
    out.append(f"{f}text\n{t}\n{f}\n")

open(OUT, "w", encoding="utf-8", newline="\n").write("\n".join(out) + "\n")
print(OUT, len(items), counts, first, last)
