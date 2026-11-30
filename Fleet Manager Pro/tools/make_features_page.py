"""Developer tool: write the searchable features page (one self-contained file, nothing loaded from outside).

    python tools/make_features_page.py [output file]      ->  ..\\Guides\\features.html

AREAS holds the words: (area id, area name, [features]); a feature is
(id, name, where to find it, who can use it, what it does, [steps], [good to know]). Text may use <b>, <i> and <code>.
"""
import html
import os
import re
import sys

APP = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT = os.path.join(os.path.dirname(APP), "Guides", "features.html")

ALL = "Everyone"
DISP = "Everyone can look; Dispatchers, Managers and the Owner make changes"
MGR = "Everyone can look; Managers and the Owner make changes"
ADMIN = "Managers and the Owner"

AREAS = [
    ("start", "Getting around", [
        ("menu", "Menu and page help", "Left side of every page", ALL,
         "The menu keeps Dashboard and Live Cockpit at the top and groups the other pages under Driving, Fleet &amp; Leasing, Finance &amp; Expenses, Reports, Team, Community and Setup. Click a group's heading to fold it away; the group of the page you're on stays open. Each page opens with a "
         "<b>How to use this page</b> panel with short steps that fit your role.",
         ["Click a page in the menu on the left.",
          "Read <b>How to use this page</b> at the top.",
          "Fold the panel away when you know the page. Your browser remembers that for each page."],
         ["Admin pages only show for Managers and the Owner.", "Click a driver, a job or a truck on most pages to see its details."]),
        ("game-box", "Game box (ATS, ETS2 or both)", "Top bar", ALL,
         "Chooses which game's data you see and in which units: ATS in miles and pounds, ETS2 in kilometres and tonnes, or both games.",
         ["Open the <b>Game</b> box at the top.", "Pick <b>ATS only</b>, <b>ETS2 only</b> or <b>Both games</b>."],
         ["It filters the logbook, dashboard, dispatch, events, leaderboard, driver figures, garages, trucks and map.",
          "Money (Finance) is for the whole company.", "If jobs seem to be missing, check this box first."]),
        ("status", "Connection status", "Top bar", ALL,
         "Shows whether Fleet Manager Pro can see your game, and your truck and speed while you drive.",
         ["Start the game and get into your truck.", "Look at the top bar: your speed and truck appear."],
         ["<b>waiting for game</b>: the game plugin isn't loaded. Install it in <b>Settings &gt; Telemetry</b>.",
          "<b>game not running</b>: the game is closed or still in its menus."]),
        ("notifications", "Notifications", "Bell in the top bar", ALL,
         "Tells you about things meant for you: a contract assigned to you, a level up, low fuel, an event that changed, a new application.",
         ["Click the bell. The red number counts unread ones.", "Click a notification to open what it is about.",
          "Click <b>x</b> to delete one, <b>Mark all read</b> to clear the number, or <b>Delete all</b>."], []),
        ("theme", "Light and dark look", "Sun button in the top bar", ALL,
         "Switches between the dark and light look.", ["Click the sun button. Click it again to go back."],
         ["Company colours are a separate setting: see <b>Company settings</b>."]),
        ("roles", "Roles", "Drivers", "Managers and the Owner set them",
         "A member's role decides what they can do: <b>Owner</b> (everything), <b>Manager</b> (fleet, finance, members, recruitment and settings), "
         "<b>Dispatcher</b> (contracts, events and announcements), <b>Driver</b> and <b>Trainee</b> (drive, claim contracts, log jobs, sign up for events).",
         ["Open <b>Drivers</b> and click the member.", "Under <b>Management</b>, choose the role and press <b>Save</b>."],
         ["Only the Owner can make someone a Manager, take loans, or dissolve the company.",
          "A Manager can't edit or remove anyone at their own level or above."]),
    ]),
    ("drive", "While you drive", [
        ("dashboard", "Dashboard", "Dashboard", ALL,
         "Your company at a glance: the last 14 days of revenue and distance, who is driving now, recent jobs, top drivers, your wallet and level, "
         "news, upcoming events and open contracts.",
         ["Open it when you start a session.", "Look at <b>Open contracts</b> for work and <b>Announcements</b> for news.",
          "Click any job, driver or event to open it."],
         ["Managers also see jobs awaiting approval and new applications."]),
        ("live", "Live Cockpit", "Live Cockpit", ALL,
         "A live dashboard for your truck that updates 4 times a second: speed and limit, RPM, gear, cruise control, current job, fluids, damage, "
         "your pedals and steering, lights, warnings, navigation, Hours of Service, trailers and wheels.",
         ["Start the game and get into your truck. The page fills in by itself.", "Put it on a second screen, or on a tablet with <b>Connect a Tablet</b>.",
          "Press <b>Stream overlay</b> for OBS, or <b>All data points</b> for every value."], []),
        ("advisor", "Job advisor", "Live Cockpit &gt; Current job", ALL,
         "While you haul a load it works out what the load will really earn you: the pay minus driver pay, fuel, tolls, and the fines and cargo damage "
         "your company usually has, whether you will make the deadline, whether the fuel in the tank gets you there, and the cheapest diesel on the way.",
         ["Take a job in the game.", "Look at <b>Job advisor</b> in the <b>Current job</b> card.",
          "Red means a loss, a late arrival or not enough fuel. Follow the hint, such as where to fill up."],
         ["Fuel use comes from your truck's own trip computer, or from your past loads.",
          "Tolls, fines and damage are averages from your company's own deliveries, so the more you drive the better it gets.",
          "Managers and Dispatchers see it for the driver they pick."]),
        ("fluids", "Fuel &amp; AdBlue", "Driving &gt; Fuel &amp; AdBlue", ALL,
         "Live tank levels and a graph of them over time, the diesel price in the state you are in, what filling up would cost, and a list of every fill-up with its price and cost.",
         ["Drive: the bars and graph fill in by themselves.", "Pick 1 hour, 6 hours, 24 hours or 7 days.", "Scroll down for the fill-ups."],
         ["Diesel is charged at the game's own price in each state or country.", "The games have no AdBlue price: set yours in <b>Settings &gt; Economy</b>.", "Readings are kept for 30 days.", "Managers can pick another driver at the top.",
          "The driver, Managers and the Owner are told when fuel or AdBlue runs low. Turn that off in <b>Settings &gt; Compliance</b>."]),
        ("sessions", "Play Sessions", "Driving &gt; Play Sessions", "Everyone sees their own; Managers and the Owner see everyone's",
         "Every time you drive is a session, numbered Day 1, Day 2 and on: how long you drove, the loads, the route, what you earned and the profit, "
         "with an episode summary ready to paste into a video description or Discord.",
         ["Drive with Fleet Manager Pro running. Sessions are made by themselves.", "Open <b>Play Sessions</b> and click <b>Episode summary</b> on a day.",
          "Press <b>Copy</b> and paste it where you want."],
         ["A break of 30 minutes or more starts a new session.", "Short sessions with no loads are left out.",
          "Managers pick a driver at the top."]),
        ("map", "Fleet Map", "Driving &gt; Fleet Map", ALL,
         "A real map of borders and cities. Roads your company drives are drawn in and remembered, places you visit are marked, and drivers on the road show live.",
         ["Scroll to zoom and drag to move.", "Choose ATS or ETS2.", "Press <b>Whole map</b> to see everything, or <b>Fit drivers</b> to zoom to the trucks driving now."],
         ["The map starts empty and fills in as your drivers haul.", "Cities become exact once you have been there; unvisited UK cities in ETS2 are approximate."]),
        ("fuelmap", "Diesel prices on the map", "Fleet Map &gt; Diesel prices", ALL,
         "Puts the game's diesel price on every state or country of the map, green where it is cheap and red where it is dear.",
         ["Open the Fleet Map and tick <b>Diesel prices</b>.", "Press <b>Whole map</b> to see every price.", "Plan your fill-ups in the green."],
         ["Prices are per gallon in miles and per litre in kilometres.", "Your browser remembers whether the layer is on.",
          "It shows when diesel is charged at the game's own prices (<b>Settings &gt; Economy</b>)."]),
        ("telemetry", "Telemetry Data", "Reports &gt; Telemetry Data", ALL,
         "Every value the game sends, grouped and searchable: truck, engine, lights, damage, job, navigation, wheels and trailers. Values that change flash red.",
         ["Type part of a name to find a value, or pick a group.", "Press <b>Pause</b> to hold the list still.", "Press <b>Download snapshot</b> to save everything as a JSON file."],
         ["Managers also get a raw view for troubleshooting."]),
        ("overlay", "In-game overlay", "Setup &gt; Overlays", ALL,
         "A small panel that floats over the game with the values you choose, plus pop-ups for breaks due, drive time running out, violations, inspections, defects and low fuel.",
         ["Run the game in <b>windowed</b> or <b>borderless</b> mode.", "Tick the values you want: driving, job, fuel and truck, or Hours of Service.",
          "Choose alerts, position, opacity, size and the hide/show key.", "Press <b>Save</b>, then <b>Open the overlay</b>.",
          "In the game, press <b>Ctrl + I</b> (or your key) to hide or show it."],
         ["Clicks go straight through it to the game.", "Exclusive full screen hides it, like every other window.",
          "It can open by itself when Fleet Manager Pro starts, and hide when the game is closed."]),
        ("stream", "Stream overlay (OBS)", "Setup &gt; Overlays", ALL,
         "A see-through panel for OBS, a second screen or a tablet: company and driver, speed, gear, trip, deadline, fuel, Hours of Service, damage, clock, your chosen values and alerts.",
         ["Choose a layout: wide bar, column or compact.", "Tick what to show, set the size and watch the preview.", "Press <b>Copy</b> to copy your link.",
          "In OBS: <b>Sources &gt; + &gt; Browser</b>, paste the link, width 1920, height 220, OK.", "Drag it where you want it."],
         ["Keep the link private: it signs in by itself. If it leaks, press <b>New token</b> on your profile.",
          "Use <b>Solid background</b> for a second screen; leave it off for OBS."]),
        ("tablet", "Connect a Tablet", "Setup &gt; Connect a Tablet", "Everyone; Managers and the Owner turn it on",
         "Opens Fleet Manager Pro on a tablet or phone by scanning a code. You are signed in as yourself.",
         ["A Manager presses <b>Turn on tablet access</b>. If Windows asks, choose <b>Private networks</b> and <b>Allow</b>.",
          "Put the tablet on the same Wi-Fi as the PC.", "Scan the code with the camera and tap the link.",
          "The browser warns about the certificate the first time. iPad: <b>Show Details &gt; visit this website</b>. Android: <b>Advanced &gt; Proceed</b>.",
          "Use <b>Add to Home Screen</b> to open it like an app."],
         ["Each code works once and for a few minutes. Keep it private.", "Press <b>Turn off tablet access</b> when you don't need it."]),
    ]),
    ("jobs", "Jobs and dispatch", [
        ("logbook", "Logbook", "Driving &gt; Logbook", ALL,
         "Every delivery. A job you drive is logged the moment you deliver it, with route, cargo, distance, pay, costs, profit and driving score.",
         ["Start Fleet Manager Pro <i>before</i> you drive.", "Take a job in the game and deliver it.", "Use search, driver, status and game, then <b>Filter</b>.",
          "Click a job to open it.", "Press <b>Export CSV</b> for a spreadsheet."],
         ["Jobs from the demo simulator are marked <i>demo</i> and can be cleared."]),
        ("job", "Job details", "Logbook &gt; click a job", "Everyone; Managers and the Owner approve and delete",
         "One delivery in full: the route you drove, a timeline, every cost, anything the game took off the pay, damage, speeding, fuel and the driving score.",
         ["Open a job from the Logbook.", "Managers: press <b>Approve &amp; pay</b> or <b>Reject</b> on a held job, or <b>Clear flags</b>.", "Managers: <b>Delete job</b> removes it."],
         ["Pay is held when the checks find something odd: a position jump without a ferry or train, too much distance, a trip finished too fast, a drive the app barely saw, or pay far above the offer."]),
        ("replay", "Trip replay", "Logbook &gt; click a job &gt; Replay trip", ALL,
         "Watch a delivery again on the map: the truck drives the route it took, with its speed, and the fines, tolls, refuels and ferries appear where they happened.",
         ["Open a job from the Logbook.", "Press <b>Play</b> under the map. Pick 20 seconds, 1 minute or 3 minutes for the whole trip.",
          "Drag the slider to jump to any point. The line under the map shows the time, the distance and the speed there."],
         ["It needs a job driven with telemetry: jobs logged by hand have no route to replay."]),
        ("manual", "Log a job by hand", "Logbook &gt; Log a job", ALL,
         "Adds a delivery you drove without telemetry.",
         ["Press <b>Log a job</b>.", "Fill in the cargo, route, distance and pay. Add fuel, tolls, fines and damage if you know them.",
          "Put a screenshot link in <b>Notes / proof</b> if your company wants one.", "Press <b>Submit job</b>."],
         ["Drivers' manual jobs wait for a Manager unless that is turned off in <b>Settings &gt; Economy</b>."]),
        ("score", "Driving score, XP, levels and ranks", "Logbook and your profile", ALL,
         "Each delivery gets a score from 0 to 100. You start at 100 and lose points for cargo damage, truck wear, fines, speeding and arriving late. "
         "Distance and weight earn XP, and a better score earns more.",
         ["Drive carefully and on time.", "See a job's score on its page.", "See your level and next rank on your profile."],
         ["The most you can lose: cargo damage 40, fines 30 (8 each), truck wear 25, speeding 25, late 15.",
          "Special transport adds 25% of the base XP and a company contract adds 20%.",
          "Ranks: Rookie, Driver (level 5), Senior Driver (10), Road Captain (20), Veteran (35), Elite (50), Legend (75).",
          "XP rates and how much speeding is forgiven are in <b>Settings &gt; Economy</b>."]),
        ("dispatch", "Dispatch Board", "Driving &gt; Dispatch", "Everyone can claim; Dispatchers, Managers and the Owner post",
         "Contracts the company wants driven, with a bonus, priority and deadline. A matching delivery completes the contract by itself.",
         ["Dispatchers: press <b>New contract</b>.", "Choose the game, cities, companies and cargo from the lists. Only the destination city is required.",
          "Set the bonus, deadline, priority and who it is for, then <b>Post contract</b>.", "Drivers: press <b>Claim</b>. <b>Release</b> gives it back.",
          "Pick up the matching load in the game and deliver it."],
         ["Company lists only show companies that are in the city you picked.", "It matches even when the driver plays in another language.",
          "Dispatchers can press <b>Done</b>, <b>Cancel</b> or <b>Reopen</b>.",
          "You can't claim when you are out of hours or your truck is on hold."]),
        ("send", "Send to game", "Dispatch &gt; Send to game", "Everyone, in a browser on the game PC",
         "Puts a contract into the game's freight market so you can pick it up in the truck.",
         ["Save your game.", "Press <b>Send to game</b> on the contract and pick the save to start from.",
          "In the game, load <b>Fleet Manager Pro - Contract #N</b>.", "Drive to the pickup company, take the job and deliver it."],
         ["It makes a new save and never changes your others.", "The contract needs a From city, To city and Cargo from the lists.",
          "Single-player only: TruckersMP doesn't use your saves.", "The job stays in the market for about a game day."]),
        ("planner", "Route Planner", "Driving &gt; Route Planner", ALL,
         "Tells you whether a lane pays before you take it, using your company's own deliveries: average pay, costs, profit, time on the road and where to go next.",
         ["Choose a From city and a To city. Cargo is optional.", "Press <b>Check this lane</b>.", "New lane? The distance comes from the game's road distances in your save, or type it yourself.",
          "Look at <b>Best next legs</b> and <b>Most profitable lanes</b>."],
         ["It needs some deliveries before it has anything to show.",
          "It shows what tolls and fines a load on the lane usually costs, with tolls in the estimate and in the best lanes."]),
        ("nextload", "Best next load", "Driving &gt; Best Next Load", ALL,
         "Reads the jobs on offer in your newest save and ranks them by what they should earn per mile or kilometre, counting the empty drive to the pickup.",
         ["Save the game, or let it autosave.", "Open <b>Best Next Load</b> on the PC where the game is installed.",
          "It starts from where your truck is now, or where your last load was delivered. Type a city under <b>Starting from</b> to start somewhere else.",
          "Take the job at the top in the game's freight market at the pickup company.",
          "<b>Two loads ahead</b> pairs each top load with the best job on offer where it delivers (one that won't have expired by the time you get there) and ranks the pairs by what both earn per mile together.",
          "Press <b>Map</b> to see the job on the Fleet Map: dashed for the empty drive, solid for the loaded leg, "
          "with the diesel price in each state on the way and where it's cheapest. While you're driving, it also says "
          "where to fill up on the fuel in your tank: the cheapest state you reach with 15% to spare, updated every 30 seconds as you drive.",
          "Leave the <b>Great-load alert</b> on: when you save and the best job earns 25% more per distance than your "
          "average load, you get a notification, on Windows too."],
         ["The game doesn't put the pay in the save, so pay is estimated from what your own loads of that cargo paid, "
          "and what your hired drivers earned (the save keeps a log of their loads). Hiring a few drivers in the game "
          "makes the estimates better without you driving more.",
          "Jobs that would expire before you could reach them are left out.",
          "Cities that aren't on the bundled map are placed from the road distances in your save, so nearly every job "
          "can be ranked. Their empty distances are marked <b>~</b>: they can be some 50 miles out.",
          "Text and binary saves both work: no need to change <code>g_save_format</code>.",
          "The Dashboard shows the best 3 jobs, read again when the save changes.",
          "The map draws straight lines between the cities, not the roads.",
          "It only works in a browser on the PC with the game, because it reads the save from that PC."]),
    ]),
    ("eld", "ELD &amp; Compliance", [
        ("hos", "Electronic logbook (Hours of Service)", "ELD &amp; Compliance", ALL,
         "Records your duty status on in-game time and shows how long you can still drive. ATS uses US rules and ETS2 uses EU rules, each with its own log.",
         ["Drive: driving and on-duty time record themselves. Sleeping in the game logs as sleeper berth.",
          "Press <b>Off duty</b>, <b>Sleeper</b> or <b>On duty</b> when you stop for the day.", "Use <b>Previous day</b> and <b>Next day</b> to look back."],
         ["US: 11 h driving, 14 h window, 30-minute break after 8 h, 70 h in 8 days or 60 h in 7.", "EU: 9 h driving, 45-minute break after 4.5 h, 56 h a week.",
          "Breaking a rule is a violation with a fine."]),
        ("rest", "Simulate rest", "ELD &amp; Compliance", "Each driver, for themselves",
         "Takes a break, a sleeper berth or a full restart now, without waiting in the game.",
         ["Press the rest you need: break, sleeper berth or restart.", "Your clocks update and the rest shows in green on the graph."],
         ["Only you can simulate your own rest."]),
        ("bank", "Driver bank accounts", "Finance &amp; Expenses &gt; My Bank", "Everyone for themselves; Managers and the Owner see the drivers they manage",
         "Each driver has a bank account of their own, separate from the company account. Pay is deposited every Friday at noon.",
         ["Deliver loads: the pay shows under <b>Next payday</b> until Friday.", "Fines, tickets and licence fines come out of it. Open <b>Statement</b> to see each one.", "Open a <b>Pay slip</b> to see the loads in it."],
         ["Every account opens with 3,000; change it in <b>Settings &gt; Economy</b>.", "Noon is the clock of the PC Fleet Manager Pro runs on. If it was closed, the payday is made up when it next runs.", "The company pays at delivery, so the week's payroll is always set aside."]),
        ("ploans", "Personal loans", "Finance &amp; Expenses &gt; My Bank &gt; Personal loans", "Everyone for themselves",
         "Borrow at one of four APRs. The money goes straight into your own bank account and is paid back from it every Friday.",
         ["Press <b>Take a loan</b>.", "Pick a plan, type the amount and look at the weekly payment.", "Press <b>Borrow</b>. Press <b>Pay off now</b> any time."],
         ["Short 4 weeks 4.9%, Starter 12 weeks 6.9%, Standard 26 weeks 8.9%, Extended 52 weeks 11.5%.", "500 to 25,000, up to three loans at once.",
          "They work like the company's loans but never touch the company's money. They can be turned off in <b>Settings &gt; Economy</b>."]),
        ("cdl", "Driver's licences: CDL &amp; Points", "Driving &gt; CDL &amp; Points", "Everyone for themselves; Managers and the Owner see all",
         "Drivers pass a drivers test of two in-game hours to get a licence with 12 points. Breaking the law costs points and a ticket.",
         ["Managers: turn it on in <b>Settings &gt; Compliance</b>. <b>Issue licences to all current drivers</b> skips the test for your existing team.",
          "Drivers: sit in your truck with the game running and press <b>Start the drivers test</b>.",
          "Work through pre-trip, control skills, the road drive and parking. The page shows your marks live; 80 of 100 pass.",
          "At zero points the licence is suspended: wait, or press <b>Pay</b> to clear your points, then retake the test."],
         ["One point comes back every real day.", "Every 5 real minutes of speeding costs a point.",
          "Without a licence a driver can't claim contracts, and new loads are held until a manager approves them.", "Off until you turn it on."]),
        ("dvir", "Vehicle inspections (DVIR)", "ELD &amp; Compliance &gt; DVIR", "Everyone; Managers and the Owner mark repairs",
         "A pre-trip or post-trip report of eight items. Telemetry hints help you spot problems.",
         ["Choose pre-trip or post-trip and your truck.", "Mark each item <b>OK</b> or <b>Defect</b> and add notes.", "Tick the signature box and press <b>Submit report</b>.",
          "Managers: mark the report <b>Repaired</b> when it is fixed."],
         ["Picking up a load without a pre-trip in the last 24 game-hours is a violation.", "A defect puts the truck on hold until it is repaired, and repairs cost a set price per defect."]),
        ("roadside", "Roadside inspections", "ELD &amp; Compliance &gt; Inspections", "Everyone sees them; Dispatchers and above can start one",
         "On some loads an inspector checks you at a stop on the way. Level 1 checks driver, vehicle and load; level 2 driver and vehicle; level 3 hours and reports.",
         ["Keep your hours legal, do your pre-trip and fix defects.", "Read the results and pass rate here.", "Dispatchers: pick a driver who is driving and a level to inspect them now."],
         ["Serious findings put you out of service with a bigger fine.", "The chance per load starts at 15%. Change it in <b>Settings &gt; Compliance</b>."]),
        ("reset-eld", "Reset compliance records", "ELD &amp; Compliance &gt; Reset", ADMIN,
         "Clears logbooks, violations, reports or inspections for one driver or all, for example for a new season.",
         ["Press <b>Reset</b>.", "Choose the driver, game and what to clear.", "Type <b>RESET</b> and confirm."],
         ["It can't be undone. Fines already charged stay in the books."]),
    ]),
    ("fleet", "Trucks, trailers and leasing", [
        ("trucks", "Trucks", "Fleet &amp; Leasing &gt; Fleet &amp; Garages", MGR,
         "Your trucks with plate, driver, garage, odometer, condition and jobs. A truck is added by itself the first time it is driven.",
         ["Drive, and the truck appears. Or press <b>Truck</b> to buy one from the dealer list.", "Click a truck for its condition, jobs and maintenance.",
          "Press <b>Edit</b> to change its plate, driver, garage or service interval.",
          "Press <b>Sell</b> in the truck's row, or on its page, to take it out of the fleet and bank the money.", "<b>Delete sold</b> clears sold trucks from the list.",
          "A truck the game lends for a quick job is marked <b>quick job</b>: no repairs or maintenance are charged for it, it can't be sold, and it leaves the fleet when the job ends (or press <b>Hand back</b>)."],
         ["A purchase can't take the company account below zero.",
          "Suggested resale is 60% of what you paid, or of the dealer price for a truck that was added by telemetry.",
          "A leased truck can't be sold: buy it out first."]),
        ("maintenance", "Maintenance", "Fleet &amp; Garages &gt; Maintenance log &gt; Record", MGR,
         "Records services, repairs, tyres, inspections, washes and upgrades. Repairs you do in the game are noticed by themselves.",
         ["Press <b>Record</b>, pick the truck and the type.", "Check the cost, add notes and press <b>Save</b>."],
         ["Prices come from <b>Settings &gt; Economy</b> and can't be changed here. A repair costs the truck's wear times the repair rate.", "A service clears the <i>service due</i> reminder."]),
        ("service", "Service reminders", "Dashboard, and each truck's page", ADMIN,
         "Warns you when a truck is nearly due for a service (within 10% of its interval, or about a week at its recent pace) and when it is due, "
         "on the dashboard and as a notice to you and the truck's driver.",
         ["Set a truck's service interval with <b>Edit</b> on its page.", "Watch for <b>Service soon</b> and <b>Service due</b> on the dashboard.",
          "Press <b>Log service</b> to record the service at the standard price."],
         ["Each warning is sent once; logging a service starts the count again.", "The days left come from how far the fleet drove in the last 30 days."]),
        ("truckpnl", "Profit and loss per truck", "Fleet &amp; Garages &gt; click a truck; Reports &gt; Insights", "Dispatchers, Managers and the Owner",
         "What each truck earned against every cost: fuel on loads and driving empty, tolls, fines, ferries, driver pay, repairs and its lease, "
         "with profit per mile or kilometre and when a bought truck has paid for itself.",
         ["Open a truck and scroll to <b>Profit and loss</b>.", "Pick 30 days, 90 days, a year or all time.",
          "On <b>Insights</b>, compare every truck in <b>Profit and loss per truck</b>."],
         ["Fines a driver paid out of their own pocket don't count against the truck."]),
        ("garages", "Garages", "Fleet &amp; Leasing &gt; Fleet &amp; Garages", MGR,
         "Home bases for your trucks, in any garage location in either game.",
         ["Press <b>Garage</b> and choose a location and size.", "Leave the price blank for the standard price, then <b>Buy garage</b>.", "Use <b>Edit</b> to change it, or <b>Delete</b> to sell it."],
         ["Small: 1 truck, 100,000, 500 a week. Medium: 3 trucks, 250,000, 1,500 a week. Large: 5 trucks, 450,000, 2,500 a week."]),
        ("trailers", "Trailers", "Fleet &amp; Leasing &gt; Fleet &amp; Garages", MGR,
         "Trailers the company owns or leases.",
         ["Press <b>Trailer</b> and choose a model: name, brand and price fill in.", "Set its type, plate and garage, then <b>Add trailer</b>.", "Press <b>Sell</b> or <b>Delete</b> when you no longer need it."],
         ["Suggested resale is 60% of what you paid."]),
        ("lease", "Truck Leasing", "Fleet &amp; Leasing &gt; Truck Leasing", MGR,
         "Use a truck for a small down payment and a weekly payment, with a set number of miles included. Every cost is shown before you sign.",
         ["Pick a new truck, or one you own, under <b>Compare lease plans</b>.", "Compare length, miles, interest, down payment, weekly payment and buyout price.",
          "Press <b>Lease on</b> under the plan you want.", "Click the lease to see miles used, your pace and what ending it today would cost.", "After the last payment: <b>Buy it</b>, <b>Return</b> or <b>Renew</b>."],
         ["Payments are taken from the company account every week.", "Built-in plans: Short Haul (12 weeks), Regional (26), Long Haul (52), Owner-Operator (104).",
          "Extra miles are charged when you return it. Ending early costs a share of the payments left.", "Managers add or change plans with <b>New plan</b> and <b>Edit</b>; signed leases keep their terms."]),
        ("trailer-lease", "Trailer Leasing", "Fleet &amp; Leasing &gt; Trailer Leasing", MGR,
         "The same idea for trailers, with no mileage limit.",
         ["Pick a trailer under <b>Compare trailer lease plans</b>.", "Compare the plans and press <b>Lease on</b>.", "Click a lease to see what it costs and what ending it would cost.", "At the end: buy it, return it at no charge, or renew."],
         ["Built-in plans: Short Term (12 weeks), Seasonal (26), Annual (52), Long Term (104).", "The game doesn't report trailer mileage, so there is no mileage charge."]),
    ]),
    ("money", "Money and results", [
        ("finance", "Finance", "Finance &amp; Expenses &gt; Finance", MGR,
         "The company ledger: freight income, driver pay, fuel, tolls, fines, repairs, garages, leases and loans, with a 30-day cash-flow chart.",
         ["Read the balance, income and expenses at the top.", "Look at <b>By category</b> and <b>Driver earnings</b>.", "Managers: press <b>Entry</b> to record money in or out by hand.", "Press <b>CSV</b> for a spreadsheet."],
         ["Every company starts with 300,000. That can't be changed.", "Costs from driving are booked by themselves."]),
        ("loans", "Loans", "Finance &gt; Take a loan", "The Owner",
         "Borrows money for the company and pays it back every week.",
         ["Press <b>Take a loan</b>.", "Choose a plan: Starter (12 weeks, 6.9%), Standard (26 weeks, 8.9%) or Expansion (52 weeks, 11.5%).", "Type an amount from 10,000 to 5,000,000 and press <b>Borrow</b>.", "Press <b>Pay off now</b> to finish early."],
         ["Up to 3 loans at a time. There is no penalty for paying off early."]),
        ("expenses", "Expenses", "Finance &amp; Expenses &gt; Expenses", MGR,
         "Every cost the company has paid, with search, filters and totals by category.",
         ["Filter by category, truck, driver, source or words.", "Managers: press <b>Add expense</b> for costs the game doesn't know, such as insurance, parking, food or showers.", "Use <b>Edit</b> or <b>Delete</b> to fix an expense entered by hand."],
         ["The page shows the newest 500. Press <b>CSV</b> for all of them."]),
        ("insights", "Insights", "Reports &gt; Insights", ALL,
         "How the company really makes money: profit margin, pay, cost and profit per mile or kilometre, 12-month trends, and the best lanes, cargo, trucks and drivers.",
         ["Pick a period at the top.", "Compare profit with cost per distance.", "Use the best lanes and cargo to choose your next loads.",
          "Scroll to <b>Hired drivers</b> to see what each AI driver in the game earns and costs.",
          "<b>Where to hire next</b> compares your garages by profit per driver and says where the next driver should go."],
         ["Only delivered loads count.",
          "Hired drivers come from the company's linked save (link it on <b>Save game</b>), from the game's own log of their recent loads."]),
        ("analysis", "Truck costs, fuel economy, damage and fines", "Reports &gt; Insights, lower down", ALL,
         "What each truck nets a month after its repairs and services, flagged when it is <b>losing money</b> or its <b>repairs are rising</b>; "
         "each truck's fuel economy and fuel cost per distance; and what cargo damage and fines cost, by cargo, offence and driver.",
         ["Open <b>Insights</b> and scroll to <b>Truck costs over time</b>.", "A flagged truck may be due for replacement.",
          "Use <b>Cargo damage &amp; fines</b> to see which loads and habits cost the most."],
         ["Truck costs cover the last 6 months.", "Fuel economy needs loads with fuel readings."]),
        ("fuelweight", "Fuel by load weight", "Reports &gt; Insights &gt; Fuel by load weight", ALL,
         "Your mpg (or L/100 km) grouped by cargo weight, from empty up to heavy haul, so you can see what heavy loads really cost in fuel.",
         ["Open <b>Insights</b> and pick a period.", "Compare each weight band with the first row: the last column shows how much more fuel it burns."],
         ["Empty is measured while you drive with no cargo, from this version on.", "Fuel per distance uses what you paid for diesel."]),
        ("emptymiles", "Empty miles", "Reports &gt; Insights &gt; Empty miles", ALL,
         "How far your trucks drive with no cargo between loads, what that costs in fuel and repairs, and which deliveries leave you stranded far from the next load.",
         ["Open <b>Insights</b> and scroll to <b>Empty miles</b>.", "Check <b>Drop-offs that strand you</b> before taking a load to that city."],
         ["Empty miles are each truck's odometer between a drop-off and its next pickup.", "Repairs are the truck's repair and service spend per distance."]),
        ("paytrends", "Pay trends", "Reports &gt; Insights &gt; Pay trends", ALL,
         "Pay per mile or kilometre over the months, by job market and by cargo: whether jobs are paying better or worse, and which market to work.",
         ["Open <b>Insights</b> and scroll to <b>Pay trends</b>.", "Compare the last 90 days with the 90 before, per market and per cargo."],
         ["Only delivered loads count."]),
        ("reports", "Reports, CSV and Excel", "Reports &gt; Reports", "Everyone can look; Managers and the Owner set budgets and post to Discord",
         "A report for each month: profit, income and expenses compared with the month before, where the money came from and went, "
         "distance, damage-free loads, on-time rate and the top drivers, trucks, cargo and lanes.",
         ["Open <b>Reports</b>. The arrow changes the month.", "Press <b>CSV</b> or <b>Excel</b> to download the month: a summary, every ledger line and every job."],
         ["The Excel file opens in Excel, LibreOffice and Google Sheets. Nothing extra to install."]),
        ("statement", "Monthly statement (PDF)", "Reports &gt; Reports &gt; Statement (PDF)", ADMIN,
         "A clean, printable statement for the month: income and expenses by category, the company account at the start and end, "
         "loans, drivers, trucks and the month's operations.",
         ["Open <b>Reports</b> and pick the month with the arrow.", "Press <b>Statement (PDF)</b>. It opens in a new tab.",
          "Press <b>Print or save as PDF</b> and choose <i>Save as PDF</i> as the printer."],
         ["The menu and buttons are left off the printed page."]),
        ("budgets", "Budgets and targets", "Reports &gt; Set budgets and targets", ADMIN,
         "Monthly targets for profit, loads, distance, damage-free loads and fines, and a budget for any kind of expense, with bars that show "
         "whether you are ahead of the month or behind it.",
         ["Press <b>Set budgets and targets</b>.", "Type the targets and budgets you want. Leave a box empty for none.", "Press <b>Save</b> and watch the bars through the month."],
         ["<b>Behind pace</b> means the month is further along than the target."]),
        ("digest", "Weekly digest and year in review", "Reports &gt; Reports", "Everyone can copy; Managers and the Owner post to Discord",
         "A summary of the last 7 days and of the whole year, written ready to share: loads, distance, money, damage-free loads, driver of the week, "
         "best month, top cargo and best lane.",
         ["Scroll to <b>Weekly digest</b> or <b>Year in review</b>.", "Press <b>Copy</b>, or <b>Post to Discord</b>.", "Change the year with the arrow."],
         ["<b>Post to Discord</b> uses the webhook in <b>Settings &gt; Discord</b>."]),
        ("recap", "Weekly Discord recap", "Setup &gt; Settings &gt; Discord", ADMIN,
         "Posts the week in review to your Discord channel by itself every week: loads, distance, money, driver of the week, and any records broken, "
         "like a record week for profit or the longest load yet.",
         ["Open <b>Settings &gt; Discord</b> and set the webhook.", "Tick <b>Post the week in review every week</b> and pick the day.", "Press <b>Save</b>."],
         ["It posts from 9:00 on that day while Fleet Manager Pro is running, or as soon as it starts after that.",
          "The weekly digest on <b>Reports</b> shows the same text."]),
        ("savegame", "Save game money sync", "Finance &amp; Expenses &gt; Save game", "Managers and the Owner look; the Owner links profiles",
         "Treats the game's own save as the truth about money. Each time the game saves (autosaves too), the bank balance in the save is compared with "
         "the account, and any difference is booked as a <b>save game</b> entry. The company account can follow the Owner's profile, "
         "and each driver who plays on this PC can have their My Bank follow their own profile.",
         ["Open <b>Save game</b>.", "Owner: pick your game profile under <b>Company account</b> and press <b>Save and match now</b>.",
          "For a driver on this PC, pick their profile and press <b>Save</b>.", "Read <b>What your save says</b>: loans, hired drivers, garages and trucks in the save."],
         ["A backup of the database is saved before the first adjustment.",
          "Anything the game doesn't know about (other drivers' loads, upkeep, wages, leases) is undone by the next save, because the save wins.",
          "Entries made by hand, the company's maintenance and wear charges and Fleet Manager Pro's own fines (ELD and HOS violations, inspections, licence fines, traffic tickets) stay on top of the save: a save never refunds them. Fines the game gives are already in the save.",
          "<b>Fleet</b> lists your hired drivers' trucks from the save with their permanent wear (what a repair can't fix), and flags the worn-out ones.",
          "<b>One save for the company and your My Bank</b>: link your My Bank to the company's profile and the game's bank holds both; pay moving to you doesn't change it. Finance shows how the game's bank adds up.",
          "<b>Take them out of the save</b> writes a save slot, Fleet Manager Pro - Fees paid, with those fees taken out of the game's own bank. Load it in the game; Fleet Manager Pro sees it at your next save (and <b>That wasn't the Fees paid slot</b> undoes a wrong guess). The Dashboard reminds you when the fees reach an amount you choose.",
          "Encrypted and binary saves are read too. The save is only read, never changed."]),
        ("performance", "Driver Performance", "Reports &gt; Driver Performance", ALL,
         "Each driver's loads, distance, on-time rate, score, revenue, damage and fines.",
         ["Pick a period.", "Click a driver to see each load's deadline and arrival time."], []),
    ]),
    ("people", "Drivers and recruitment", [
        ("drivers", "Drivers and divisions", "Team &gt; Drivers", MGR,
         "Everyone in the company: role, division, level, jobs, distance, hours left and who is on the road.",
         ["Press <b>Add member</b>, type a username and temporary password, choose a role and press <b>Add</b>.", "Give the driver their username and password.",
          "Press <b>Divisions</b> to make teams, then set a member's division on their profile."],
         ["Passwords need at least 8 characters."]),
        ("profile", "Profiles", "Drivers &gt; click a member", "Everyone edits their own; Managers and the Owner manage others",
         "A member's level, recent jobs, favourite cargo, destinations, achievements, records and contact names.",
         ["Open your own profile to change your name, colour, country, bio or password.", "Managers: change role, status, division or pay, or reset a password.",
          "<b>New token</b> makes a fresh key for remote telemetry and the stream overlay."],
         ["<b>Leave the company</b> deletes your account for good.",
          "Forgot your password? There's no email, so press <b>Forgot your password?</b> on the sign-in page and use a "
          "one-time code: a <b>recovery code</b> you made on your profile, a <b>reset code</b> from a Manager (it lasts 24 "
          "hours), or, on the PC that runs Fleet Manager Pro, a code written to a file in the data folder. The Owner "
          "should make recovery codes, since nobody outranks them: the Dashboard reminds the Owner and Managers until they have.",
          "Forgot your username? Leave it empty on that page and use your code: you're told your username. It's also on "
          "every profile as @username, and the PC that runs Fleet Manager Pro can list everyone's.", "<b>Fire</b> (Managers) deletes a member for good. Deliveries and pay stay in the books as \"Former driver\"."]),
        ("connect", "Connect a driver (their own PC)", "Drivers &gt; Connect a driver", ADMIN,
         "Lets a driver play on their own PC, at home or anywhere, and have their jobs logged here.",
         ["Press <b>Let other PCs in</b> (once).", "Save your internet address, or press <b>Find it for me</b>.",
          "Press <b>Open the port for me</b>, or forward the port on your router yourself.", "Pick the driver and press <b>Download file</b> (or <b>Copy the line</b>). Send it only to them.",
          "The driver installs Fleet Manager Pro and the game plugin, puts the file in their Fleet Manager Pro folder, double-clicks it and leaves it open."],
         ["The driver needs no key or company of their own.", "The file holds their private token. If it leaks, make a <b>New token</b> and send a new file.",
          "Keep your PC on, with Fleet Manager Pro open, while they drive.", "Drivers on your own Wi-Fi don't need the router step."]),
        ("lan", "Let other PCs in (LAN mode)", "Drivers &gt; Connect a driver", ADMIN,
         "Lets other PCs on your network open your company in a browser, encrypted.",
         ["Press <b>Let other PCs in</b>. It works at once and at every start.", "Allow it if Windows Firewall asks. If other PCs time out, the page says when Windows Firewall is blocking them: press <b>Allow through firewall</b> and click <b>Yes</b>.",
          "On the other PC, open the <code>https://</code> address the page shows.", "Accept the certificate warning the first time, then sign in."],
         ["While it is off (and tablet access is too), only your own PC can open it.", "<b>Stop letting other PCs in</b> disconnects everyone.", "If it's on but other PCs can't connect (the port is in use, say), the page and the Dashboard say why, with <b>Try again</b>."]),
        ("recruitment", "Recruitment", "Team &gt; Recruitment", ADMIN,
         "An online Apply page for your company. It works even when your PC is off, and applications arrive here.",
         ["Copy your Apply link and share it on Discord, TruckersMP or your website.", "Press <b>Check now</b>, or wait about 10 minutes.", "Choose <b>Accept</b>, <b>Interview</b> or <b>Reject</b>.",
          "Accepting makes the driver's account: send them their username and password."],
         ["Open or close applications and change the page's text in <b>Settings &gt; Recruitment</b>.", "<b>Clean up old applications</b> deletes ones you have already decided.", "At most 300 can wait at once, so open the app regularly.",
          "A blue <b>New application</b> banner shows on every page until you review it or press <b>Hide</b>."]),
        ("vtcprofile", "VTC Profile", "Community &gt; VTC Profile", ADMIN,
         "Your company's public page in the VTC Finder, where drivers look for a company to join.",
         ["Write about your company and choose its game, region, style and languages.", "Say what you ask for and offer, and add links and up to 5 questions of your own.",
          "Tick <b>List my company in the VTC Finder</b> and press <b>Save</b>."],
         ["Not listed until you tick the box. Untick and save to take it off at once.", "Names, money and your PC's address are never shown.",
          "Answers to your questions show on the Recruitment page, with where the driver found you."]),
    ]),
    ("community", "Community", [
        ("events", "Events &amp; Convoys", "Community &gt; Events &amp; Convoys", DISP,
         "Convoys, meetings, training, public events and races, with sign-up and XP for showing up.",
         ["Dispatchers: press <b>New event</b> and fill in the time, game, server, meet-up and route.", "Everyone: open the event and choose your RSVP.", "Afterwards the organiser ticks who attended and presses <b>Save attendance &amp; award XP</b>."],
         ["You can set required DLC, a minimum level and slots.", "Drivers who signed up are told when the time, place or route changes."]),
        ("findvtc", "Find a VTC", "Community &gt; Find a VTC", ALL,
         "Search every listed company by name, game, language, region, style or size, read its profile and apply. A public web page: no account or app needed.",
         ["Press <b>Open the VTC Finder</b>.", "Search, then click a company.", "Press <b>Apply</b> and fill in the form."],
         ["Only companies open to drivers show unless you choose <b>Everyone</b>.", "Owner and Managers: the page also shows whether your own company is listed, with a <b>List my company</b> button.", "Use <b>Report this company</b> on a profile if something is wrong with it."]),
        ("leaderboard", "Leaderboard", "Community &gt; Leaderboard", ALL,
         "Ranks your drivers by distance, revenue, deliveries, tonnage, score, XP or realism.",
         ["Pick what to rank by and the period."], ["Realism rewards careful driving: distance weighted by driving score and cargo condition."]),
        ("global", "Global Leaderboard", "Leaderboard &gt; Global", "Everyone can look; Managers and the Owner choose what is shared",
         "Ranks every Fleet Manager Pro company together, and the drivers of companies that share their names. A public page shows the same board.",
         ["Press <b>Global</b> on the Leaderboard.", "Pick what to rank by, the period and the game.", "Press <b>Update now</b> to refresh, at most once every 30 seconds.",
          "Managers: untick <b>Show my company on the global leaderboard</b> to leave, or tick <b>Show my drivers' names too</b>."],
         ["It updates every 10 minutes while the app runs.", "Shared: your company name, currency and totals, including revenue. Driver names only if you tick the box.",
          "Leaving removes your company straight away, and so does dissolving the company.", "Simulator drives don't count. Companies that don't update for 30 days drop off.", "Each company reports its own numbers, so treat it as friendly competition."]),
        ("achievements", "Achievements", "Community &gt; Achievements", ALL,
         "Badges that unlock as you drive, each worth 250 XP: first delivery, long hauls, heavy loads, perfect scores, ferries, trains, special transport, convoys and contracts.",
         ["Drive. They unlock by themselves.", "Open the page to see what each one still needs."], []),
        ("announcements", "Announcements", "Team &gt; Announcements", DISP,
         "Company news for everyone.",
         ["Dispatchers: write a title and message, choose Info, Important or Event, and press <b>Post</b>.", "Tick <b>Pin to top</b> to keep it first."],
         ["Posts also go to Discord when a webhook is set."]),
        ("messages", "Messages", "Team &gt; Messages", ALL,
         "Company chat for everyone, and private messages to one member.",
         ["Pick <b>Company chat</b> or a member.", "Type your message and press <b>Send</b>."],
         ["The menu shows how many you haven't read."]),
        ("discord", "Discord posts", "Settings &gt; Discord", ADMIN,
         "Posts deliveries, announcements, events, contracts and new applications to your Discord server.",
         ["In Discord: <b>Server Settings &gt; Integrations &gt; Webhooks &gt; New Webhook &gt; Copy URL</b>.", "Paste it into <b>Settings &gt; Discord</b> and tick what to post.", "Press <b>Save</b>, then <b>Send test message</b>."],
         ["Applications can use their own webhook, for a staff-only channel."]),
    ]),
    ("admin", "Settings and admin", [
        ("set-company", "Company settings and colours", "Settings &gt; Company", ADMIN,
         "Company name, tag, motto, main game, units, currency symbol and colours.",
         ["Change what you need.", "Pick a main and accent colour, or a ready-made pair. You see a preview straight away.", "Press <b>Save</b>."],
         ["Everyone sees the colours, including on the sign-in page. <b>Reset</b> brings back navy and crimson."]),
        ("set-economy", "Economy settings", "Settings &gt; Economy", ADMIN,
         "Fuel price, driver pay and commission, repair and service prices, XP rates and how much speeding is forgiven.",
         ["Type the new values and press <b>Save</b>."],
         ["Values use your units.", "Here you also choose whether in-game repairs are charged and whether manual jobs need approval."]),
        ("set-telemetry", "Telemetry settings and game plugin", "Settings &gt; Telemetry", ADMIN,
         "Installs the plugin that reads the game, and chooses where the data comes from and which driver this PC's game is credited to.",
         ["Close the game and press <b>Install</b> next to it.", "Start the game and click <b>OK</b> on the \"advanced SDK features\" message.", "Choose the driver under <b>Credit this PC's telemetry to</b> and press <b>Save</b>."],
         ["The plugin only reads data.", "Not listed? Type the game's folder and press <b>Install here</b>.", "You can hold every remote driver's delivery for approval, and list allowed host names."]),
        ("gamestart", "Start with the game", "Settings &gt; Telemetry &gt; Start with the game", "The Owner",
         "A small batch file that starts Fleet Manager Pro in the background (if it isn't running yet) and then the game, so you never forget to start it.",
         ["Press <b>Put it on my Desktop</b> next to ATS or ETS2, or <b>Download</b> it.",
          "Double-click it instead of the game.",
          "Or copy the Steam launch option, and in Steam: right-click the game &gt; <b>Properties</b> &gt; <b>Launch options</b>, paste it, and press <b>Play</b> as usual."],
         ["Moved the file? Put it on the Desktop again, or change the path in Steam."]),
        ("autostart", "Auto start", "Settings &gt; Auto start", "The Owner, from the PC that runs Fleet Manager Pro",
         "Fleet Manager Pro starts by itself, in the background, when you start American Truck Simulator or Euro Truck Simulator 2. Nothing to double-click and nothing to set in Steam.",
         ["Open <b>Settings &gt; Auto start</b>.", "Tick ATS, ETS2 or both and press <b>Turn auto start on</b>.", "Start the game as usual: Fleet Manager Pro's icon appears by the clock.", "Tick <b>Open the dashboard in the browser when the game starts</b> to have the Dashboard open too."],
         ["Turn it off on the same tab.", "No admin rights needed: it adds one entry to your Windows start-up list (Task Manager &gt; Startup apps).",
          "Closed Fleet Manager Pro while playing? It starts again the next time you start a game."]),
        ("tracker", "Tracker stopped banner", "Every page", "Managers and the Owner",
         "If the tracker that reads the game and logs your jobs stops, hangs or keeps failing, a banner says so on every page, with a button to restart it.",
         ["Press <b>Restart the tracker</b> on the banner.", "Or use <b>Restart the tracker</b> on Settings &gt; Telemetry at any time."],
         ["Restarting it doesn't restart Fleet Manager Pro or lose any data."]),
        ("demo", "Demo simulator", "Settings &gt; Telemetry &gt; Source", ADMIN,
         "Drives a truck between real ATS cities so you can try everything without the game.",
         ["Set <b>Source</b> to <b>Demo simulator</b> and press <b>Save</b>.", "Watch Live Cockpit and the Logbook.", "Set it back to <b>Game</b> when you are done."],
         ["Its jobs and money go into your real books. Clear them from the Logbook with <b>Clear demo jobs</b>."]),
        ("set-compliance", "Compliance settings", "Settings &gt; Compliance", ADMIN,
         "Turns the logbook, inspections, roadside checks and low-fuel alerts on or off, and sets the rules, chances and fines.",
         ["Tick what you want, set the numbers and press <b>Save</b>."], ["Starting fines: 500 per hours violation, 250 for no pre-trip, 1,500 out of service."]),
        ("about", "About", "Settings &gt; About", ADMIN,
         "Shows the version, when the licence agreement was accepted, and your company's online ID.",
         ["Moving to another PC? Close the app, copy the <b>data</b> folder into the same place on the new PC and start it there."],
         ["Fleet Manager Pro is free: no key, no activation, and it works without internet.", "Run the company on one PC at a time."]),
        ("traynotify", "Windows notifications", "Settings &gt; About", ADMIN,
         "Shows Fleet Manager Pro's notifications (level ups, new trucks, approvals, low fuel and more) as Windows notifications from the tray icon, for the driver on this PC.",
         ["Tick <b>Windows notifications</b>. It saves at once."], ["They also stay in the bell at the top of every page."]),
        ("updates", "Updates", "Setup &gt; Updates", ADMIN,
         "Finds and installs new versions. Your data is never touched.",
         ["Press <b>Check for updates</b>.", "Read <b>What's new</b> and press <b>Update now</b>. The app closes and reopens.", "New companies have <b>Install updates automatically</b> on: updates install by themselves when nobody is driving. Press <b>Turn off automatic updates</b> to choose when."],
         ["Automatic updates wait until nobody is driving.", "Every update is signed and checked before it installs."]),
        ("backups", "Backups", "Setup &gt; System &amp; Backups", ADMIN,
         "Saves copies of your company database.",
         ["Press <b>Back up now</b>.", "Leave <b>Automatic backups</b> on for one copy a day."],
         ["The newest 14 automatic copies are kept in <code>data\\backups</code>. Your own are kept until deleted.", "Only the Owner can download or delete them.",
          "Safest of all: close the app and copy the whole <b>data</b> folder. <b>READ ME - Your Data.txt</b> explains how to go back to a backup."]),
        ("logs", "Logs and health", "Setup &gt; System &amp; Backups", ADMIN,
         "Shows how this copy is doing and what it has been doing, for when you need help.",
         ["Pick a log and type a word to filter it.", "Press <b>Download all logs</b> to send them with a question about a problem."],
         ["Passwords, tokens and secrets are hidden in the logs."]),
        ("audit", "Audit log", "Settings &gt; Audit log", ADMIN,
         "A list of who changed what, and when.", ["Open the tab and read the newest lines."], []),
        ("clear", "Clear all data", "Settings &gt; Clear data", "The Owner",
         "Starts the company over: deletes jobs, money, fleet and records, and keeps your account and settings.",
         ["Press <b>Clear all data</b>.", "Choose whether to keep the members, tick the box, type the word shown and your password."],
         ["A backup is saved to <code>data\\backups</code> first."]),
        ("dissolve", "Dissolve the company", "Settings &gt; Clear data", "The Owner",
         "Ends the company: every other member is removed for good and recruiting closes.",
         ["Press <b>Dissolve the company</b>.", "Choose to keep your books or erase everything.", "Tick the box, type the word shown and your password."],
         ["This can't be undone in the app. Erasing saves a backup first.", "The company also leaves the Global Leaderboard and the VTC Finder."]),
        ("newvtc", "Start a new VTC", "Settings &gt; Clear data, after dissolving", "The Owner",
         "After the company is dissolved, starts a new one: a new name, tag, motto, game, units and currency, with fresh books or the old ones.",
         ["Dissolve the company first.", "Under <b>Start a new VTC</b>, fill in the new company.", "Choose <b>Fresh books</b> (a new 300,000 start, the old books backed up first) or keep the old books.",
          "Type your password and press <b>Start the new VTC</b>."],
         ["You stay the Owner. The new company gets its own online ID and recruiting opens again."]),
    ]),
]

CSS = """
:root{--bg:#f4f7fb;--card:#fff;--ink:#1b2a41;--muted:#4c6283;--line:#d3dcea;--pale:#eef2f8;--accent:#c8102e;--mark:#ffe08a}
@media (prefers-color-scheme:dark){:root{--bg:#071327;--card:#0d203d;--ink:#e8eef8;--muted:#93a7c6;--line:#1d3a66;--pale:#12294c;--accent:#f0556d;--mark:#6b5200}}
*{box-sizing:border-box}html{scroll-behavior:smooth;scroll-padding-top:100px}
body{margin:0;background:var(--bg);color:var(--ink);font:16px/1.6 "Segoe UI",system-ui,sans-serif}a{color:var(--accent)}
header{background:linear-gradient(135deg,#050e1c,#15325e);border-bottom:5px solid #c8102e;color:#fff;padding:44px 20px;text-align:center}
header h1{margin:0;font-size:clamp(28px,5vw,42px);line-height:1.15}header p{margin:8px auto 0;color:#b9cbe6;max-width:62ch}header a{color:#fff}
.search{display:none}.js .search{display:block;position:sticky;top:0;z-index:5;background:var(--bg);border-bottom:1px solid var(--line);padding:12px 20px}
.search div{max-width:1080px;margin:0 auto;display:flex;flex-wrap:wrap;gap:4px 12px;align-items:center}
.search input{flex:1 1 220px;min-width:0;padding:11px 14px;font:inherit;color:var(--ink);background:var(--card);border:1px solid var(--line);border-radius:8px}
.search label{font-weight:600}.search p{margin:0;color:var(--muted);font-size:14px;flex:0 0 100%;min-height:1.6em}
.wrap{max-width:1120px;margin:0 auto;padding:24px 20px;display:grid;grid-template-columns:230px minmax(0,1fr);gap:28px;align-items:start}
nav{position:sticky;top:110px;max-height:calc(100vh - 130px);overflow-y:auto;font-size:14.5px}
nav b{display:block;margin:12px 0 4px}nav b:first-child{margin-top:0}
nav a{display:block;padding:3px 10px;color:var(--ink);text-decoration:none;border-left:3px solid var(--line)}
nav a:hover,nav a:focus-visible{border-color:var(--accent);color:var(--accent)}
main{min-width:0}h2{font-size:25px;margin:30px 0 12px}h2:first-child,section:first-child h2{margin-top:0}
article{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:18px 26px;margin:0 0 14px}
article h3{margin:0;font-size:20px;color:var(--accent)}article h4{margin:14px 0 2px;font-size:15px}
.meta{margin:2px 0 10px;color:var(--muted);font-size:14px}article p{margin:6px 0}ol,ul{margin:4px 0;padding-left:24px}li{margin:4px 0}li::marker{color:var(--accent);font-weight:700}
code{font-family:Consolas,monospace;font-size:.92em;overflow-wrap:anywhere}[hidden]{display:none!important}
::highlight(found){background-color:var(--mark)}
footer{text-align:center;color:var(--muted);font-size:14px;padding:0 20px 34px}
@media (max-width:760px){.wrap{grid-template-columns:minmax(0,1fr);padding:16px}nav{position:static;max-height:260px;border:1px solid var(--line);border-radius:10px;padding:10px}article{padding:16px}}
@media print{nav,.search{display:none!important}.wrap{display:block;padding:0}article{border:0;break-inside:avoid}}
"""

JS = """
(function () {
  document.documentElement.classList.add("js");
  var box = document.getElementById("q"), found = document.getElementById("found"), nav = document.querySelector("nav");
  var arts = [].slice.call(document.querySelectorAll("article")), areas = [].slice.call(document.querySelectorAll("section"));
  var texts = arts.map(function (a) { return a.textContent.toLowerCase(); });
  function mark(words) {
    if (!window.CSS || !CSS.highlights || typeof Highlight === "undefined") return;
    CSS.highlights.delete("found");
    if (!words.length) return;
    var h = new Highlight();
    arts.forEach(function (a) {
      if (a.hidden) return;
      var w = document.createTreeWalker(a, NodeFilter.SHOW_TEXT), n;
      while ((n = w.nextNode())) {
        var t = n.nodeValue.toLowerCase();
        words.forEach(function (word) {
          for (var i = t.indexOf(word); i >= 0; i = t.indexOf(word, i + word.length)) {
            var r = document.createRange(); r.setStart(n, i); r.setEnd(n, i + word.length); h.add(r);
          }
        });
      }
    });
    CSS.highlights.set("found", h);
  }
  function run() {
    var words = box.value.toLowerCase().split(/\\s+/).filter(Boolean), count = 0;
    arts.forEach(function (a, i) {
      a.hidden = !words.every(function (w) { return texts[i].indexOf(w) >= 0; });
      if (!a.hidden) count++;
      nav.querySelector('a[href="#' + a.id + '"]').hidden = a.hidden;
    });
    areas.forEach(function (s) {
      s.hidden = !s.querySelector("article:not([hidden])");
      nav.querySelector('[data-area="' + s.id + '"]').hidden = s.hidden;
    });
    found.textContent = !words.length ? arts.length + " features" : count ? count + (count === 1 ? " feature found" : " features found") : "Nothing found. Try another word.";
    mark(words);
  }
  box.addEventListener("input", run);
  document.addEventListener("keydown", function (e) {
    if (e.key === "Escape" && box.value) { box.value = ""; run(); }
    if (e.key === "/" && document.activeElement !== box) { e.preventDefault(); box.focus(); }
  });
  run();
})();
"""


def items(tag, rows):
    return f"<{tag}>" + "".join(f"<li>{r}</li>" for r in rows) + f"</{tag}>"


def build(out=OUT):
    nav, body, seen = "", "", set()
    for aid, aname, feats in AREAS:
        nav += f'<b data-area="a-{aid}">{aname}</b>'
        body += f'<section id="a-{aid}"><h2>{aname}</h2>\n'
        for fid, name, where, who, what, steps, notes in feats:
            assert fid not in seen, fid
            seen.add(fid)
            nav += f'<a href="#{fid}">{name}</a>'
            body += (f'<article id="{fid}"><h3>{name}</h3><p class="meta"><b>Where:</b> {where} &middot; <b>Who:</b> {who}</p>\n'
                     f"<h4>What it does</h4><p>{what}</p>\n<h4>How to use it</h4>{items('ol', steps)}\n"
                     + (f"<h4>Good to know</h4>{items('ul', notes)}\n" if notes else "") + "</article>\n")
        body += "</section>\n"
    page = f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Features - Fleet Manager Pro</title>
<meta name="description" content="What every Fleet Manager Pro feature does and how to use it, for American Truck Simulator and Euro Truck Simulator 2.">
<style>{CSS}</style>
</head>
<body>
<header><h1>Features</h1><p><b>Not just a manager, a business simulator.</b> What every Fleet Manager Pro feature does, and how to use it.</p>
<p>Installing? See the <a href="install.html">installation guide</a>. Something wrong? See the <a href="faq.html">FAQ &amp; troubleshooting</a>.</p></header>
<div class="search" role="search"><div><label for="q">Search</label>
<input id="q" type="search" placeholder="For example: overlay, lease, loan, backup" autocomplete="off"><p id="found" role="status"></p></div></div>
<div class="wrap">
<nav aria-label="Features">{nav}</nav>
<main>
{body}</main>
</div>
<footer>Fleet Manager Pro is (c) 2026 Jeff Poblocki. American Truck Simulator and Euro Truck Simulator 2 are trademarks of SCS Software, which is not affiliated with Fleet Manager Pro.</footer>
<script>{JS}</script>
</body>
</html>
"""
    bad = re.findall(r"&(?!#?\w+;)", re.sub(r"(?s)<(style|script)>.*?</\1>", "", page))
    assert not bad, "a bare & in the text: write &amp;"
    with open(out, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(page)
    print("written:", out, f"({len(page) // 1024} KB, {len(seen)} features)", html.unescape(", ".join(a[1] for a in AREAS)))


if __name__ == "__main__":
    build(*sys.argv[1:2])
