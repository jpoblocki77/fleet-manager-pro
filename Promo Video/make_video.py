"""Fleet Manager Pro feature video: real screenshots, pans/zooms, captions, crossfades."""
import sys, math, os
import numpy as np
from PIL import Image, ImageDraw, ImageFont, ImageFilter
import imageio_ffmpeg

SCREENS = r"D:\Fleet Manager Pro\Website\screens"
OUT = sys.argv[1] if len(sys.argv) > 1 else "out.mp4"
PREVIEW = os.environ.get("PREVIEW")  # e.g. "3,40,70" seconds -> write PNGs only
W, H, FPS = 1920, 1080, 30
XF = 0.6  # crossfade seconds

NAVY = (7, 13, 31)
RED = (214, 28, 52)
WHITE = (240, 244, 250)
GREY = (160, 172, 196)
F = r"C:\Windows\Fonts"
def font(name, size): return ImageFont.truetype(os.path.join(F, name), size)
TITLE = font("segoeuib.ttf", 58)
SUB = font("segoeui.ttf", 34)
SMALL = font("seguisb.ttf", 24)
BIG = font("segoeuib.ttf", 118)
TAG = font("segoeuisl.ttf", 44)

# (image, title, subtitle, zoom start, zoom end, focus x, focus y) focus = 0..1 of the image
SCENES = [
    ("dashboard.png", "Your company at a glance", "Balance, revenue, miles, driving score and recent jobs on one dashboard", 1.0, 1.10, 0.55, 0.35),
    ("live.png", "Live Cockpit", "Real-time speed, RPM, job, truck, fluids and damage, four times a second", 1.02, 1.16, 0.45, 0.30),
    ("telemetry.png", "Every telemetry data point", "Straight from ATS and ETS2 through the game plugin", 1.0, 1.10, 0.6, 0.4),
    ("map.png", "Fleet Map", "Roads your company has driven, and every driver on the road right now", 1.0, 1.12, 0.6, 0.5),
    ("fuelmap.png", "Diesel prices on the map", "Find the cheapest fuel on your route", 1.0, 1.12, 0.55, 0.5),
    ("dispatch.png", "Dispatch Board", "Assign loads, plan routes and send jobs to the game", 1.0, 1.10, 0.55, 0.35),
    ("advisor.png", "Job advisor", "Pick the best next load for profit, time and distance", 1.0, 1.10, 0.55, 0.4),
    ("logbook.png", "Automatic logbook", "Every delivery recorded, with XP, levels and a driving score", 1.0, 1.10, 0.55, 0.35),
    ("job.png", "Job details and trip replay", "Income, costs, damage and the route of every job", 1.0, 1.12, 0.5, 0.4),
    ("eld.png", "ELD & Compliance", "Hours of Service, inspections, CDL points and rest", 1.0, 1.10, 0.55, 0.35),
    ("fleet.png", "Trucks, trailers and garages", "Maintenance, leasing, a truck market and profit per truck", 1.0, 1.10, 0.55, 0.35),
    ("finance.png", "Finance", "Cash flow, loans, invoices, fuel tax and a monthly statement", 1.0, 1.10, 0.55, 0.35),
    ("costs.png", "Truck costs and insights", "Fuel economy, damage, fines, empty miles and pay trends", 1.0, 1.10, 0.55, 0.4),
    ("expenses.png", "Expenses", "Track every bill, claim and repair", 1.0, 1.10, 0.55, 0.35),
    ("drivers.png", "Drivers and divisions", "Profiles, pay, raises, time off and owner-operators", 1.0, 1.10, 0.55, 0.35),
    ("performance.png", "Driver Performance", "See who drives safest, fastest and earns the most", 1.0, 1.10, 0.55, 0.4),
    ("recruitment.png", "Recruitment", "Applications, a company handbook and a welcome checklist", 1.0, 1.10, 0.55, 0.35),
    ("sessions.png", "Play Sessions", "Every session tracked: time, miles and earnings", 1.0, 1.10, 0.55, 0.4),
    ("savegame.png", "Save game money sync", "Keep the company's money in step with your game save", 1.0, 1.10, 0.55, 0.4),
    ("reports.png", "Reports, CSV and Excel", "Weekly digest, year in review and exports", 1.0, 1.10, 0.55, 0.4),
]
INTRO_LEN, OUTRO_LEN = 5.0, 5.5
TARGET = float(os.environ.get("TARGET", "0"))  # seconds; 0 = default 3.6 s scenes
# total = INTRO + n*SCENE + OUTRO - (n+1)*XF  ->  solve for SCENE when a target length is given
SCENE_LEN = (TARGET - INTRO_LEN - OUTRO_LEN + 21 * 0.6) / 20 if TARGET else 3.6

def ease(t):  # smoothstep
    t = max(0.0, min(1.0, t)); return t * t * (3 - 2 * t)

cache = {}
def load(name):
    if name not in cache:
        im = Image.open(os.path.join(SCREENS, name)).convert("RGB")
        s = max(W / im.width, H / im.height) * 1.0
        cache[name] = im.resize((round(im.width * s), round(im.height * s)), Image.LANCZOS)
    return cache[name]

def kenburns(im, z, fx, fy):
    cw, ch = W / z, H / z
    cx = min(max(fx * im.width, cw / 2), im.width - cw / 2)
    cy = min(max(fy * im.height, ch / 2), im.height - ch / 2)
    box = (cx - cw / 2, cy - ch / 2, cx + cw / 2, cy + ch / 2)
    return im.resize((W, H), Image.BICUBIC, box=box)

# bottom gradient overlay for captions
grad = np.zeros((H, W, 4), np.uint8)
grad[..., :3] = NAVY
ys = np.arange(H)
alpha = np.clip((ys - H * 0.55) / (H * 0.45), 0, 1) ** 1.3 * 235
grad[..., 3] = alpha[:, None].astype(np.uint8)
GRAD = Image.fromarray(grad, "RGBA")

def text_layer(draw_fn):
    layer = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    draw_fn(ImageDraw.Draw(layer))
    return layer

def with_alpha(layer, a):
    if a >= 1: return layer
    r, g, b, al = layer.split()
    al = al.point(lambda v: int(v * a))
    return Image.merge("RGBA", (r, g, b, al))

# static background for feature scenes: navy with a soft red glow
_bg = np.zeros((H, W, 3), np.float32); _bg[:] = NAVY
yy, xx = np.mgrid[0:H, 0:W]
glow = np.exp(-(((xx - 250) / 700.0) ** 2 + ((yy - 300) / 500.0) ** 2))
_bg += glow[..., None] * np.array([60, 6, 14], np.float32)
BG = Image.fromarray(np.clip(_bg, 0, 255).astype(np.uint8)).convert("RGBA")
WX, WY, WW, WH = 600, 130, 1240, 775  # screenshot window (16:10)
MASK = Image.new("L", (WW, WH), 0); ImageDraw.Draw(MASK).rounded_rectangle((0, 0, WW - 1, WH - 1), 18, fill=255)
SHADOW = Image.new("RGBA", (W, H), (0, 0, 0, 0))
ImageDraw.Draw(SHADOW).rounded_rectangle((WX - 6, WY + 14, WX + WW + 6, WY + WH + 26), 24, fill=(0, 0, 0, 170))
SHADOW = SHADOW.filter(ImageFilter.GaussianBlur(22))
BORDER = Image.new("RGBA", (W, H), (0, 0, 0, 0))
ImageDraw.Draw(BORDER).rounded_rectangle((WX - 2, WY - 2, WX + WW + 1, WY + WH + 1), 20, outline=(70, 86, 120, 255), width=2)

shots = {}
def shot(name):
    if name not in shots:
        im = Image.open(os.path.join(SCREENS, name)).convert("RGB")
        s = WW * 1.6 / im.width  # keep extra pixels so zooms stay sharp
        shots[name] = im.resize((round(im.width * s), round(im.height * s)), Image.LANCZOS)
    return shots[name]

def window_view(im, z, fx, fy):
    cw, ch = im.width / z, im.height / z
    cx = min(max(fx * im.width, cw / 2), im.width - cw / 2)
    cy = min(max(fy * im.height, ch / 2), im.height - ch / 2)
    return im.resize((WW, WH), Image.BICUBIC, box=(cx - cw / 2, cy - ch / 2, cx + cw / 2, cy + ch / 2))

def wrap(dr, text, f, width):
    lines, cur = [], ""
    for w_ in text.split():
        t = (cur + " " + w_).strip()
        if dr.textlength(t, font=f) <= width: cur = t
        else: lines.append(cur); cur = w_
    lines.append(cur); return lines

def feature_frame(i, t):
    img, title, sub, z0, z1, fx, fy = SCENES[i]
    p = t / SCENE_LEN
    frame = BG.copy()
    frame.alpha_composite(SHADOW)
    view = window_view(shot(img), z0 + (z1 - z0) * ease(p), fx, fy)
    frame.paste(view, (WX, WY), MASK)
    frame.alpha_composite(BORDER)
    a = ease((t - 0.2) / 0.5)
    slide = int((1 - a) * 30)
    def d(dr):
        x = 90 - slide
        dr.text((x, 300), f"{i + 1:02d}", font=SMALL, fill=RED + (255,))
        dr.text((x + dr.textlength(f"{i + 1:02d} ", font=SMALL), 300), f"/ {len(SCENES):02d}", font=SMALL, fill=GREY + (180,))
        y = 350
        for ln in wrap(dr, title, TITLE, 450):
            dr.text((x, y), ln, font=TITLE, fill=WHITE + (255,)); y += 76
        dr.rectangle((x, y + 18, x + 70, y + 24), fill=RED + (255,))
        y += 50
        for ln in wrap(dr, sub, SUB, 450):
            dr.text((x, y), ln, font=SUB, fill=GREY + (255,)); y += 46
    frame.alpha_composite(with_alpha(text_layer(d), a))
    def hdr(dr):
        dr.text((90, 70), "FLEET MANAGER PRO", font=SMALL, fill=WHITE + (230,))
        dr.text((90 + dr.textlength("FLEET MANAGER PRO  ", font=SMALL), 70), "Feature tour", font=SMALL, fill=GREY + (200,))
    frame.alpha_composite(text_layer(hdr))
    return frame.convert("RGB")

HERO = None
def hero_frame(t, length, outro=False):
    global HERO
    if HERO is None:
        im = Image.open(os.path.join(SCREENS, "hero.jpg")).convert("RGB")
        s = max(W / im.width, H / im.height)
        HERO = im.resize((round(im.width * s), round(im.height * s)), Image.LANCZOS)
    p = t / length
    z = 1.12 - 0.08 * ease(p) if not outro else 1.0 + 0.08 * ease(p)
    frame = kenburns(HERO, z, 0.62, 0.55)
    frame = Image.blend(frame, Image.new("RGB", (W, H), NAVY), 0.5).convert("RGBA")
    a1 = ease((t - 0.3) / 0.8); a2 = ease((t - 1.1) / 0.8); a3 = ease((t - 1.9) / 0.8)
    def d1(dr):
        dr.text((W / 2, H / 2 - 70), "Fleet Manager Pro", font=BIG, fill=WHITE + (255,), anchor="mm")
        dr.rectangle((W / 2 - 90, H / 2 + 10, W / 2 + 90, H / 2 + 16), fill=RED + (255,))
    if outro:
        l2, l3 = "Download it, start your company, and hit the road.", "American Truck Simulator  ·  Euro Truck Simulator 2"
    else:
        l2, l3 = "Not just a manager, a business simulator.", "For American Truck Simulator  ·  Euro Truck Simulator 2"
    def d2(dr): dr.text((W / 2, H / 2 + 75), l2, font=TAG, fill=WHITE + (255,), anchor="mm")
    def d3(dr): dr.text((W / 2, H / 2 + 145), l3, font=SUB, fill=GREY + (255,), anchor="mm")
    frame.alpha_composite(with_alpha(text_layer(d1), a1))
    frame.alpha_composite(with_alpha(text_layer(d2), a2))
    frame.alpha_composite(with_alpha(text_layer(d3), a3))
    if outro:  # fade to black at the end
        frame = Image.blend(frame.convert("RGB"), Image.new("RGB", (W, H), (0, 0, 0)), ease((t - (length - 1.0)) / 1.0))
    return frame.convert("RGB")

# timeline: list of (start, length, render(t))
segs = [(INTRO_LEN, lambda t: hero_frame(t, INTRO_LEN))]
for i in range(len(SCENES)):
    segs.append((SCENE_LEN, (lambda i: lambda t: feature_frame(i, t))(i)))
segs.append((OUTRO_LEN, lambda t: hero_frame(t, OUTRO_LEN, outro=True)))
starts, s = [], 0.0
for L, _ in segs:
    starts.append(s); s += L - XF
TOTAL = s + XF

def render(T):
    active = [(k, T - starts[k]) for k in range(len(segs)) if 0 <= T - starts[k] < segs[k][0]]
    if len(active) == 1:
        k, t = active[0]; return segs[k][1](t)
    (k0, t0), (k1, t1) = active[0], active[-1]
    return Image.blend(segs[k0][1](t0), segs[k1][1](t1), ease(t1 / XF))

if PREVIEW:
    for sec in PREVIEW.split(","):
        render(float(sec)).save(os.path.join(os.path.dirname(OUT), f"preview_{sec}.png"))
    print("total", TOTAL); sys.exit()

n = int(round(TOTAL * FPS))
w = imageio_ffmpeg.write_frames(OUT, (W, H), fps=FPS, codec="libx264", quality=8,
                                macro_block_size=8, output_params=["-pix_fmt", "yuv420p", "-preset", "slow", "-movflags", "+faststart"])
w.send(None)
for f in range(n):
    w.send(np.asarray(render(f / FPS)).tobytes())
    if f % 150 == 0: print(f"{f}/{n}", flush=True)
w.close()
print("done", OUT, round(TOTAL, 1), "s")
