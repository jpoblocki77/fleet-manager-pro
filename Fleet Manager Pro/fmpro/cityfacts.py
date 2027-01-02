"""Talk to Dispatch: what Wikipedia and its travel guide Wikivoyage say about a city.

A small AI makes city facts up, so they're looked up instead. Only the city's name goes to them, when a city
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
VOYAGE = "https://en.wikivoyage.org/w/api.php"              # its sister, a travel guide: museums and sights, for a full report
TIMEOUT = 5
FULL = 6000                                                # letters for a full report
LEAD, PART, MOST = 900, 330, 3200                          # letters: the introduction, one section, all of it
ASKS = re.compile(r"\b(?:city|town|places?|report|tell me (?:\w+ ){0,2}about|know (?:\w+ )?about|ever been|been (?:to|in|through)|heard of|think (?:of|about)|like (?:in|there|here)|what(?:'s| is| are) [^?]{2,30} like|"
                  r"famous|known for|history|founded|landmarks?|attractions?|sights?|food|eat|cuisine|sports?|teams?|industry|population|crime|dangerous|climate|museums?|historic|mayor|city council|city hall|local government|how (?:big|old)|many people|facts?|trivia|"
                  r"what(?:'s| is) (?:\w+ )?(?:in|special))\b", re.I)
_HERE = re.compile(r"\b(?:here|this (?:city|town|place)|where (?:are we|we are|we're|am i|i am)|we're in|around here|nearest (?:city|town))\b", re.I)
_THERE = re.compile(r"\b(?:where (?:we're|we are|i'm|i am) (?:going|headed|heading)|(?:the|our|my) destination|next (?:city|town|stop))\b", re.I)
_NAME = re.compile(r"(?:\b(?:about|on|in|to|of|through|like|is|was|for|at|from)|\b[Ww]hat's)\s+((?:(?:St|Ft|Mt)\.? )?[A-Z][\w'’.-]+(?:[ -][A-Z][\w'’-]+){0,3}(?:, ?[A-Z]\w+(?: [A-Z]\w+)?)?)")
_PLACE = re.compile(r"\b(?:city|town|village|municipality|capital|community|borough|census-designated|settlement|commune|county seat|metropolis|locality)\b", re.I)
_NOT = {"joe", "dispatch", "wikipedia", "i", "ats", "ets", "america", "texas", "the"}
_PARTS = (("HISTORY", r"history"), ("INDUSTRY", r"econom\w*|industr\w*"), ("SIGHTS", r".*(?:landmark|attraction|tourism|sights|points of interest|museum|cityscape|architecture).*"),
          ("FOOD", r".*(?:cuisine|food|culinary).*"), ("CULTURE", r".*(?:culture|music|festival|events).*"), ("SPORTS", r"sports?.*"), ("KNOWN FROM", r".*popular culture.*"),
          ("GOVERNMENT", r"(?:local |city |municipal )?government.*|law and government|politics"), ("PEOPLE", r"demographics|population"), ("CLIMATE", r"climate|weather"), ("CRIME", r"crime.*|.*public safety.*"))
_ONLY = {"PEOPLE": r"population|people|how (?:big|many)", "CLIMATE": r"climate|weather|rain|snow|hot|cold", "CRIME": r"crime|safe|dangerous", "GOVERNMENT": r"government|mayor|council|city hall|who runs"}      # otherwise only in a full report
_TOWN = re.compile(r"\bis (?:an?|the)(?: \S+){0,6} (?:city|town|village|municipality|community|borough|district|region|county|college|university|formation)\b", re.I)
_MORE = re.compile(r"museum|histor(?:y|ic)|landmark|attraction|sights?\b|visit|mayor|city council|government|city hall", re.I)      # worth looking up the places themselves
_STALE = re.compile(r"\b(?:admission|free|tickets?|adults?|open(?:s|ing)? (?:daily|hours?|from|at)|\d+ ?[AP]M|(?:mon|tue|wed|thu|fri|sat|sun)\w*[ -]+(?:mon|tue|wed|thu|fri|sat|sun))\b", re.I)      # goes out of date
_cache = {}
FIRST = {"kansas city": "Missouri", "springfield": "Missouri", "portland": "Oregon", "columbus": "Ohio", "aberdeen": "South Dakota", "burlington": "Iowa",
         "carlsbad": "New Mexico", "longview": "Texas", "salina": "Kansas", "sidney": "Nebraska", "texarkana": "Texas"}      # which one is meant when no state is said
US = ("Tennessee", "Missouri", "Alabama", "Alaska", "Arizona", "Arkansas", "California", "Colorado", "Connecticut", "Delaware", "Florida", "Georgia", "Hawaii", "Idaho", "Illinois", "Indiana",
      "Iowa", "Kansas", "Kentucky", "Louisiana", "Maine", "Maryland", "Massachusetts", "Michigan", "Minnesota", "Mississippi", "Montana", "Nebraska", "Nevada", "New Hampshire", "New Jersey",
      "New Mexico", "New York", "North Carolina", "North Dakota", "Ohio", "Oklahoma", "Oregon", "Pennsylvania", "Rhode Island", "South Carolina", "South Dakota", "Texas", "Utah", "Vermont",
      "Virginia", "Washington", "West Virginia", "Wisconsin", "Wyoming")


def _get(title, api=""):
    """(title, text, is it a list of meanings, is it somewhere on the map) for a Wikipedia page, or None when there's no such page."""
    p = _ask(api, prop="extracts|pageprops|coordinates", ppprop="disambiguation", explaintext=1, exsectionformat="wiki", redirects=1, titles=title[:120])[0]
    if p.get("missing") or p.get("invalid"):
        return None
    return p["title"], p.get("extract") or "", "disambiguation" in (p.get("pageprops") or {}), bool(p.get("coordinates"))


def _ask(api="", **q):
    """The pages Wikipedia, or a sister site, answers with."""
    q = urllib.parse.urlencode({"action": "query", "format": "json", "formatversion": 2, **q})
    req = urllib.request.Request(f"{api or API}?{q}", headers={"User-Agent": "FleetManagerPro"})
    for again in (True, False):
        try:
            with urllib.request.urlopen(req, timeout=TIMEOUT) as r:  # nosec B310  # fixed https address
                return json.loads(r.read(3_000_000)).get("query", {}).get("pages", [])
        except urllib.error.HTTPError as e:                # asked too quickly: once more after a moment
            if e.code != 429 or not again:
                raise
            time.sleep(min(4, int(e.headers.get("Retry-After") or 0) if str((e.headers or {}).get("Retry-After") or "").isdigit() else 0) or 1.5)
    return []


def _find(words, most=8):
    """[(title, the start of the page)] of the Wikipedia pages a search finds, the best first."""
    got = _ask(generator="search", gsrsearch=words, gsrlimit=most, prop="extracts", exintro=1, explaintext=1, exlimit=most)
    return [(p["title"], p.get("extract") or "") for p in sorted(got, key=lambda p: p.get("index", 99))]


def places(title, name):
    """Wikipedia's own pages about a city's museums, its historic sites and its local government, a few lines of each."""
    key = ("places", title)
    if key in _cache:
        return _cache[key]
    near, out, seen = f'neartitle:"15km,{title}"', [], {title}
    try:
        for head, words, most in (("MUSEUMS", f"{near} museum", 4), ("HISTORIC SITES", f'{near} "National Register of Historic Places" OR "historic site" OR landmark', 4),
                                  ("LOCAL GOVERNMENT", f'intitle:"{name}" (intitle:mayor OR intitle:"city council" OR intitle:"city hall" OR intitle:government)', 2)):
            got = []
            for t, text in _find(words):
                first = text[:400].lower()
                if t in seen or len(text) < 90 or name.lower() not in (t + first).lower() or _TOWN.search(text[:260]) or len(got) >= most or "election" in t.lower():
                    continue
                state = title.partition(", ")[2]
                if head == "LOCAL GOVERNMENT" and state and state not in text and (name.lower() in FIRST or any(s in text for s in US)):      # the one in another state
                    continue
                seen.add(t)
                about = _cut(text, 300) or _cut(text, 600)
                if about:
                    got.append(f"{t}: {about}")
            if got:
                out.append(f"{head}: " + " ".join(got))
    except (OSError, ValueError, KeyError) as e:
        log.info("Wikipedia's search didn't answer: %s", e)
        return "\n".join(out)
    _cache[key] = "\n".join(out)
    return _cache[key]


def _cut(text, most):
    """Whole sentences, up to `most` letters."""
    text = " ".join(text.split())
    if len(text) <= most:
        return text
    end = max(text.rfind(x, 0, most) for x in (". ", "! ", "? "))
    return text[:end + 1] if end > 40 else ""


def digest(text, question="", full=False):
    """The page boiled down: its introduction and the start of the sections worth talking about. The one that was asked about gets more."""
    bits = re.split(r"\n*^(=+) (.+?) =+$\n*", text, flags=re.M)
    lead = re.sub(r"^([^.(]{2,60}?) \([^()]*(?:\([^()]*\)[^()]*)*\)", r"\1", bits[0].strip())      # how it's pronounced
    secs, top = [], ""
    for lv, head, body in zip(bits[1::3], bits[2::3], bits[3::3]):
        top = head if len(lv) == 2 else top
        secs.append((top, head, body.strip()))
    out = [_cut(lead, LEAD)]
    for name, rx in _PARTS:
        if name in _ONLY and not full and not re.search(_ONLY[name], question, re.I):
            continue
        want = PART * 3 if name in _ONLY and not full or re.search({"HISTORY": r"histor|founded|old", "INDUSTRY": r"industr|econom|work", "SIGHTS": r"landmark|attraction|sight|see", "FOOD": r"food|eat|cuisine|restaurant",
                                      "SPORTS": r"sport|team"}.get(name, r"$^"), question, re.I) else PART * 2 if full and name in ("HISTORY", "SIGHTS", "CRIME") else PART
        got = ""
        for top, head, body in secs:
            if body and (re.fullmatch(rx, head, re.I) or re.fullmatch(rx, top, re.I)) and len(got) < want * .6:
                got = f"{got} {_cut(body, want - len(got))}".strip()
        if got:
            out.append(f"{name}: {got}")
    return "\n".join(x for x in out if x)[:FULL if full else MOST]


def sights(title, name):
    """Museums and sights from Wikivoyage, without addresses and opening hours. "" when it has nothing or can't be reached."""
    key = ("voyage", title)
    if key not in _cache:
        out = ""
        try:
            for t in dict.fromkeys((name, title.replace(", ", " (") + ")" if ", " in title else title)):
                p = _get(t, VOYAGE)
                if p and not p[2] and (title.partition(", ")[2] or name).lower() in p[1][:3000].lower():      # the same town, not its namesake
                    m = re.search(r"^== See ==$(.*?)(?=^== |\Z)", p[1], re.M | re.S)
                    for line in (m[1] if m else "").splitlines():
                        line = re.sub(r"\([^()]*\)|☏[^.]*|[$€]\d\S*", " ", re.sub(r"^\W*\d*\s*", "", line))
                        what, _, tells = line.partition(". ")
                        tells = " ".join(x for x in re.split(r"(?<=[.!?])\s+", tells) if not _STALE.search(x))
                        tells = _cut(tells, 220)
                        if len(tells) > 50 and len(out) < 1100:
                            out += f"{what.split(',')[0].strip()}: {tells} "
                    break
        except (OSError, ValueError, KeyError, IndexError) as e:
            log.info("Wikivoyage didn't answer: %s", e)
            return ""
        _cache[key] = " ".join(out.split())
    return _cache[key]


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
    from . import talkpages
    if talkpages.NAMES.search(said):                       # "tell me about Big Projects" is a page, not a town
        said = ""
    if said and said.lower() not in _NOT and said.split()[0].lower() not in _NOT:
        name, _, st = said.partition(",")
        return name.strip(), st.strip()
    there = bool(_THERE.search(q))
    here = nextload._city_at(game, v["x"], v["z"]) if _HERE.search(q) and not there and isinstance(v.get("x"), (int, float)) and isinstance(v.get("z"), (int, float)) else None
    name = here or (v.get("destination_city") if there else None)
    if name:
        return known.get(distance._fold(name), (name, ""))
    return before


def about(question, v=None, before=None, at=None, full=False):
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
    more = sights(p[0], city[0]) if full else ""
    known = places(p[0], city[0]) if full or _MORE.search(q) else ""
    here = ", the town the truck is in or nearest to right now" if _HERE.search(q) and not _THERE.search(q) else ", where the load is going" if _THERE.search(q) else ""
    return city, f"CITY FACTS about {p[0]}{here}, which is the city this question is about, from Wikipedia. Everything you say about this city must come from here:\n{digest(p[1], question, full)}" + (f"\n{known}" if known else "") + (f"\nMUSEUMS AND SIGHTS, from Wikivoyage: {more}" if more else ""), \
        {"name": p[0], "url": "https://en.wikipedia.org/wiki/" + urllib.parse.quote(p[0].replace(" ", "_"), safe=",")}
