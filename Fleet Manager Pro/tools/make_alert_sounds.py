"""Makes the overlay's alert sounds (fmpro/static/sounds/alert-*.wav), one per level, from plain tones: nothing recorded
or downloaded.    python tools/make_alert_sounds.py
"""
import array
import math
import os
import wave

RATE = 22050
OUT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "fmpro", "static", "sounds")
# (starts at, lasts, Hz, overtones (times the note, strength), fade: higher dies away faster)
SOFT, HORN, BUZZ = ((2, .25), (3, .08)), ((2, .45), (3, .25)), ((3, .33), (5, .2), (7, .12))
SOUNDS = {
    "info": [(0, .5, 880, SOFT, 7), (.13, .6, 1318.5, SOFT, 6)],                                   # soft chime, going up
    "warn": [(0, .2, 740, HORN, 3), (.27, .32, 740, HORN, 4)],                                     # two firm beeps
    "bad": [(i * .17, .15, 988 if i % 2 == 0 else 659.3, BUZZ, 1) for i in range(6)],               # fast two-tone alarm
}


def make(notes):
    n = int(RATE * max(a + d for a, d, *_ in notes)) + RATE // 50
    mix = [0.0] * n
    for at, secs, hz, over, fade in notes:
        for i in range(int(secs * RATE)):
            t = i / RATE
            edge = min(1, t / .006, (secs - t) / .02)            # no clicks at the ends
            s = math.sin(2 * math.pi * hz * t) + sum(k * math.sin(2 * math.pi * hz * m * t) for m, k in over)
            mix[int(at * RATE) + i] += s * edge * math.exp(-fade * t)
    top = max(abs(x) for x in mix)
    return array.array("h", (int(x / top * 29000) for x in mix))


if __name__ == "__main__":
    os.makedirs(OUT, exist_ok=True)
    for name, notes in SOUNDS.items():
        with wave.open(os.path.join(OUT, f"alert-{name}.wav"), "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(RATE)
            w.writeframes(make(notes).tobytes())
        print(name, os.path.getsize(os.path.join(OUT, f"alert-{name}.wav")), "bytes")
