"""Fleet Manager Pro — virtual trucking company manager for ATS / ETS2."""
import datetime as _dt
import os
import secrets
import sys
import time

from flask import Flask, request, g
from werkzeug.routing import IntegerConverter
from flask.sessions import SecureCookieSessionInterface


class _Sessions(SecureCookieSessionInterface):
    """Marks the session cookie Secure whenever the request arrived over HTTPS (LAN mode)."""

    def get_cookie_secure(self, app):
        return request.is_secure

APP_NAME = "Fleet Manager Pro"
COPYRIGHT = "© 2026 Jeff Poblocki. All rights reserved."
WEBSITE_URL = "http://fleetmanager.servehttp.com:8080/"   # the Fleet Manager Pro website: FAQ, guides, download
DISCORD_URL = "https://discord.gg/uZF8HbfyUD"   # the Fleet Manager Pro Discord: help, news and other players
# FROZEN: running as the buyer's Fleet Manager Pro.exe. Our .exe is built with Nuitka, which never sets sys.frozen
# and points sys.executable at a phantom python.exe (8.3 short path) in the .exe's folder - it marks compiled
# modules with __compiled__ instead. PyInstaller builds set sys.frozen.
_NUITKA = "__compiled__" in globals()
FROZEN = (_NUITKA or bool(getattr(sys, "frozen", False))
          or os.path.basename(sys.executable).lower() == "fleet manager pro.exe")
# ROOT: where the user's files live (data folder).  RES: where the program's own files are.
_HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))  # Nuitka: the .exe's folder (long path)
if FROZEN and not _NUITKA:
    RES = getattr(sys, "_MEIPASS", None) or os.path.dirname(os.path.abspath(sys.executable))
    ROOT = os.path.dirname(sys.executable)
else:
    RES = ROOT = _HERE
# how a driver starts the remote agent with this copy: the .exe, the no-exe buyer copy's .bat, or the source
if FROZEN:
    AGENT_CMD = '"Fleet Manager Pro.exe" agent'
elif not os.path.isfile(os.path.join(RES, "run.py")) and os.path.isfile(os.path.join(os.path.dirname(RES), "Driver Agent.bat")):
    AGENT_CMD = '"Driver Agent.bat"'
else:
    AGENT_CMD = "python run.py agent"
BUILT_VERSION = "1.3"          # used when the VERSION file is missing (e.g. lost when a copy was re-zipped)
try:
    with open(os.path.join(RES, "VERSION"), encoding="utf-8") as _f:
        VERSION = _f.read().strip() or BUILT_VERSION
except OSError:
    VERSION = BUILT_VERSION


class _RecordId(IntegerConverter):
    """Record numbers in addresses: anything SQLite can't hold doesn't exist, so it's a 404 rather than a crash."""
    def __init__(self, url_map, *args, **kw):
        kw.setdefault("max", 2 ** 63 - 1)
        super().__init__(url_map, *args, **kw)


def create_app(data_dir=None, start_telemetry=True, check_licence=True):
    """check_licence=True is the real program: background backups, online syncs and the updater start (the name
    is kept from when copies were licensed; tests pass False for their many throwaway apps)."""
    from . import db, auth, pages, api, licensing, compliance_views
    from .telemetry.service import HUB

    data_dir = data_dir or os.path.join(ROOT, "data")
    os.makedirs(data_dir, exist_ok=True)
    from . import logs, tracelog
    logs.setup(data_dir)
    tracelog.setup(data_dir)                # logs/debug.log: everything, for troubleshooting
    db.init(os.path.join(data_dir, "fleet.db"))
    from . import sessions as _sessions
    _sessions.init()
    from . import analysis as _analysis
    _analysis.init()                        # empty driving per truck (fuel and distance with no load)
    from . import whatsnew as _whatsnew
    _whatsnew.note_start()                  # just updated? each member sees What's new once
    emb = licensing.load_build()            # a built copy: pages compiled in, and its build tag (update channel)
    if check_licence:                       # the real program (the tests make many throwaway apps)
        tracelog.system_report(data_dir)
        tracelog.start_heartbeat()
        from . import insights
        insights.start_auto_backup()           # a daily copy of the company database in data/backups
        from . import recruit
        recruit.start()
        from . import buyout
        buyout.start()
        from . import global_board
        global_board.start()
        from . import updater
        updater.start()
        from . import servermsg
        servermsg.start()                       # messages from the makers, through the server
        from . import fleetplus
        fleetplus.start_weekly_recap()          # Settings > Discord: post the week in review every week

    app = Flask(__name__)
    from . import i18n
    i18n.install(app)                       # English, German, Polish, Spanish, French: per member, with a company default
    app.url_map.converters["int"] = _RecordId
    from . import howto
    howto.install(app)                      # the "How to use this page" panel at the top of each page
    if emb is not None:
        from jinja2 import DictLoader
        app.jinja_loader = DictLoader(getattr(emb, "TEMPLATES", {}))
    app.session_interface = _Sessions()
    key_file = os.path.join(data_dir, "secret.key")
    if not os.path.exists(key_file):
        with open(key_file, "w", encoding="utf-8") as f:
            f.write(secrets.token_hex(32))
    with open(key_file, encoding="utf-8") as f:
        app.secret_key = f.read().strip()
    app.config.update(SESSION_COOKIE_NAME="fmp_session", SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax",
                      PERMANENT_SESSION_LIFETIME=60 * 60 * 24 * 90,   # "Keep me signed in" (renewed on every visit)
                      MAX_CONTENT_LENGTH=2 * 1024 * 1024,
                      DATA_DIR=data_dir)

    app.register_blueprint(auth.bp)
    from . import recovery
    app.register_blueprint(recovery.bp)
    app.register_blueprint(pages.bp)
    app.register_blueprint(api.bp)
    app.register_blueprint(compliance_views.bp)
    from . import ops, leasing_views, trailer_leasing_views, cleanup, insights
    app.register_blueprint(ops.bp)
    app.register_blueprint(insights.bp)
    from . import network, tablet
    app.register_blueprint(tablet.bp)
    app.register_blueprint(network.bp)
    from . import fluids_views
    app.register_blueprint(fluids_views.bp)
    app.register_blueprint(cleanup.bp)
    from . import vtc_profile
    app.register_blueprint(vtc_profile.bp)
    app.register_blueprint(leasing_views.bp)
    app.register_blueprint(trailer_leasing_views.bp)
    from . import bank_views, cdl_views, reports, savemoney_views
    app.register_blueprint(bank_views.bp)
    app.register_blueprint(savemoney_views.bp)
    from . import insurance_views
    app.register_blueprint(insurance_views.bp)
    app.register_blueprint(reports.bp)
    app.register_blueprint(_sessions.bp)
    app.register_blueprint(cdl_views.bp)
    from . import nextload
    app.register_blueprint(nextload.bp)
    from . import settings_tools                     # Settings search, reset, export / import, change history
    app.register_blueprint(settings_tools.bp)
    from . import customers
    app.register_blueprint(customers.bp)
    from . import move
    app.register_blueprint(move.bp)
    from . import discord_bot, stream_chat
    app.register_blueprint(discord_bot.bp)
    from . import discord_login
    app.register_blueprint(discord_login.bp)
    app.register_blueprint(stream_chat.bp)
    from . import brokers, invoices, pwa, retirement
    app.register_blueprint(invoices.bp)
    from . import income
    app.register_blueprint(income.bp)
    from . import moneycal, moneypage
    app.register_blueprint(moneycal.bp)
    app.register_blueprint(moneypage.bp)
    from . import whatif
    app.register_blueprint(whatif.bp)
    app.register_blueprint(retirement.bp)
    app.register_blueprint(brokers.bp)
    from . import fuelcontracts, investments, marketing, perks, training, upgrades
    for m in (training, marketing, upgrades, fuelcontracts, perks, investments):
        app.register_blueprint(m.bp)
    app.register_blueprint(pwa.bp)
    from . import calfeed
    app.register_blueprint(calfeed.bp)
    from . import search
    app.register_blueprint(search.bp)
    from . import kudos, dotm, referral, profitshare, dividends, truckmarket, payraise, warranty, fuelalerts, reviews
    from . import trailermarket
    for m in (kudos, dotm, referral, profitshare, dividends, truckmarket, trailermarket, payraise, warranty, fuelalerts, reviews):
        app.register_blueprint(m.bp)
    app.jinja_env.globals.update(payraise=payraise, warranty=warranty, fuelalerts=fuelalerts, reviews=reviews)
    from . import cargoclaims, pto, expclaims, annualinsp, fuelbonus
    app.register_blueprint(expclaims.bp)
    app.jinja_env.globals.update(cargoclaims=cargoclaims, pto=pto, expclaims=expclaims, annualinsp=annualinsp,
                                 fuelbonus=fuelbonus)
    from . import polls, handbook, welcome, accidents
    for m in (polls, handbook, welcome, accidents):
        app.register_blueprint(m.bp)
    app.jinja_env.globals.update(polls=polls, handbook=handbook, welcome=welcome, accidents=accidents)
    from . import budget, seasons, trips, rivals, terminals, tenders, shop, weather, market, registration, emissions
    for m in (budget, seasons, trips, rivals, terminals, tenders, shop, weather, market, registration, emissions):
        app.register_blueprint(m.bp)
    app.jinja_env.globals.update(shop=shop, weather=weather, market=market, registration=registration)
    from . import distance
    app.register_blueprint(distance.bp)
    from . import house                     # a home of your own, from My Bank
    app.register_blueprint(house.bp)
    from . import medcard                   # medical cards: exams paid from My Bank
    app.register_blueprint(medcard.bp)
    from . import vacations                 # trips paid from My Bank
    app.register_blueprint(vacations.bp)
    from . import mygarage                  # hobby vehicles paid from My Bank
    app.register_blueprint(mygarage.bp)
    from . import sidebiz                   # side businesses bought from My Bank
    app.register_blueprint(sidebiz.bp)
    from . import creditcard                # a driver's own credit card
    app.register_blueprint(creditcard.bp)
    from . import nightschool               # courses that give a driver a lasting perk
    app.register_blueprint(nightschool.bp)
    from . import yearlytax                 # one income tax bill a year, and the calculator
    app.register_blueprint(yearlytax.bp)
    from . import family                    # a driver's pets, partner and kids
    app.register_blueprint(family.bp)
    from . import servermsg                 # messages from the makers of the program
    app.register_blueprint(servermsg.bp)
    from . import truckshow                 # the monthly truck show
    app.register_blueprint(truckshow.bp)
    from . import rivalshares               # shares in the rival companies, and hostile takeovers
    app.register_blueprint(rivalshares.bp)
    from . import rivalresearch             # paid reports on them, with an evaluation
    app.register_blueprint(rivalresearch.bp)
    from . import crew                      # computer-run drivers for the trucks nobody drives
    app.register_blueprint(crew.bp)
    from . import cargomarket               # cargo bought and sold by the company, and its storage
    from . import cargoroutes  # noqa: F401  # its best routes, on the same blueprint
    app.register_blueprint(cargomarket.bp)
    from . import linkup                    # what companies linked with a join code share
    app.register_blueprint(linkup.bp)
    from . import industries                # the company's own sites, which make cargo for it
    app.register_blueprint(industries.bp)
    from . import supplyruns                # cargo between the company's own cities
    app.register_blueprint(supplyruns.bp)
    from . import supplydeals               # customers that take cargo every week at a fixed price
    app.register_blueprint(supplydeals.bp)
    from . import bigprojects               # building projects, bid for against the rivals
    app.register_blueprint(bigprojects.bp)
    from . import worldevents               # hurricanes, strikes, shortages: news on the map
    app.register_blueprint(worldevents.bp)
    from . import joint                     # a project hauled together with linked companies
    app.register_blueprint(joint.bp)
    from . import bankruptcy                # a way back for a company far below zero
    app.register_blueprint(bankruptcy.bp)
    from . import scorecard, roadside, mergers, shares, newsletter  # 2.2.07
    for m in (scorecard, roadside, mergers, shares, newsletter):
        app.register_blueprint(m.bp)
    from . import buyout                    # 2.2.14: buy another player's company
    app.register_blueprint(buyout.bp)
    buyout.install(app)
    from . import relay, relay_views        # 2.2.16: drivers join with a code, through the server
    app.register_blueprint(relay_views.bp)
    relay.setup(app)
    from . import compliance_views
    from . import calview
    app.jinja_env.globals.update(game_calendar=compliance_views.game_calendar, schedule_calendar=calview.schedule)
    handbook.install(app)
    from . import milestones
    app.jinja_env.globals.update(kudos=kudos, dotm=dotm, referral=referral, milestones=milestones)
    from . import roles
    app.register_blueprint(roles.bp)
    from . import driver_views, drivers, maint_plans, maint_schedule, maint_views   # driver records; work orders, parts, downtime
    drivers.init()
    maint_schedule.init()
    maint_plans.init()
    from . import profitplan
    profitplan.init()
    app.register_blueprint(profitplan.bp)
    from . import careers
    careers.init()
    app.register_blueprint(careers.bp)
    app.jinja_env.globals.update(careers=careers)
    app.register_blueprint(driver_views.bp)
    app.register_blueprint(maint_views.bp)
    from . import talk_views             # ask out loud while driving, on this PC
    app.register_blueprint(talk_views.bp)
    roles.install(app)
    pwa.install()                       # notifications go to members' phones too
    auth.install(app)
    _filters(app)
    _logging_hooks(app)

    if check_licence:
        discord_bot.start(app)              # Settings > Integrations: the Owner's own bot answers slash commands
        stream_chat.start(app)              # ... and !load / !route / !eta in the Owner's Twitch and YouTube chat

    if start_telemetry:
        HUB.start_local()
    return app


def _logging_hooks(app):
    """Log every web request (except static files and the high-frequency telemetry feed) and any unhandled error."""
    from . import logs, tracelog

    @app.before_request
    def _log_start():
        g._log_t0 = time.time()

    @app.after_request
    def _log_access(resp):
        try:
            ep = request.endpoint or ""
            dt = (time.time() - getattr(g, "_log_t0", time.time())) * 1000
            u = None
            if ep not in ("static", "api.agent_frame"):
                from .auth import user as _user
                u = _user()
                logs.get("access").info("%s %s -> %s  %.0fms  user=%s ip=%s", request.method, request.path,
                                        resp.status_code, dt, (u["display_name"] if u else "-"), request.remote_addr)
            tracelog.request_line(request, resp, u, dt)
        except Exception:  # nosec B110  # logging must never break a response
            pass
        return resp

    @app.teardown_request
    def _log_error(exc):
        if exc is not None:
            try:
                from . import db
                db.conn().rollback()    # whatever the failed request had half-written is undone, and nothing stays locked
            except Exception:  # nosec B110  # the error itself is what matters, and it is logged below
                pass
            try:
                logs.get("error").error("unhandled error on %s %s", request.method, request.path, exc_info=exc)
            except Exception:  # nosec B110  # logging an error must never raise another
                pass


def _filters(app):
    from . import db, economy
    import functools
    from jinja2 import pass_context

    def _live(name):
        """Jinja works out a filter on a fixed value ({{ 1000000|dist }}, {{ 5000|money }}) once, when the template is
        compiled, and keeps that text for every viewer, so the first viewer's units, currency or time zone would stick.
        A filter that takes the context is always run at render time. The plain function stays callable from Python."""
        def register(f):
            @pass_context
            @functools.wraps(f)
            def run(_ctx, *a, **k):
                return f(*a, **k)
            app.add_template_filter(run, name)
            return f
        return register


    @_live("money")
    def money(v, decimals=0):
        v = float(v or 0)
        cur = db.setting("currency", "$")
        s = f"{abs(v):,.{decimals}f}"
        return f"-{cur}{s}" if v < 0 else f"{cur}{s}"

    from . import units as U

    @_live("dist")
    def dist(km, decimals=0, game=None):
        return U.dist(km, game, decimals)

    @_live("speed")
    def speed(kmh, game=None):
        return U.speed(kmh, game)

    @_live("mass")
    def mass(kg, game=None):
        return U.mass(kg, game)

    @_live("economy")
    def economy_f(l100, game=None, decimals=1):
        return U.economy(l100, game, decimals)

    app.jinja_env.globals["U"] = U           # U.rate_val(per_km), U.dist_unit(), U.price_val(per_litre) ...

    def ach_value(a, v):
        """An achievement number in the viewer's units: distance (mi / km), weight (lb / t), money or a count."""
        u = a.get("unit")
        if u == "dist":
            return dist(v)
        if u == "mass":
            return mass(v)
        if u == "money":
            return money(v)
        return f"{int(v or 0):,}"

    @_live("ach_desc")
    def ach_desc(a):
        return a["description"].replace("{need}", ach_value(a, a["need"]))

    @_live("ach_progress")
    def ach_progress(a):
        return f"{ach_value(a, a['current'])} / {ach_value(a, a['need'])}"

    @app.template_filter("note_items")
    def note_items(notes):
        from .whatsnew import items
        return items(notes)

    @_live("liquid")
    def liquid(litres, decimals=0, game=None):
        return U.vol(litres, game, decimals)

    @_live("dt")
    def dt(ts, fmt="%b %d, %Y %H:%M"):
        if not ts:
            return "—"
        return i18n.date_words(_dt.datetime.fromtimestamp(float(ts)).strftime(fmt))

    @_live("ago")
    def ago(ts):
        if not ts:
            return "never"
        s = time.time() - float(ts)
        if s < 0:
            s = -s
            for n, u in ((86400, "day"), (3600, "hour"), (60, "minute")):
                if s >= n:
                    k = int(s // n)
                    return f"in {k} {u}{'s' if k > 1 else ''}"
            return "in moments"
        for n, u in ((86400 * 30, "month"), (86400, "day"), (3600, "hour"), (60, "minute")):
            if s >= n:
                k = int(s // n)
                return f"{k} {u}{'s' if k > 1 else ''} ago"
        return "just now"

    @app.template_filter("pct")
    def pct(v, d=0):
        return f"{float(v or 0) * 100:.{d}f}%"

    @app.template_filter("gametime")
    def gametime(minutes):
        if minutes is None:
            return "—"
        m = int(minutes)
        dow = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"][(m // 1440) % 7]
        return f"{i18n.date_words(dow)} {(m % 1440) // 60:02d}:{m % 60:02d}"

    @app.template_filter("dur")
    def dur(sec):
        sec = int(sec or 0)
        h, m = sec // 3600, (sec % 3600) // 60
        return f"{h}h {m:02d}m" if h else f"{m}m {sec % 60:02d}s"

    def _theme_css():
        from . import theme
        return theme.from_settings(db.all_settings())   # plain text, still auto-escaped: only #rrggbb values ever get in

    def _offline_copy():
        from . import offcopy
        uid = auth.user()["id"]
        return {"pages": offcopy.pages(uid), "uid": uid, "game": offcopy.game()}

    @app.context_processor
    def globals_():
        from . import recruit, tlsfront, updater, whatsnew
        from .telemetry.service import HUB
        copy = _offline_copy() if request.environ.get("fmpro.copy") else None
        return {"OFFLINE_COPY": copy, "NEW_APPS": recruit.waiting(auth.user()), "APP_NAME": APP_NAME, "COPYRIGHT": COPYRIGHT, "DISCORD_URL": DISCORD_URL, "WEBSITE_URL": WEBSITE_URL, "STARTING_CAPITAL": db.STARTING_CAPITAL, "VERSION": VERSION, "progress": economy.progress,
                "lan_pin": tlsfront.fingerprint(app.config["DATA_DIR"]),
                "S": db.all_settings(), "now": time.time(), "AGENT_CMD": AGENT_CMD,
                "UPDATE": None if copy else updater.state(), "TRACKER": None if copy else HUB.tracker_problem(),
                "WHATS_NEW": [] if copy else whatsnew.for_user(auth.user()),
                "dvir_price": economy.dvir_repair_price, "THEME_CSS": _theme_css()}
