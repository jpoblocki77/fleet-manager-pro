"""The "How to use this page" panel shown at the top of every page.

GUIDES maps a page's template name to a short list of steps. base.html shows the guide for whichever page is being
drawn (see install()); the panel can be folded away and each browser remembers that per page.

Each step is either a plain string (shown to everyone) or a (min_role, text) pair that only appears for members at
that role or above (roles: trainee, driver, dispatcher, admin = "Manager", owner). That way the panel fits the
person reading it: a driver isn't told to press buttons only a Manager can see, and Managers get the extra steps.
"""
from flask import before_render_template, g

GUIDES = {
    "dashboard": [
        "This is your company at a glance: the last 14 days of deliveries, who is driving right now, recent jobs and the top drivers.",
        "Needs your attention lists what is waiting for you, the most pressing first. It goes away when there is nothing to do.",
        "Click a driver, a job or a truck anywhere on the page to open its full details.",
        "Announcements, upcoming events and open contracts appear here too, so check this page when you start a session.",
        "Press Game time or Real time to switch between the In-game calendar and the Schedule calendar.",
        "The In-game calendar marks the days your loads are due with a dot and lists them below: the game's own deadline and your dispatch contract's. A contract gets its day once its load is picked up.",
        "The Schedule calendar has real dates: who is off, the season's last day, and when your stored cargo starts to lose its worth or is thrown away.",
        "Use the game picker at the top of the window to show ATS, ETS2 or both.",
        ("admin", "Service reminders appear here when a truck is due or nearly due; Log service records it in one click."),
        "Celebrations this week: work anniversaries coming up and milestones (100th load, 50,000 miles...) reached in the last seven days.",
    ],
    "live": [
        "Start American Truck Simulator or Euro Truck Simulator 2 and this page fills in by itself (it updates 4 times a second).",
        "Current job, truck, fuel, damage, lights, warnings, navigation and your Hours of Service clocks are all shown live.",
        "With the Multi Drop Plugin, each stop is recorded on the load's page as you unload, and its pay is added when the last stop is delivered.",
        "If it says \"Waiting for the game\", make sure the game is running and the telemetry plugin is installed (Settings, Telemetry tab).",
    ],
    "fluids": [
        "Drive with the game running and the tank bars and graph fill in on their own.",
        "Pick a range (1 hour, 6 hours, 24 hours or 7 days) to see how the levels changed; refuels show as jumps up.",
        "Each tank shows the price where the truck is and what filling it up would cost.",
        "Every fill-up is listed at the bottom with the price, what it cost, and where it was.",
        ("admin", "Diesel uses the game's own price in each state; set the AdBlue price in Settings, Economy tab."),
        ("admin", "Pick a driver at the top to see their truck instead of your own."),
        "When fuel or AdBlue gets low you get a notification.",
        ("admin", "Turn the low-fluid notification off in Settings, Compliance tab."),
    ],
    "telemetry": [
        "Every value the game sends through scs-telemetry.dll is listed here, grouped by truck, trailers and job.",
        "Values that change flash red, so you can see what reacts when you press something in the truck.",
        "Pause freezes the list; Download snapshot saves everything as a JSON file for troubleshooting.",
    ],
    "overlay_setup": [
        "In-game overlay: tick the values you want, choose alerts and where it sits, press Save, then Open the overlay.",
        "In the game, press the hide/show key (Ctrl + I unless you changed it). Clicks go straight through it.",
        "Run the game in windowed or borderless mode; exclusive full screen hides every other window.",
        "Each alert plays a sound: a chime for a notice, two beeps for a warning, an alarm for something serious. Set the volume or turn it off under Alerts.",
        "Stream overlay: pick a layout and panels, then Copy the link into an OBS Browser source. Keep that link private.",
    ],
    "map": [
        "Scroll to zoom and drag to pan. The lines are roads your company has driven; dots are drivers on the road right now.",
        "Whole map shows everything; Fit drivers zooms to the trucks that are driving.",
        "The map fills in as your drivers deliver more loads, so it grows over time.",
    ],
    "jobs": [
        "Every delivery is listed here. Jobs driven with telemetry log themselves the moment you deliver.",
        "Use the filters (driver, game, status) and press Filter to narrow the list.",
        "Click a job to see its route, timeline, costs and driving score.",
        "Drove without telemetry? Use Log a job manually; a Manager approves it before it is paid.",
    ],
    "job_detail": [
        "This page shows one delivery: the route driven, a timeline of the trip, the costs and the driving score.",
        "Press Replay trip to watch the truck drive the route again, with its speed and the fines, tolls and refuels "
        "appearing where they happened. Drag the slider to jump to any point.",
        ("admin", "Approve & pay or Reject a manual job, clear warning flags, or delete the job."),
        "Use your browser's Back button to return to the Logbook.",
        "Kudos: on someone else's delivered load, press Give kudos with a short note. Five a day; one per load.",
    ],
    "distance": [
        "Type or pick a From city and a To city, then press Get distance. Add a stop for a longer route (up to four).",
        "The game's distance comes from the job offers in your newest save; From a past load is what the game said when your company took a load on that route.",
        "Estimate is worked out from the map. It's usually close, but mountains, ferries and short trips can make the real drive longer.",
        "Some cities share a name, like Springfield: pick the one in the right state.",
    ],
    "company_finder": [
        "The table lists every company depot in the game: one row per company and city.",
        "Type a company, a city, a state or a country in the box; pick ATS or ETS2 next to it.",
        "Click a company or city name in the table to show only that one. Click a column heading to sort by it.",
        "Type of place says what a company is: a warehouse, store, factory, farm, port and so on. Pick one in Type of place, or click it in the table, to see only those.",
        ("owner", "Is a type wrong? Press Change next to it and pick the right one, for every city or only that one."),
        ("dispatcher", "Using a map mod? On the game PC press Scan for map mods: its companies and cities join this table and the New contract lists, with the real city, state and province names read from the mods switched on in your game profile (the mod files are only read). Cargo mods are found by the same scan: their cargo joins the New contract cargo list as Mod cargo."),
    ],
    "job_new": [
        "Use this form for a delivery you drove without telemetry, for example on another PC.",
        "Fill in the route, cargo, distance and pay, then press Submit job.",
        "If manual approval is on, the job waits in the Logbook until a Manager approves it.",
    ],
    "dispatch": [
        "Contracts are jobs the company wants driven.",
        ("dispatcher", "Press New contract to post one (route, cargo, pay and deadline). Pick both cities and the distance and driving time show."),
        "A contract's deadline is in game hours. It starts when its load is picked up and runs on that driver's in-game clock, sleep included. The game keeps its own deadline for what it pays.",
        "Each open contract shows its distance. Press it for the driving time, fuel cost and a map of the route.",
        ("dispatcher", "Give to crew hands an open contract to a crew driver. They haul it as their next load, and the bonus is paid when they arrive."),
        "Drivers press Claim to take an open contract (Release gives it back).",
        "Pick up the matching load in the game and the contract links up and completes by itself on delivery; Done finishes it by hand.",
        "Send to game puts the contract into your game's freight market so you can pick it up in the truck.",
        "Press Company & City Finder to see which cities a company is in, or which companies a city has.",
        ("dispatcher", "Assigned drivers get a notification; Cancel or Reopen a contract if plans change."),
    ],
    "planner": [
        "Pick a start city and a destination, then press Check this lane.",
        "You'll see what that lane has really paid your company, what it costs and how long it takes, from your own loads.",
        "Best next legs suggests where to head after you arrive; Most profitable lanes shows your best routes overall.",
        "A new lane gets its distance from the game's road distances in your save, or from the map; a distance you type is used first.",
        "The city lists have every city on your map, also the ones a map mod adds, once you've scanned for map mods.",
    ],
    "medical_card": [
        "Your card shows how long your medical exam is good for. Press Book exam to take one: it's paid straight away and you get the result at once.",
        "Most exams give a full card, good for a year of game time (365 game days). A short card lasts 182, with a follow-up at half price after 30.",
        "Silver and Gold medical insurance, picked on the Household page, pay part of the exam.",
        "Drive for several companies with join codes? An exam you pay for in one is good in all of them.",
        "A full card can be renewed in its last 30 game days without losing any. You're reminded 14 and 3 game days before it runs out.",
        "Game days pass on your own in-game clock, sleep included. Time with the game closed doesn't count.",
        ("admin", "The team's cards shows who needs one. An exam you add on Driver Records counts too."),
        ("owner", "Turn cards on in Settings, Compliance, and choose who pays and whether drivers without one are held back."),
    ],
    "credit_card": [
        "Get a card with one press. Your credit score sets its limit and interest, and both get better as the score goes up.",
        "Tick what goes on it: vacations, My Garage, household bills, inspections and registration, medical card exams, night school, family and pets, and truck shows. If something doesn't fit, your bank account pays. You can pay your yearly income tax with it on the Income Tax page.",
        "A statement comes every 4 weeks, and you have 2 weeks to pay it. Pay it in full and there's no interest.",
        "Pay at least the minimum. Paying on time raises your credit score. Missing a payment lowers it, adds a late fee and puts the card on hold until you've caught up.",
        "Autopay pays the whole statement for you. If there isn't enough money, it pays the minimum.",
        ("owner", "Turn cards on in Settings, Economy. Limits follow Household costs there."),
    ],
    "income_tax": [
        "With the yearly bill on, nothing is taken from your paydays. The tax adds up here, and you pay it once a year.",
        "Your tax year lasts 365 days on your in-game clock, sleep included, or a real year if that ends first.",
        "When it's over you get a bill and have 30 days to pay it from your bank account and savings, or with your credit card. If it's more than your card has room for, the bank account pays the rest. Pay late and it costs 5% more and lowers your credit score.",
        "The calculator estimates the year's tax from your usual week, and how much to put aside each payday. Change any number to try something else.",
        "Money you put into retirement isn't taxed until you take it out.",
        ("owner", "Turn the yearly bill on in Settings, Economy. The rate is always 18%."),
    ],
    "night_school": [
        "Pick a course and pay for it from your bank account, or your credit card if night school is ticked there. You take one at a time.",
        "Read the study notes while the course runs. It takes 30 days on your in-game clock, sleep included. If you don't play much, it's over after 30 real days at the latest.",
        "When it's over, take the exam: 5 questions, and 4 have to be right. If you don't pass, you can pay to try again with new questions.",
        "Pass and the perk is yours for good. There are 9 courses, and you can pass them all. The diesel perk takes money off repairs of whichever truck is assigned to you.",
        ("owner", "Turn night school on in Settings, Economy. Prices follow Household costs there."),
    ],
    "family": [
        "Adopt a dog or a cat for more XP on every load. You can have two pets.",
        "Get married, then have up to 3 kids. A baby comes 4 weeks after you pay the hospital, and better medical insurance pays more of it.",
        "Kids grow a year every 4 real weeks. They move out at 18.",
        "Everyone adds to your weekly household bills. A family also needs more than a room in a shared house.",
        "End the week in your home state and the home time bonus is bigger for a partner and each kid. Set your home city on the Household page.",
        ("owner", "Turn this on in Settings, Economy. The weekly costs are only charged when drivers pay household bills."),
    ],
    "truck_show": [
        "Pick the truck you drive, or a vehicle you've finished restoring in My Garage, and enter the next show.",
        "Get it ready. Repair the wear, have it detailed for the show, and add chrome and paint, which stay on the vehicle.",
        "The judges add 0 to 30 points of their own, so anything can happen.",
        "The three best win $2,000, $1,000 and $500 (before Household costs) and a trophy. Drivers from the same company compete with each other too.",
        "Withdraw before the day and you get the entry fee back.",
        ("owner", "Turn truck shows on in Settings, Economy. Prices and prizes follow Household costs there."),
    ],
    "side_business": [
        "Buy a business from your bank account; savings make up what it lacks. You can run up to 2 at once.",
        "It pays you every Friday: the week's sales less its running costs. Some weeks are slow, and a slow week can lose money.",
        "Now and then something breaks. It sells half as much until you press Fix it.",
        "Each business has two upgrades that raise its sales for good.",
        "Sell it whenever you like, for a bit less than you paid. The bar shows how much of its cost it has earned back: a year or so is usual.",
        ("owner", "Turn it on in Settings, Economy. Prices follow Household costs there."),
    ],
    "my_garage": [
        "Buy a vehicle from this week's ads. The list changes every Friday, and a vehicle someone buys is gone.",
        "Restore it in four stages: engine, body, paint and interior. You pay for a stage when you start it, and it takes 2 real days. The next one waits until you start it. Work on one vehicle at a time.",
        "Now and then a stage has a hidden problem and costs half as much again. You see that before you pay.",
        "Sell it whenever nobody is working on it. You only learn what it's really worth once it's finished: up to 25% more or less than usual.",
        "A home you live in has room: 1 for a mobile home or condo, 3 for a family house, 6 for a ranch. Otherwise you rent one storage spot.",
        "Insurance and storage come out every Friday. These vehicles are for fun: driving pays much better.",
        ("owner", "Turn it on in Settings, Economy. Prices follow Household costs there."),
    ],
    "vacations": [
        "Pick a trip and its first day, then press Book. The price comes out of your bank account; savings make up what it lacks.",
        "Your time off is booked with it, so dispatch won't give you loads. These are real days, not game days.",
        "Cancel before the first day to get all your money back. Once the trip has started, nothing comes back.",
        "When the trip ends you get a souvenir. It shows here and on your driver page.",
        ("owner", "Turn vacations on in Settings, Economy. Prices follow Household costs there."),
    ],
    "house": [
        "Pick your home city on the Household page first: the house is there.",
        "Pick a home, how much to pay now and how long the mortgage runs, then press Buy. Savings make up what your bank account lacks.",
        "The mortgage comes out every Friday after payday. A better credit score means less interest; a Poor score means cash only.",
        "While you live there, the home bill on the Household page isn't charged. Rent it out and tenants pay you every Friday, but the home bill comes back.",
        "The value moves a little each week. Selling pays you the value, less the fees and what you still owe.",
        ("owner", "Turn it on in Settings, Economy: Drivers can buy a house."),
    ],
    "bank": [
        "Your own bank account, separate from the company account. Your pay is deposited every Friday at noon.",
        "Next payday shows what you have earned so far and the loads it comes from.",
        "The statement lists every deposit, traffic ticket and fine; Pay slips lists the loads in each payday.",
        "Personal loans: pick one of four APRs and the money is in your account straight away; it is paid back every Friday.",
        ("admin", "Driver accounts at the bottom opens any driver's account you manage."),
        ("owner", "Your own truck: as the Owner you can go owner-operator here even when drivers can't. You keep a share of "
                  "each load's pay and pay your own fuel, repairs and insurance from this account."),
    ],
    "cdl": [
        "Take the drivers test to get your licence: two in-game hours, in your own truck, with the game running.",
        "A licence has 12 points. Accidents, red lights, fines and every few real minutes of driving too far over the speed limit cost points and a ticket. The speeding minutes start again with every load, and after 10 real minutes without speeding.",
        "One point comes back every real day. At zero your licence is suspended: wait, or pay the fine, then retake the test.",
        "Drive for several companies with join codes? You have one licence and one points total for all of them. Each company still charges its own ticket.",
        ("admin", "Turn licences on in Settings, Compliance tab. Issue, suspend or clear a driver's licence in the table here."),
    ],
    "compliance": [
        "The logbook records your duty status on in-game time: driving, on duty, off duty and sleeper berth.",
        "The clocks and the daily log update every 15 seconds while the page is open, on computers, tablets and phones.",
        "Use Change duty status when you stop or start work; driving is recorded by itself from telemetry.",
        "Simulate rest gives you a break, a sleeper berth or a full restart without waiting in the game.",
        "Fill in a DVIR (inspection report) before and after trips, and mark defects Repaired once they are fixed.",
        "The checks start on OK. Where the game shows a problem, like wear, low fuel or a warning lamp, the check is marked for you. Look at it before you sign.",
        "Fuel, papers and parking are only reminders: they never hold the truck or cost anything.",
        "Connected to other companies with a join code? Reports, roadside inspections, rests and driving hours go to all of them, so you do each one once.",
        "Rules and limits are set in Settings, Compliance tab (US or EU rules per game).",
    ],
    "fleet": [
        "Trucks, garages and trailers your company owns. Trucks driven with telemetry are added by themselves.",
        "Use the Truck, Trailer and Garage buttons to add or buy one by hand.",
        "Click a truck to see its condition, jobs and maintenance history; Record maintenance logs a repair or service.",
        ("admin", "Sell in a truck's or trailer's row sells it: the suggested price is 60% of what you paid, or of the "
                  "dealer price for a truck added by telemetry. A leased one shows Lease instead: buy it out first."),
        "Sold trucks and trailers can be cleared from the list with Delete sold & returned; Delete sold trucks and Delete returned clear just one kind (returned: leases ended, quick jobs), and each one has its own Delete button. A garage with no truck, trailer or driver based there shows Sell, and Sell unused sells all of them for what they cost.",
        "A truck marked quick job was lent by the game for a quick job: it costs nothing to repair or maintain, can't be "
        "sold, and leaves the fleet by itself when the job ends (or press Hand back).",
    ],
    "truck": [
        "This page shows one truck: its condition, the jobs driven in it and its maintenance history.",
        ("dispatcher", "Profit and loss shows what the truck earned against every cost (fuel loaded and empty, tolls, "
                       "fines, driver pay, repairs, lease), per mile too. Pick 30 days, 90 days, a year or all time."),
        "Next service in counts down to the next service; at its recent pace you also see about how many days are left.",
        "Edit changes the name, plate or details; Sell takes it out of the fleet and credits the company.",
        "Delete from list only removes the record, without any money changing hands.",
        "A quick-job truck (lent by the game) has Hand back instead of Sell: no repairs or maintenance are charged for it.",
    ],
    "leasing": [
        "Lease a truck instead of buying it: pick a plan in Compare lease plans and press Lease on.",
        "Your leases shows what you are paying now; click a lease to buy it out, end it or renew it.",
        ("admin", "Add or edit lease plans with New plan."),
    ],
    "lease": [
        "This page shows one lease: what it costs, what ending it today would cost, and every payment so far.",
        "Use Buy it to own the truck outright, or Renew when the term ends.",
    ],
    "trailer_leasing": [
        "Lease a trailer instead of buying it: pick a plan in Compare trailer lease plans and press Lease on.",
        "Trailer leases have no mileage limit; you pay a fixed amount every week and decide at the end.",
        "Your trailer leases shows what you are paying now; click a lease to buy it out, end it or renew it.",
        ("admin", "Add or edit trailer lease plans with New plan."),
    ],
    "trailer_lease": [
        "This page shows one trailer lease: what it costs, what ending it today would cost, and every payment so far.",
        "Use Buy it to own the trailer outright, or Renew when the term ends.",
    ],
    "finance": [
        "The company ledger: freight income, fuel, tolls, repairs, payroll, garages and loans. Fines are here only when the company pays them (Settings, Economy tab).",
        "Entry records money in or out by hand; Take a loan borrows cash and Pay off now clears a loan early.",
        "Driver earnings shows what each driver has earned; it reaches their own bank account on Friday at noon.",
        ('admin', "Profit Share (when it's on in Settings): approve or skip last month's share of the profit; drivers are paid on payday."),
    ],
    "bankruptcy": [
        ("owner", "Turn bankruptcy on in Settings, Economy, and set how far below zero the company has to be. It never happens by itself: you file here, by typing the company's name."),
        ("owner", "Reorganize keeps everything. Half the debt is forgiven and the rest is paid in 26 weekly payments. Miss 3 in a row and closing out is the only way left."),
        ("owner", "Close out keeps one truck, one garage, your drivers and all history. The rest is sold at 60% of its value and the company starts over with 10,000."),
        ("owner", "Afterwards the credit score drops (it fades over two years), the bank lends nothing for 13 weeks and charges more for 26 weeks after that, your reputation drops, and you can't file again for 52 weeks. Drivers' own money is never touched."),
    ],
    "income": [
        "Every bit of money that has come into the company account: freight, broker premiums, sales, loans, capital and the rest.",
        "Earned income is what the company makes by working; the other kinds of money in are shown apart so they don't flatter the numbers.",
        "Click a type or category to see only those entries, or filter by driver or search for a customer or cargo.",
    ],
    "money": [
        "Your own money: what you have, what you owe, what came in and went out, where it went, and your next bills. It warns you when your bank account can't cover one.",
        ("admin", "The company's money is at the top, with a warning when its account is heading below zero in the next 30 days."),
        "Under Savings you can move money to and from savings and set a goal to save for.",
        "Press a bill to open the page it belongs to. Your own bills marked 'not paid automatically' have a Pay button.",
    ],
    "bills": [
        "Your bills in the order they're due, the overdue ones first. A bill that comes back every week is on one line, with what it adds up to. Most are paid automatically on their date; the others have a Pay button.",
        "Paid in the last 30 days, under each list, shows what was paid already. With two or more bills of your own to pay by hand, Pay all does them in one go.",
        "Pay it off, on a loan or a mortgage, pays all of it today, which saves the interest still to come.",
        ("admin", "The company's bills are next to yours: loans, leases, garage upkeep, terminal rent, wages, insurance, office upgrades and company tax."),
        ("admin", "Day by day, further down, shows what the company account would hold after each payment. Expected balance adds an average day of trading; With no new loads is the dated payments alone, the worst case."),
        ("admin", "A red badge marks a day the account would go below zero: move money, slow spending or pay a loan off before then."),
    ],
    "what_if": [
        "Tick what you're thinking of doing: buy a truck, hire a driver, take a loan, open a garage. You can tick several at once.",
        "Show what changes compares the next 4 weeks of cash, the monthly profit and the credit score with and without it. Nothing is bought or changed.",
        "The break-even rate at the bottom is what a load has to pay per distance to cover the fixed costs and the running costs.",
    ],
    "expenses": [
        "Every cost the company has paid, including fuel, tolls, fines, repairs and payroll.",
        "Filter by category, driver, truck or period to see where the money goes.",
        "Add expense records a cost by hand; Edit or Delete fixes one entered by mistake.",
    ],
    "insights": [
        "How the company really makes money, from delivered loads only.",
        "Pick a period at the top, then compare trends, cost and pay per distance, best lanes, cargo, trucks and drivers.",
        "Use it to decide which routes, cargo and trucks to focus on.",
        "Lower down: fuel by load weight (what heavy loads cost in fuel), empty miles (driving with no cargo between loads, "
        "and which drop-offs leave you far from the next load) and pay trends (pay per distance by job market and cargo).",
        "Profit and loss per truck lists every truck's revenue, all its costs and its profit per distance for the period.",
        "Hired drivers lists each AI driver in the company's linked save: loads, distance, revenue, wages, fuel, repairs and profit.",
        "Where to hire next compares your garages by profit per driver and says where the next driver should go.",
    ],
    "next_load": [
        "Save the game (or let it autosave), then open this page on the PC where the game is installed.",
        "The jobs on offer in your newest save are ranked by estimated profit per distance, counting the empty drive to the pickup.",
        "Weight is the cargo only, without the trailer. It counts the mods you have switched on, since some change what cargo weighs.",
        "Two loads ahead pairs each top load with the best job on offer where it delivers, and ranks the pairs by what both earn per mile together.",
        "The starting point is where your truck is now, or where your last load was delivered; type a city to start somewhere else.",
        "Pay is an estimate from what your own loads of that cargo paid, plus your hired drivers' loads from the save; "
        "the more loads, the better the estimates.",
        "Hiring drivers in the game helps: a few drivers working for a few in-game weeks add dozens of loads.",
        "Text and binary saves both work. Cities that aren't on the bundled map are placed from the road distances in "
        "your save; their empty distances are marked ~ because they are rougher.",
        "Take the job you like in the game's freight market at the pickup company.",
        "Best Short Loads (in the menu, or the button at the top) lists only the jobs with a loaded drive under "
        "500 mi (800 km), with the same filters. The limit can be changed in Settings.",
        "Map shows the job on the Fleet Map: dashed for the empty drive to the pickup, solid for the loaded leg, and "
        "the diesel price in each state on the way. While you're driving, it also says where to fill up: the cheapest "
        "state your tank reaches with 15% to spare, kept up to date as you drive. The Dashboard shows the best 3 too.",
        "Great-load alert (at the bottom): when you save and the best job pays well above your average, you get a notification.",
        "Best Short Loads has its own alert at the bottom, for a short load that pays well above your average short load.",
        "Each load has an on-time badge: on time, tight on time or likely late. It counts the loaded drive from the "
        "pickup plus the Hours of Service stops (in ATS a 30-minute break after 8 hours of driving and a 10-hour sleep "
        "after 11; in ETS2 the EU rules), and compares it with the time the game gave your own past loads of a similar "
        "length. It assumes you start rested: (rest first) means your logbook is nearly out, so sleep before you take "
        "the load. Hover it for the hours.",
        "Delivery reputation (the score at the top, 0 to 100, starting at 50): an on-time, undamaged delivery raises it, "
        "being late, cargo damage and accidents lower it. Every perfect load (on time, 2% damage or less, no accident) "
        "adds a bonus, 5 perfect in a row adds more, and gains count double while the score is under 50.",
        "A high reputation pays up to 8% more per delivery and brings more and better customer offers; a low one pays "
        "less. The pay shown here already counts it. Turn it off in Settings (Delivery reputation).",
        "Roadside inspections count too: a clean one raises the reputation; violations, out-of-service orders, overweight "
        "loads at weigh stations and cargo claims from customers lower it.",
    ],
    "performance": [
        "Shows each driver's loads, distance and whether loads arrived before the in-game deadline.",
        "Pick a period at the top; click a driver to see every load they delivered and how late any were.",
    ],
    "drivers": [
        "Everyone in the company. Click a member to see their profile, jobs and records.",
        ("admin", "Press Add member to create a login for a new driver and set their role."),
        ("admin", "Roles you add in Settings, Roles tab show up in the role list, with their own name and colour."),
        ("admin", "Divisions groups drivers into teams; former members can be deleted once they have left."),
        ("admin", "Connect a driver sets up a driver who plays on their own PC, at home or anywhere, so their jobs show up here."),
    ],
    "driver_records": [
        "Certifications, medical exams and training for each member, with a score from their loads: on time, damage, revenue per distance and violations.",
        "Training and safety courses the company paid for, and night school courses, are listed under Training by themselves.",
        "You always see your own records. Only the Owner and Managers see everyone's.",
        ("admin", "Open a member to add or delete a record. Expiring lists what has run out or will within 30 days; a renewed one drops off the list."),
        "These are for your own records: an expired one doesn't stop anyone driving or change their pay.",
    ],
    "careers": [
        "Every driver has a step on the company's ladder. Each step has goals; meet them all and you're ready for the next one.",
        "Safe distance counts loads with under 1% damage and no fines. On time and damage look at your last 30 loads, so a bad start can be driven off.",
        "The level and rank from XP are separate: they still go up by themselves.",
        ("admin", "You and the driver are told when their goals are met. Nobody moves up until you press Approve, and you can leave the raise out."),
        ("admin", "Place somebody by hand puts drivers who were here before the ladder on the right step, without a raise. A trainee joins the ladder once promoted to Driver."),
        ("admin", "Under What a step opens, keep a truck for a step and up, or open the brokers' hazmat and oversize loads from a step. The game itself can't be stopped from letting somebody drive a kept truck."),
    ],
    "profitplan": [
        "What each truck and trailer earned, what the next 12 months look like if it goes on like that, and whether to keep, repair, sell or replace it.",
        "Open a row to see how its figures add up.",
        "It only advises. Nothing here buys, sells, repairs or books anything.",
        "The next 12 months use the pace of the last 90 days, and the upkeep from your maintenance plans where there are any (Maintenance > Plans).",
        "A trailer's loads are the truck's loads too, so don't add the two tables together. Contract and other bonuses aren't in the truck's figures.",
    ],
    "maintenance": [
        "Schedule shows what each truck and trailer needs next, by distance and by date: its service, or a work order that is due sooner. Overdue ones come first, and trailers are only due by date.",
        ("admin", "Plans makes work orders by itself: say what repeats, for which trucks or trailers and how often. You're told when one is made and again if it goes overdue. Cancelling a plan's work order skips that round."),
        ("admin", "Create a work order for a job on a truck or trailer, with a due odometer, a due date or both. Start it when it goes in and press Done when it's finished."),
        "If a driver's companies are connected with a join code and both have the truck or trailer, its work orders show in both. The company that presses Done pays, and the other sees it as done at no charge.",
        ("admin", "Done pays for it from the company account and adds it to the maintenance history. A truck's service also restarts its service countdown, and insurance and warranty pay their part of a truck's repair."),
        ("admin", "Each type costs its price in Settings > Economy, and a repair the truck's or trailer's wear. A trailer needs hooking up in the game once before it can have a repair. For something else, type the cost before pressing Done."),
        "Downtime counts from when a work order is started until it's done or cancelled.",
        "Parts is a simple stock list. It's separate from the Repair Shop's parts kits.",
        "Repairs done in the game are paid and logged by themselves, so they don't need a work order.",
    ],
    "relay_join": [
        "Type the join code a company's owner sent you (FMP-XXXXX-XXXXX) and press Join. A code works once, for 48 hours.",
        "The company then shows under My companies: press Open and sign in with the username and password they gave you.",
        "Once you've signed in, you can still read your main pages there while the company's PC is off. It's a copy from the last time it was on. Signing out deletes it.",
        "In that copy you can still claim a load, book time off, send a message or claim an expense. It's sent when the company's PC is back. Someone else may have taken the load by then; the answer shows here and in your notifications.",
        "While Fleet Manager Pro is open on this PC, your truck and jobs go to that company by themselves. Its pages only "
        "open while the company's PC has Fleet Manager Pro open; otherwise you see that it's offline.",
        "Loads you finish while the company's PC is off are kept here and sent when it's back, for up to 30 days. The company checks and pays them then. Both need version 2.2.72 or newer.",
        "Both companies also share what they turn on in Settings, Compliance tab: Dispatch loads, cargo for sale, a chat, and the papers, wear and history of trucks and trailers they both have. Both need version 2.2.67 or newer.",
        "Leave closes that company's window on this PC; you'd need a new code to come back.",
    ],
    "drivers_connect": [
        "Easiest: turn on join codes (Owner), pick a driver and press Invite. Send them the code; they type it into "
        "Join a company in their own Fleet Manager Pro. It goes through the Fleet Manager server, end-to-end encrypted: "
        "no port forward, firewall or router setup. Keep this PC on with Fleet Manager Pro open while they drive.",
        "Disconnect cuts a driver's PC off; removing or suspending the driver does it too.",
        "The direct connection below (Or connect directly) still works for anyone who prefers it:",
        "Work down the steps: press Let other PCs in (once), save your internet address, open the port on your router once.",
        "If it's on but other PCs can't connect, this page and the Dashboard say why: fix that and press Try again.",
        "If Windows Firewall would stop other PCs (they time out), this page says so: press Allow through firewall on this PC and click Yes when Windows asks.",
        "Open port 8760 and the firewall (step 3) does both at once on this PC: a Windows Firewall exception for the "
        "port (click Yes when Windows asks) and the port forward on your router. With UPnP off on the router, forward "
        "the port by hand as the card shows.",
        "Pick the driver, then Download file (or Copy the line) and send it to them. Only that driver should get it: it holds their private token.",
        "The driver puts the file in their own Fleet Manager Pro folder, double-clicks it and leaves it open while they drive.",
        "Keep this PC on with Fleet Manager Pro open while drivers are on the road.",
    ],
    "driver": [
        "This member's profile: recent jobs, favourite cargo, top destinations, achievements and records.",
        "Remote telemetry gives a token so this driver can send live data from their own PC (New token makes a fresh one).",
        "Edit profile, change password, and (for Managers) change role or fire the member at the bottom of the page.",
        ("admin", "Under Management, give the member a home terminal and a home garage; both show on their profile and the Drivers page."),
        ("owner", "Delete their records (Owner only, near the bottom): deletes just this one player's loads, expenses, fuel, money lines, "
                  "logs and XP. Nobody else's records are touched, the account stays, and one adjustment line keeps the company balance the same. "
                  "The Drivers page has the same button for the loads kept as Former driver."),
        "Recovery codes (your own profile): one-time codes that let you set a new password from the sign-in page if you forget it. "
        "The Dashboard reminds the Owner and Managers until they've made some.",
        "Your username is shown at the top of your profile (@username). Forgot it? A recovery or reset code finds your account.",
        "Sign in with Discord (your own profile, once the Owner turns it on): press Link Discord once, then the Sign in with Discord "
        "button on the sign-in page signs you in. Your password keeps working, and Unlink Discord removes the link.",
        ("owner", "The Owner can unlink a member's Discord account from that member's profile."),
        ("admin", "Forgotten password? Make a reset code and send it to them: they choose the new password themselves."),
        "Records shows the clean run: loads in a row with under 1% cargo damage and no fines, now and the best ever.",
        "A trainee's profile shows Promotion to Driver: loads delivered against the rules in Settings, Recruitment tab.",
        "When a trainee meets the rules, Managers are told once and the Drivers page shows Ready for promotion; a Manager presses Promote.",
        "Mentoring: a Manager picks a trainee's mentor on the trainee's profile; the mentor gets XP for each clean load they deliver.",
        "A mentor's profile lists their trainees with loads, average damage and how close each is to promotion.",
        "Time off: book the days you're away on your profile (up to 60 days at a time); a Manager can book or remove them for anyone.",
        "While you're on time off, Dispatch won't let you claim loads or be assigned one, and the dashboard lists who's off this week.",
        "Events page, Add to my calendar: a private link that puts company events in Google, Outlook or Apple Calendar.",
        "New link turns the old calendar link off, if you shared it by mistake.",
        "Fleet Map, Explored: how many of the game's cities the company (or one driver) has been to, and a list of the ones nobody has visited yet. Click one to find it on the map.",
        "The first driver to reach a new city gets a \"First visit\" notice, and Discord gets a post if event posts are on.",
        "Co-driver screen, Voice on: the tablet says the new speed limit, low fuel (20% and 10%), a rest break 30 and 10 minutes ahead, and cargo damage going up. Tap it once each time you open the screen if it stays quiet: browsers need a tap first.",
        "Talk to Dispatch: pick a wheel button or key, then hold it, ask a question out loud and let go. The answer comes from your live truck data and your company's records, and is read to you. It needs Ollama and the speech-to-text files on your PC.",
        "Search (Ctrl+K, or / anywhere): find a page, job (#123 or cargo or city), driver, truck, customer, event or city in one box. Arrow keys pick, Enter opens, Esc closes.",
        "Kudos: give a member a 👏 with a short note; their last five show here.",
        "Your referral link (your own profile): send it to a driver you know. Once they're hired and deliver a few loads, you get a bonus on payday.",
    ],
    "recruitment": [
        "Share your Apply link (press Copy) on Discord, TruckersMP or socials; it works even when this PC is off.",
        "Applications appear here; press Check now to fetch new ones, then Accept, Interview or Reject each one.",
        "Applications must be opened in Settings, Recruitment tab.",
        "A blue banner on every page tells Owners and Managers about new applications; Hide keeps it away until the next one.",
        "When owner-operators are on, the Apply page also offers Owner-operator on contract: they name the truck they bring and see the terms.",
        "Accepting an owner-operator with an account makes them a Driver on contract, paid the owner-operator share from their first load.",
        "Their profile shows the contract with Renew and End contract; they and Managers are reminded a week before it ends.",
        "🤝 shows who referred an applicant (from their link or what they wrote). Set referrer corrects it before you accept them.",
    ],
    "vtc_profile": [
        "Write about your company, choose its game, region, style and languages, and say what you ask for and offer.",
        "Tick List my company in the VTC Finder, then Save: drivers on the web can now find it, read it and apply.",
        "Your own questions are added to your Apply form; the answers show on the Recruitment page.",
        "The box at the top says why the company can't be seen, or gives its public link to share.",
    ],
    "find_vtc": [
        "Open the VTC Finder to search for a company by name, game, language, region, style or size.",
        "Open a company to read its profile, then press Apply. The company answers you with the contact details you give.",
    ],
    "leaderboard": [
        "Pick what to rank by (distance, revenue, deliveries, tonnage, score, XP, realism or safety) and the period.",
        "Realism rewards careful driving: distance weighted by driving score and cargo condition.",
        "Safety is the time driven within the speed limit times cargo condition, weighted by distance. A load with a fine counts half.",
        "Press Global to see every Fleet Manager Pro company ranked together; it updates every 10 minutes.",
        "Admins choose there whether the company is on the global board and whether its drivers' names are shown.",
        "Most kudos this month: the members whose loads and profiles got the most 👏 from the team.",
        "Driver of the Month (Community menu): in the last days of each month everyone except trainees votes; the winner gets XP and a 🏆 badge.",
    ],
    "dotm": [
        "Voting opens for the last few days of each month. Vote for anyone who delivered a load this month, except yourself.",
        "You can change your vote until voting closes. Trainees can't vote yet. Vote counts stay hidden until the month is over.",
        "The winner gets XP, a 🏆 badge on their profile and the Driver of the Month achievement. A tie goes to more loads that month.",
    ],
    "polls": [
        "Vote in any open poll; you can change your vote until it closes. Results show once you've voted or the poll has closed.",
        "Members with the Company polls permission (Settings > Roles) can start, close and delete polls. Everyone is told the result.",
        "Tick Anonymous when you start a poll and nobody, managers included, ever sees who voted for what. On other polls, whoever manages polls sees each answer's voters. A Discord result goes out only while Settings > Discord posts announcements.",
    ],
    "handbook": [
        "Read the company handbook and press Sign. When the Owner publishes a new version, everyone signs it again.",
        "Anyone who hasn't signed a few days after a new version (Settings > Recruitment, default 3 days) gets one reminder, and whoever sees the sign-off list is told who.",
        "A small fix (spelling) doesn't need everyone to sign again. In Settings > Recruitment the Owner can require signing before the app can be used.",
    ],
    "welcome": [
        "Each new member's welcome checklist: connect the game, sign the handbook, set up their bank, deliver a first load.",
        'The Owner picks the steps at the bottom of the Welcome Checklist page: switch built-in steps off, add up to 6 of their own (members tick those off themselves) and set the XP.',
        "Finishing it pays the XP set in Settings > Recruitment.",
    ],
    "accidents": [
        "File a report after a crash or a rough load: where, what happened and whose fault. A load with a lot of damage asks you to.",
        "Members with the Accident reports permission (Settings > Roles) review each report, but never their own.",
        'The reviewer ticks Driver was at fault. That load then counts as unsafe in the Safety score, and with an at-fault charge set in Settings the driver pays that share of the repair from their bank account.',
    ],
    "profit_share": [
        "After a month with a profit, the pool (the share of profit set in Settings) is split among the drivers who delivered that month.",
        "Approve & pay sends each driver's share to their wages; it lands on their next payday. Skip pays nobody.",
        "The Owner and owner-operators aren't included. Nothing is ever paid without your approval.",
    ],
    "achievements": [
        "Achievements unlock by themselves as you drive; each one is worth +250 XP.",
        "Unlocked ones are highlighted; each one says what you need to do to earn it.",
        "Clean Run, Steady Hands and Spotless count loads in a row with under 1% cargo damage and no fines; a damaged or fined load starts the count again.",
    ],
    "events": [
        "Company convoys, meetings and training. Press New event to plan one.",
        "Open an event and set your RSVP; showing up earns XP.",
    ],
    "event": [
        "Shows one event and who is coming. RSVP so the organiser knows you'll be there.",
        "Organisers mark who attended, then press Save attendance & award XP; Edit, Cancel or Delete the event if plans change.",
    ],
    "announcements": [
        "Company news for everyone — check here for the latest updates.",
        ("admin", "Write a post and press Post to share news with the company."),
        ("admin", "Posts also go to Discord if a webhook is set in Settings, Discord tab."),
    ],
    "messages": [
        "Pick Company chat or a member from the list, type your message and press Send.",
        "Company chat goes to everyone; picking a member sends a private message only they can read.",
    ],
    "tablet": [
        "Turn on tablet access, then scan the code with your tablet or phone camera; it opens here already signed in.",
        "The tablet must be on the same Wi-Fi network as this PC. If Windows Firewall blocks it, press Allow through firewall here.",
        "The first time, the tablet may warn about the security certificate; choose to continue. Turn access off when you're done.",
    ],
    "settings": [
        "Use the tabs across the top to move between Company, Economy, Telemetry, Compliance, Discord, Recruitment, Licence and the audit log.",
        "Change what you need and press Save at the bottom of that tab.",
        "The Telemetry tab installs the game plugin; the Licence tab moves this copy to another PC.",
        ("owner", "The Auto start tab makes Fleet Manager Pro start by itself when you start ATS or ETS2."),
        ("admin", "The Roles tab adds your own roles (Senior Driver, Night Dispatcher...): a name, a colour and a pay rate on top of a built-in level, which decides what they can do."),
        ("owner", "Only the Owner can add or hand out a role on the Manager level."),
        ("owner", "Under the permission grid, Quick fill sets a whole role's column at once: a Driver, Dispatcher or Manager preset, or the same ticks as another role."),
        ("owner", "Integrations tab, Sign in with Discord: paste your Discord app's Client ID and Client Secret, add the listed redirect addresses "
                  "in the Developer Portal (Copy buttons), then tick Show Sign in with Discord. Members link their own Discord on My Profile."),
    ],
    "updates": [
        "New versions come from the Fleet Manager server. Press Check for updates to look now.",
        "Update now installs the new version; the app closes and reopens by itself. Your data is never touched.",
        "Automatic updates (on for new companies) install them by themselves as soon as nobody is driving; turn them off to install each one yourself.",
    ],
    "system": [
        "Back up now saves a copy of the company database; automatic backups are also made every day.",
        "Logs show what the app has been doing. Filter them when you need to report a problem.",
    ],
    "customers": [
        "Customers offer lane contracts of 4, 8 or 12 weeks at a rate above spot; the better your reliability, the higher the rate.",
        "Each week of a contract needs its loads. A missed week costs a penalty and reputation with that customer.",
        ("dispatcher", "Near the end a customer offers to renew: accept, walk away, or counter once for a better rate."),
        "Contract loads due this week show on the dashboard, and Dispatch marks contract loads.",
        "Your delivery reputation (Best loads shows it) changes how many offers you get and how good they are.",
    ],
    "budget": [
        "Each expense category has a monthly budget. The bars show what has been spent so far and where the month is heading at this pace.",
        ("dispatcher", "Type a budget for any category and press Save; leave it blank for no budget. Copy last month uses last month's actual spending as this month's budget."),
        "Managers are told once when a category reaches 80% of its budget and again at 100%.",
        "The 12-month table shows what the company spent in each category, month by month.",
    ],
    "seasons": [
        "Each quarter is a season. Standings rank drivers by loads, distance, revenue, Safety (3 loads or more) and kudos.",
        "When a season ends, the top three in each category get a medal, XP and a place in the Hall of Fame, and the standings start again.",
        ("owner", "If Settings sets a season cash bonus, you approve or skip it here; nothing is paid without that click."),
    ],
    "trips": [
        "Chain 2 to 5 loads into one trip: pick an open contract or type the cities for each leg.",
        "Work it out shows the deadhead, Hours of Service breaks and rests, fuel and driver pay, the whole-trip profit, the cheapest diesel on the way and whether each deadline is met.",
        ("dispatcher", "Save the trip and assign it to a driver; they're told. Each leg is ticked off by itself when they deliver it."),
    ],
    "trip": [
        "Each leg is ticked off when the driver delivers a job between the same cities (with the same cargo, if one was set), or the contract the leg came from.",
        "When every leg is delivered the trip is done and the planner is told.",
    ],
    "rivals": [
        "Three to ten computer-run companies compete with yours in each game. Each has a home region.",
        "Where a rival holds a big share, brokers offer fewer premium loads there and pay less for them. Every load you deliver from that region pushes it back.",
        "Press Research on a rival for a report: its money, its strengths and weaknesses, how much of a threat it is and what to do about it. The Owner or a Manager orders it, and the company pays.",
        ("owner", "A rival that runs out of money goes broke. Buy it out within a few weeks and its trucks join your fleet."),
        ("admin", "Buy shares in a rival when you think it will grow, and sell them when they're worth more. Each share you buy makes the next one a little dearer."),
        ("owner", "With 60% of a rival's shares you can take it over against its will. You only pay the lawyers then; its trucks join your fleet."),
        "With Industries on, rivals own farms and factories too. Buy or take over a rival and its sites are yours. One you have no place for is sold.",
        "A bad world event at a rival's home slows it down: it loses share and money, and you can take twice as much from it there.",
        "A rival that goes broke and closes takes its shares with it: they're worth nothing then.",
    ],
    "terminal": [
        "One terminal: the trucks and drivers based there, its recent loads and how each of its last 12 months went.",
        "A load counts for the terminal its truck (or driver) was based at when it was delivered, even if they move later.",
        "With Terminal upgrades on, Buildings shows what it has, what the next level does and costs, and what each one brought in. The more levels, the higher its rank: Yard, Depot, Branch, Hub.",
        "Its branch manager can ask here for a garage or a building, or for a truck to move to or from the terminal. Nothing happens until the Owner or a Manager approves.",
        ("admin", "At the bottom, change its name, slots, branch manager and monthly targets, add a garage, or close it."),
        "Money is shown to the Owner, Managers, anyone allowed to see company money, and the terminal's own branch manager.",
        "After two full months in a row at a loss, its branch manager and the Owner get one message about it.",
    ],
    "terminals": [
        "Terminals are yards the company rents in cities. Each has parking slots, a monthly rent and a branch manager.",
        "A load that starts or ends in a terminal's city earns the terminal bonus. Each terminal shows this month's loads, profit, bonuses and rent.",
        ("admin", "Open a terminal, then give trucks and drivers a home terminal below. A truck needs a free parking slot."),
        "A terminal's branch manager can approve or reject the jobs and expense claims of the drivers based there, and sees that terminal's money.",
        "Branch standings rank the terminals each month. The leader, if it reached its targets, is the branch of the month and its drivers get XP.",
        ("admin", "Suggested cities lists where you deliver most without a terminal, with the bonus one would have earned against its rent. Fill in puts the city in the form."),
        ("admin", "Requests from branch managers wait at the top. Approving pays and does it at once, at today's cost and only if there's still money and a free slot."),
        ("admin", "Add a garage to a terminal so its trucks spend less time in the repair shop and use fewer parts kits, set monthly targets on its page, and transfer trucks between terminals for a fee."),
        ("admin", "Need more room? Under Add parking slots on a terminal's page, pick how many. Each has a one-time price and adds to the rent from next month."),
        ("owner", "Turn on Terminal upgrades in Settings > Recruitment to build a fuel island, a driver lounge, a truck wash, a sales office and a security gate at a terminal."),
    ],
    "tenders": [
        "Shippers put a lane out to tender: a number of loads between two cities over some weeks. Bidding stays open for 3 days.",
        "The lowest rate wins; a company with a good on-time record gets a small edge.",
        "Won lanes pay at least your bid rate. At the end the company owes a penalty for each load short and for an on-time rate under the target.",
        ("dispatcher", "Type your rate per mile (or km) and press Bid. You can change or withdraw it until bidding closes."),
    ],
    "bigprojects": [
        "Customers put building projects up for bids. The lowest price wins, and it comes on top of what each load pays.",
        ("admin", "Press Review and bid on a project. The review shows what it costs you, who else is bidding, whether you have the time, and what to bid."),
        "Bids stay open three game days on the Owner's in-game clock. Bigger projects open after you finish smaller ones.",
        "A project you win posts its own loads in Dispatch, one stage after the other. Claim one there, or send it into your game.",
        "10% of the price is paid when you win, and the rest as each stage is finished. Finish a game day early for 5% extra. Late days cost 2% of a stage's pay each, and after ten a rival gets the rest.",
        ("admin", "Under Joint projects are the ones a linked company asks you to haul with it. Open one to see what a load pays, and press Join the project."),
        "Finished projects hang on the wall further down, with who brought the most loads. The Fleet Map shows where you're building and where you're done.",
    ],
    "bigproject": [
        ("admin", "The suggested price gives the best mix of chance to win and money kept. Safer wins more often for less, and Higher pays more but wins less often."),
        ("admin", "Press the button under a price to bid it, or type your own. You can change or withdraw it until bidding closes."),
        ("admin", "The costs are your own: what you paid for fuel and repairs, your tolls, and your drivers' pay. Change how much you drive back empty to see what it does to the price."),
        ("admin", "Under Crew, pick the crew drivers that haul for a running project. Each takes one load at a time by themselves."),
        ("admin", "Under Cargo from your storage, sell the site lumber or metal coils you bought on the Cargo Market. With less than a full trailer in storage, the supplier sends the loads as before."),
        ("admin", "Under Share with linked companies, tick who hauls with you. They need a join code with you and this version. Each is paid for the loads it delivers."),
    ],
    "jointproject": [
        "A linked company won this project and hauls it with others. It keeps the clock and the deadline.",
        ("admin", "Press Join the project, and its loads come to your Dispatch by themselves."),
        "Claim a load there and wait until the other company confirms it. Then haul it like any other: it pays when it's delivered.",
        ("admin", "You can leave at any time. A load you already claimed is still yours to deliver."),
    ],
    "crew": [
        "The crew are computer-run drivers for the company's spare trucks. They don't log in and don't count in the Logbook or on the leaderboard.",
        ("admin", "Hire from this week's applicants. More skill costs a higher weekly wage, and most are best at one kind of work."),
        ("admin", "Give each driver a truck nobody else drives. They work from that truck's home terminal; pick one if the truck has none yet."),
        "They find a load at their terminal, drive it in real time and bring another one back, about a load a day. It goes on while the program is closed; you see it when you open it again.",
        "A load pays the company when it arrives. Fuel comes off, and the miles and wear go on the truck. With a part 25% worn they wait until the truck is repaired.",
        "Some loads meet trouble: a breakdown, a delay, damaged cargo or a ticket. Skilled and careful drivers have less of it, and a worn truck breaks down more. A late load pays 15% less.",
        ("dispatcher", "When a bad world event is on, this page asks what the crew should do: stay out of the area, carry on, or haul there for triple pay."),
        "With the Repair Shop on and a mechanic hired, they bring a worn-out truck in by themselves.",
        "They can haul your contracts and your own cargo too: give them a load on Dispatch or under Waiting to be hauled on the Cargo Market. It comes before the loads they find themselves.",
        "Your own cargo pays no freight. It's sold or put in storage when they arrive.",
        ("admin", "Course sends a driver away for three days. They come back one level better, with a higher wage."),
        ("admin", "Look at how they feel under their name. Low pay, no truck and no days off make them unhappy; a raise helps. Someone who wants to leave says so a week before."),
        ("admin", "A rival may offer a good driver more money. You have four days to match it. Without that they may go, though a happy driver often stays."),
        "The Fleet Map shows where each truck is on its trip, in blue. Reports has a Crew part with what every driver left that month.",
        ("dispatcher", "How they're doing shows who makes money after fuel, trouble and wages, over 7 or 30 days, and names a truck that isn't worth keeping. The Profit Planner has the full sum."),
        ("admin", "Every morning you get a short summary of the crew's last day. Turn it off in Settings, Recruitment."),
        ("admin", "Wages are paid every seven days from the day they were hired. Letting someone go pays the days since their last payday."),
    ],
    "shop": [
        "The company's own repair shop fixes trucks and trailers for less than the dealer, using parts from stock.",
        "A truck in the shop is off the road until it's done. Each mechanic fixes a set amount of wear an hour.",
        ("admin", "Hire mechanics, buy parts and send trucks in. Mechanics are paid every week, busy or not."),
        ("admin", "Buy parts kits in bulk for a discount: by default 10% off 50 kits or more, 15% off 100 and 20% off 250 (set in Settings)."),
        ("admin", "Hire from 10 candidates a week. Each has a level (Apprentice to Master: faster, and paid more) and may have a specialty that makes them quicker on that part. A waiting truck goes to the fastest free mechanic for it."),
        ("admin", "Send a mechanic on a training course to go up a level. They're away from the shop for a few days, then come back faster and paid to match."),
        "Repair the truck in the game afterwards: the game still charges for it, so the part the shop already fixed comes back as a shop repair credit in the Fleet Manager Pro Fees Received save slot (when that save is linked). Until then the game still shows the old wear, but the shop won't charge for it again.",
        "Trailers work the same way. Hook your own trailer up in the game once and its wear shows on Fleet & Garages; a Manager can then send it to the shop. Repair it in the game afterwards and the part the shop fixed is refunded like a truck's.",
        "Trailers that come with freight market or quick jobs belong to the game, so they aren't tracked or repaired.",
        "Trucks based at a terminal with a garage are fixed quicker and use fewer parts kits.",
        ("admin", "Turn on automatic reorder: when stock falls to the level you set, the shop buys more kits by itself and lets you know. If the company can't afford them, you get a warning once a day."),
    ],
    # 2.2.22
    "registration": [
        "Every truck and trailer the company keeps is registered for a year of game time for a fee. The tables show when each one runs out. Trailers the game lends you for a load don't count.",
        "Only in-game days count, sleeping included. Nothing runs down while the game is closed. A truck or trailer follows the game clock of its driver; one without a driver follows the Owner's.",
        "Each one also needs a yearly inspection, and can't be registered without a passed one. It fails with a part worn 25% or more, or a reported defect that isn't repaired: fix it, then have it inspected again.",
        "One whose registration or inspection has run out is fined at every roadside inspection until that's done.",
        "An overweight permit lets a truck carry loads over the weight limit without being fined at weigh stations or inspections, for as long as it lasts. Permits run on real days.",
        "The driver pays for the inspection and registration from their own bank account, then their savings: whoever the truck is assigned to, or last pulled the trailer. You can press Inspect and Renew on your own. The company pays for ones without a driver, and for overweight permits.",
        ("admin", "Press Inspect, then Renew, or use the button at the top to do both for everything that's due. Renewing early adds the time on from the current end date."),
        ("admin", "Owners and Managers get a reminder when something runs out soon. Set the fees, lengths and fines in Settings. There you can also keep Dispatch from giving loads to a driver whose truck or trailer has expired."),
    ],
    "emissions": [
        "Each delivered load's CO2 is worked out from the fuel it burnt, and compared per tonne-kilometre: the cargo's weight times the distance driven.",
        "Lower is better. Heavy loads, steady speeds and fewer empty kilometres bring it down.",
        "A load at or under the company's target earns a green bonus on top of its pay (set the target and the bonus in Settings).",
    ],
    "worldevents": [
        "World Events are big things that happen on the map: a hurricane, an earthquake, a tornado, a port strike or a record harvest.",
        "You get a warning a day or two ahead. Then the event lasts about a week of game time, and things ease back to normal.",
        "Some warnings turn out weaker than expected, or come to nothing.",
        "Loads into or out of the area can pay extra. It's booked when you deliver, and a load keeps the extra it had when you picked it up.",
        "Bad events need relief loads. They wait in Dispatch and pay a bonus each. Reach the goal in time for one big bonus, a better delivery reputation, and XP for everyone who hauled.",
        ("dispatcher", "With a crew, pick what they do while a bad event lasts: stay out of the area, carry on, or haul there for triple pay. Triple pay means far more trouble and wear."),
        "Rivals based in the area lose part of their share and money, and don't win any back while it lasts. Loads you deliver from there take twice as much from them.",
        "After a disaster like a hurricane, an earthquake or a wildfire, part of the area has to be rebuilt. With Big Projects on, that job is put up for bids and pays more than usual.",
        "Diesel can cost more in the area, and prices on the Cargo Market move. Each card says what changes and by how much.",
        "The Fleet Map shows each area as a colored circle. The Owner's in-game calendar shows when an event starts and ends.",
        "Companies linked with a join code get the same events, each on its own game clock. Everyone's relief loads count toward one goal, and each company that brings at least one gets the bonus.",
        "Only the Owner's in-game days count. Nothing happens while the game is closed.",
        ("owner", "Turn World Events on in Settings, Recruitment, under Freight market. You also set there how often big events happen."),
    ],
    "weather": [
        "Each region gets a forecast every week: clear, rain, fog, snow, storms or roadworks.",
        "Loads that start or end in bad weather earn hazard pay and XP, but are more likely to run late. The trip planner warns about them.",
    ],
    "industries": [
        "The company's own farms, sawmills and oil wells make cargo every game day, and factories work it up. It goes into each site's yard, which costs no rent.",
        ("owner", "Pick a kind of site and a city, and press Buy. You can have one of each kind in a city, and ten sites in all."),
        ("admin", "Sell what's in a yard on the Cargo Market page, or press Where to haul it to see which city pays most. Drivers and the crew can haul it."),
        "A factory turns cargo into something worth more, like wheat into flour. It uses what's in storage in its own city: what a farm there makes, or what you buy.",
        ("admin", "Press Buy on a factory's card to get five game days of what it needs. Stop it when you'd rather sell or haul that cargo."),
        ("admin", "Set up a supply run to haul cargo from a farm in one city to a factory in another. Its loads post themselves in Dispatch, for everyone or for one driver."),
        ("admin", "Sign a supply deal to sell cargo every week at a fixed price. A week is seven game days. Its loads post themselves in Dispatch from the storage you pick."),
        "A week that ends short costs a quarter of what's missing, and after two short weeks the customer ends the deal. An offer a rival wants too is gone after a few game days.",
        "A full yard stops the site until some of its cargo is gone. It still costs part of its running costs.",
        "Sites work on the Owner's in-game clock, so nothing is made while the game is closed. Fruit and milk still spoil in real days.",
        "Farms follow the seasons: 14 game days each, with the best harvest in autumn and the least in winter. Wells, sawmills and factories work the same all year.",
        ("admin", "Sites wear as they work. Press Service to bring one back to 100%, and Repair after a breakdown. Or turn on automatic repairs, and the company account pays by itself."),
        ("owner", "Open Upgrades on a site's card to make it bigger, give it more yard, or fit sturdier equipment."),
        ("admin", "A grain farm can grow something else, and some factories can make something else. Nothing is made for three game days after a switch."),
        ("owner", "A site sells for 70% of what you paid, upgrades included. Empty its yard first."),
    ],
    "cargo_market": [
        "The company buys cargo here, keeps it in storage and sells it later. Everyone can look; Managers and the Owner trade.",
        ("admin", "Rent storage in a city first. Dry storage takes lumber, steel, flour and the like. Food that has to stay cold needs cold storage."),
        ("admin", "Loose wheat, barley, corn, soybeans and rye go in bulk storage."),
        ("admin", "Liquids go in tanks. Crude oil, diesel, gasoline and propane need fuel tanks; bulk milk, fruit juice and vegetable oil need food tanks. Not every city has them: the city list shows the ones that do."),
        ("admin", "Buy when a cargo is marked cheap and sell when it's marked high. The line shows its price over the last 14 game days."),
        "Prices and rent follow the Owner's in-game clock, so they stand still while the game is closed. Freshness doesn't: it goes by real days.",
        "Every city has its own prices, up to 8% above or below the market's. Pick a cargo to see where it's cheapest and where it pays most.",
        ("admin", "To haul your own cargo, pick a city under City prices, buy there and choose the storage it goes to. Each trailer load is posted as a contract in Dispatch."),
        "Haul one of those loads like any contract. When it's delivered, what the trailer carried goes into storage; the damaged share is lost.",
        ("admin", "To sell where the price is better, pick that city under City prices and haul cargo there from storage. It's sold when it's delivered, at that city's price that day."),
        "Best routes shows today's most profitable trips with their miles: what the cargo makes, plus what the haul usually pays after fuel, wear and driver pay. One button posts the load, and buys the cargo first when it isn't in storage yet.",
        ("dispatcher", "Give a load to a driver or a crew driver under Waiting to be hauled, or leave it open for anyone to claim."),
        "If a load is cancelled, its cargo waits where it was. Post it again, sell it back where it was bought, or put it back in storage.",
        "News can move a price a lot for a while. Each cargo has only so much for sale a day.",
        "A world event moves prices too, everywhere and even more in its own area. The page lists the ones going on now.",
        "Weights and prices follow your own units, like in Dispatch.",
        "Big orders are 5% off. The smaller price under each cargo's price shows how much you have to buy.",
        "Cold cargo, bulk milk and fruit juice stay fresh for a number of real days, counted from when they're bought, also while the game is closed. After that they lose 10% of their worth every day, until they're thrown away. The Schedule calendar on the dashboard shows both dates.",
    ],
    "market": [
        "Each region's freight demand moves every week with the season and how much the company hauls there.",
        "Busy regions pay more. The job board, Best Next Load, the trip planner and the budget all use these rates.",
        "Best lanes this week lists the routes into the busiest regions.",
    ],
    # 2.2.07
    "scorecard": [
        "Each delivery gets a driving score out of 100 from the moments telemetry caught: hard braking, speeding, sharp turns and collisions.",
        "The graph shows your score by day; open a load to replay the trip with each moment marked on the map.",
        ("dispatcher", "Pick a driver to see their scorecard and leave coaching notes on their loads."),
        ("admin", "Set a safe-trip bonus in Settings: a load that scores at or above the minimum pays it into the driver's bank account."),
    ],
    "safety": [
        "Roadside events happen on real trips: weigh stations, breakdowns when a truck is badly worn, and cargo theft at long stops.",
        "The company's safety rating comes from those events and your drivers' scores: Satisfactory, Conditional or Unsatisfactory.",
        "A good rating earns better pay from shippers; a poor one costs some. Keep trucks repaired and stops short to stay safe.",
    ],
    "mergers": [
        "Buy a rival company: pay for due diligence to see its hidden problems, then make a friendly offer at or above its asking price.",
        "Shares you own in the rival come off the price. To take one over that won't sell, buy 60% of its shares on the Rivals page. Each problem found adds a cost after the deal; integration costs per truck too.",
        "When your company runs out of money, a rival may offer to buy some of your trucks. Accept or decline before the offer runs out.",
        "Buy another player's company on Mergers > Buy a player's company: type its company ID, then offer its listed value. Everyone and everything, the cargo in storage too, joins your company once their Owner accepts.",
        "To sell yours, turn on Open to buyout offers in Settings. Only the Owner can accept, and the sold copy becomes read-only.",
    ],
    "shares": [
        "Once the company is big enough the Owner can hold an IPO: outside investors buy part of the company and the money comes in.",
        "The share price is worked out every week from the book value (cash, trucks and the cargo in storage), recent profit growth and the safety rating.",
        "Stock options let a driver share in the growth: once they vest, exercise them to get the gain paid into your bank account.",
        ("owner", "Each quarter's earnings come in on their own; pay a dividend per share if the company can afford it."),
    ],
    "newsletter": [
        "Every Monday a newsletter is written about the week before: loads, top drivers, the safest driver, achievements and new members.",
        ("admin", "Add a note and publish it, or it goes out by itself after the hold time in Settings. The money section is for Managers only."),
    ],
}

TITLE = "How to use this page"


def guide():
    """The steps for the page being drawn, tailored to who is signed in, or None. A (min_role, text) step only
    shows to members at that role or above; plain strings show to everyone."""
    steps = GUIDES.get(getattr(g, "howto_page", None) or "")
    if not steps:
        return None
    from .auth import can
    out = []
    for step in steps:
        if isinstance(step, tuple):
            min_role, text = step
            if can(min_role):
                out.append(text)
        else:
            out.append(step)
    from . import units
    from .i18n import tr
    word = "mile" if units.imp() else "km"          # the steps are written for both games; show the viewer's unit
    try:
        from .nextload import short_km
        short = short_km()[1]                         # the company's own limit, in the viewer's units
    except Exception:                                 # noqa: BLE001  the step still reads fine with the usual limit
        short = "500 mi" if word == "mile" else "800 km"
    out = [s.replace("per mile (or km)", f"per {word}").replace("per mile", f"per {word}")
           .replace("500 mi (800 km)", short) for s in out]
    return [tr(s) for s in out] or None


def _remember(sender, template, context, **extra):
    name = (template.name or "").rsplit("/", 1)[-1].rsplit(":", 1)[-1]     # "de:dashboard.html" is the German copy
    if name.endswith(".html") and not name.startswith("_") and name != "base.html":
        g.howto_page = name[:-5]


def install(app):
    before_render_template.connect(_remember, app)
    app.jinja_env.globals.update(howto=guide, HOWTO_TITLE=TITLE)
