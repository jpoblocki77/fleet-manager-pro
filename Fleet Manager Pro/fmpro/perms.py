"""What each role may do: the Owner ticks, per job (approve expense claims, review applications, see the money
pages ...), which roles may do it. Settings > Roles, Owner only.

Each permission is stored as the setting perm_<key>: a comma list of the roles that have it ("driver,dispatcher"),
"-" for nobody but the Owner, or nothing at all for the default (Managers and the Owner). The Owner always has every
permission. Custom roles count as the built-in level they borrow (users.role).

A route guarded with login_required(role="admin") whose URL rule is listed under a permission is let through by
that permission instead (see auth.login_required). Routes that are Owner-only stay Owner-only. Settings, roles,
removing or promoting members, pay raises, profit share, investments and the System page are never in the grid.
"""
from . import db

GRID_ROLES = ("trainee", "driver", "dispatcher", "admin")      # the Owner always has everything

# key, label, what it covers, URL rules it opens
PERMS = [
    ("expenses", "Company expenses", "Add, change and delete company expenses and download them as CSV.",
     ("/expenses/save", "/expenses/<int:eid>/delete", "/expenses.csv")),
    ("expense_claims", "Expense claims", "Approve or reject other members' expense claims.",
     ("/expense-claims/<int:cid>/approve", "/expense-claims/<int:cid>/reject")),
    ("loads", "Broker loads and contracts", "Take, counter or turn down broker offers and sign customer contracts.",
     ("/brokers/<int:oid>/accept", "/brokers/<int:oid>/counter", "/brokers/<int:oid>/decline",
      "/customers/<int:did>/accept", "/customers/<int:did>/decline")),
    ("job_review", "Approve jobs", "Approve, reject, clear flags on and delete jobs in the Logbook.",
     ("/jobs/<int:jid>/review",)),
    ("fleet", "Fleet records", "Add and edit trucks, trailers and garages, and record maintenance.",
     ("/fleet/truck/save", "/fleet/trailer/save", "/fleet/garage/save", "/fleet/maintenance")),
    ("markets", "Truck and trailer markets", "Put company trucks and trailers up for sale, and take them off.",
     ("/truck-market/list", "/truck-market/<int:tid>/unlist", "/trailer-market/list",
      "/trailer-market/<int:tid>/unlist")),
    ("finance", "Company money", "See the credit score, tax and cash forecast on Finance, the company's Bills and the "
     "What-if Planner; add ledger entries; download the ledger.",
     ("/finance/entry", "/finance/fuel-tax", "/api/export/ledger.csv", "/money-calendar", "/what-if")),
    ("growth", "Growth spending", "Spend company money on training, marketing, sponsorships, upgrades and fuel "
     "contracts.",
     ("/training/enroll", "/marketing/campaign", "/marketing/sponsor", "/upgrades/office/<key>", "/upgrades/truck",
      "/fuel-contracts/sign")),
    ("reports", "Reports and goals", "Post reports to Discord, set budgets and targets, and open statements.",
     ("/reports/post", "/reports/goals", "/reports/<key>/statement")),
    ("recruitment", "Recruitment", "Read and decide job applications and make accounts for new members.",
     ("/recruitment", "/recruitment/sync", "/recruitment/<int:aid>", "/recruitment/<int:aid>/delete",
      "/recruitment/banner/hide", "/recruitment/clear", "/recruitment/<int:aid>/referrer")),
    ("reviews", "Driver reviews", "Write performance reviews for members of a lower role.",
     ("/drivers/<int:uid>/review",)),
    ("vtc_profile", "VTC profile", "Edit the company's public VTC profile.", ("/vtc-profile",)),
    ("polls", "Company polls", "Start, close and delete company polls.", ()),
    ("accidents", "Accident reports", "Review accident reports and see everyone's reports.", ()),
    ("handbook_status", "Handbook sign-off", "See who hasn't signed the company handbook yet.", ()),
    ("welcome_status", "Welcome checklist", "See how far new members are on their welcome checklist.", ()),
]
KEYS = [p[0] for p in PERMS]
RULES = {rule: p[0] for p in PERMS for rule in p[3]}


def allowed_roles(key):
    """The roles (besides the Owner) that have this permission."""
    v = db.setting(f"perm_{key}", "")
    if not v:
        return {"admin"}
    if v == "-":
        return set()
    return {r for r in v.split(",") if r in GRID_ROLES}


def has(key, u=None):
    from .auth import user
    u = u or user()
    if not u:
        return False
    if u["role"] == "owner":
        return True
    return u["role"] in allowed_roles(key)


def for_rule(rule):
    return RULES.get(rule or "")


def grid():
    return [{"key": k, "label": label, "help": help_, "roles": allowed_roles(k)} for k, label, help_, _ in PERMS]


def save(form):
    """Returns the list of changed permission labels."""
    changed = []
    for k, label, _, _ in PERMS:
        if f"present_{k}" not in form:
            continue
        roles = [r for r in GRID_ROLES if form.get(f"{k}_{r}") == "1"]
        value = "" if roles == ["admin"] else (",".join(roles) or "-")
        if (db.setting(f"perm_{k}", "") or "") != value:
            db.set_setting(f"perm_{k}", value)
            changed.append(label)
    return changed


# One-click starting points for a role's column of the grid (Settings > Roles); the Owner can fine-tune after.
PRESETS = {
    "none": ("Nothing", ()),
    "driver": ("Driver", ("polls",)),
    "dispatcher": ("Dispatcher", ("loads", "job_review", "fleet", "accidents", "polls", "handbook_status",
                                  "welcome_status", "expense_claims")),
    "manager": ("Manager", tuple(KEYS)),
}


def apply_preset(role, preset):
    """Set one role's column to a preset, or to a copy of another role's column ("copy:<role>"). Returns the list
    of changed permission labels, or None when the role or preset is unknown."""
    if role not in GRID_ROLES:
        return None
    if preset.startswith("copy:"):
        src = preset[5:]
        if src not in GRID_ROLES or src == role:
            return None
        want = {k for k in KEYS if src in allowed_roles(k)}
    elif preset in PRESETS:
        want = set(PRESETS[preset][1])
    else:
        return None
    changed = []
    for k, label, _, _ in PERMS:
        roles = allowed_roles(k)
        new = (roles | {role}) if k in want else (roles - {role})
        if new == roles:
            continue
        ordered = [r for r in GRID_ROLES if r in new]
        db.set_setting(f"perm_{k}", "" if ordered == ["admin"] else (",".join(ordered) or "-"))
        changed.append(label)
    return changed


def holders(key):
    """Active members' ids who have this permission (the Owner included): who gets told about it."""
    roles = allowed_roles(key) | {"owner"}
    marks = ",".join("?" * len(roles))
    return [r["id"] for r in db.q(f"SELECT id FROM users WHERE status='active' AND role IN ({marks})",  # nosec B608  # only ? marks
                                  tuple(roles))]
