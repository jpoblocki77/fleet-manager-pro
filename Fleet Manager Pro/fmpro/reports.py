"""Reports: the monthly report (CSV and Excel), the printable monthly statement (print it or save it as a PDF), the
weekly digest with the records the week broke and the year in review (copy them, or post them to Discord; the digest
can also post itself every week, see fleetplus), budgets per expense category, a monthly profit goal and monthly
targets.

Months are calendar months on this PC's clock. "Profit" is the company account's income minus its expenses, leaving
out money that isn't earned or spent: starting capital and loans taken.
"""
import calendar
import csv
import datetime as dt
import io
import json
import time
import zipfile
from xml.sax.saxutils import escape  # nosec B406  # writes the Excel file's XML; nothing untrusted is parsed

from flask import Blueprint, Response, abort, flash, redirect, render_template, request, url_for

from . import db, economy, units
from .auth import login_required, user

bp = Blueprint("reports", __name__)
DAY = 86400
KM_PER_MI = units.KM_PER_MI
NOT_PROFIT = ("capital", "loan", "receivable", "share issue")                # money in that isn't earned
# ... and a bankruptcy's settlement and sale, which aren't trading
TRANSFERS = ("investment", "cargo stock", "rival shares", "reserve", "reserve cover", "bankruptcy settlement", "bankruptcy sale")          # company money moved to its own accounts and back
KM = "COALESCE(NULLIF(driven_km, 0), planned_km, 0)"
TRUCK_COSTS = ("repairs", "maintenance", "tyres")  # what your own trucks cost that a quick job's truck doesn't
TARGETS = (("target_loads", "Loads delivered", "at least"), ("target_dist", "Distance driven", "at least"),
           ("target_clean", "Damage-free loads", "at least"), ("target_fines", "Fines", "at most"))


# ------------------------------------------------------------------------------------------------ periods
def month_key(t=None):
    return time.strftime("%Y-%m", time.localtime(t or time.time()))


def month_bounds(key):
    """(start, end, label) of a calendar month 'YYYY-MM' on this PC's clock. ValueError when it isn't a month."""
    y, m = (int(x) for x in key.split("-"))
    if not (2000 <= y <= 2100 and 1 <= m <= 12):
        raise ValueError(key)
    start = dt.datetime(y, m, 1).timestamp()
    end = dt.datetime(y + (m == 12), m % 12 + 1, 1).timestamp()
    return start, end, f"{calendar.month_name[m]} {y}"


def prev_month(key):
    y, m = (int(x) for x in key.split("-"))
    return f"{y - (m == 1):04d}-{(m - 2) % 12 + 1:02d}"


def next_month(key):
    y, m = (int(x) for x in key.split("-"))
    return f"{y + (m == 12):04d}-{m % 12 + 1:02d}"


# ------------------------------------------------------------------------------------------------ numbers
def _units():
    """('mi', km per mile) or ('km', 1.0): the viewer's units, or the company's outside a request."""
    from . import units
    return units.per_unit()


def money_txt(v, decimals=0):
    cur = db.setting("currency", "$") or "$"
    sign = "-" if v < 0 else ""
    return f"{sign}{cur}{abs(v):,.{decimals}f}"


def ledger_totals(start, end):
    """Company income and expenses by category in [start, end)."""
    rows = db.q("SELECT category, SUM(amount) total, COUNT(*) n FROM ledger WHERE account='company' AND created_at>=? "
                "AND created_at<? GROUP BY category ORDER BY total DESC", (start, end))
    income = [r for r in rows if r["total"] > 0 and r["category"] not in NOT_PROFIT + TRANSFERS]
    expense = sorted([r for r in rows if r["total"] < 0 and r["category"] not in TRANSFERS], key=lambda r: r["total"])
    inc, exp = sum(r["total"] for r in income), -sum(r["total"] for r in expense)
    return {"income": income, "expense": expense, "income_total": round(inc, 2), "expense_total": round(exp, 2),
            "profit": round(inc - exp, 2)}


def job_totals(start, end):
    r = db.one(f"""SELECT COUNT(*) loads, COALESCE(SUM(revenue),0) revenue, COALESCE(SUM(profit),0) profit,
                   COALESCE(SUM({KM}),0) km, COALESCE(SUM(fuel_cost),0) fuel, COALESCE(SUM(fuel_used),0) litres,
                   COALESCE(SUM(tolls),0) tolls, COALESCE(SUM(fines),0) fines, COALESCE(AVG(cargo_damage),0) damage,
                   COALESCE(SUM(CASE WHEN COALESCE(cargo_damage,0) < 0.005 THEN 1 ELSE 0 END),0) clean,
                   COALESCE(SUM(CASE WHEN game_time_deadline IS NOT NULL AND game_time_end IS NOT NULL
                                     AND game_time_end <= game_time_deadline THEN 1 ELSE 0 END),0) on_time,
                   COALESCE(SUM(CASE WHEN game_time_deadline IS NOT NULL AND game_time_end IS NOT NULL THEN 1 ELSE 0 END),0) timed,
                   COALESCE(AVG(NULLIF(score,0)),0) score
                   FROM jobs WHERE status='delivered' AND COALESCE(finished_at, started_at)>=? AND COALESCE(finished_at, started_at)<?""",  # nosec B608  # fixed SQL fragment
               (start, end))
    return dict(r)


def market_split(start, end):
    """Own trucks and quick jobs apart: a quick job's truck is the game's, so it costs nothing to keep, and mixing the
    two makes your own trucks' profit per distance look worse (or better) than it is. Own trucks are also shown after
    the month's repairs, maintenance and tyres. None when the month had no quick jobs (then every load is your own)."""
    rows = {r["g"]: dict(r) for r in db.q(
        f"""SELECT CASE WHEN market='quick_job' THEN 'quick' ELSE 'own' END g, COUNT(*) loads,
            COALESCE(SUM(revenue),0) revenue, COALESCE(SUM(profit),0) profit, COALESCE(SUM({KM}),0) km
            FROM jobs WHERE status='delivered' AND COALESCE(finished_at, started_at)>=? AND COALESCE(finished_at, started_at)<?
            GROUP BY g""", (start, end))}  # nosec B608  # fixed SQL fragment
    if not rows.get("quick"):
        return None
    unit, per = _units()
    costs = -(db.val(f"SELECT COALESCE(SUM(amount),0) FROM ledger WHERE account='company' AND category IN "
                     f"({','.join('?' * len(TRUCK_COSTS))}) AND created_at>=? AND created_at<?",  # nosec B608  # fixed text; every value is a ? parameter
                     (*TRUCK_COSTS, start, end), 0) or 0)
    out = {"costs": round(costs, 2), "unit": unit}
    for g in ("own", "quick"):
        r = rows.get(g) or {"loads": 0, "revenue": 0.0, "profit": 0.0, "km": 0.0}
        dist = r["km"] / per
        r["dist"] = dist
        r["per"] = r["profit"] / dist if dist else 0.0
        r["rev_per"] = r["revenue"] / dist if dist else 0.0
        out[g] = r
    own = out["own"]
    own["after"] = round(own["profit"] - costs, 2)
    own["after_per"] = own["after"] / own["dist"] if own["dist"] else 0.0
    return out


def top(start, end, what, n=5):
    if what == "drivers":
        sql = ("SELECT u.display_name name, COUNT(*) loads, SUM(j.profit) profit, SUM(" + KM.replace("driven_km", "j.driven_km")
               .replace("planned_km", "j.planned_km") + ") km FROM jobs j JOIN users u ON u.id=j.user_id ")  # nosec B608  # fixed SQL fragments
        group = "u.id"
    elif what == "trucks":
        sql = ("SELECT t.brand || ' ' || t.model || CASE WHEN t.plate!='' THEN ' (' || t.plate || ')' ELSE '' END name, "
               "COUNT(*) loads, SUM(j.profit) profit, SUM(" + KM.replace("driven_km", "j.driven_km")
               .replace("planned_km", "j.planned_km") + ") km FROM jobs j JOIN trucks t ON t.id=j.truck_id ")  # nosec B608  # fixed SQL fragments
        group = "t.id"
    elif what == "cargo":
        sql = "SELECT j.cargo name, COUNT(*) loads, SUM(j.profit) profit, SUM(j.revenue) km FROM jobs j "
        group = "j.cargo"
    else:
        sql = ("SELECT j.source_city || ' → ' || j.destination_city name, COUNT(*) loads, SUM(j.profit) profit, "
               "SUM(j.revenue) km FROM jobs j ")
        group = "j.source_city, j.destination_city"
    return db.q(sql + "WHERE j.status='delivered' AND COALESCE(j.finished_at, j.started_at)>=? "  # nosec B608  # fixed SQL fragments
                "AND COALESCE(j.finished_at, j.started_at)<? AND COALESCE(" + group.split(",")[0] + ", '')!='' "
                f"GROUP BY {group} ORDER BY SUM(j.profit) DESC LIMIT ?", (start, end, n))


# ------------------------------------------------------------------------------------------------ budgets & targets
def budgets():
    """{category: monthly limit} (Settings on the Reports page)."""
    try:
        b = json.loads(db.setting("budgets", "") or "{}")
        return {str(k)[:40]: float(v) for k, v in b.items() if float(v) > 0} if isinstance(b, dict) else {}
    except (ValueError, TypeError):
        return {}


def goals():
    out = {"profit_goal": db.setting_f("profit_goal", 0)}
    for k, _l, _d in TARGETS:
        out[k] = db.setting_f(k, 0)
    return out


def budget_status(start, end, lt=None):
    lt = lt or ledger_totals(start, end)
    spent = {r["category"]: -r["total"] for r in lt["expense"]}
    out = []
    for cat, limit in sorted(budgets().items()):
        s = round(spent.get(cat, 0.0), 2)
        out.append({"category": cat, "limit": limit, "spent": s, "pct": s / limit * 100 if limit else 0,
                    "over": s > limit, "left": round(limit - s, 2)})
    return out


def target_status(start, end, jt=None, lt=None):
    jt = jt or job_totals(start, end)
    lt = lt or ledger_totals(start, end)
    unit, per = _units()
    g = goals()
    have = {"target_loads": jt["loads"], "target_dist": jt["km"] / per, "target_clean": jt["clean"],
            "target_fines": jt["fines"]}
    out = []
    if g["profit_goal"] > 0:
        out.append({"key": "profit_goal", "label": "Profit", "goal": g["profit_goal"], "have": lt["profit"],
                    "kind": "at least", "money": True})
    for k, label, kind in TARGETS:
        if g[k] > 0:
            out.append({"key": k, "label": label + (f" ({unit})" if k == "target_dist" else ""), "goal": g[k],
                        "have": have[k], "kind": kind, "money": k == "target_fines"})
    for t in out:
        t["met"] = t["have"] >= t["goal"] if t["kind"] == "at least" else t["have"] <= t["goal"]
        t["pct"] = max(0.0, min(100.0, (t["have"] / t["goal"] * 100) if t["goal"] else 0))
    return out


def month_progress(key=None):
    """How far through the month we are (0..1): to say whether a target is on pace."""
    start, end, _l = month_bounds(key or month_key())
    return max(0.0, min(1.0, (time.time() - start) / (end - start)))


# ------------------------------------------------------------------------------------------------ the monthly report
def month_report(key):
    start, end, label = month_bounds(key)
    lt, jt = ledger_totals(start, end), job_totals(start, end)
    ps, pe, plabel = month_bounds(prev_month(key))
    plt, pjt = ledger_totals(ps, pe), job_totals(ps, pe)
    unit, per = _units()
    from . import crewreport
    return {"key": key, "label": label, "start": start, "end": end, "lt": lt, "jt": jt, "unit": unit,
            "dist": jt["km"] / per, "prev": {"label": plabel, "lt": plt, "jt": pjt, "dist": pjt["km"] / per},
            "drivers": top(start, end, "drivers"), "trucks": top(start, end, "trucks"), "cargo": top(start, end, "cargo"),
            "lanes": top(start, end, "lanes"), "budgets": budget_status(start, end, lt),
            "targets": target_status(start, end, jt, lt), "current": key == month_key(),
            "split": market_split(start, end), "crew": crewreport.total(start, end)}


def _rows(key):
    """The report as sheets: [(name, [header] + rows)]."""
    r = month_report(key)
    lt, jt, unit = r["lt"], r["jt"], r["unit"]
    summary = [["Fleet Manager Pro monthly report", r["label"]], ["Company", db.setting("company_name", "") or ""], [],
               ["Income", lt["income_total"]], ["Expenses", lt["expense_total"]], ["Profit", lt["profit"]], [],
               ["Loads delivered", jt["loads"]], [f"Distance ({unit})", round(r["dist"], 1)],
               ["Freight revenue", round(jt["revenue"], 2)], ["Fuel", round(jt["fuel"], 2)], ["Tolls", round(jt["tolls"], 2)],
               ["Fines", round(jt["fines"], 2)], ["Damage-free loads", jt["clean"]],
               ["On time", f"{jt['on_time']}/{jt['timed']}" if jt["timed"] else "-"], [], ["Income by category", ""]]
    if r["split"]:
        sp = r["split"]
        split = [[], ["Own trucks and quick jobs", "Loads", f"Distance ({unit})", "Profit", f"Profit per {unit}"],
                    ["Own trucks", sp["own"]["loads"], round(sp["own"]["dist"], 1), round(sp["own"]["profit"], 2), round(sp["own"]["per"], 2)],
                    ["Own trucks after repairs and maintenance", sp["own"]["loads"], round(sp["own"]["dist"], 1),
                     round(sp["own"]["after"], 2), round(sp["own"]["after_per"], 2)],
                    ["Quick jobs (the game's trucks)", sp["quick"]["loads"], round(sp["quick"]["dist"], 1),
                     round(sp["quick"]["profit"], 2), round(sp["quick"]["per"], 2)]]
        summary = summary[:-2] + split + summary[-2:]           # before the income by category
    if r["crew"]:
        c = r["crew"]
        summary = summary[:-2] + [[], ["Crew (not in the loads above)", ""], ["Crew loads", c["loads"]], ["Paid", c["pay"]], ["Fuel", c["fuel"]], ["Repairs and fines", c["trouble"]],
                                  ["Wages for these days", c["wage"]], ["Left over", c["net"]]] + summary[-2:]
    summary += [[x["category"], round(x["total"], 2)] for x in lt["income"]]
    summary += [[], ["Expenses by category", ""]] + [[x["category"], round(-x["total"], 2)] for x in lt["expense"]]
    if r["budgets"]:
        summary += [[], ["Budget", "Limit", "Spent", "Left"]] + [[b["category"], b["limit"], b["spent"], b["left"]]
                                                                 for b in r["budgets"]]
    if r["targets"]:
        summary += [[], ["Target", "Goal", "Result", "Met"]] + [[t["label"], t["goal"], round(t["have"], 2),
                                                                 "yes" if t["met"] else "no"] for t in r["targets"]]
    ledger = [["Date", "Category", "Description", "Amount", "Job"]] + [
        [time.strftime("%Y-%m-%d %H:%M", time.localtime(x["created_at"])), x["category"], x["description"] or "",
         round(x["amount"], 2), x["job_id"] or ""]
        for x in db.q("SELECT * FROM ledger WHERE account='company' AND created_at>=? AND created_at<? ORDER BY created_at, id",
                      (r["start"], r["end"]))]
    per = KM_PER_MI if unit == "mi" else 1.0
    jobs = [["Delivered", "Driver", "From", "To", "Cargo", f"Distance ({unit})", "Revenue", "Fuel", "Tolls", "Fines",
             "Profit", "Damage %", "Score"]] + [
        [time.strftime("%Y-%m-%d %H:%M", time.localtime(j["t"])), j["driver"] or "", j["source_city"] or "",
         j["destination_city"] or "", j["cargo"] or "", round((j["km"] or 0) / per, 1), round(j["revenue"] or 0, 2),
         round(j["fuel_cost"] or 0, 2), round(j["tolls"] or 0, 2), round(j["fines"] or 0, 2), round(j["profit"] or 0, 2),
         round((j["cargo_damage"] or 0) * 100, 1), j["score"] or 0]
        for j in db.q(f"""SELECT j.*, COALESCE(j.finished_at, j.started_at) t, {KM.replace('driven_km', 'j.driven_km').replace('planned_km', 'j.planned_km')} km,
                          u.display_name driver FROM jobs j LEFT JOIN users u ON u.id=j.user_id WHERE j.status='delivered'
                          AND COALESCE(j.finished_at, j.started_at)>=? AND COALESCE(j.finished_at, j.started_at)<? ORDER BY t""",  # nosec B608
                      (r["start"], r["end"]))]
    crew = [("Crew", [["Driver", "Loads", f"Distance ({unit})", "Paid", "Fuel", "Repairs and fines", "Wages", "Left over"]] + [
        [d["name"], d["loads"], round(d["km"] / per, 1), round(d["pay"], 2), round(d["fuel"], 2), round(d["trouble"], 2), round(d["wage"], 2), d["net"]] for d in r["crew"]["drivers"]])] if r["crew"] else []
    return [("Summary", summary), ("Ledger", ledger), ("Jobs", jobs)] + crew


def to_csv(key):
    out = io.StringIO()
    w = csv.writer(out)
    for i, (name, rows) in enumerate(_rows(key)):
        if i:
            w.writerow([])
        w.writerow([f"## {name}"])
        for row in rows:
            w.writerow([_cell_safe(c) for c in row])
    return "﻿" + out.getvalue()           # Excel reads the BOM as UTF-8


def _cell_safe(v):
    """Text that a spreadsheet would run as a formula is made plain (=, +, -, @ at the start)."""
    if isinstance(v, str) and v[:1] in ("=", "+", "-", "@") and not _is_number(v):
        return "'" + v
    return v


def _is_number(s):
    try:
        float(s)
        return True
    except ValueError:
        return False


def _col(i):
    s = ""
    i += 1
    while i:
        i, r = divmod(i - 1, 26)
        s = chr(65 + r) + s
    return s


def to_xlsx(key):
    """A real .xlsx (Office Open XML) with one sheet per part of the report. Text cells are inline strings, so
    nothing in them is ever run as a formula."""
    sheets = _rows(key)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml",
                   '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                   '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
                   '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
                   '<Default Extension="xml" ContentType="application/xml"/>'
                   '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
                   '<Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>'
                   + "".join(f'<Override PartName="/xl/worksheets/sheet{i + 1}.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
                             for i in range(len(sheets))) + "</Types>")
        z.writestr("_rels/.rels",
                   '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                   '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                   '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>'
                   "</Relationships>")
        z.writestr("xl/workbook.xml",
                   '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                   '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
                   'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheets>'
                   + "".join(f'<sheet name="{escape(n)}" sheetId="{i + 1}" r:id="rId{i + 1}"/>' for i, (n, _r) in enumerate(sheets))
                   + "</sheets></workbook>")
        z.writestr("xl/_rels/workbook.xml.rels",
                   '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                   '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                   + "".join(f'<Relationship Id="rId{i + 1}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet{i + 1}.xml"/>'
                             for i in range(len(sheets)))
                   + f'<Relationship Id="rId{len(sheets) + 1}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>'
                   "</Relationships>")
        z.writestr("xl/styles.xml",
                   '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                   '<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
                   '<fonts count="2"><font><sz val="11"/><name val="Calibri"/></font><font><b/><sz val="11"/><name val="Calibri"/></font></fonts>'
                   '<fills count="2"><fill><patternFill patternType="none"/></fill><fill><patternFill patternType="gray125"/></fill></fills>'
                   '<borders count="1"><border><left/><right/><top/><bottom/><diagonal/></border></borders>'
                   '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>'
                   '<cellXfs count="3"><xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/>'
                   '<xf numFmtId="0" fontId="1" fillId="0" borderId="0" xfId="0" applyFont="1"/>'
                   '<xf numFmtId="4" fontId="0" fillId="0" borderId="0" xfId="0" applyNumberFormat="1"/></cellXfs>'
                   "</styleSheet>")
        for i, (_n, rows) in enumerate(sheets):
            xml = ['<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                   '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData>']
            for r, row in enumerate(rows):
                cells = []
                for c, v in enumerate(row):
                    ref = f"{_col(c)}{r + 1}"
                    if isinstance(v, bool) or v is None or v == "":
                        continue
                    if isinstance(v, (int, float)):
                        style = ' s="2"' if isinstance(v, float) else ""
                        cells.append(f'<c r="{ref}"{style}><v>{v}</v></c>')
                    else:
                        bold = ' s="1"' if r == 0 or (c == 0 and len(row) <= 2 and not any(isinstance(x, (int, float)) for x in row[1:])) else ""
                        cells.append(f'<c r="{ref}" t="inlineStr"{bold}><is><t xml:space="preserve">{escape(str(v))}</t></is></c>')
                xml.append(f'<row r="{r + 1}">{"".join(cells)}</row>')
            xml.append("</sheetData></worksheet>")
            z.writestr(f"xl/worksheets/sheet{i + 1}.xml", "".join(xml))
    return buf.getvalue()


# ------------------------------------------------------------------------------------------------ digest & year in review
def digest(days=7, now=None):
    """The last week in a few lines (Discord friendly)."""
    end = now or time.time()
    start = end - days * DAY
    lt, jt = ledger_totals(start, end), job_totals(start, end)
    unit, per = _units()
    name = db.setting("company_name", "") or "The company"
    lines = [f"**{name}: the week in review** ({time.strftime('%b %d', time.localtime(start))} – "
             f"{time.strftime('%b %d', time.localtime(end))})"]
    if not jt["loads"] and not lt["income"] and not lt["expense"]:
        return lines[0] + "\nA quiet week: no loads delivered."
    lines.append(f"🚚 {jt['loads']} load{'s' if jt['loads'] != 1 else ''} delivered · {jt['km'] / per:,.0f} {unit}")
    lines.append(f"💰 Income {money_txt(lt['income_total'])} · expenses {money_txt(lt['expense_total'])} · "
                 f"profit **{money_txt(lt['profit'])}**")
    if jt["loads"]:
        lines.append(f"📦 {jt['clean']} of {jt['loads']} damage-free" + (f" · {jt['on_time']}/{jt['timed']} on time" if jt["timed"] else ""))
    best = top(start, end, "drivers", 1)
    if best and best[0]["profit"]:
        lines.append(f"🏆 Driver of the week: {best[0]['name']} ({best[0]['loads']} loads, {money_txt(best[0]['profit'])} profit)")
    lane = top(start, end, "lanes", 1)
    if lane and lane[0]["profit"]:
        lines.append(f"🛣️ Best lane: {lane[0]['name']} ({money_txt(lane[0]['profit'])})")
    from . import crewreport
    crew = crewreport.total(start, end, end)
    if crew:
        lines.append(f"👷 Crew: {crew['loads']} load{'s' if crew['loads'] != 1 else ''} more, {money_txt(crew['net'])} after fuel, trouble and wages")
    if jt["fines"]:
        lines.append(f"🚔 Fines: {money_txt(jt['fines'])}")
    lines += records(start, end)
    return "\n".join(lines)


def records(start, end, weeks=52):
    """Lines for what the week [start, end) did better than every one of the weeks before it (up to a year back,
    counting only weeks with loads), and its longest load."""
    unit, per = _units()
    this = job_totals(start, end)
    this_profit = ledger_totals(start, end)["profit"]
    past = []
    for k in range(1, weeks + 1):
        s_, e_ = start - k * 7 * DAY, end - k * 7 * DAY
        jt = job_totals(s_, e_)
        if jt["loads"]:
            past.append((jt, ledger_totals(s_, e_)["profit"]))
    out = []
    if past and this["loads"]:
        if this_profit > 0 and this_profit > max(p for _j, p in past):
            out.append(f"🎉 Record week for profit ({money_txt(this_profit)})")
        if this["loads"] > max(j["loads"] for j, _p in past):
            out.append(f"🎉 Record week for loads ({this['loads']})")
        if this["km"] > max(j["km"] for j, _p in past):
            out.append(f"🎉 Record week for distance ({this['km'] / per:,.0f} {unit})")
    far = db.one(f"""SELECT source_city a, destination_city b, cargo, {KM} km FROM jobs WHERE status='delivered'
                     AND COALESCE(finished_at, started_at)>=? AND COALESCE(finished_at, started_at)<? ORDER BY km DESC LIMIT 1""",  # nosec B608
                 (start, end))
    if far and far["km"]:
        out.append(f"📏 Longest load: {far['a']} → {far['b']}, {far['km'] / per:,.0f} {unit} ({far['cargo']})")
    return out


def year_review(year):
    start, end = dt.datetime(year, 1, 1).timestamp(), dt.datetime(year + 1, 1, 1).timestamp()
    lt, jt = ledger_totals(start, end), job_totals(start, end)
    unit, per = _units()
    months = []
    for m in range(1, 13):
        s, e, label = month_bounds(f"{year:04d}-{m:02d}")
        mlt = ledger_totals(s, e)
        months.append({"label": label.split()[0][:3], "profit": mlt["profit"], "loads": job_totals(s, e)["loads"]})
    best_m = max(months, key=lambda x: x["profit"]) if any(x["loads"] or x["profit"] for x in months) else None
    r = {"year": year, "lt": lt, "jt": jt, "unit": unit, "dist": jt["km"] / per, "months": months, "best_month": best_m,
         "drivers": top(start, end, "drivers", 3), "cargo": top(start, end, "cargo", 3), "lanes": top(start, end, "lanes", 3),
         "trucks": top(start, end, "trucks", 3)}
    name = db.setting("company_name", "") or "The company"
    lines = [f"**{name}: {year} in review**"]
    if not jt["loads"] and not lt["income"]:
        lines.append("No loads delivered this year yet.")
    else:
        lines.append(f"🚚 {jt['loads']:,} loads · {r['dist']:,.0f} {unit} driven")
        lines.append(f"💰 Income {money_txt(lt['income_total'])} · expenses {money_txt(lt['expense_total'])} · profit **{money_txt(lt['profit'])}**")
        if best_m and best_m["profit"]:
            lines.append(f"📈 Best month: {best_m['label']} ({money_txt(best_m['profit'])} profit)")
        if r["drivers"]:
            lines.append("🏆 Top drivers: " + ", ".join(f"{d['name']} ({money_txt(d['profit'] or 0)})" for d in r["drivers"]))
        if r["cargo"]:
            lines.append("📦 Top cargo: " + ", ".join(c["name"] for c in r["cargo"]))
        if r["lanes"]:
            lines.append(f"🛣️ Best lane: {r['lanes'][0]['name']}")
        lines.append(f"✨ {jt['clean']:,} damage-free loads" + (f", {jt['on_time']:,} of {jt['timed']:,} on time" if jt["timed"] else ""))
    r["text"] = "\n".join(lines)
    return r


def _change(now, before):
    """Percent up or down on the year before (None when there's nothing to compare with)."""
    if not before:
        return None
    return round((now - before) / abs(before) * 100)


def report_years():
    """The years the company has loads or money in, newest first (always this year too)."""
    ys = {r["y"] for r in db.q("""SELECT DISTINCT CAST(strftime('%Y', COALESCE(finished_at, started_at), 'unixepoch', 'localtime') AS INTEGER) y
                                  FROM jobs WHERE status='delivered' UNION
                                  SELECT DISTINCT CAST(strftime('%Y', created_at, 'unixepoch', 'localtime') AS INTEGER) y
                                  FROM ledger WHERE account='company'""") if r["y"]}
    ys.add(dt.date.today().year)
    return sorted((y for y in ys if 2000 <= y <= 2100), reverse=True)


def year_report(year):
    """The whole year on one printable page: its totals against the year before, month by month, the drivers, trucks,
    cargo and lanes that made it, its records, the fleet and the people it added."""
    r = year_review(year)
    start, end = dt.datetime(year, 1, 1).timestamp(), dt.datetime(year + 1, 1, 1).timestamp()
    now = time.time()
    r["current"] = start <= now < end
    r["future"] = now < start
    pstart = dt.datetime(year - 1, 1, 1).timestamp()
    pend = min(start, pstart + (now - start)) if r["current"] else start     # this year so far: the same part of last year
    plt, pjt = ledger_totals(pstart, pend), job_totals(pstart, pend)
    jt, lt = r["jt"], r["lt"]
    r["vs"] = {"loads": _change(jt["loads"], pjt["loads"]), "km": _change(jt["km"], pjt["km"]),
               "income": _change(lt["income_total"], plt["income_total"]), "profit": _change(lt["profit"], plt["profit"])}
    r["prev_had"] = bool(pjt["loads"] or plt["income"])
    r["clean_pct"] = round(jt["clean"] / jt["loads"] * 100) if jt["loads"] else None
    r["on_time_pct"] = round(jt["on_time"] / jt["timed"] * 100) if jt["timed"] else None

    months = []
    for m in range(1, 13):
        s, e, label = month_bounds(f"{year:04d}-{m:02d}")
        mj, ml = job_totals(s, e), ledger_totals(s, e)
        months.append({"key": f"{year:04d}-{m:02d}", "name": calendar.month_name[m], "short": calendar.month_abbr[m],
                       "loads": mj["loads"], "km": mj["km"], "income": ml["income_total"], "expenses": ml["expense_total"],
                       "profit": ml["profit"], "future": s > now})
    r["month_rows"] = months
    busy = [m for m in months if m["loads"]]
    r["busiest"] = max(busy, key=lambda m: m["loads"]) if busy else None
    r["best"] = max(months, key=lambda m: m["profit"]) if any(m["profit"] for m in months) else None
    r["top_month"] = max([abs(m["profit"]) for m in months] + [1])
    r["top_loads"] = max([m["loads"] for m in months] + [1])

    r["drivers"] = top(start, end, "drivers", 10)
    r["trucks"] = top(start, end, "trucks", 5)
    r["cargo"] = top(start, end, "cargo", 5)
    r["lanes"] = top(start, end, "lanes", 5)
    where = "status='delivered' AND COALESCE(finished_at, started_at)>=? AND COALESCE(finished_at, started_at)<?"
    r["cities"] = db.q(f"""SELECT destination_city name, COUNT(*) n FROM jobs WHERE {where} AND COALESCE(destination_city,'')!=''
                           GROUP BY destination_city ORDER BY n DESC, name LIMIT 5""", (start, end))  # nosec B608  # fixed SQL
    r["city_count"] = db.val(f"""SELECT COUNT(DISTINCT city) FROM (SELECT source_city city FROM jobs WHERE {where}
                                 UNION SELECT destination_city FROM jobs WHERE {where}) WHERE COALESCE(city,'')!=''""",  # nosec B608
                             (start, end, start, end), 0)
    r["games"] = db.q(f"""SELECT game, COUNT(*) loads, COALESCE(SUM({KM}),0) km, COALESCE(SUM(profit),0) profit
                          FROM jobs WHERE {where} GROUP BY game ORDER BY loads DESC""", (start, end))  # nosec B608
    r["xp"] = db.val(f"SELECT COALESCE(SUM(xp),0) FROM jobs WHERE {where}", (start, end), 0)  # nosec B608

    rec = {}
    for k, order in (("longest", KM), ("richest", "profit"), ("heaviest", "cargo_mass")):
        row = db.one(f"""SELECT j.source_city a, j.destination_city b, j.cargo, {KM} km, j.profit, j.cargo_mass mass, j.id,
                         u.display_name who, COALESCE(j.finished_at, j.started_at) t FROM jobs j LEFT JOIN users u ON u.id=j.user_id
                         WHERE j.status='delivered' AND COALESCE(j.finished_at, j.started_at)>=? AND COALESCE(j.finished_at, j.started_at)<?
                         ORDER BY {order} DESC LIMIT 1""", (start, end))  # nosec B608  # fixed SQL; values are ? parameters
        if row and (row["km"] if k == "longest" else row["profit"] if k == "richest" else row["mass"]):
            rec[k] = dict(row)
    best_week = None
    w = start
    while w < min(end, now):
        p = ledger_totals(w, w + 7 * DAY)["profit"]
        if p > 0 and (best_week is None or p > best_week["profit"]):
            best_week = {"start": w, "profit": p}
        w += 7 * DAY
    rec["week"] = best_week
    r["records"] = rec

    r["trucks_added"] = db.q("SELECT brand, model, plate, purchase_price FROM trucks WHERE created_at>=? AND created_at<? "
                             "ORDER BY created_at", (start, end))
    r["trailers_added"] = db.val("SELECT COUNT(*) FROM trailers WHERE created_at>=? AND created_at<?", (start, end), 0)
    r["fleet_now"] = db.val("SELECT COUNT(*) FROM trucks WHERE status NOT IN ('sold','returned')", (), 0)
    r["joined"] = db.q("SELECT display_name, role FROM users WHERE created_at>=? AND created_at<? AND status!='removed' "
                       "ORDER BY created_at", (start, end))
    r["members_now"] = db.val("SELECT COUNT(*) FROM users WHERE status NOT IN ('removed')", (), 0)
    r["achievements"] = db.val("SELECT COUNT(*) FROM user_achievements WHERE earned_at>=? AND earned_at<?", (start, end), 0)
    r["events"] = db.one("""SELECT COUNT(*) n, COALESCE((SELECT COUNT(*) FROM event_rsvps v JOIN events e2 ON e2.id=v.event_id
                            WHERE v.attended=1 AND e2.status='completed' AND e2.start_at>=? AND e2.start_at<?), 0) went
                            FROM events WHERE status='completed' AND start_at>=? AND start_at<?""", (start, end, start, end))

    bal = lambda t: round(db.val("SELECT COALESCE(SUM(amount),0) FROM ledger WHERE account='company' AND created_at<?",  # noqa: E731
                                 (t,), 0) or 0, 2)
    r["opening"], r["closing"] = bal(start), bal(min(end, now + 1))
    r["company"] = db.setting("company_name", "") or "Fleet Manager Pro"
    r["tag"] = db.setting("company_tag", "") or ""
    r["made"] = now
    return r


# ------------------------------------------------------------------------------------------------ pages
def _key_arg():
    key = request.args.get("month", "") or month_key()
    try:
        month_bounds(key)
    except (ValueError, TypeError):
        abort(404)
    return key


@bp.route("/reports")
@login_required
def page():
    key = _key_arg()
    r = month_report(key)
    year = int(request.args.get("year", "") or key[:4]) if (request.args.get("year", "") or key[:4]).isdecimal() else int(key[:4])
    year = max(2000, min(2100, year))
    cats = [x["category"] for x in db.q("SELECT DISTINCT category FROM ledger WHERE account='company' AND amount<0 ORDER BY category")]
    return render_template("reports.html", r=r, prev=prev_month(key), nxt=next_month(key) if key < month_key() else None,
                           digest=digest(), review=year_review(year), budgets=budgets(), goals=goals(), cats=cats,
                           pace=month_progress(key) if r["current"] else 1.0,
                           discord=bool((db.setting("discord_webhook", "") or "").startswith("https://")))


def statement(key):
    """The month on one printable page: income and expenses by category, the cash position, loans, loads."""
    r = month_report(key)
    start, end = r["start"], r["end"]
    bal = lambda t: round(db.val("SELECT COALESCE(SUM(amount),0) FROM ledger WHERE account='company' AND created_at<?",  # noqa: E731
                                 (t,), 0) or 0, 2)
    r["opening"], r["closing"] = bal(start), bal(min(end, time.time() + 1))
    r["loans"] = db.q("""SELECT lender, principal, balance, installment, payments_made, weeks, status FROM loans
                         WHERE created_at < ? AND (status='active' OR created_at >= ?) ORDER BY created_at""", (end, start))
    r["owed"] = round(sum(x["balance"] or 0 for x in r["loans"] if x["status"] == "active"), 2)
    r["company"] = db.setting("company_name", "") or "Fleet Manager Pro"
    r["tag"] = db.setting("company_tag", "") or ""
    r["made"] = time.time()
    return r


@bp.route("/reports/<key>/statement")
@login_required(role="admin")
def statement_page(key):
    try:
        month_bounds(key)
    except (ValueError, TypeError):
        abort(404)
    return render_template("statement.html", r=statement(key))


@bp.route("/reports/year/<int:year>")
@login_required
def year_page(year):
    if not 2000 <= year <= 2100:
        abort(404)
    return render_template("year_review.html", r=year_report(year), years=report_years(),
                           discord=bool((db.setting("discord_webhook", "") or "").startswith("https://")))


@bp.route("/reports/<key>.csv")
@login_required
def csv_file(key):
    try:
        month_bounds(key)
    except (ValueError, TypeError):
        abort(404)
    resp = Response(to_csv(key), mimetype="text/csv; charset=utf-8")
    resp.headers["Content-Disposition"] = f'attachment; filename="Fleet Manager Pro report {key}.csv"'
    return resp


@bp.route("/reports/<key>.xlsx")
@login_required
def xlsx_file(key):
    try:
        month_bounds(key)
    except (ValueError, TypeError):
        abort(404)
    resp = Response(to_xlsx(key), mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    resp.headers["Content-Disposition"] = f'attachment; filename="Fleet Manager Pro report {key}.xlsx"'
    return resp


@bp.route("/reports/post", methods=["POST"])
@login_required(role="admin")
def post_discord():
    what = request.form.get("what", "")
    if what == "digest":
        text = digest()
    elif what == "year" and request.form.get("year", "").isdecimal():
        text = year_review(max(2000, min(2100, int(request.form["year"][:4]))))["text"]
    else:
        abort(400)
    if not (db.setting("discord_webhook", "") or "").startswith("https://"):
        flash("Set a Discord webhook in Settings > Discord first.", "error")
    else:
        economy.webhook("report", text)
        db.audit(user()["id"], "report posted", what)
        flash("Posted to Discord.", "success")
    if what == "year" and request.form.get("back") == "report":
        return redirect(url_for("reports.year_page", year=int(request.form["year"][:4])))
    return redirect(url_for("reports.page") + ("#year" if what == "year" else "#digest"))


@bp.route("/reports/goals", methods=["POST"])
@login_required(role="admin")
def save_goals():
    f = request.form
    b = {}
    for cat, lim in zip(f.getlist("budget_cat"), f.getlist("budget_limit")):
        cat = (cat or "").strip().lower()[:40]
        try:
            lim = round(float(lim or 0), 2)
        except ValueError:
            continue
        if cat and 0 < lim < 1e12:
            b[cat] = lim
    db.set_setting("budgets", json.dumps(b))
    for k in ("profit_goal",) + tuple(t[0] for t in TARGETS):
        try:
            v = max(0.0, min(1e12, float(f.get(k, "") or 0)))
        except ValueError:
            v = 0.0
        db.set_setting(k, str(round(v, 2)))
    db.audit(user()["id"], "goals", json.dumps(b)[:200])
    flash("Budgets and targets saved.", "success")
    return redirect(url_for("reports.page") + "#goals")

