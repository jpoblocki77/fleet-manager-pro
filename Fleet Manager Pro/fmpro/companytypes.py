"""What kind of place each company depot is: warehouse, store, factory, farm, quarry ...

The game has no such field. In ATS a company's id says it ("wal_mkt" = a store, "nmq_min_qry" = a quarry), and so does
the yard layout its depot uses in a city ("d_gen_whs" in def/company/<company>/editor/<city>.sii), so:
  1. the owner's own correction, when there is one (company_types);
  2. the company's id (ETS2 ids are only names, so those are listed by hand below, from what each company ships and takes in);
  3. the yard layout, which the map-mod scan (mapmods.py) reads for companies whose id says nothing;
  4. a word in the company's name ("SuperMercado Soriana", "Regan National Airport").
A place none of these can tell is "other".
"""
import functools
import re
import time
import unicodedata

from . import db

SCHEMA = """
CREATE TABLE IF NOT EXISTS company_types (
    game TEXT NOT NULL, company_id TEXT NOT NULL, city_id TEXT NOT NULL DEFAULT '',
    kind TEXT NOT NULL, set_by INTEGER, set_at REAL,
    PRIMARY KEY (game, company_id, city_id)
);
"""
# the order is the number the pages use
KINDS = ("warehouse", "store", "factory", "storage", "dealer", "gas", "service", "yard", "farm", "sawmill", "logging",
         "quarry", "scrap", "rail", "port", "airport", "site", "power", "oil", "other")
LABELS = ("Warehouse", "Store", "Factory", "Storage depot", "Dealer", "Gas station", "Service shop", "Garage or yard", "Farm",
          "Sawmill", "Logging site", "Quarry or mine", "Scrap or waste yard", "Rail yard", "Seaport", "Airport",
          "Construction site", "Power site", "Oil field or refinery", "Other")

# the last part of an id or layout that is one of these says what the place is
_WORDS = {
    "warehouse": "whs warehouse bodega almacen", "store": "mkt market store supermarket mall",
    "factory": "pln plnt plant plants sml shp print factory works fabrica", "storage": "str storage silo",
    "dealer": "dlr deal dealer", "gas": "gst gas", "service": "svc service", "yard": "grg garage yard",
    "farm": "farm frm auc ranch wine", "sawmill": "saw sawmill", "logging": "hrv logging", "quarry": "qry quarry mine mina",
    "scrap": "scr scrap", "rail": "train rail", "port": "port mar marina", "airport": "aport airport",
    "site": "sit site hom", "oil": "well ref refinery",
}
_BY_WORD = {w: k for k, words in _WORDS.items() for w in words.split()}
# (branch, last part) that means something else than the last part alone
_BRANCH = {("wst", "whs"): "scrap", ("oil", "sit"): "oil", ("oil", "site"): "oil", ("road", "wrk"): "site", ("rd", "wrk"): "site",
           ("met", "wrk"): "factory", ("car", "exp"): "port", ("air", "svc"): "airport"}
_WHOLE = {"epw": "power", "rail": "rail", "train": "rail"}      # every place of this branch, whatever its last part
_BY_NAME = {"ats": {"h_castle": "site", "lsf_crg_fwd": "warehouse", "publixfl": "store", "alimentos": "factory",
                    "conmex": "factory", "chelas": "store"}, "ets2": {}}
# whole words of a mod company's name, the first match wins
_NAME_WORDS = (("airport", "airport aeropuerto aeropurto flight"), ("port", "port puerto harbor harbour terminal"),
               ("store", "supermarket supermercado store market mall"), ("warehouse", "bodega bodegas warehouse freight forwarding"
                " logistica logistics transportes fletes cedis"), ("farm", "farm farms rancho granja"), ("sawmill", "sawmill"),
               ("quarry", "quarry mine mina"), ("factory", "tequila tequilera cerveceria factory fabrica"))


def _ets2(kind, ids):
    _BY_NAME["ets2"].update(dict.fromkeys(ids.split(), kind))


_ets2("warehouse", """app baltrak blt blt_ru brawen cargotras drekkar exomar fallow globeur gnt lisette_log lkwlog lognstick
    log_atlan norrsken posped renar rosmark rosmark_ru rt_log sal_fi stokes te_logistica tradeaux trans_cab tras_med
    transinet ttk_bg wilnet_trans eurogoodies villco nch nch_ru""")
_ets2("store", """cesare_smar cesta_sl domdepo domdepo_ru ika_bohag ika_ru kaarfor norr_food sellplan supercesta suprema
    suprema_ru villco_mkt byggpro tm_istanbul han_expo""")
_ets2("factory", """aaa acc ai alumcore ateria bcp bltmetal cgla charmey chimi comoto cortica daf_fac dulcis ee_paper engeron
    eppa eumefa fcp feldbinder feldbinder_t fintyre fintyre_ru gomme_monde granoro imp_otel itcc kathode krone krone_t ladoga
    ladoga_ru lateds lavish_food libellula lvr muromec nbfc nord_crown nosko ns_chem ns_chem_ru ortiz piac pk_medved_ru
    polar_fish pp_chimica radus radus_ru renat rump scania_fac scs_paper shuttle skoda spinelli sporklift st_roza_bg
    stronghold subse suikersmij syllurgy syschema tesore_gust trainfoundry trameri viljo_paper viln_paper voitureux volvo_fac
    vpc wgcc agregados blt_yacht blt_yacht_ru borealis c_navale ocean_sol""")
_ets2("storage", "cnp_str huilant mjolnir_min rock_eat_str sanbuild_cem steinbr_str")
_ets2("dealer", "bhv daf_dlr scania_dlr volvo_dlr")
_ets2("gas", "eco ini primel tqg")
_ets2("farm", """agrominta agrominta_a agronord casa_olivera dans_jardin egres euroacres eviksi eviksi_a fattoria_f freyr fui
    huerta low_field nos_pat onnelik onnelik_a rimaf dobr_ferm_bg zelenye zelenye_a""")
_ets2("sawmill", "baltomorsk baltomors_ru lintukainen sal timberturtle tree_et")
_ets2("logging", "bjork boisserie sag_tre tree_et_log")
_ets2("quarry", "cantera canteras_ds kamen_ru kivi marmo ms_stein mvm_carriere nord_sten quadrelli quarry rock_eater")
_ets2("scrap", "itcc_scrap")
_ets2("rail", "balkan_loco")
_ets2("port", """cont_port cont_port_fr cont_port_it cont_port_ru dfh eolo_lines euroflow gallia_ferry marina polarislines
    tdc_auto ts_atlas""")
_ets2("airport", "aci aerobalt fle sirin")
_ets2("site", """batisse_base batisse_hs batisse_road ccg_bas ccg_fla ccg_hal cemelt_bas cemelt_fla cemelt_hal cemelt_fl_ru
    costruzi_bas costruzi_fla costruzi_hal elcano_fla elcano_hms konstnr konstnr_hal konstnr_hs sanbuild_bas sanbuild_hal
    sanbuild_hms sanbuilders""")
_ets2("power", """batisse_wind cemelt_win costruzi_win konstnr_wind sanbuild_win iberatomica nucleon renor severoatm_ru ukko
    vitas_pwr vitas_pwr_co""")
_ets2("oil", "bhb_raffin cnp ibp ns_oil ns_oil_ru")


def _from_parts(text):
    parts = [re.sub(r"\d+[a-z]?$", "", p) for p in (text or "").lower().split("_")]
    for p in parts:
        if p in _WHOLE:
            return _WHOLE[p]
    for i in range(len(parts) - 1, -1, -1):
        for p in (parts[i], parts[i][:-1]):                     # "qryp", "plne": a letter for the variant
            if i and (parts[i - 1], p) in _BRANCH:
                return _BRANCH[parts[i - 1], p]
            if len(p) > 2 and p in _BY_WORD:
                return _BY_WORD[p]
    return ""


@functools.lru_cache(maxsize=4096)
def of_id(game, company_id):
    """The kind a company's id says, '' when it says nothing."""
    return _BY_NAME.get(game, {}).get(company_id) or _from_parts(company_id)


@functools.lru_cache(maxsize=4096)
def of_layout(layout):
    """The kind a yard layout says ("d_gen_whs2" -> warehouse), '' for the general ones ("d_cust_1") and codes ("454")."""
    return "" if re.match(r"d_cust_", layout or "") else _from_parts(layout)


@functools.lru_cache(maxsize=4096)
def of_name(name):
    """The kind a company's shown name says, '' when it says nothing."""
    plain = unicodedata.normalize("NFD", name or "").encode("ascii", "ignore").decode().lower()
    words = set(re.findall(r"[a-z]+", plain))
    return next((k for k, w in _NAME_WORDS if words & set(w.split())), "")


def init():
    c = db.conn()
    c.executescript(SCHEMA)
    c.commit()


def labels():
    """The shown names in the reader's language, in KINDS order."""
    from .i18n import tr
    return [tr(x) for x in LABELS]


def _depots(game, base):
    """(company id, city id, shown name, layout) of every depot: the game's own and the map mods'."""
    names = {c["id"]: c["name"] for c in base.get("companies", {}).get(game, [])}
    for city, ids in base.get("depots", {}).get(game, {}).items():
        for i in ids:
            if i in names:
                yield i, city, names[i], ""
    for r in db.q("SELECT company_id, city_id, company, layout FROM map_depots WHERE game=?", (game,)):
        yield r["company_id"], r["city_id"], r["company"], r["layout"] or ""


def _set(game):
    return {(r["company_id"], r["city_id"]): r["kind"] for r in
            db.q("SELECT company_id, city_id, kind FROM company_types WHERE game=?", (game,)) if r["kind"] in KINDS}


def _kind(game, own, company_id, city_id, name, layout):
    return (own.get((company_id, city_id)) or own.get((company_id, "")) or of_id(game, company_id)
            or of_layout(layout) or of_name(name) or "other")


def by_city(game, base):
    """{city id: {company name: sorted [kind numbers]}}. One name can be two places in a city (a plant and its storage)."""
    own, out = _set(game), {}
    for i, city, name, layout in _depots(game, base):
        out.setdefault(city, {}).setdefault(name, set()).add(KINDS.index(_kind(game, own, i, city, name, layout)))
    return {city: {n: sorted(k) for n, k in cos.items()} for city, cos in out.items()}


def shown(types, city_id, company):
    """The kind numbers to show for a contract's company: its depot in that city, or everywhere when it's one kind only.
    types = by_city()."""
    if not company:
        return []
    if city_id and company in types.get(city_id, {}):
        return types[city_id][company]
    every = {k for cos in types.values() for k in cos.get(company, ())}
    return sorted(every) if len(every) == 1 else []


def correct(game, base, city_id, company, was, kind, everywhere, user_id=None):
    """The owner's correction for the depots of `company` in `city_id` that show as `was`; kind '' = work it out again.
    everywhere: those companies in every city. Returns how many companies were changed (0 = no such depot)."""
    own = _set(game)
    ids = {i for i, city, name, layout in _depots(game, base)
           if city == city_id and name == company and _kind(game, own, i, city, name, layout) == was}
    c = db.conn()
    for i in ids:
        if everywhere:
            c.execute("DELETE FROM company_types WHERE game=? AND company_id=?", (game, i))
        else:
            c.execute("DELETE FROM company_types WHERE game=? AND company_id=? AND city_id=?", (game, i, city_id))
        if kind:
            c.execute("INSERT INTO company_types (game, company_id, city_id, kind, set_by, set_at) VALUES (?,?,?,?,?,?)",
                      (game, i, "" if everywhere else city_id, kind, user_id, time.time()))
    c.commit()
    return len(ids)
