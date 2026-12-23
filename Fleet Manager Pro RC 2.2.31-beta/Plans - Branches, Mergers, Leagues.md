# Plans: Branch offices 2.0, Mergers and acquisitions, VTC leagues

Written 2026-12-14. Not built yet. Nothing here is committed. This file sits outside the repo.

## What already exists (checked in the code)
- **Branch offices** are mostly built already as **Terminals** (`fmpro/terminals.py`, shipped in 02f3d70). It has:
  - yards in cities with parking slots and monthly rent;
  - a branch manager;
  - home terminals for trucks and drivers;
  - a bonus on loads that start or end in the terminal's city;
  - a monthly profit and loss for each terminal.
  So plan 1 only adds what Terminals lacks.
- **Buying a rival** exists only for an **AI rival that has gone broke** (`rivals.buy`: a fixed price, and up to a few trucks join the fleet). There's nothing for healthy rivals or for real companies.
- **The Global Leaderboard** (`global_board.py` and the server's `/v1/leaderboard`) already sends every joined company's rolling week, month, year and all-time totals for each game to the server every 10 minutes. Plan 3 builds on that, so no new data leaves the PC.

---

## 1. Branch offices 2.0 (an extension of Terminals)
**Goal:** make each terminal feel like a real branch with its own people, garage and goals. Today it's a yard with a P&L.

**1a. Branch map**
- A map card on `/terminals` and on the dashboard: each open terminal is a pin on the existing map page (`map.html` / `mapspots.py`). The pin's colour shows this month's profit (green or red), and its size shows the number of trucks.
- Clicking a pin opens that terminal's P&L.

**1b. Branch garage**
- A terminal can add a garage for a one-off fee (setting `terminal_garage_fee`) and a monthly upkeep added to its rent.
- Trucks sent to the repair shop (`shop.send`) while based at a terminal with a garage get `terminal_garage_pct` (default 25%) off the repair time. The saving shows on the terminal's P&L.

**1c. Branch manager powers**
- A terminal's manager can approve the jobs, expense claims and time-off requests of their terminal's drivers, even if their role is only Driver. The check goes in `perms.py` as one helper, `manages(uid, member_id)`.
- They can't see company-wide money: only their terminal's P&L.

**1d. Branch goals and standings**
- The Owner sets a monthly target per terminal (loads or profit).
- A "Branch standings" card ranks the terminals each month. The winning branch's drivers get `terminal_win_xp` XP. This runs once a month from the existing `terminals.process()`.
- The Discord post goes through `webhook("achievement")`.

**1e. Moving trucks between branches**
- "Transfer" on a truck moves it to another terminal's free slot, for a transfer cost per distance band.
- It's written to the audit log, and the old and new managers are notified.

**Tests (e2e and security):**
- garage discount applied only to that terminal's trucks;
- a manager can approve only their own drivers' items, and gets 403 on others;
- monthly standings pay XP exactly once;
- transfers refuse a full terminal;
- CSRF and roles on every new POST.

---

## 2. Mergers and acquisitions
Two parts. 2a is entirely on this PC. 2b needs the Fleet Manager server, and moves data between two real companies.

### 2a. Takeover offers for healthy AI rivals (local)
- **Valuation:** each active rival has a value, `valuation(r)`, worth its fleet × truck value plus its cash, × a premium for its market share. The Rivals page shows it as an "Offer to buy" price.
- **Offers:** the Owner can make a **friendly offer**, at or above the value. It's accepted by an odds roll weighted by how far above the value it is and how the rival is doing (a rival losing share accepts more easily). The roll uses `random.Random` seeded per offer, so the tests can fix it.
- **Turned down:** a 4-week cooldown before the next offer to that rival.
- **Accepted:** the price is paid with `economy.post("acquisition", -price)`. The rival's region and share become the company's; the whole fleet joins (no cap, unlike a buyout); its cash is added. A **merger integration** cost for the next 4 weeks (setting `merger_cost_weeks`) is posted each week by `rivals.week()`.
- **Financing:** a takeover can be paid with a bank loan through the existing `bank.py` loan rules, when the company is short.
- **Recorded:** an "Acquisitions" history card on the Rivals page, an audit entry, a Discord achievement post, and the achievement `acquire_1` "Empire Builder".

### 2b. Merging two real Fleet Manager Pro companies
For two VTCs that agree to join, for example a small VTC folding into a bigger one.

**Handshake through the server**, using the companies' online IDs (`online_id.py`, which already signs requests with the company secret):
1. The buying company's Owner opens Company → Mergers and makes an offer to a company listed on the VTC Finder or the Global board, using its public id. The offer is a price plus what transfers. The server stores it at `/v1/merger/offer`.
2. The selling Owner sees it in the app (it's fetched with the existing 10-minute sync) and accepts or declines it. Nothing moves until the seller accepts.

**The package:**
- On accept, the seller's app builds a **merger package** with the `move.py` machinery: a zip of the selected tables. It holds the members (without password hashes: they set a new password, or sign in with their linked Discord), the trucks, the trailers, and optionally the job history marked "from <old company>", plus a move.json. It's signed with the seller's company secret through the server, so the buyer can check where it came from.
- The package is **handed over directly** between the two Owners (a file download and upload). The server only stores the offer and the signature hash, never company data. That keeps the server small and private, as it is today.

**The buyer imports it** (Owner only, with a preview first):
- Usernames that clash get a suffix, and a review list lets the Owner rename them.
- Roles are mapped: the seller's Owner becomes a Manager unless changed.
- Trucks and trailers are added; cash moves in as one "merger" ledger line equal to the agreed price.
- Job history is imported read-only, so it doesn't count toward XP, seasons or the leaderboard twice.
- Each imported member gets a one-time recovery code (the existing `recovery.py`) to set their password.

**Afterwards:**
- The seller's company goes read-only, with a "Merged into X" banner. It leaves the Global board and the VTC Finder through the existing leave calls.
- Server: new endpoints `/v1/merger/offer`, `/v1/merger/respond` and `/v1/merger/status`, signed with the company secret, rate-limited, with offers expiring after 14 days. Admin pages list them. Offers to a company that hasn't joined the VTC Finder or the board are refused.

**Tests:**
- 2a: valuation; acceptance odds with a fixed seed; the cooldown; the price and integration cost on the ledger; a loan-financed buy.
- 2b:
  - the package refuses a bad signature;
  - password hashes are never in the package;
  - a username clash gets a rename;
  - imported jobs don't change XP, seasons or the board;
  - the seller goes read-only;
  - only the Owner can make or accept an offer (security_test);
  - the server tests (signature, expiry, rate limit, no company data stored).
- The tests use a fake server, as the board tests do.

---

## 3. Leagues and tournaments between VTCs
Built on the Global Leaderboard data, so a company takes part only if it has joined the board.

**Weekly cups (automatic):**
- Every Monday 00:00 UTC the server starts one cup per game. Each cup has a metric picked in rotation: distance, deliveries, average score, realism, tonnage. Revenue is never used, because currencies differ.
- Every company on the board is entered.
- At the cup's end, the server takes each company's **rolling-week** figure from its last sync before the close. The rolling week then covers exactly the cup's 7 days, so no new data has to be sent.
- Gold, silver and bronze are stored.

**Divisions:**
- Companies are placed by size (drivers who delivered: 1–3, 4–10, 11+), so a 2-driver VTC isn't up against a 40-driver one.
- Per-driver metrics (distance per active driver) are used where that's fairer.

**Seasonal league:**
- A cup place earns league points (10/6/4, then 1 for taking part).
- A league season runs for a calendar quarter, the same as VTC seasons, with promotion and relegation between tiers at the end.

**Challenges:**
- A company's Owner can challenge one other board company to a head-to-head for a week, on a chosen metric.
- The other Owner accepts it in the app.
- Endpoints: `/v1/league/challenge` and `/v1/league/respond`, signed and rate-limited.

**In the app:**
- A new **Leagues** page (under Community): this week's cup live standings (from the board sync), our division, the league table, past trophies, and challenges to send or answer.
- Cup and league trophies go on the **VTC profile** and the Hall of Fame. The company's drivers get XP for a podium (`league_xp`).
- A Discord post goes out through `webhook("achievement")`.

**On the server:**
- A public `/leagues` page next to `/leaderboard`, with plain HTML and no scripts, as the board page has today.
- Tables: `cups`, `cup_results`, `league_points`, `challenges`.
- The cup is closed by the server's own timer, and it's idempotent per cup id.

**Fair play:**
- The board numbers are self-reported, as they are today. A company that leaves and rejoins the board within a cup isn't ranked in that cup.
- The admin can hide a company from leagues (the existing hide flag on the board).

**Tests:**
- Server: cup close picks the right places and runs once; divisions; points; promotion; challenge accept and expiry; signature and rate limits; the public page escapes company names.
- App: the page renders from a faked reply; XP is paid once per trophy; no data is sent unless the company has joined the board.

---

## Build order and size
1. **Branch offices 2.0:** smallest, and app-only. About one session.
2. **Leagues:** medium. Server and app changes; a server update must be uploaded before the app's Leagues page shows anything.
3. **Mergers:** 2a is small and app-only. 2b is the largest and riskiest piece (moving members and data between companies), so it should go to beta testers first.

Server changes (plans 2b and 3) need you to upload the new License Host files. I won't upload anything myself.
