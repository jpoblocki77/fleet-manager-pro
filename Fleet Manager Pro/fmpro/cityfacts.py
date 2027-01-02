"""Talk to Dispatch: what Wikipedia says about a city the driver asks about.

A small AI makes city facts up, so they're looked up instead. Only the city's name goes to Wikipedia, when a city
is asked about or driven into: nothing about the driver, the company or the question. Pages are kept in memory until the program
closes. Anything that isn't a page about a place is left out."""
import json
import logging
import re
import time
import urllib.error
import urllib.parse
import urllib.request

log = logging.getLogger("fmpro.talk")

API = "https://en.wikipedia.org/w/api.php"
TIMEOUT = 5
LEAD, PART, MOST = 900, 330, 3200                          # letters: the introduction, one section, all of it
ASKS = re.compile(r"\b(?:city|town|places?|report|tell me (?:\w+ ){0,2}about|know (?:\w+ )?about|ever been|been (?:to|in|through)|heard of|think (?:of|about)|like (?:in|there|here)|what(?:'s| is| are) [^?]{2,30} like|"
                  r"famous|known for|history|founded|landmarks?|attractions?|sights?|food|eat|cuisine|sports?|teams?|industry|population|how (?:big|old)|many people|facts?|trivia|"
                  r"what(?:'s| is) (?:\w+ )?(?:in|special))\b", re.I)
_HERE = re.compile(r"\b(?:here|this (?:city|town|place)|where (?:are we|we are|we're|am i|i am)|we're in|around here|nearest (?:city|town))\b", re.I)
_THERE = re.compile(r"\b(?:where (?:we're|we are|i'm|i am) (?:going|headed|heading)|(?:the|our|my) destination|next (?:city|town|stop))\b", re.I)
_NAME = re.compile(r"(?:\b(?:about|on|in|to|of|through|like|is|was|for|at|from)|\b[Ww]hat's)\s+((?:(?:St|Ft|Mt)\.? )?[A-Z][\w'’.-]+(?:[ -][A-Z][\w'’-]+){0,3}(?:, ?[A-Z]\w+(?: [A-Z]\w+)?)?)")
_PLACE = re.compile(r"\b(?:city|town|village|municipality|capital|community|borough|census-designated|settlement|commune|county seat|metropolis|locality)\b", re.I)
_NOT = {"joe", "dispatch", "wikipedia", "i", "ats", "ets", "america", "texas", "the"}
_PARTS = (("HISTORY", r"history"), ("INDUSTRY", r"econom\w*|industr\w*"), ("SIGHTS", r".*(?:landmark|attraction|tourism|sights|points of interest|museum|cityscape|architecture).*"),
          ("FOOD", r".*(?:cuisine|food|culinary).*"), ("CULTURE", r".*(?:culture|music|festival|events).*"), ("SPORTS", r"sports?.*"), ("KNOWN FROM", r".*popular culture.*"))
_cache = {}
FIRST = {"kansas city": "Missouri", "springfield": "Missouri", "portland": "Oregon", "columbus": "Ohio", "aberdeen": "South Dakota", "burlington": "Iowa",
         "carlsbad": "New Mexico", "longview": "Texas", "salina": "Kansas", "sidney": "Nebraska", "texarkana": "Texas"}      # which one is meant when no state is said
US = ("Tennessee", "Missouri", "Alabama", "Alaska", "Arizona", "Arkansas", "California", "Colorado", "Connecticut", "Delaware", "Florida", "Georgia", "Hawaii", "Idaho", "Illinois", "Indiana",
      "Iowa", "Kansas", "Kentucky", "Louisiana", "Maine", "Maryland", "Massachusetts", "Michigan", "Minnesota", "Mississippi", "Montana", "Nebraska", "Nevada", "New Hampshire", "New Jersey",
      "New Mexico", "New York", "North Carolina", "North Dakota", "Ohio", "Oklahoma", "Oregon", "Pennsylvania", "Rhode Island", "South Carolina", "South Dakota", "Texas", "Utah", "Vermont",
      "Virginia", "Washington", "West Virginia", "Wisconsin", "Wyoming")


def _get(title):
    """(title, text, is it a list of meanings, is it somewhere on the map) for a Wikipedia page, or None when there's no such page."""
    q = urllib.parse.urlencode({"action": "query", "format": "json", "formatversion": 2, "prop": "extracts|pageprops|coordinates", "ppprop": "disambiguation",
                                "explaintext": 1, "exsectionformat": "wiki", "redirects": 1, "titles": title[:120]})
    req = urllib.request.Request(f"{API}?{q}", headers={"User-Agent": "FleetManagerPro"})
    for again in (True, False):
        try:
            with urllib.request.urlopen(req, timeout=TIMEOUT) as r:  # nosec B310  # fixed https address
                p = json.loads(r.read(3_000_000))["query"]["pages"][0]
            break
        except urllib.error.HTTPError as e:                # asked too quickly: once more after a moment
            if e.code != 429 or not again:
                raise
            time.sleep(1.5)
    if p.get("missing") or p.get("invalid"):
        return None
    return p["title"], p.get("extract") or "", "disambiguation" in (p.get("pageprops") or {}), bool(p.get("coordinates"))


def _cut(text, most):
    """Whole sentences, up to `most` letters."""
    text = " ".join(text.split())
    if len(text) <= most:
        return text
    end = max(text.rfind(x, 0, most) for x in (". ", "! ", "? "))
    return text[:end + 1] if end > 40 else ""


def digest(text, question=""):
    """The page boiled down: its introduction and the start of the sections worth talking about. The one that was asked about gets more."""
    bits = re.split(r"\n*^(=+) (.+?) =+$\n*", text, flags=re.M)
    lead = re.sub(r"^([^.(]{2,60}?) \([^()]*(?:\([^()]*\)[^()]*)*\)", r"\1", bits[0].strip())      # how it's pronounced
    secs, top = [], ""
    for lv, head, body in zip(bits[1::3], bits[2::3], bits[3::3]):
        top = head if len(lv) == 2 else top
        secs.append((top, head, body.strip()))
    out = [_cut(lead, LEAD)]
    for name, rx in _PARTS:
        want = PART * 3 if re.search({"HISTORY": r"histor|founded|old", "INDUSTRY": r"industr|econom|work", "SIGHTS": r"landmark|attraction|sight|see", "FOOD": r"food|eat|cuisine|restaurant",
                                      "SPORTS": r"sport|team"}.get(name, r"$^"), question, re.I) else PART
        got = ""
        for top, head, body in secs:
            if body and (re.fullmatch(rx, head, re.I) or re.fullmatch(rx, top, re.I)) and len(got) < want * .6:
                got = f"{got} {_cut(body, want - len(got))}".strip()
        if got:
            out.append(f"{name}: {got}")
    return "\n".join(x for x in out if x)[:MOST]


def page(name, state=""):
    """(title, the whole text) of the Wikipedia page about a city, or None when there isn't one. Raises OSError offline."""
    key = (name.lower(), state.lower())
    if key in _cache:
        return _cache[key]
    found = None
    state = state or FIRST.get(name.lower(), "")
    state = "England" if state in ("United Kingdom", "UK") else state
    for t in ["New York City"] if name.lower() == "new york" else ([f"{name}, {state}"] if state else []) + [name]:
        p = _get(t)
        if p and p[2]:                                     # several places: the American one first, as most drivers mean it
            m = re.search(rf"\b{re.escape(name)}, ({'|'.join(map(re.escape, US))})\b", p[1])
            p = _get(m[0]) if m else None
        if p and p[1] and not p[2] and p[3] and _PLACE.search(p[1][:500]):
            found = p[:2]
            break
    if len(_cache) > 200:
        _cache.clear()
    _cache[key] = found
    return found


def _known(game):
    """{folded name: (name, state or country)}: the game's own cities. A name in two states is left without one."""
    from . import distance
    out = {}
    for name, label in distance.cities(game).values():
        at = label.split(",", 1)[1].strip() if "," in label else ""
        k = distance._fold(name)
        out[k] = (name, at if k not in out or out[k][1] == at else "")
    return out


def which(question, v=None, before=None):
    """(city, state) a question is about, or None. `before` is the city the talk was about."""
    q, v = question or "", v or {}
    if not ASKS.search(q) and not _HERE.search(q):
        return None
    from . import distance, nextload
    game = v.get("game") if v.get("game") in ("ats", "ets2") else "ats"
    known = _known(game)
    flat = f" {distance._fold(re.sub(r'[?!.;:]', ' ', q))} "
    hit = max((k for k in known if f" {k} " in flat), key=len, default=None)
    m = _NAME.search(q)
    said = m[1].strip(" .,'’") if m else ""
    if hit and not (said and len(said) > len(hit) and hit in said.lower() and "," not in said):
        st = re.search(rf"\b{re.escape(hit)}\W+({'|'.join(US)})\b", q, re.I)            # "Springfield, Illinois"
        return known[hit][0], st[1].title() if st else known[hit][1]
    if said and said.lower() not in _NOT and said.split()[0].lower() not in _NOT:
        name, _, st = said.partition(",")
        return name.strip(), st.strip()
    there = bool(_THERE.search(q))
    here = nextload._city_at(game, v["x"], v["z"]) if _HERE.search(q) and not there and isinstance(v.get("x"), (int, float)) and isinstance(v.get("z"), (int, float)) else None
    name = here or (v.get("destination_city") if there else None)
    if name:
        return known.get(distance._fold(name), (name, ""))
    return before


def about(question, v=None, before=None, at=None):
    """(the city, lines for the AI, {"name", "url"} of the page) for a question about a city; (None, "", None) for any other."""
    from . import distance
    city = _known((v or {}).get("game") or "ats").get(distance._fold(at), (at, "")) if at else which(question, v, before)
    if not city:
        return None, "", None
    name = ", ".join(x for x in city if x)
    try:
        p = page(*city)
    except (OSError, ValueError, KeyError, IndexError) as e:
        log.warning("Wikipedia didn't answer: %s", e)
        return city, f"CITY FACTS about {name}: Wikipedia can't be reached right now. Say you can't look the city up, and give no facts about it.", None
    if not p:
        return city, f"CITY FACTS about {name}: Wikipedia has no page for it. Say you don't know the place, and give no facts about it.", None
    q = question or ""
    here = ", the town the truck is in or nearest to right now" if _HERE.search(q) and not _THERE.search(q) else ", where the load is going" if _THERE.search(q) else ""
    return city, f"CITY FACTS about {p[0]}{here}, which is the city this question is about, from Wikipedia. Everything you say about this city must come from here:\n{digest(p[1], question)}", \
        {"name": p[0], "url": "https://en.wikipedia.org/wiki/" + urllib.parse.quote(p[0].replace(" ", "_"), safe=",")}
