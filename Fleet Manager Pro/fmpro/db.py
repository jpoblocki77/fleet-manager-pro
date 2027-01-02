"""SQLite storage. One connection per thread, WAL mode, schema created on start."""
import json
import logging
import re
import sqlite3
import threading
import time

from . import tracelog

_local = threading.local()
_all = []                      # every connection opened, so close_all() can release the file
DB_PATH = None

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT);

CREATE TABLE IF NOT EXISTS divisions (
    id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE, description TEXT DEFAULT '',
    color TEXT DEFAULT '#c8102e');

CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY, username TEXT NOT NULL UNIQUE COLLATE NOCASE,
    display_name TEXT NOT NULL, password_hash TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT 'driver', division_id INTEGER REFERENCES divisions(id),
    status TEXT NOT NULL DEFAULT 'active', xp INTEGER NOT NULL DEFAULT 0,
    color TEXT DEFAULT '#c8102e', bio TEXT DEFAULT '', country TEXT DEFAULT '', game_pref TEXT DEFAULT 'both',
    discord TEXT DEFAULT '', steam_id TEXT DEFAULT '', truckersmp_id TEXT DEFAULT '',
    pay_per_km REAL, agent_token TEXT UNIQUE, failed_logins INTEGER DEFAULT 0,
    locked_until REAL DEFAULT 0, last_seen REAL, created_at REAL NOT NULL);

CREATE TABLE IF NOT EXISTS applications (
    id INTEGER PRIMARY KEY, name TEXT NOT NULL, contact TEXT NOT NULL, discord TEXT DEFAULT '',
    age INTEGER, country TEXT DEFAULT '', games TEXT DEFAULT '', experience TEXT DEFAULT '',
    message TEXT DEFAULT '', status TEXT NOT NULL DEFAULT 'pending', notes TEXT DEFAULT '',
    reviewed_by INTEGER REFERENCES users(id), created_at REAL NOT NULL, reviewed_at REAL);

CREATE TABLE IF NOT EXISTS garages (
    id INTEGER PRIMARY KEY, city TEXT NOT NULL, game TEXT DEFAULT 'ats', size TEXT DEFAULT 'small',
    slots INTEGER NOT NULL DEFAULT 3, upkeep_per_week REAL NOT NULL DEFAULT 0,
    purchase_price REAL NOT NULL DEFAULT 0, created_at REAL NOT NULL);

CREATE TABLE IF NOT EXISTS trucks (
    id INTEGER PRIMARY KEY, game_truck_id TEXT DEFAULT '', brand TEXT NOT NULL, model TEXT NOT NULL,
    plate TEXT DEFAULT '', plate_country TEXT DEFAULT '', garage_id INTEGER REFERENCES garages(id),
    assigned_user_id INTEGER REFERENCES users(id), odometer REAL DEFAULT 0,
    purchase_price REAL DEFAULT 0, status TEXT NOT NULL DEFAULT 'active',
    wear_engine REAL DEFAULT 0, wear_transmission REAL DEFAULT 0, wear_cabin REAL DEFAULT 0,
    wear_chassis REAL DEFAULT 0, wear_wheels REAL DEFAULT 0, last_service_odo REAL DEFAULT 0,
    service_interval_km REAL DEFAULT 50000, fuel_capacity REAL DEFAULT 0, notes TEXT DEFAULT '',
    auto_detected INTEGER DEFAULT 0, created_at REAL NOT NULL, last_seen REAL);

CREATE TABLE IF NOT EXISTS trailers (
    id INTEGER PRIMARY KEY, game_trailer_id TEXT DEFAULT '', name TEXT NOT NULL,
    body_type TEXT DEFAULT '', brand TEXT DEFAULT '', plate TEXT DEFAULT '',
    garage_id INTEGER REFERENCES garages(id), owned INTEGER DEFAULT 1,
    status TEXT NOT NULL DEFAULT 'active', wear REAL DEFAULT 0, purchase_price REAL DEFAULT 0,
    auto_detected INTEGER DEFAULT 0, created_at REAL NOT NULL, last_seen REAL);

CREATE TABLE IF NOT EXISTS maintenance (
    id INTEGER PRIMARY KEY, truck_id INTEGER REFERENCES trucks(id), trailer_id INTEGER REFERENCES trailers(id),
    kind TEXT NOT NULL, cost REAL NOT NULL DEFAULT 0, odometer REAL, notes TEXT DEFAULT '',
    user_id INTEGER REFERENCES users(id), auto INTEGER DEFAULT 0, created_at REAL NOT NULL);

CREATE TABLE IF NOT EXISTS contracts (
    id INTEGER PRIMARY KEY, title TEXT NOT NULL, game TEXT DEFAULT 'ats',
    source_city TEXT DEFAULT '', destination_city TEXT NOT NULL, cargo TEXT DEFAULT '', cargo_id TEXT DEFAULT '',
    source_company TEXT DEFAULT '', destination_company TEXT DEFAULT '',
    source_city_id TEXT DEFAULT '', destination_city_id TEXT DEFAULT '',
    min_mass_t REAL DEFAULT 0, bonus REAL NOT NULL DEFAULT 0, priority TEXT DEFAULT 'normal',
    deadline REAL, assigned_user_id INTEGER REFERENCES users(id), status TEXT NOT NULL DEFAULT 'open',
    notes TEXT DEFAULT '', job_id INTEGER, created_by INTEGER REFERENCES users(id),
    created_at REAL NOT NULL, completed_at REAL);

CREATE TABLE IF NOT EXISTS jobs (
    id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id),
    truck_id INTEGER REFERENCES trucks(id), contract_id INTEGER REFERENCES contracts(id),
    game TEXT DEFAULT 'ats', source TEXT NOT NULL DEFAULT 'telemetry',
    status TEXT NOT NULL DEFAULT 'in_progress',
    source_city TEXT DEFAULT '', source_company TEXT DEFAULT '',
    destination_city TEXT DEFAULT '', destination_company TEXT DEFAULT '',
    cargo TEXT DEFAULT '', cargo_id TEXT DEFAULT '', cargo_mass REAL DEFAULT 0, unit_count INTEGER DEFAULT 0,
    market TEXT DEFAULT '', special INTEGER DEFAULT 0, trailer_name TEXT DEFAULT '',
    planned_km REAL DEFAULT 0, driven_km REAL DEFAULT 0, odo_start REAL, odo_end REAL,
    income REAL DEFAULT 0, revenue REAL DEFAULT 0, driver_pay REAL DEFAULT 0, profit REAL DEFAULT 0,
    fuel_used REAL DEFAULT 0, fuel_cost REAL DEFAULT 0, tolls REAL DEFAULT 0, fines REAL DEFAULT 0,
    ferry REAL DEFAULT 0, train REAL DEFAULT 0, penalty REAL DEFAULT 0,
    cargo_damage REAL DEFAULT 0, truck_wear_start REAL DEFAULT 0, truck_wear_end REAL DEFAULT 0,
    max_speed REAL DEFAULT 0, avg_speed REAL DEFAULT 0, speeding_s REAL DEFAULT 0, driving_s REAL DEFAULT 0,
    game_xp INTEGER DEFAULT 0, xp INTEGER DEFAULT 0, score INTEGER DEFAULT 0,
    autopark INTEGER DEFAULT 0, autoload INTEGER DEFAULT 0, flags TEXT DEFAULT '',
    game_time_start INTEGER, game_time_deadline INTEGER, game_time_end INTEGER,
    notes TEXT DEFAULT '', started_at REAL NOT NULL, finished_at REAL,
    reviewed_by INTEGER REFERENCES users(id));
CREATE INDEX IF NOT EXISTS ix_jobs_user ON jobs(user_id, status);
CREATE INDEX IF NOT EXISTS ix_jobs_finished ON jobs(finished_at);

CREATE TABLE IF NOT EXISTS job_events (
    id INTEGER PRIMARY KEY, job_id INTEGER REFERENCES jobs(id), user_id INTEGER REFERENCES users(id),
    kind TEXT NOT NULL, amount REAL DEFAULT 0, detail TEXT DEFAULT '', x REAL, z REAL,
    created_at REAL NOT NULL);
CREATE INDEX IF NOT EXISTS ix_events_job ON job_events(job_id);

CREATE TABLE IF NOT EXISTS job_points (
    job_id INTEGER NOT NULL REFERENCES jobs(id), t REAL NOT NULL, x REAL, z REAL, speed REAL);
CREATE INDEX IF NOT EXISTS ix_points_job ON job_points(job_id);

CREATE TABLE IF NOT EXISTS ledger (
    id INTEGER PRIMARY KEY, account TEXT NOT NULL DEFAULT 'company', user_id INTEGER REFERENCES users(id),
    category TEXT NOT NULL, amount REAL NOT NULL, description TEXT DEFAULT '',
    job_id INTEGER REFERENCES jobs(id), created_at REAL NOT NULL);
CREATE INDEX IF NOT EXISTS ix_ledger_acct ON ledger(account, user_id, created_at);

CREATE TABLE IF NOT EXISTS loans (
    id INTEGER PRIMARY KEY, lender TEXT NOT NULL DEFAULT 'Bank', principal REAL NOT NULL,
    apr REAL NOT NULL, weeks INTEGER NOT NULL, installment REAL NOT NULL, balance REAL NOT NULL,
    payments_made INTEGER NOT NULL DEFAULT 0, next_due REAL NOT NULL,
    status TEXT NOT NULL DEFAULT 'active', created_at REAL NOT NULL);

CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY, title TEXT NOT NULL, kind TEXT DEFAULT 'convoy', game TEXT DEFAULT 'ats',
    description TEXT DEFAULT '', start_at REAL NOT NULL, meetup TEXT DEFAULT '', departure TEXT DEFAULT '',
    destination TEXT DEFAULT '', server TEXT DEFAULT '', dlc TEXT DEFAULT '', min_level INTEGER DEFAULT 0,
    max_slots INTEGER DEFAULT 0, xp_reward INTEGER DEFAULT 0, status TEXT DEFAULT 'scheduled',
    created_by INTEGER REFERENCES users(id), created_at REAL NOT NULL);

CREATE TABLE IF NOT EXISTS event_rsvps (
    event_id INTEGER NOT NULL REFERENCES events(id) ON DELETE CASCADE,
    user_id INTEGER NOT NULL REFERENCES users(id), status TEXT NOT NULL, attended INTEGER DEFAULT 0,
    created_at REAL NOT NULL, PRIMARY KEY (event_id, user_id));

CREATE TABLE IF NOT EXISTS announcements (
    id INTEGER PRIMARY KEY, title TEXT NOT NULL, body TEXT NOT NULL, pinned INTEGER DEFAULT 0,
    level TEXT DEFAULT 'info', author_id INTEGER REFERENCES users(id), created_at REAL NOT NULL);

CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY, from_id INTEGER REFERENCES users(id), to_id INTEGER REFERENCES users(id),
    body TEXT NOT NULL, read INTEGER DEFAULT 0, created_at REAL NOT NULL);

CREATE TABLE IF NOT EXISTS user_achievements (
    user_id INTEGER NOT NULL REFERENCES users(id), code TEXT NOT NULL, earned_at REAL NOT NULL,
    PRIMARY KEY (user_id, code));

CREATE TABLE IF NOT EXISTS notifications (
    id INTEGER PRIMARY KEY, user_id INTEGER REFERENCES users(id), kind TEXT DEFAULT 'info',
    text TEXT NOT NULL, link TEXT DEFAULT '', read INTEGER DEFAULT 0, created_at REAL NOT NULL);

CREATE TABLE IF NOT EXISTS hos_logs (
    id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id), status TEXT NOT NULL,
    start_min INTEGER NOT NULL, end_min INTEGER, truck_id INTEGER, location TEXT DEFAULT '',
    auto INTEGER DEFAULT 1, note TEXT DEFAULT '', created_at REAL NOT NULL);
CREATE INDEX IF NOT EXISTS ix_hos_user ON hos_logs(user_id, start_min);

CREATE TABLE IF NOT EXISTS hos_violations (
    id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id), rule TEXT NOT NULL,
    detail TEXT DEFAULT '', game_min INTEGER, period_key TEXT, fine REAL DEFAULT 0, created_at REAL NOT NULL);
CREATE UNIQUE INDEX IF NOT EXISTS ux_hos_viol ON hos_violations(user_id, rule, period_key);

CREATE TABLE IF NOT EXISTS dvirs (
    id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id), truck_id INTEGER REFERENCES trucks(id),
    kind TEXT NOT NULL, items TEXT NOT NULL, defects TEXT DEFAULT '', status TEXT NOT NULL,
    odometer REAL, game_min INTEGER, location TEXT DEFAULT '', created_at REAL NOT NULL,
    repaired_at REAL, repaired_by INTEGER);

CREATE TABLE IF NOT EXISTS inspections (
    id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id), truck_id INTEGER, job_id INTEGER,
    level INTEGER NOT NULL, result TEXT NOT NULL, findings TEXT NOT NULL, fine REAL DEFAULT 0,
    game_min INTEGER, location TEXT DEFAULT '', created_at REAL NOT NULL);

CREATE TABLE IF NOT EXISTS road_points (
    id INTEGER PRIMARY KEY, game TEXT NOT NULL, cx INTEGER NOT NULL, cz INTEGER NOT NULL,
    x REAL NOT NULL, z REAL NOT NULL, user_id INTEGER, t REAL NOT NULL, UNIQUE (game, cx, cz));

CREATE TABLE IF NOT EXISTS map_places (
    id INTEGER PRIMARY KEY, game TEXT NOT NULL, name TEXT NOT NULL COLLATE NOCASE, x REAL NOT NULL, z REAL NOT NULL,
    visits INTEGER NOT NULL DEFAULT 1, updated_at REAL NOT NULL, UNIQUE (game, name));

-- told to someone who was fired: their account is gone, so it is found by hashes of the sign-in and overlay key they had
CREATE TABLE IF NOT EXISTS farewells (
    session_hash TEXT NOT NULL, token_hash TEXT NOT NULL, text TEXT NOT NULL, created_at REAL NOT NULL);

CREATE TABLE IF NOT EXISTS login_failures (ip TEXT NOT NULL, username TEXT NOT NULL, t REAL NOT NULL);

CREATE TABLE IF NOT EXISTS reset_codes (
    id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL, kind TEXT NOT NULL, code_hash TEXT NOT NULL,
    created_by INTEGER, created_at REAL NOT NULL, expires_at REAL, used_at REAL);
CREATE INDEX IF NOT EXISTS ix_reset_codes ON reset_codes(user_id);
CREATE INDEX IF NOT EXISTS ix_login_fail ON login_failures(ip, t);

CREATE TABLE IF NOT EXISTS fluid_samples (
    id INTEGER PRIMARY KEY, user_id INTEGER, t REAL NOT NULL, game TEXT DEFAULT '',
    fuel REAL DEFAULT 0, fuel_cap REAL DEFAULT 0, adblue REAL DEFAULT 0, adblue_cap REAL DEFAULT 0);
CREATE INDEX IF NOT EXISTS ix_fluid_user_t ON fluid_samples(user_id, t);

CREATE TABLE IF NOT EXISTS audit_log (
    id INTEGER PRIMARY KEY, user_id INTEGER, action TEXT NOT NULL, detail TEXT DEFAULT '',
    created_at REAL NOT NULL);

-- 1.6: the save game is the truth about money (savemoney.py)
CREATE TABLE IF NOT EXISTS save_links (
    user_id INTEGER PRIMARY KEY REFERENCES users(id), game TEXT NOT NULL, profile_dir TEXT NOT NULL,
    created_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS save_sync (
    key TEXT PRIMARY KEY, path TEXT, slot TEXT, mtime REAL, bank REAL, had REAL, diff REAL, game_time INTEGER,
    checked_at REAL);
-- 2.0.11: Fleet Manager Pro's own fees taken out of the game's bank by a save slot the player loads
CREATE TABLE IF NOT EXISTS save_fee_slots (
    id INTEGER PRIMARY KEY, key TEXT NOT NULL, amount REAL NOT NULL, bank_before REAL, game_time INTEGER,
    source TEXT, slot TEXT, status TEXT NOT NULL DEFAULT 'pending', created_at REAL NOT NULL, settled_at REAL);
-- 2.1.1: a simulated rest written into the game (restsave.py): pending until the game loads it
CREATE TABLE IF NOT EXISTS rest_saves (
    id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL, game TEXT NOT NULL, log_id INTEGER, target INTEGER NOT NULL,
    slot TEXT, source TEXT, quick_backup TEXT DEFAULT '', status TEXT NOT NULL DEFAULT 'pending',
    created_at REAL NOT NULL, loaded_at REAL);
-- 2.1: marks against the company's credit score (an instalment that left the company account overdrawn)
CREATE TABLE IF NOT EXISTS credit_marks (
    id INTEGER PRIMARY KEY, kind TEXT NOT NULL, loan_id INTEGER, amount REAL, created_at REAL NOT NULL);
-- 2.1: customer contracts (customers.py): offer -> active -> done / ended; declined, expired
CREATE TABLE IF NOT EXISTS customer_deals (
    id INTEGER PRIMARY KEY, game TEXT NOT NULL DEFAULT 'ats', company TEXT NOT NULL, side TEXT NOT NULL DEFAULT 'either',
    cargo TEXT DEFAULT '', loads_per_week INTEGER NOT NULL, weeks INTEGER NOT NULL, bonus_pct REAL NOT NULL,
    penalty REAL NOT NULL, status TEXT NOT NULL DEFAULT 'offer', week_start REAL, week_no INTEGER DEFAULT 0,
    loads_this_week INTEGER DEFAULT 0, loads_total INTEGER DEFAULT 0, clean_total INTEGER DEFAULT 0,
    bonus_paid REAL DEFAULT 0, penalties REAL DEFAULT 0, offered_at REAL, started_at REAL, ended_at REAL,
    created_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS customer_loads (
    id INTEGER PRIMARY KEY, deal_id INTEGER NOT NULL, job_id INTEGER NOT NULL UNIQUE, clean INTEGER DEFAULT 0,
    late INTEGER DEFAULT 0, bonus REAL DEFAULT 0, created_at REAL NOT NULL);
-- 2.1.5: what Best next load estimated a job would pay (nextload.py), to check against what it paid
CREATE TABLE IF NOT EXISTS nl_estimates (
    id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL, game TEXT NOT NULL, from_city TEXT NOT NULL COLLATE NOCASE,
    to_city TEXT NOT NULL COLLATE NOCASE, cargo TEXT NOT NULL COLLATE NOCASE, est_pay REAL NOT NULL,
    first_seen REAL NOT NULL, last_seen REAL NOT NULL, UNIQUE (user_id, game, from_city, to_city, cargo));
"""

STARTING_CAPITAL = 300000          # every new company starts with this; it can't be changed

DEFAULT_SETTINGS = {
    "company_name": "", "company_tag": "", "company_motto": "", "company_color": "#c8102e", "theme_navy": "", "theme_accent": "",
    "currency": "$", "units": "imperial", "default_game": "ats", "language": "en",
    "tablet_access": "0",               # 1 = tablets/phones on this network can connect (HTTPS on port+1)
    "fluid_alerts": "1",                # 1 = notify the driver and managers when fuel or AdBlue runs low
    "fees_remind_at": "1000",           # Dashboard: remind the Owner when fees not in the game's bank reach this (0 = never)
    "fees_received_auto": "1",          # savemoney.auto_settle: write the Fees Received slot at every save when owed
    "save_balance_sync": "1",           # savemoney.sync: 0 = stop matching the balance to the save (fee saves still work)
    "fees_paid_auto": "1",              # savemoney.auto_settle: write the Fees paid slot at every save once fees reach fees_remind_at
    "auto_update": "1",                 # 1 = install verified updates by themselves when nobody is driving. On for
                                        # new companies (2.0.10); existing ones keep the value they already had
    "auto_backup": "1",                 # daily copy of fleet.db in data/backups (newest 14 kept)
    "fuel_price": "1.25",               # per litre, where the game's own diesel price isn't known or isn't used
    "fuel_price_game": "1", "adblue_price": "1.2",       # fuel_prices.py; AdBlue per litre
    "driver_pay_per_km": "0.40",        # paid to the driver from company revenue
    "driver_commission_pct": "0",       # optional % of revenue on top of per-km pay
    "xp_per_km": "1.0", "xp_per_tonne": "2.0",
    "speeding_tolerance_kmh": "5",
    "nl_short_km": "0",                 # Best next load: a short load's loaded drive is under this (0 = 500 mi / 800 km)
    "auto_create_trucks": "1", "auto_charge_repairs": "1", "repair_cost_per_pct": "40", "trailer_repair_cost_per_pct": "40", "wear_soon_pct": "10", "worn_truck_pct": "15",
    # price list shown in Record maintenance (a repair is priced from the truck's wear instead)
    "maint_price_service": "800", "maint_price_tyres": "2400", "maint_price_inspection": "150",
    "maint_price_upgrade": "0", "maint_price_wash": "40", "dvir_repair_per_defect": "250",
    "agent_jobs_need_approval": "0",    # hold every remote driver's delivery for a manager
    "require_manual_approval": "1",     # manual (non-telemetry) jobs wait for approval
    "telemetry_mode": "auto",           # auto | demo | off
    "telemetry_user_id": "",            # who local telemetry is credited to
    "discord_webhook": "", "webhook_on_delivery": "1", "webhook_on_event": "1", "webhook_on_achievement": "1",
    "webhook_applications": "", "webhook_on_application": "1",   # new driver applications: own channel optional
    "weekly_recap": "0", "weekly_recap_day": "0",                # Settings > Discord: the week in review every week
    "recruitment_open": "1", "recruitment_text": "We're hiring professional, friendly drivers!",
    "lan_access": "0",                                  # let other PCs in on a normal start (network.py)
    "vtc_listed": "0", "vtc_profile": "",               # VTC Finder: off until a manager ticks it
    "global_board": "1", "global_board_drivers": "0",   # the global leaderboard: join it / share driver names
    "starting_balance": str(STARTING_CAPITAL), "initialized": "0",
    # compliance (ELD / Hours of Service, DVIR, roadside inspections)
    "hos_enabled": "1", "hos_rules_ats": "us70", "hos_rules_ets2": "eu",
    "hos_fine": "500", "dvir_required": "1", "dvir_fine": "250", "dvir_grace_min": "15", "inspect_link_accept": "1",
    "licence_link_accept": "1", "hos_link_accept": "1", "medical_link_accept": "1", "records_link_accept": "1", "xp_link_accept": "1", "work_link_accept": "1", "jobs_link_accept": "1", "jobs_link_hold": "0", "offline_copies": "1",
    "papers_link_accept": "1", "wear_link_accept": "1", "timeoff_link_accept": "1", "loads_link_accept": "1", "trade_link_accept": "1", "chat_link_accept": "1", "projects_link_accept": "1", "events_link_accept": "1",
    "inspections_enabled": "1", "inspection_chance_pct": "15", "oos_fine": "1500",
    # driver's licences (cdl.py): off until the Owner or a Manager turns them on
    "licence_enabled": "0", "licence_block": "1", "licence_tickets": "1", "licence_fine": "5000",
    "licence_speed_over_kmh": "16.09344", "licence_speed_min": "5", "licence_retest_hours": "0",
    "personal_loans": "1",                               # drivers may borrow (personal_loans.py)
    "bank_opening": "3000",                              # what a driver's bank account starts with
    "drivers_pay_fines": "1",                            # fines come out of the driver's bank account
    "household_bills": "0",                              # drivers pay their household bills on Fridays (household.py)
    "household_scale": "1",                              # household costs x this
    "household_home_bonus": "100",                       # paid on payday when the week's last drive ended at home
    "homes_on": "0",                                     # drivers can buy a home of their own (house.py)
    "credit_card_on": "0",                               # drivers can get a credit card (creditcard.py)
    "night_school_on": "0",                              # courses with a lasting perk (nightschool.py)
    "family_on": "0",                                    # pets, marriage and kids (family.py)
    "truck_show_on": "0",                                # the monthly truck show (truckshow.py)
    "side_business_on": "0",                             # drivers can buy a side business (sidebiz.py)
    "my_garage_on": "0",                                 # drivers can buy and restore hobby vehicles (mygarage.py)
    "bankruptcy_on": "0",                                # the Owner can file for bankruptcy (bankruptcy.py)
    "bankruptcy_limit": "50000",                         # ... from this far below zero
    "vacations_on": "0",                                 # drivers can pay for a trip (vacations.py)
    "surprises_on": "0", "surprises_limit": "4000",       # now and then the furnace quits (surprises.py)
    "medcard_on": "0", "medcard_block": "0", "medcard_company": "0", "medcard_cost": "120",      # medical cards (medcard.py)
    "owner_operators": "0",                              # drivers can buy or lease their own truck (owneroperator.py)
    "mentor_xp": "100",                                  # mentors.py: XP a mentor gets per clean trainee load
    "promote_on": "1", "promote_loads": "10", "promote_damage_free": "1", "promote_max_points": "3",  # promotion.py
    "oo_apply": "1", "oo_contract_weeks": "26",           # owner-operators may apply with their own truck, on contract
    "dotm_on": "1", "dotm_days": "5", "dotm_xp": "500",  # dotm.py: Driver of the Month vote
    "budget_alerts_on": "1", "seasons_on": "1", "season_xp": "1000", "season_bonus": "0",  # budget.py, seasons.py
    "trips_on": "1", "rivals_on": "1", "rivals_count": "4", "rival_research_fee": "1500",  # trips.py, rivals.py
    "terminals_on": "1", "terminal_rent_per_slot": "250", "terminal_open_fee": "20000", "terminal_bonus_pct": "5",  # terminals.py
    "terminal_slot_fee": "1000", "terminal_garage_fee": "15000", "terminal_garage_upkeep": "500", "terminal_garage_pct": "25", "terminal_garage_parts_pct": "10",
    "terminal_transfer_cost": "1500", "terminal_win_xp": "250",  # terminals.py (branch offices 2.0)
    "terminal_buildings_on": "0", "terminal_fuel_price": "3000", "terminal_lounge_price": "5000", "terminal_wash_price": "3000", "terminal_sales_price": "15000", "terminal_gate_price": "1000",
    "terminal_building_upkeep": "3",                      # terminal upgrades (buildings.py)
    "world_events_on": "0", "world_events_often": "normal", "world_relief_on": "1",      # worldevents.py, relief.py
    "bigprojects_on": "0",                                               # bigprojects.py
    "tenders_on": "1", "tender_base_rate": "1.8", "tender_penalty": "1500",  # tenders.py
    "shop_on": "1", "mechanic_wage": "900", "shop_parts_price": "20", "shop_bulk1_qty": "50", "shop_bulk1_pct": "10", "shop_bulk2_qty": "100", "shop_bulk2_pct": "15", "shop_bulk3_qty": "250", "shop_bulk3_pct": "20", "mechanic_train_cost": "2500", "mechanic_train_days": "2", "shop_reorder_at": "0", "shop_reorder_qty": "50",  # shop.py
    "trailer_registration_fee": "300", "trailer_registration_fine": "400", "trailer_inspection_price": "75", "registration_block": "0", "registration_driver_pays": "1",
    "registration_on": "1", "registration_fee": "1500", "registration_days": "365", "registration_fine": "750", "permit_fee": "400", "permit_days": "30",  # registration.py
    "emissions_on": "1", "co2_target": "55", "green_bonus_pct": "2",  # emissions.py
    "weather_on": "1", "hazard_pay_pct": "8", "hazard_xp": "50",  # weather.py
    "market_on": "1",  # market.py
    "delivery_rep_on": "1",  # companyrep.py
    "scorecard_on": "1", "safe_trip_bonus": "0", "safe_trip_min": "90",  # scorecard.py (2.2.07)
    "roadside_on": "1", "weigh_chance_pct": "30", "breakdown_wear_pct": "15", "breakdown_chance_pct": "20",
    "theft_stop_min": "15", "theft_chance_pct": "3", "theft_loss_pct": "25", "tow_cost": "1200",
    "safety_pay_on": "1", "safety_pay_good_pct": "2", "safety_pay_cond_pct": "2", "safety_pay_bad_pct": "5",  # roadside.py
    "mergers_on": "1", "shares_on": "1",  # mergers.py, shares.py
    "newsletter_on": "1", "newsletter_discord": "0", "newsletter_hold_h": "48",  # newsletter.py
    "handbook_block": "0", "handbook_remind_days": "3", "welcome_xp": "250", "accident_damage_pct": "10",
    "accident_safety": "1", "accident_charge_pct": "0",  # handbook.py, welcome.py, accidents.py
    "referral_on": "1", "referral_loads": "5", "referral_xp": "500", "referral_cash": "5000",  # referral.py
    "profit_share_on": "0", "profit_share_pct": "10", "profit_share_split": "loads",  # profitshare.py (Manager approves)
    "oo_share": "72",                                    # % of a load's pay an owner-operator keeps
    "oo_insurance": "120",                               # an owner-operator's truck insurance a week
    "income_tax_yearly": "0",                            # or one bill a year instead (yearlytax.py)
    "income_tax_pct": "0",                               # income tax taken from each payday (taxes.py)
    "company_tax_pct": "21", "truck_insurance_weekly": "150",
    "per_diem": "0", "savings_apr": "2", "savings_credit_min": "1000",   # perdiem.py, savings.py
    "offsite_backup": "0", "offsite_dir": "", "offsite_keep": "10",       # offsite.py
    "invoice_terms": "0", "invoice_factor_pct": "3", "invoice_late_fee": "15",                     # invoices.py: days to pay, factoring fee
    "retire_match_pct": "50", "retire_match_cap": "6", "retire_return": "5", "retire_vest_weeks": "26", "retire_free_years": "2", "fuel_card_limit": "0",  # retirement.py
    "warranty_pct": "6", "warranty_months": "12", "overtime_hours": "0", "overtime_pct": "50",  # warranty.py, overtime.py
    "cargo_claim_pct": "0", "cargo_claim_x": "1", "cargo_claim_driver_pct": "0",          # cargoclaims.py
    "pto_hours": "0", "pto_day_pay": "200",                                                # pto.py
    "inspection_due_days": "365", "inspection_overdue_fine": "500",                        # annualinsp.py
    "fuel_bonus": "0", "fuel_bonus_min_km": "50",                                          # fuelbonus.py
    "brokers_on": "1",                                                   # brokers.py
    "crew_on": "0", "crew_wage": "1500", "crew_pay": "30", "crew_trouble": "1", "crew_workdays": "6", "crew_shop": "1", "crew_daily": "1",                # computer-run drivers (crew.py)
    "industries_on": "0", "industries_price": "100", "industries_seasons": "1", "industries_breakdowns": "1",     # the company's own sites that make cargo (industries.py)
    "cargo_market_on": "1",                              # the Cargo Market and its storage (cargomarket.py)
    "growth_on": "1", "perk_safety_bonus": "0", "perk_signon_bonus": "0",  # training/marketing/upgrades/perks.py
    "reserve_target": "25000",                                           # investments.py
    "pwa_on": "1", "push_on": "1", "push_contact": "",                   # pwa.py: phone app, notifications on phones
}


def init(path):
    global DB_PATH
    DB_PATH = path
    c = conn()
    c.executescript(SCHEMA)
    # columns added after a database was first created
    for table, col, decl in (("users", "game_pref", "TEXT DEFAULT 'both'"), ("trucks", "game", "TEXT"),
                             ("users", "lang", "TEXT DEFAULT ''"),          # 2.1: a member's language ('' = the company's)
                             ("users", "seen_version", "TEXT DEFAULT ''"),  # 2.1.1: the version whose What's new they closed
                             # 2.0.11: a truck the game lends for a quick job (not the company's: no repairs, no sale)
                             ("trucks", "quick_job", "INTEGER DEFAULT 0"),
                             # 2.1.1: a repair's whole bill and the part the company's insurance paid (cost: the rest)
                             ("maintenance", "driver_paid", "REAL DEFAULT 0"), ("maintenance", "bill", "REAL"), ("maintenance", "insured", "REAL DEFAULT 0"),
                             ("contracts", "cargo_id", "TEXT DEFAULT ''"),
                             ("contracts", "source_company", "TEXT DEFAULT ''"),
                             ("contracts", "destination_company", "TEXT DEFAULT ''"),
                             ("contracts", "source_city_id", "TEXT DEFAULT ''"),
                             ("contracts", "destination_city_id", "TEXT DEFAULT ''"),
                             ("hos_logs", "game", "TEXT"), ("hos_violations", "game", "TEXT"), ("dvirs", "game", "TEXT"),
                             ("dvirs", "wear", "TEXT DEFAULT ''"),            # 2.2.69: the wear at a pre-trip, for the post-trip's new damage
                             ("contracts", "game_slot", "TEXT DEFAULT ''"), ("contracts", "sent_at", "REAL"),
                             # 2.2.54: a deadline in game hours from the pickup (contracts.py); deadline was a real time
                             ("contracts", "deadline_h", "REAL"),
                             ("contracts", "crew_id", "INTEGER"), ("contracts", "crew_at", "REAL"),        # 2.2.59: given to a crew driver (crewloads.py)
                             # 0.02: pay deductions (cargo damage / late), expenses, garages from the game's list
                             ("jobs", "source_city_id", "TEXT DEFAULT ''"), ("jobs", "destination_city_id", "TEXT DEFAULT ''"),
                             ("jobs", "came_in", "REAL"),     # when a load driven while this PC was off arrived (offloads.py)
                             ("jobs", "driver_fines", "REAL DEFAULT 0"),       # the part of fines the driver paid
                             ("jobs", "deduction", "REAL DEFAULT 0"), ("jobs", "deduction_reason", "TEXT DEFAULT ''"),
                             ("ledger", "truck_id", "INTEGER"), ("ledger", "driver_id", "INTEGER"),
                             ("ledger", "manual", "INTEGER DEFAULT 0"), ("ledger", "entered_by", "INTEGER"),
                             ("garages", "city_id", "TEXT DEFAULT ''"), ("garages", "notes", "TEXT DEFAULT ''"),
                             ("applications", "remote_id", "INTEGER"), ("applications", "source", "TEXT DEFAULT 'local'"),
                             ("event_rsvps", "xp_awarded", "INTEGER DEFAULT 0"),
                             # 1.5.22: the new-application banner (hidden up to this time), VTC Finder applications
                             ("users", "apps_seen", "REAL DEFAULT 0"), ("users", "away_seen", "REAL DEFAULT 0"), ("applications", "answers", "TEXT DEFAULT ''"),
                             ("applications", "found_via", "TEXT DEFAULT ''"),
                             # 2.1.18: owner-operators apply with their own truck, on a contract
                             ("applications", "kind", "TEXT DEFAULT 'driver'"), ("applications", "oo_truck", "TEXT DEFAULT ''"),
                             # 2.1.18: referral bonus
                             ("users", "ref_code", "TEXT"), ("users", "referred_by", "INTEGER"), ("users", "referral_paid_at", "REAL"),
                             ("applications", "referred_by", "INTEGER"), ("applications", "referred_text", "TEXT DEFAULT ''"),
                             # 2.2.07: a driver's home garage (their home terminal is users.terminal_id, terminals.py)
                             ("users", "garage_id", "INTEGER"),
                             # 2.1.39: customer contract renewals and missed weeks (customers.py)
                             ("customer_deals", "renewal", "TEXT DEFAULT ''"), ("customer_deals", "renew_bonus_pct", "REAL"),
                             ("customer_deals", "renew_weeks", "INTEGER"), ("customer_deals", "renew_counters", "INTEGER DEFAULT 0"),
                             ("customer_deals", "renew_of", "INTEGER"), ("customer_deals", "missed_weeks", "INTEGER DEFAULT 0"),
                             # 1.4.4: a simulated rest (minutes) - a zero-length marker line the HOS clocks count as rest
                             ("hos_logs", "sim_rest", "INTEGER DEFAULT 0"),
                             # 2.1.13: a loaded Fees paid / Fees Received slot moved to the Recycle Bin (savemoney.py)
                             ("save_fee_slots", "recycled_at", "REAL"),
                             # 2.2.12: the part of a Fees Received slot that was money earned before the link (savemoney.py)
                             ("save_fee_slots", "extra", "REAL DEFAULT 0")):
        if col not in {r[1] for r in c.execute(f"PRAGMA table_info({table})")}:
            c.execute(f"ALTER TABLE {table} ADD COLUMN {col} {decl}")
            if col == "game" and table in ("hos_logs", "hos_violations", "dvirs"):
                c.execute(f"UPDATE {table} SET game='ats' WHERE game IS NULL")     # logbooks before the split  # nosec B608  # table/column names are fixed in the code; every value is a ? parameter
            if (table, col) == ("trucks", "quick_job"):          # trucks only ever seen on quick jobs before 2.0.11
                c.execute("""UPDATE trucks SET quick_job=1 WHERE
                             EXISTS (SELECT 1 FROM jobs j WHERE j.truck_id=trucks.id AND j.market='quick_job') AND
                             NOT EXISTS (SELECT 1 FROM jobs j WHERE j.truck_id=trucks.id AND COALESCE(j.market,'')!='quick_job')""")
            if (table, col) == ("event_rsvps", "xp_awarded"):                  # XP already paid before 1.01
                c.execute("""UPDATE event_rsvps SET xp_awarded=COALESCE((SELECT xp_reward FROM events
                             WHERE events.id=event_rsvps.event_id AND events.status='completed'), 0) WHERE attended=1""")
    for k, v in DEFAULT_SETTINGS.items():
        c.execute("INSERT OR IGNORE INTO settings(key, value) VALUES (?, ?)", (k, v))
    c.execute("UPDATE settings SET value=? WHERE key='starting_balance'", (str(STARTING_CAPITAL),))   # locked
    # 2.1.22: from now on all of Fleet Manager Pro's own charges come out of a linked save (savemoney.SPENT), not older ones
    c.execute("INSERT OR IGNORE INTO settings(key, value) VALUES ('save_spend_from', ?)", (str(time.time()),))
    # 2.2.66: the same for what terminals cost (savemoney.COSTS)
    c.execute("INSERT OR IGNORE INTO settings(key, value) VALUES ('save_costs_from', ?)", (str(time.time()),))
    c.commit()
    backfill_map()
    backfill_deductions()
    from . import cdl, customers, drivercredit, fuel_prices, household, leasing, owneroperator, personal_loans, taxes,         trailer_leasing
    leasing.init()
    customers.init()
    from . import companyrep
    companyrep.init()
    trailer_leasing.init()
    cdl.init()
    personal_loans.init()
    household.init()
    from . import house
    house.init()
    from . import bankruptcy, contracts, creditcard, family, medcard, mygarage, nightschool, sidebiz, surprises, truckshow, vacations
    bankruptcy.init()
    contracts.init()
    from . import moneypage
    moneypage.init()
    mygarage.init()
    sidebiz.init()
    creditcard.init()
    nightschool.init()
    family.init()
    from . import servermsg
    servermsg.init()
    truckshow.init()                                     # after mygarage: it adds a column to its table
    vacations.init()
    surprises.init()
    medcard.init()
    drivercredit.init()
    owneroperator.init()
    taxes.init()
    from . import yearlytax
    yearlytax.init()
    fuel_prices.init()
    from . import brokers, ifta, invoices, perdiem, pwa, retirement, savings
    invoices.init()
    retirement.init()
    brokers.init()
    pwa.init()
    ifta.init()
    perdiem.init()
    savings.init()
    from . import fuelcontracts, investments, marketing, perks, training, upgrades
    training.init()
    upgrades.init()
    marketing.init()                                    # after brokers: it adds columns to broker_offers
    fuelcontracts.init()
    perks.init()
    investments.init()
    from . import bigprojects, cargomarket, crew, eventcrew, industries, jointevents, relief, rivalresearch, rivalshares, supplydeals, supplyruns, worldevents
    bigprojects.init()
    worldevents.init()
    jointevents.init()
    relief.init()
    crew.init()
    eventcrew.init()
    cargomarket.init()
    industries.init()
    supplyruns.init()
    supplydeals.init()
    rivalshares.init()
    rivalresearch.init()
    from . import roles
    roles.init()
    from . import streaks
    streaks.init()
    from . import promotion
    promotion.init()
    from . import mentors
    mentors.init()
    from . import timeoff
    timeoff.init()
    from . import mapmods
    mapmods.init()
    from . import companytypes
    companytypes.init()
    from . import calfeed
    calfeed.init()
    from . import explore
    explore.init()
    from . import kudos, dotm, milestones, referral, profitshare
    for m in (kudos, dotm, milestones, referral, profitshare):
        m.init()
    from . import truckmarket, trailermarket
    truckmarket.init()
    trailermarket.init()
    from . import payraise, warranty, fuelalerts, reviews
    for m in (payraise, warranty, fuelalerts, reviews):
        m.init()
    from . import cargoclaims, pto, expclaims, annualinsp
    for m in (cargoclaims, pto, expclaims, annualinsp):
        m.init()
    from . import polls, handbook, welcome, accidents
    for m in (polls, handbook, welcome, accidents):
        m.init()
    from . import budget, seasons, trips, rivals, terminals, tenders, shop, weather, market
    for m in (budget, seasons, trips, rivals, terminals, tenders, shop, weather, market):
        m.init()
    from . import scorecard, roadside, mergers, shares, newsletter, registration, emissions  # 2.2.07, 2.2.22
    for m in (scorecard, roadside, mergers, shares, newsletter, registration, emissions):
        m.init()
    from . import drivers, gametime                      # after registration and annualinsp: it takes their dates over
    drivers.init()                                       # its medical exams get a column
    gametime.init()
    from . import linked
    linked.init()                                       # last: it adds columns to the tables made above
    from . import discord_login                          # 2.2.03: Sign in with Discord (users.discord_id)
    discord_login.init()
    from . import settings_tools                         # 2.2.10: the settings change history
    settings_tools.init()
    if setting("repair_cost_lowered") != "1":            # 0.02: 180 per 1% wear made repairs cost far too much
        if setting("repair_cost_per_pct") == "180":
            set_setting("repair_cost_per_pct", "40")
        set_setting("repair_cost_lowered", "1")


def deduction_reason(job):
    """Why the game paid less than the job offered."""
    if (job.get("cargo_damage") or 0) > 0:
        return "cargo damage"
    if job.get("game_time_deadline") and job.get("game_time_end") and job["game_time_end"] > job["game_time_deadline"]:
        return "late delivery"
    return "pay deduction"


def backfill_deductions():
    """0.02: deliveries booked before pay deductions were shown. The game pays the offer minus cargo damage
    (or lateness); the ledger had only the net amount. Book the offer as freight and the deduction as an
    expense - same balance, but the $ lost to damage is now visible in the logbook and on Expenses."""
    if setting("deductions_backfilled") == "1":
        return
    c = conn()
    rows = c.execute("""SELECT * FROM jobs WHERE status='delivered' AND source='telemetry' AND revenue > 0
                        AND income > revenue AND COALESCE(deduction, 0) = 0""").fetchall()
    for r in rows:
        j = dict(r)
        amount = round(j["income"] - j["revenue"], 2)
        reason = deduction_reason(j)
        led = c.execute("SELECT id, created_at FROM ledger WHERE job_id=? AND category='freight' AND account='company' "
                        "AND ABS(amount - ?) < 0.01 ORDER BY id LIMIT 1", (j["id"], j["revenue"])).fetchone()
        if led:
            c.execute("UPDATE ledger SET amount=? WHERE id=?", (round(j["income"], 2), led[0]))
            c.execute("INSERT INTO ledger(account, category, amount, description, job_id, truck_id, driver_id, created_at) "
                      "VALUES ('company', ?, ?, ?, ?, ?, ?, ?)",
                      (reason, -amount, _deduction_text(j, reason), j["id"], j["truck_id"], j["user_id"], led[1]))
        c.execute("UPDATE jobs SET deduction=?, deduction_reason=? WHERE id=?", (amount, reason, j["id"]))
    c.execute("INSERT OR REPLACE INTO settings(key, value) VALUES ('deductions_backfilled', '1')")
    c.commit()


def _deduction_text(j, reason):
    route = f"{j['source_city']} → {j['destination_city']}"
    if reason == "cargo damage":
        return f"Cargo damage {j['cargo_damage'] * 100:.1f}% on job #{j['id']} {route}"
    return f"{reason.capitalize()} on job #{j['id']} {route}"


def backfill_map():
    """First start with the map: turn the route trails of earlier (real, non-demo) jobs into roads and places."""
    if setting("map_backfilled") == "1":
        return
    c = conn()
    rows = c.execute("""SELECT j.game, p.x, p.z, j.user_id, p.t FROM job_points p JOIN jobs j ON j.id=p.job_id
                        WHERE j.source='telemetry' AND COALESCE(j.flags,'') NOT LIKE '%demo%' AND j.game IN ('ats','ets2')
                        AND (p.x != 0 OR p.z != 0) ORDER BY p.job_id, p.t""").fetchall()
    for g, x, z, uid, t in rows:
        c.execute("INSERT OR IGNORE INTO road_points(game, cx, cz, x, z, user_id, t) VALUES (?,?,?,?,?,?,?)",
                  (g, int(x // 400), int(z // 400), x, z, uid, t))
    ends = c.execute("""SELECT j.game, j.destination_city, p.x, p.z FROM jobs j JOIN job_points p ON p.job_id=j.id
                        WHERE j.status='delivered' AND j.source='telemetry' AND COALESCE(j.flags,'') NOT LIKE '%demo%'
                        AND j.destination_city != '' AND j.game IN ('ats','ets2')
                        AND p.t = (SELECT MAX(t) FROM job_points WHERE job_id=j.id)""").fetchall()
    for g, name, x, z in ends:
        c.execute("INSERT OR IGNORE INTO map_places(game, name, x, z, updated_at) VALUES (?,?,?,?,?)",
                  (g, name, x, z, time.time()))
    c.commit()
    set_setting("map_backfilled", "1")


_gen = [0]          # bumped by close_all(): every thread then opens a fresh connection (e.g. after a move-in restore)


def conn():
    c = getattr(_local, "conn", None)
    if c is not None and getattr(_local, "gen", None) != _gen[0]:
        c = None
    if c is None:
        c = sqlite3.connect(DB_PATH, timeout=15, check_same_thread=False)
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA journal_mode=WAL")
        c.execute("PRAGMA foreign_keys=ON")
        c.execute("PRAGMA synchronous=NORMAL")
        _local.conn, _local.gen = c, _gen[0]
        _all.append(c)
    return c


def done():
    """Close this thread's connection: for threads that come and go."""
    c = getattr(_local, "conn", None)
    if c is not None:
        _local.conn = None
        if c in _all:
            _all.remove(c)
        c.close()


def close_all():
    """Close every thread's connection (used at shutdown and by the tests)."""
    for c in list(_all):
        try:
            c.close()
        except sqlite3.Error:
            pass
    _all.clear()
    _local.conn = None
    _gen[0] += 1


def q(sql, args=()):
    t = time.perf_counter()
    rows = [dict(r) for r in conn().execute(sql, args).fetchall()]
    tracelog.db_read(sql, args, (time.perf_counter() - t) * 1000, len(rows))
    return rows


def one(sql, args=()):
    t = time.perf_counter()
    r = conn().execute(sql, args).fetchone()
    tracelog.db_read(sql, args, (time.perf_counter() - t) * 1000, int(r is not None))
    return dict(r) if r else None


def val(sql, args=(), default=None):
    t = time.perf_counter()
    r = conn().execute(sql, args).fetchone()
    tracelog.db_read(sql, args, (time.perf_counter() - t) * 1000, int(r is not None))
    return default if r is None or r[0] is None else r[0]


def ex(sql, args=(), _cols=None):
    t = time.perf_counter()
    c = conn()
    try:
        cur = c.execute(sql, args)
        c.commit()
    except Exception as e:
        c.rollback()                    # a failed write must not keep the database locked for everyone else
        tracelog.db_error(sql, args, e, _cols)
        raise
    tracelog.db_write(sql, args, (time.perf_counter() - t) * 1000, _cols, cur.lastrowid)
    return cur.lastrowid


_IDENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")


def ident(*names):
    """Refuse anything but plain SQL identifiers (table / column names are only ever written in the code, never taken
    from a request - this makes sure that stays true)."""
    for n in names:
        if not _IDENT.match(str(n)):
            raise ValueError(f"bad SQL identifier: {n!r}")
    return names[0] if len(names) == 1 else names


def insert(table, **cols):
    ident(table, *cols)
    keys = ",".join(cols)
    marks = ",".join("?" * len(cols))
    return ex(f"INSERT INTO {table} ({keys}) VALUES ({marks})", tuple(cols.values()), _cols=list(cols))  # nosec B608  # table/column names are fixed in the code; every value is a ? parameter


def update(table, row_id, **cols):
    if not cols:
        return
    ident(table, *cols)
    sets = ",".join(f"{k}=?" for k in cols)
    ex(f"UPDATE {table} SET {sets} WHERE id=?", tuple(cols.values()) + (row_id,), _cols=list(cols))  # nosec B608  # table/column names are fixed in the code; every value is a ? parameter


# ------------------------------------------------------------------ settings
_settings_lock = threading.Lock()


def setting(key, default=None):
    v = val("SELECT value FROM settings WHERE key=?", (key,))
    return default if v is None else v


def setting_f(key, default=0.0):
    try:
        return float(setting(key, default))
    except (TypeError, ValueError):
        return default


def set_setting(key, value):
    with _settings_lock:
        ex("INSERT INTO settings(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
           (key, str(value)))


def all_settings():
    return {r["key"]: r["value"] for r in q("SELECT key, value FROM settings")}


def audit(user_id, action, detail=""):
    insert("audit_log", user_id=user_id, action=action,
           detail=detail if isinstance(detail, str) else json.dumps(detail), created_at=time.time())


NOTIFY_HOOKS = []                  # f(user_id, text, link, kind): e.g. the tray icon's Windows notifications


def notify(user_id, text, link="", kind="info"):
    insert("notifications", user_id=user_id, text=text, link=link, kind=kind, created_at=time.time())
    for hook in list(NOTIFY_HOOKS):
        try:
            hook(user_id, text, link, kind)
        except Exception:                 # a notification pop-up must never break what made it
            logging.getLogger("fmpro.db").exception("notification hook failed")


def notify_staff(text, link="", kind="info"):
    """A notification for the Owner and every Manager, whoever did it included (often the Owner is the only one).
    Hiring and firing use it: each shows in the bell, pops up as a toast on any open page, in the game overlay and
    as a Windows notification at the PC that runs the company."""
    for r in q("SELECT id FROM users WHERE role IN ('owner','admin') AND status!='removed'"):
        notify(r["id"], text, link, kind)
