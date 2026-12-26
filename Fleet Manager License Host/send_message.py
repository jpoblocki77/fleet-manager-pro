r"""Seller tool: send a message to every copy of Fleet Manager Pro. Double-click "Send Message.bat" for the window.

    python send_message.py                                     the window
    python send_message.py list                                what copies are showing now
    python send_message.py send "Title" "Message" [--days 7] [--important] [--managers] [--beta | --public] [--link https://...]
    python send_message.py remove ID                           take one down

The list of messages is signed here with your private key (host_key.json) and sent to the server, which only takes a list
with a genuine signature that is newer than the one it has. No admin token or key ever leaves this PC, so it works from
home: there's no need to go onto the cloud server. Copies ask for it when they start and every hour, and show each message as a
popup, once to each member, until its time is up or you take it down.
Copies older than 2.2.48 don't show messages.
"""
import argparse
import importlib.util
import json
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import ed25519  # noqa: E402

BETA, PUBLIC = "FMPB-6OA2-DTZC-2A25-NE4E", "FMPB-ARM3-W2HW-T3FS-TGY3"      # the two update channels
CHANNELS = {"": "everyone", BETA: "beta testers", PUBLIC: "the public version"}
MOST, TITLE_MAX, BODY_MAX, LINK_MAX = 10, 80, 1000, 300                     # the same as in the app (servermsg.py)


class Problem(Exception):
    pass


def _app():
    """The app's own link to the server (address, certificate pin, signature check)."""
    path = os.path.join(os.path.dirname(HERE), "Fleet Manager Pro", "fmpro", "licensing.py")
    if not os.path.isfile(path):
        raise Problem(f"Can't find the app next to this folder ({path}).")
    spec = importlib.util.spec_from_file_location("fmp_licensing", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class Sender:
    def __init__(self, folder=HERE):
        self.app = _app()
        try:
            with open(os.path.join(folder, "host_key.json"), encoding="utf-8") as fh:
                self.secret = bytes.fromhex(json.load(fh)["private"])
        except (OSError, ValueError, KeyError):
            raise Problem("Your private signing key (host_key.json) isn't in this folder. Run this from the License Host folder that has it.")
        if ed25519.public_key(self.secret) != self.app.public_key():
            raise Problem("The signing key in this folder isn't the one the app trusts, so copies would ignore the message.")

    def _post(self, path, body):
        try:
            return self.app._post(path, body, timeout=15)
        except self.app.ServerRefused as e:
            if e.code == "not_found":
                raise Problem("The server doesn't know about messages yet. Put the new license_server.py on it and restart License Server.")
            raise Problem(f"The server refused it: {e.message}")
        except ConnectionError as e:
            raise Problem(f"{e} Nothing was sent.")

    def _doc(self):
        doc = self._post("/v1/messages", {"product": self.app.PRODUCT}).get("doc") or {"rev": 0, "messages": []}
        if doc.get("sig") and not self.app.ed25519_verify(self.app.public_key(), self.app._canonical(doc), bytes.fromhex(doc["sig"])):
            raise Problem("The list on the server isn't signed by you. Nothing was sent.")
        return doc

    def current(self, now=None):
        """What's up now, newest first."""
        now = now or time.time()
        return sorted((m for m in self._doc()["messages"] if not m["until"] or m["until"] > now), key=lambda m: -m["id"])

    def _publish(self, change):
        doc, now = self._doc(), time.time()
        rows = change([m for m in doc["messages"] if not m["until"] or m["until"] > now])
        new = {"kind": "messages", "product": self.app.PRODUCT, "rev": max(int(now * 1000), doc["rev"] + 1), "messages": rows}
        new["sig"] = ed25519.sign(self.secret, self.app._canonical(new)).hex()
        self._post("/v1/messages/publish", {"doc": new})

    def send(self, title, body="", days=7, important=False, managers=False, build="", link=""):
        """Returns the message's id. days 0 = until it's taken down."""
        title, body, link = " ".join(title.split()), body.replace("\r\n", "\n").strip(), link.strip()
        if not title:
            raise Problem("Give it a title.")
        if len(title) > TITLE_MAX:
            raise Problem(f"Keep the title to {TITLE_MAX} characters (it's {len(title)}).")
        if len(body) > BODY_MAX:
            raise Problem(f"Keep the message to {BODY_MAX} characters (it's {len(body)}).")
        if link and (not link.startswith("https://") or len(link) > LINK_MAX or any(c.isspace() for c in link)):
            raise Problem("A link has to start with https:// and have no spaces.")
        if build not in CHANNELS or not 0 <= days <= 365:
            raise Problem("Pick who it's for, and up to 365 days.")
        now = time.time()
        msg = {"id": int(now * 1000), "title": title, "body": body, "level": "important" if important else "info", "to": "staff" if managers else "all",
               "build": build, "link": link, "at": round(now), "until": round(now + days * 86400) if days else 0}

        def add(rows):
            if len(rows) >= MOST:
                raise Problem(f"There are already {MOST} messages up. Take one down first.")
            return rows + [msg]
        self._publish(add)
        return msg["id"]

    def remove(self, mid):
        def drop(rows):
            left = [m for m in rows if m["id"] != mid]
            if len(left) == len(rows):
                raise Problem("That message isn't up any more.")
            return left
        self._publish(drop)


def describe(m):
    until = time.strftime("until %b %d, %H:%M", time.localtime(m["until"])) if m["until"] else "until you take it down"
    who = CHANNELS.get(m["build"], m["build"]) + (", Owners and Managers only" if m["to"] == "staff" else "")
    return f"{'IMPORTANT  ' if m['level'] == 'important' else ''}{m['title']}   ({who}, {until})"


# ------------------------------------------------------------------------------------------------ the window
WHO = (("Everyone", ""), ("Beta testers only", BETA), ("Public version only", PUBLIC))
DAYS = (("1 day", 1), ("3 days", 3), ("1 week", 7), ("2 weeks", 14), ("1 month", 30), ("Until I take it down", 0))


class Window:
    def __init__(self, root, sender):
        import tkinter as tk
        from tkinter import messagebox, ttk
        self.tk, self.box, self.sender, self.rows = tk, messagebox, sender, []
        root.title("Fleet Manager Pro: send a message to every copy")
        root.minsize(620, 560)
        f = ttk.Frame(root, padding=16)
        f.pack(fill="both", expand=True)
        f.columnconfigure(1, weight=1)
        self.title, self.link = tk.StringVar(), tk.StringVar()
        self.who, self.days = tk.StringVar(value=WHO[0][0]), tk.StringVar(value=DAYS[2][0])
        self.important, self.managers, self.status = tk.BooleanVar(), tk.BooleanVar(), tk.StringVar()

        def row(n, label, w, **k):
            ttk.Label(f, text=label).grid(row=n, column=0, sticky="nw", padx=(0, 12), pady=5)
            w.grid(row=n, column=1, sticky=k.pop("sticky", "ew"), pady=5, **k)
        row(0, "Title", ttk.Entry(f, textvariable=self.title))
        self.body = tk.Text(f, height=7, wrap="word", font="TkTextFont", undo=True)
        row(1, "Message", self.body, sticky="nsew")
        row(2, "Link (optional)", ttk.Entry(f, textvariable=self.link))
        row(3, "Who gets it", ttk.Combobox(f, textvariable=self.who, values=[w for w, _ in WHO], state="readonly", width=24), sticky="w")
        row(4, "Show it for", ttk.Combobox(f, textvariable=self.days, values=[d for d, _ in DAYS], state="readonly", width=24), sticky="w")
        ttk.Checkbutton(f, text="Important (marked in red, and shown first)", variable=self.important).grid(row=5, column=1, sticky="w")
        ttk.Checkbutton(f, text="Only Owners and Managers see it", variable=self.managers).grid(row=6, column=1, sticky="w")
        self.send_button = ttk.Button(f, text="Send", command=self.send)
        self.send_button.grid(row=7, column=1, sticky="w", pady=(10, 4))
        ttk.Label(f, textvariable=self.status, wraplength=560).grid(row=8, column=0, columnspan=2, sticky="w", pady=(4, 10))
        ttk.Label(f, text="Showing now").grid(row=9, column=0, columnspan=2, sticky="w")
        self.list = tk.Listbox(f, height=6, activestyle="none")
        self.list.grid(row=10, column=0, columnspan=2, sticky="nsew", pady=4)
        f.rowconfigure(1, weight=2)
        f.rowconfigure(10, weight=1)
        b = ttk.Frame(f)
        b.grid(row=11, column=0, columnspan=2, sticky="w")
        ttk.Button(b, text="Take it down", command=self.remove).pack(side="left")
        ttk.Button(b, text="Refresh", command=self.refresh).pack(side="left", padx=8)
        self.refresh()

    def _try(self, do, done=""):
        try:
            do()
            self.status.set(done)
            return True
        except Problem as e:
            self.status.set(str(e))
            return False

    def _load(self):
        self.rows = self.sender.current()
        self.list.delete(0, "end")
        for m in self.rows:
            self.list.insert("end", describe(m))

    def refresh(self):
        self._try(self._load)

    def send(self):
        who, days = self.who.get(), dict(DAYS)[self.days.get()]
        to = who.lower() + (", Owners and Managers only" if self.managers.get() else "")
        text = self.body.get("1.0", "end").strip()
        if not self.box.askyesno("Send this message?", f"To: {to}\nFor: {self.days.get().lower()}\n\n{self.title.get().strip()}\n\n{text}"):
            return
        if self._try(lambda: self.sender.send(self.title.get(), text, days, self.important.get(), self.managers.get(), dict(WHO)[who], self.link.get())):
            self.title.set("")
            self.link.set("")
            self.body.delete("1.0", "end")
            self.important.set(False)
            self._try(self._load, "Sent. Copies that are open show it within an hour, and the others when they start.")

    def remove(self):
        pick = self.list.curselection()
        if not pick:
            return self.status.set("Click a message in the list first.")
        m = self.rows[pick[0]]
        if self.box.askyesno("Take it down?", f"Stop showing this message?\n\n{m['title']}") and self._try(lambda: self.sender.remove(m["id"])):
            self._try(self._load, "Taken down. Members who haven't seen it yet won't get it.")


def window():
    import tkinter as tk
    from tkinter import messagebox
    root = tk.Tk()
    try:
        Window(root, Sender())
    except Problem as e:
        root.withdraw()
        messagebox.showerror("Send a message", str(e))
        return
    root.mainloop()


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if not argv:
        return window()
    ap = argparse.ArgumentParser(description="Send a message to every copy of Fleet Manager Pro")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list")
    s = sub.add_parser("send")
    s.add_argument("title")
    s.add_argument("body", nargs="?", default="")
    s.add_argument("--days", type=int, default=7, help="0 = until you take it down")
    s.add_argument("--important", action="store_true")
    s.add_argument("--managers", action="store_true", help="only Owners and Managers see it")
    g = s.add_mutually_exclusive_group()
    g.add_argument("--beta", action="store_true")
    g.add_argument("--public", action="store_true")
    s.add_argument("--link", default="")
    sub.add_parser("remove").add_argument("id", type=int)
    a = ap.parse_args(argv)
    try:
        me = Sender()
        if a.cmd == "send":
            print("Sent:", me.send(a.title, a.body, a.days, a.important, a.managers, BETA if a.beta else PUBLIC if a.public else "", a.link))
        elif a.cmd == "remove":
            me.remove(a.id)
            print("Taken down.")
        else:
            rows = me.current()
            print("\n".join(f"{m['id']}  {describe(m)}" for m in rows) or "No messages are up.")
    except Problem as e:
        sys.exit(str(e))


if __name__ == "__main__":
    main()
