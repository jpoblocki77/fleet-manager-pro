"""Overlay alert sounds: one per level, the volume, and which one is played.   python tests/overlay_sound_test.py"""
import array
import io
import os
import shutil
import sys
import tempfile
import wave

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, HERE)
from buyout_test import open_company, setup  # noqa: E402
from fmpro import db, i18n, ingame, overlay_fields  # noqa: E402

FAILS = []


def check(cond, msg):
    print(("  ok   " if cond else "  FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


def loud(b):
    with wave.open(io.BytesIO(b)) as w:
        return max(abs(x) for x in array.array("h", w.readframes(w.getnframes())))


def frame(over, **d):
    """One drawing round of the in-game overlay, without a window."""
    over.data = dict({"config": over.cfg}, **d)
    ingame.Overlay.tick(over)


tmp = tempfile.mkdtemp(prefix="fmp-snd-")
app = open_company(tmp)
with app.app_context():
    c, post = setup(app, "Sound Freight", "SND")
    from flask import g

    def get(url):
        g.pop("user", None)
        return c.get(url)
    g.pop("user", None)
    post("/login", {"username": "boss", "password": "secret12"})
    me = db.val("SELECT id FROM users WHERE username='boss'")
    three = [ingame.sound_bytes(lv, 100) for lv in ("info", "warn", "bad")]
    check(len(set(three)) == 3 and all(loud(b) > 20000 for b in three), "three different sounds")
    check(loud(ingame.sound_bytes("bad", 50)) < loud(three[2]) * .51 and loud(ingame.sound_bytes("bad", 0)) == 0, "the volume makes them quieter")
    for lv in ("info", "warn", "bad"):
        r = get(f"/static/sounds/alert-{lv}.wav")
        check(r.status_code == 200 and r.data[:4] == b"RIFF", f"the browser overlay gets the {lv} sound")
    cfg = overlay_fields.config(me)
    check(cfg["sounds"] is True and cfg["volume"] == 70, "on at 70% to start with")
    g.pop("user", None)
    post("/overlay/ingame", {"action": "save", "volume": "35", "alerts": "1", "hos_warnings": "1", "field": "speed_kmh"})
    cfg = overlay_fields.config(me)
    check(cfg["sounds"] is False and cfg["volume"] == 35, "unticking it and the volume are saved")
    page = get("/overlay/setup").get_data(as_text=True)
    check('name="volume"' in page and 'data-sound="bad"' in page, "the setup page has the volume and the buttons to hear them")
    check('data-sound="1"' in get("/overlay?sound=1").get_data(as_text=True) and 'data-sound' not in get("/overlay").get_data(as_text=True),
          "the stream overlay only sounds when its link asks for it")
    for lang, word in (("de", "Bei jeder Meldung einen Ton abspielen"), ("pl", "Odtwarzaj dźwięk przy każdym alercie")):
        for t in ("overlay_setup.html", "settings.html", "compliance.html", "relay_join.html"):
            src = i18n.translate_source(app.jinja_loader.get_source(app.jinja_env, t)[0], lang)
            app.jinja_env.parse(src)
            if t == "overlay_setup.html":
                check(word in src, f"translated ({lang})")

played = []
ingame.play = lambda level, volume: played.append((level, volume))


class Fake:
    """Stands in for the window: tick() only needs these."""
    def __getattr__(self, name):
        return lambda *a, **k: None


o = Fake()
o.__dict__.update(cfg=dict(overlay_fields.DEFAULTS), pending=[], seen_warn=set(), banner=None, last_status=None, visible=True, toasts=[],
                  last_ok=ingame.time.time(), _topmost_at=0.0, data=None, root=Fake())
frame(o)
check(played == [], "no alert, no sound")
o.pending = [{"text": "a", "level": "info"}, {"text": "b", "level": "bad"}, {"text": "c", "level": "warn"}]
frame(o)
check(played == [("bad", 70)], "several at once: one sound, the most serious")
warn = [{"code": "break-30", "text": "Break soon", "level": "warn"}]
frame(o, warnings=warn)
frame(o, warnings=warn)
check(played[1:] == [("warn", 70)], "a warning that stays on screen sounds once")
o.visible = False
o.pending = [{"text": "a", "level": "bad"}]
frame(o, warnings=warn)
o.visible, o.cfg = True, dict(o.cfg, sounds=False)
o.pending = [{"text": "a", "level": "bad"}]
frame(o, warnings=warn)
check(len(played) == 2, "hidden, or turned off: silent")
db.close_all()
shutil.rmtree(tmp, ignore_errors=True)
print("\n" + ("FAILED: " + ", ".join(FAILS) if FAILS else "ALL PASSED"))
sys.stdout.flush()
os._exit(1 if FAILS else 0)
