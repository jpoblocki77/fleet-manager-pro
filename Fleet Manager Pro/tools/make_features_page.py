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
BETA = "New in the 2.1.35 beta; coming to everyone in the next release."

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
        ("phoneapp", "Phone app", "Setup &gt; Phone App", "Everyone; the Owner makes the phone certificate",
         "Installs Fleet Manager Pro on a phone or tablet like an app. It opens from the home screen, shows pages you already opened when there's no signal, and your notifications also go to the phone, encrypted, even when the app is closed.",
         ["Owner, once: open <b>Phone App</b> and press <b>Make a phone certificate</b>.", "On the phone, download the <b>Phone certificate</b> from the same page and install it, as the page explains for Android and iPhone.", "Open <b>Phone App</b> on the phone and add it to the home screen from the browser menu.", "Allow notifications when the phone asks."],
         ["Push notifications are turned on or off in <b>Settings &gt; Company</b>.", "iPhone notifications need iOS 16.4 or later and only work from the home-screen icon.", "The phone needs to reach this PC: the same Wi-Fi, or your own way in from outside."]),
        ("roles", "Roles", "Drivers", "Managers and the Owner set them",
         "A member's role decides what they can do: <b>Owner</b> (everything), <b>Manager</b> (fleet, finance, members, recruitment and settings), "
         "<b>Dispatcher</b> (contracts, events and announcements), <b>Driver</b> and <b>Trainee</b> (drive, claim contracts, log jobs, sign up for events).",
         ["Open <b>Drivers</b> and click the member.", "Under <b>Management</b>, choose the role and press <b>Save</b>."],
         ["Only the Owner can make someone a Manager, take loans, or dissolve the company.",
          "Rename roles, add your own and choose what each one may do in <b>Settings &gt; Roles</b> (see <a href=\"#customroles\">Custom roles</a> and <a href=\"#permissions\">Role permissions</a>).",
          "A Manager can't edit or remove anyone at their own level or above."]),
        ("search", "Search", "Top bar, or press Ctrl+K or / on any page", ALL,
         "One box that finds any page, job, driver, truck, customer, event or city.",
         ["Press <b>Ctrl+K</b> or <b>/</b>, or click the search box.", "Type a page name, a job number (#123), a cargo, a city or a name.",
          "Use the arrow keys to pick and <b>Enter</b> to open. <b>Esc</b> closes it."],
         ["You only find what your role is allowed to open."]),
        ("permissions", "Role permissions", "Settings &gt; Roles", "The Owner",
         "Choose exactly which roles may do each Manager task: recruitment, the VTC profile, polls, accident reviews, the welcome checklist and more.",
         ["Open <b>Settings &gt; Roles</b> and scroll to the permission grid.", "Tick a task under each role that may do it, or use <b>Quick fill</b> to set a whole column from a preset (Nothing, Driver, Dispatcher, Manager) or copy another role.",
          "Press <b>Save</b>."],
         ["The Owner can always do everything.", BETA]),
        ("customroles", "Custom roles, colours and pay", "Settings &gt; Roles", "Managers and the Owner",
         "Add your own roles (Senior Driver, Night Dispatcher...) and give every role, built-in or your own, a name, a name-tag colour and a default pay rate.",
         ["Open <b>Settings &gt; Roles</b>.", "Rename a built-in role, or press <b>Add role</b> and pick the built-in level it works at.",
          "Pick a colour and pay rate and press <b>Save</b>."],
         ["The new names show everywhere in the app.", "Only the Owner can add or hand out a role on the Manager level.",
          "A member's profile shows the rate they're really paid, including their role's rate."]),
        ("leave", "Leave the company", "Team &gt; Leave the company", "Every member except the Owner",
         "Lets a member leave on their own, without a Manager having to remove them.",
         ["Open <b>Team &gt; Leave the company</b>.", "Type your password and press <b>Leave the company</b>."],
         ["Leaving is for good: your account is deleted. Your deliveries and pay stay in the books as <i>Former driver</i>.", "The Owner is told you left."]),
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
        ("codriver", "Co-driver Screen", "Driving &gt; Co-driver Screen", ALL,
         "A full-screen page of big readings (speed, route, time left, fuel, hours) for a tablet or phone beside the wheel. It keeps the screen awake, and with <b>Voice on</b> it speaks speed limits, low fuel, rest breaks and cargo damage.",
         ["Open <b>Co-driver Screen</b> on the tablet or phone.", "Tap <b>Voice on</b> if you want it to talk."],
         ["Browsers need one tap before they will speak: tap the screen once if it stays quiet."]),
        ("chatcmd", "Stream chat commands", "Settings &gt; Discord &gt; Stream chat commands", "The Owner sets them up",
         "Viewers type <code>!load</code>, <code>!route</code>, <code>!eta</code>, <code>!truck</code> or <code>!fmp</code> in your Twitch or YouTube live chat, and your own account answers from the live game.",
         ["Open <b>Settings &gt; Discord</b>.", "Under <b>Stream chat commands</b>, connect your Twitch or YouTube channel and pick the commands.", "Go live."],
         ["Pay is left out of the answers unless you choose to show it."]),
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
        ("brokers", "Load brokers", "Driving &gt; Load Brokers", "Everyone can look; Managers and the Owner accept, decline and negotiate",
         "Brokers offer extra pay for a load on a lane your company already runs. You can take the offer, turn it down or ask for more.",
         ["Open <b>Load Brokers</b> to see the offers.", "Press <b>Accept</b>, <b>Decline</b> or ask for more. Push a little and they may meet you; push too hard and they walk away.", "Deliver the load within 72 hours of booking it."],
         ["The extra comes in when the broker pays its invoice, on its own terms.", "Hazmat and heavy-haul offers pay about half again as much, but only a driver with that endorsement can deliver them (<a href=\"#training\">Training</a>).", "<a href=\"#marketing\">Marketing</a> brings more and better offers; sponsorships raise every broker's premium for a few months.", "With <b>ATS only</b> or <b>ETS2 only</b> picked in the Game box, you see only that game's offers and deals.", "With a linked save, the extra is kept on top of the save. The <b>Save game</b> page can put it into the in-game bank as a new numbered save; your other saves are never changed."]),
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
        ("episode", "Episode notes", "A delivered job's page", ALL,
         "Every delivered load has a ready-to-copy YouTube title, description and tags, plus a Discord or X post, for your video of the drive.",
         ["Open the job from the <b>Logbook</b>.", "Scroll to <b>Episode notes</b> and press <b>Copy</b> on the part you want."],
         ["Pay is left out unless you add it."]),
        ("shortloads", "Best Short Loads", "Driving &gt; Best Short Loads", ALL,
         "Ranks only jobs with a loaded drive under 500 mi (800 km), with the same filters as Best Next Load.",
         ["Open <b>Best Short Loads</b>.", "Set the starting city, max distance, heading home, state or fits my hours."],
         ["The Dashboard's Best next load card links here for its best short load."]),
        ("customers", "Customer contracts and reputation", "Driving &gt; Customer Contracts", DISP,
         "Every company you load from or deliver to has a reputation that goes up with on-time, damage-free loads. Trusted customers give bigger contract bonuses and longer contracts.",
         ["Open <b>Customer Contracts</b>.", "Pick a customer to see its reputation, its contract and its loads."],
         ["Badges show on the Dispatch Board and Best Next Load too.", "Poor customers stop offering contracts."]),
        ("accidents", "Accident reports", "Driving &gt; Accident Reports", "Everyone reports; reviewers are set in Settings &gt; Roles",
         "Drivers report crashes and rough loads; a reviewer decides who was at fault. An at-fault accident lowers the driver's Safety score and can charge them part of the repair.",
         ["Press <b>New report</b>: where, what happened and whose fault. A load with a lot of damage asks you to.",
          "A reviewer opens the report and ticks <b>Driver was at fault</b>, or not, and closes it."],
         ["Nobody reviews their own report.", "The at-fault repair share is set in Settings and comes out of the driver's bank account.", BETA]),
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
        ("household", "Household bills", "Finance &amp; Expenses &gt; Household", "Everyone for themselves; Managers and the Owner can look at their drivers'",
         "Your life off the road: where you live, home insurance, medical insurance, food, car, car insurance, utilities and phone, with 4 choices each, from a room in a shared house to a house. When it's on, the week's bills come out of your own bank account every Friday, right after payday.",
         ["Open <b>Household</b>, or press <b>Change</b> on the Household card in My Bank.", "Pick one of each and press <b>Save</b>. It shows the bills a week, your average pay a week and what is left over.", "Owner: turn on <b>Drivers pay household bills</b> in <b>Settings &gt; Economy</b> (off to start). <b>Household costs &times;</b> makes every bill cheaper or dearer: 0.5 is half, 2 double."],
         ["Until you pick, you're on the cheapest of each.", "Changes count from the next Friday. Each bill is a line on your Statement.", "Fridays missed while the app was closed are made up. Turned off and on again, it starts afresh from the next Friday.", "If the bills take your account below zero you get a notification, and your next pay covers it.", "Pick <b>Where you live</b>, a home city in each game: Best Next Load can head you home. A week that ends in your home state can earn a home time bonus on payday (set in <b>Settings &gt; Economy</b>).", "A serious accident brings a medical bill and your car insurance deductible."]),
        ("ownerop", "Owner-operators", "My Bank", "Drivers, once the Owner turns it on",
         "A driver buys or lease-purchases their own truck, keeps a share of each load's pay (72% to start) and pays their own fuel, repairs and truck insurance.",
         ["Owner: turn on owner-operators in <b>Settings &gt; Economy</b> (off to start) and set the share.", "Driver: open <b>My Bank</b> and buy a truck outright or lease-purchase it with a down payment."],
         ["One truck at a time.", "The lease interest comes from your credit score.", "Not sure it pays? Your own profile has <b>Company driver or owner-operator?</b>: what your loads of the last 30 days (or 90: press <b>90 days</b>) would have paid you each way at today's settings, with fuel, repairs, insurance and each truck's lease. Dispatchers, Managers and the Owner see it on every driver's profile.", "The same card says above what distance a week owning a truck pays more (and how far you drove a week), or that it never does at these rates.", "A company driver whose own truck would have paid more in each of the last 4 weeks gets a notification linking to the card, at most once a month.", "Dispatchers, Managers and the Owner can sort the <b>Drivers</b> page by who'd gain most as an owner-operator."]),
        ("credit", "Driver credit score", "My Bank", "Every driver",
         "Each driver has their own credit score, from 300 to 850. It sets the interest on personal loans and truck leases.",
         ["Open <b>My Bank</b> to see your score."],
         ["You start at 670 (Good), which pays a loan plan's own interest.", "Loan and truck payments made, and weeks ending in the black, raise it. Going below zero lowers it.", "A Poor score can't lease a truck."]),
        ("taxes", "Taxes", "My Bank, Finance &amp; Expenses", "Drivers see their own; the Owner files the company return",
         "Income tax on drivers' pay, withheld each payday and shown on pay slips, a printable yearly tax summary for each driver, and a company tax return.",
         ["Owner: set income tax in <b>Settings &gt; Economy</b> (0 to start).", "Driver: open <b>My Bank</b> and press the tax summary for a year, then print it.", "Owner: once a year has ended, file the company tax return on the <b>Finance</b> page."],
         ["The return can only be filed once for each year, and not for the year still running."]),
        ("savings", "Savings account", "Finance &amp; Expenses &gt; My Bank", "Every driver for themselves",
         "A savings account next to each driver's bank account. It earns a little interest every Friday.",
         ["Open <b>My Bank</b> and move money into or out of savings.", "To save without thinking about it, choose a share of each payday to go to savings by itself."],
         ["The Owner sets the interest in <b>Settings &gt; Economy</b>.", "Keeping a balance helps your <a href=\"#credit\">credit score</a>.", "Savings count toward an own truck's down payment."]),
        ("retirement", "Retirement plan", "Finance &amp; Expenses &gt; Retirement", "Every driver for themselves; Managers and the Owner see the plan",
         "A retirement plan paid from each payday before income tax. The company matches part of it and the plan grows every week.",
         ["Open <b>Retirement</b>.", "Choose how much of each payday to put in, up to 15%.", "Watch the balance grow on the same page."],
         ["The Owner sets the company match in <b>Settings &gt; Economy</b>.", "The company's match is yours after 26 weeks.", "Taking money out early costs income tax and a 10% penalty."]),
        ("perdiem", "Per diem", "My Bank and pay slips", "Every driver; the Owner turns it on",
         "A daily allowance paid on payday for each day that ends away from your home city's state (or country in ETS2).",
         ["Owner: turn on per diem in <b>Settings &gt; Economy</b> (off to start) and set the daily amount.", "Driver: pick your home city on <b>Household</b>.", "Drive: the days away are counted and paid on Friday."],
         ["Per diem isn't taxed.", "It shows on pay slips and on the yearly tax summary."]),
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
        ("trucklist", "Trucks page", "Fleet &amp; Leasing &gt; Trucks", ALL,
         "Every truck in the company in one list, with its driver, garage, wear and loads, plus hired drivers' trucks from the save.",
         ["Open <b>Trucks</b>.", "Click a truck for its details."],
         ["Trucks that were sold or returned can be deleted here.", "The Fleet page lists idle trucks: those that sat without a load in the last 30 days, and what those days cost."]),
        ("truckmarket", "Truck Market and trade-ins", "Fleet &amp; Leasing &gt; Truck Market", MGR,
         "Browse used trucks for sale and buy one for the fleet, putting an old truck's value toward it as a trade-in.",
         ["Open <b>Truck Market</b>.", "Pick a truck, choose a trade-in if you want one, and press <b>Buy</b>."],
         ["Owner-operators can buy here for themselves too.", "A truck warranty can be bought to cover repair bills."]),
        ("trailermarket", "Trailer Market", "Fleet &amp; Leasing &gt; Trailer Market", MGR,
         "The company lists its trailers for sale, and owner-operators can buy them, like the Truck Market.",
         ["Managers: press <b>List</b> beside a company trailer and set the price.", "Owner-operators: pick a trailer and press <b>Buy</b>."], []),
        ("inspections", "Annual truck inspections", "A truck's page", ALL,
         "Every truck needs an inspection once a year. Badges show trucks that are due soon or overdue.",
         ["On <b>Fleet</b>, log maintenance for the truck with the type <b>inspection</b>."],
         ["An overdue truck is fined at roadside inspections until it is inspected."]),
    ]),
    ("money", "Money and results", [
        ("finance", "Finance", "Finance &amp; Expenses &gt; Finance", MGR,
         "The company ledger: freight income, driver pay, fuel, tolls, fines, repairs, garages, leases and loans, with a 30-day cash-flow chart.",
         ["Read the balance, income and expenses at the top.", "Look at <b>By category</b> and <b>Driver earnings</b>.", "Managers: press <b>Entry</b> to record money in or out by hand.", "Press <b>CSV</b> for a spreadsheet."],
         ["Every company starts with 300,000. That can't be changed.", "Costs from driving are booked by themselves."]),
        ("forecast", "Cash-flow forecast", "Finance &amp; Expenses &gt; Finance", "Everyone can look; the Owner gets the warnings",
         "Shows the next 4 weeks of money in and out: load income, loan and lease payments, garage upkeep, truck insurance, the usual running costs and invoices due.",
         ["Open <b>Finance</b> and read the forecast.", "Look for a week where the balance dips, and plan loans, leases or spending around it."],
         ["The Owner gets a warning when the company account is heading below zero.", "Income and everyday costs are the average of the last four weeks; loans, leases, upkeep and insurance are counted on the day they fall due."]),
        ("invoices", "Customer invoices", "Finance &amp; Expenses &gt; Invoices", "Managers and the Owner; the Owner gets paid early",
         "With payment terms on, a delivered load's pay comes in when the shipper pays its invoice, not at delivery.",
         ["Owner: choose payment terms in <b>Settings &gt; Economy</b> (<b>Paid at delivery</b> to start).", "Open <b>Invoices</b> to see what is due and what is late.", "Owner: press <b>Get paid now</b> on an invoice to have it paid at once, for a small factoring fee."],
         ["Trusted customers pay on time; poor ones pay late.", "The Owner is told when an invoice is past due.", "The <a href=\"#forecast\">cash-flow forecast</a> counts what's due."]),
        ("fueltax", "Fuel tax (IFTA)", "Finance &gt; Fuel tax", "Managers and the Owner look; the Owner files",
         "In American Truck Simulator, an IFTA report for each quarter: the distance driven and diesel bought in each state, and what is owed or refunded. In Euro Truck Simulator 2 the same report shows each country's fuel duty.",
         ["Open <b>Finance</b> and press <b>Fuel tax</b>.", "Pick a quarter to see each state's distance, fuel and tax.", "Owner: once an ATS quarter has ended, file it. The company pays or gets back the difference."],
         ["A quarter can only be filed once.", "The ETS2 fuel duty is shown for reference; only the IFTA return is filed."]),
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
        ("income", "Income", "Finance &amp; Expenses &gt; Income", ADMIN,
         "Every bit of money coming into the company in one place: freight, sales and money by hand, with filters and a CSV export.",
         ["Open <b>Income</b>.", "Filter by kind, driver or period, or press <b>CSV</b>."], []),
        ("moneycal", "Money Calendar", "Finance &amp; Expenses &gt; Money Calendar", ADMIN,
         "Each payment the company has coming, on the day it falls due, with the expected balance for every day and a warning before it goes below zero.",
         ["Open <b>Money Calendar</b> and look ahead."], []),
        ("whatif", "What-if Planner", "Finance &amp; Expenses &gt; What-if Planner", ADMIN,
         "Try buying a truck, hiring a driver, taking a loan or opening a garage and see what it does to the next 4 weeks of cash, the monthly profit and the credit score, without changing anything.",
         ["Open <b>What-if Planner</b>.", "Add the changes you're thinking about and read the result."],
         ["The break-even rate (what a load must pay per mile or km to make money) marks losing loads on Best Next Load and Load Brokers."]),
        ("claims", "Expense claims", "Finance &amp; Expenses &gt; Expense Claims", "Drivers send them; the Owner approves",
         "Drivers send meal, parking, lodging and other costs. The Owner approves or rejects each one, and approved claims are paid on payday.",
         ["Drivers: press <b>New claim</b>, pick the kind and the amount.", "Owner: press <b>Approve</b> or <b>Reject</b>."],
         ["Each driver's fuel card can have a weekly spending limit."]),
        ("insurance", "Insurance and cargo claims", "Finance &amp; Expenses &gt; Insurance", ADMIN,
         "Truck insurance with a weekly premium per truck, a log of insurance claims, and customer claims when a load arrives badly damaged.",
         ["Open <b>Insurance</b> to pick a policy and see claims."],
         ["A cargo claim can be shared with the driver (Settings &gt; Economy)."]),
        ("dividends", "Owner dividends", "Finance &amp; Expenses &gt; Owner Dividends", "The Owner",
         "Pay yourself a dividend from the company's profit.",
         ["Open <b>Owner Dividends</b>, enter the amount and press <b>Pay</b>."], []),
        ("profitshare", "Profit share", "Finance &amp; Expenses &gt; Profit Share", ADMIN,
         "After a month with a profit, a share of it is split among the drivers who delivered that month, by loads, revenue or equally.",
         ["Turn it on in <b>Settings &gt; Economy</b> and set the share.", "After the month ends, open <b>Profit Share</b> and press <b>Approve &amp; pay</b> or <b>Skip</b>."],
         ["Nothing is paid without your approval.", "The Owner and owner-operators aren't included. Each driver's share lands on their next payday."]),
        ("driverpay", "Raises, overtime, PTO and bonuses", "A driver's profile and Settings &gt; Economy", MGR,
         "Give a driver a raise by a percentage, pay overtime past a weekly hours limit, let drivers earn paid days off, and pay a fuel-efficiency bonus on loads that use less fuel than the fleet average.",
         ["Raises: open the driver's profile and use the pay raise form.", "Overtime, paid time off and the fuel bonus: <b>Settings &gt; Economy</b>."],
         ["Paid days off are used when booking time off on your profile.", "A quarterly performance review rates each driver on safety, on-time delivery and fuel, with suggested scores."]),
    ]),
    ("growth", "Company Growth", [
        ("growth", "Company Growth", "Menu &gt; Company Growth", "Managers and the Owner",
         "A menu section with new ways to spend the company's money to make more of it: training, marketing, upgrades, fuel contracts, driver perks and investments.",
         ["Open any page under <b>Company Growth</b> in the menu.", "Each page shows what the spending has brought in or saved, so you can see whether it pays off."],
         ["It's on to start. Turn it off in <b>Settings &gt; Economy</b> to hide the section.", "With a linked save, all of this spending is kept on top of the save like the other company costs."]),
        ("training", "Training", "Company Growth &gt; Training", "Everyone can look; Managers and the Owner spend",
         "Puts drivers through courses that cut costs or open better-paid loads.",
         ["Open <b>Training</b>.", "Pick a driver and a course, then pay for it."],
         ["<b>Defensive driving</b>: a quarter off the driver's HOS and inspection fines, and up to 15% off truck insurance as more of the fleet holds it.", "<b>Eco-driving</b>: 5% off fuel.", "<b>Hazmat</b> and <b>heavy haul</b> endorsements open <a href=\"#brokers\">broker loads</a> that pay about half again as much. Only a certified driver can deliver them.", "A certificate lasts until it runs out; then the driver needs the course again."]),
        ("marketing", "Marketing and sponsorships", "Company Growth &gt; Marketing", "Everyone can look; Managers and the Owner spend",
         "Campaigns that make brokers offer more loads, more often and for more, and sponsorships that build the company's reputation.",
         ["Open <b>Marketing</b>.", "Start a local, regional or national campaign.", "Or sponsor a charity or a community cause."],
         ["The page shows what each campaign brought in, so you can compare it with what it cost.", "A sponsorship raises every broker's premium for a few months."]),
        ("upgrades", "Upgrades", "Company Growth &gt; Upgrades", "Everyone can look; Managers and the Owner spend",
         "Buys improvements for the office and for each truck.",
         ["Open <b>Upgrades</b>.", "Start an office upgrade, or pick a truck for a truck upgrade and press <b>Fit</b>."],
         ["Office: a second dispatcher, a load board subscription and route-planning software.", "Trucks: aero kits, APUs and a tire program.", "Some office upgrades cost a little every week until you stop them.", "Each upgrade shows what it has saved."]),
        ("fuelcontracts", "Fuel contracts", "Company Growth &gt; Fuel Contracts", "Everyone can look; Managers and the Owner spend",
         "Buys diesel ahead at 8% under today's pump price.",
         ["Open <b>Fuel Contracts</b>.", "Choose how much diesel to buy ahead and pay for it."],
         ["A contract is good for 60 days, in one game.", "Company fill-ups in that game draw on the contract first.", "Litres not used by the end are lost, so buy what the fleet will burn."]),
        ("perks", "Driver perks", "Company Growth &gt; Driver Perks", "Everyone can look; Managers and the Owner spend",
         "Bonuses that reward and keep your drivers.",
         ["Open <b>Driver Perks</b>.", "Set the weekly safety bonus and the sign-on bonus, then press <b>Save</b>.", "To pay a holiday bonus, type the amount and pay it: every active driver gets it at once."],
         ["A weekly safety bonus for a clean week, a sign-on bonus for new drivers and a holiday bonus for everyone.", "The safety bonus goes to every driver who delivered a load in the week with no HOS violation and no fines. The sign-on bonus is paid after a new driver's first delivered load.", "Perks are paid with the driver's pay, with income tax like the rest of it."]),
        ("investments", "Investments and emergency reserve", "Company Growth &gt; Investments", "Everyone can look; Managers and the Owner spend",
         "Puts spare company money to work, and keeps some aside for bad weeks.",
         ["Open <b>Investments</b>.", "Open a fixed deposit, or buy units of the index fund.", "Move money into the <b>emergency reserve</b>. Its target is set in <b>Settings &gt; Economy</b>."],
         ["Fixed deposits run 4, 12 or 26 weeks at 3 to 5% a year. Broken early, the money comes back but not the interest.", "The index fund's price moves every week, up or down, so it can lose money too.", "The emergency reserve pays the week's repairs, maintenance and fines, and gives 10% off truck insurance while it is at its target."]),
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
        ("handbook", "Company Handbook", "Team &gt; Company Handbook", "Everyone reads and signs; the Owner writes it",
         "Write the company rules and have every member sign them. A new version asks everyone to sign again.",
         ["Owner: write the handbook and press <b>Publish</b>.", "Members: read it and press <b>Sign</b>."],
         ["Anyone who hasn't signed after 3 days (Settings &gt; Recruitment) gets one reminder, and whoever sees the sign-off list is told who.",
          "A small fix (spelling) doesn't need everyone to sign again.", BETA]),
        ("welcome", "Welcome Checklist", "Team &gt; Welcome Checklist", "New members; the Owner picks the steps",
         "New members get a getting-started checklist (connect the game, sign the handbook, set up their bank, deliver a first load) with an XP reward.",
         ["New members follow the checklist on their Dashboard.", "The Owner switches built-in steps on or off and adds up to 6 of their own at the bottom of the page."],
         ["The XP for finishing is set in Settings &gt; Recruitment.", BETA]),
        ("timeoff", "Time off and calendar feed", "Your profile, and Events &gt; Add to my calendar", ALL,
         "Book the days you're away; Dispatch won't assign loads to someone who's off. A private calendar link puts company events and your load deadlines in Google, Outlook or Apple Calendar.",
         ["On your profile, press <b>Book time off</b> and pick the days.", "On Events, press <b>Add to my calendar</b> and add the link to your calendar app."],
         ["A Manager can book or remove time off for anyone.", "<b>New link</b> turns an old calendar link off."]),
        ("mentors", "Trainee promotion and mentors", "A trainee's profile", MGR,
         "Trainees see their progress to Driver; Managers are told when they're ready. A mentor earns XP for each clean load their trainee delivers.",
         ["A Manager picks a trainee's mentor on the trainee's profile.", "When the trainee is ready, a Manager presses <b>Promote</b>."],
         ["The promotion rules are in Settings &gt; Recruitment."]),
        ("referral", "Referral bonus", "Your own profile", ALL,
         "Each member gets a referral link. When the driver they bring in is hired and delivers a few loads, the referrer gets XP and a cash bonus on payday.",
         ["Copy <b>Your referral link</b> from your profile and send it to a driver you know."],
         ["The Apply page never shows member names.", "Turned on and off in Settings."]),
        ("owneropapply", "Owner-operators on contract", "Recruitment and the Apply page", MGR,
         "Owner-operators can apply to join on a contract with their own truck, from the in-app or online Apply page and the VTC Finder, with renew and end reminders.",
         ["Turn on applying on contract in <b>Settings &gt; Recruitment</b>.", "Applications show in <b>Recruitment</b> as owner-operators."],
         ["They're paid as company drivers until owner-operators are turned on."]),
        ("multico", "Drive for several companies", "Connect a driver", ALL,
         "One PC can send its truck to up to 8 companies at once.",
         ["Run each company's connection file.", "One window then sends your truck to all of them."], []),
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
        ("polls", "Company Polls", "Community &gt; Company Polls", "Everyone votes; poll managers are set in Settings &gt; Roles",
         "Ask the company a question. Polls can be anonymous, and the result can be posted to Discord when the poll closes.",
         ["Press <b>New poll</b>, write the question and answers, and tick <b>Anonymous</b> if you want.", "Everyone votes; you can change your vote until it closes."],
         ["On an anonymous poll nobody, managers included, ever sees who voted for what.", BETA]),
        ("kudos", "Kudos", "A delivered job or a member's profile", ALL,
         "Give a teammate a 👏 with a short note. The leaderboard shows who got the most this month.",
         ["Open someone else's delivered job or profile and press <b>👏 Kudos</b>.", "Write a short note."],
         ["Five a day, one per load.", "Team Player and Crowd Favourite achievements."]),
        ("dotm", "Driver of the Month", "Community &gt; Driver of the Month", "Everyone except trainees votes",
         "In the last days of each month everyone votes for a driver who delivered that month. The winner gets XP, a 🏆 badge and a Discord post.",
         ["Open <b>Driver of the Month</b> while voting is open.", "Pick a driver and press <b>Vote</b>."],
         ["Vote counts stay hidden until the month is over.", "A tie goes to more loads that month."]),
        ("milestones", "Milestones and anniversaries", "Dashboard &gt; Celebrations", ALL,
         "Notices and Discord posts for the 100th load, distance and revenue milestones and work anniversaries.",
         ["Look at the <b>Celebrations</b> card on the Dashboard."], []),
        ("explored", "Explored cities and streaks", "Fleet Map and Records", ALL,
         "The Fleet Map shows which cities the company has visited and which nobody has, with a First visit notice. Records shows clean-run streaks: loads in a row with under 1% damage and no fines.",
         ["On the <b>Fleet Map</b>, open <b>Explored</b>.", "On a profile, look at <b>Records</b>."],
         ["The leaderboard can also rank by Safety."]),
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
        ("offsite", "Off-site backups", "Setup &gt; System &amp; Backups", "The Owner",
         "Keeps a copy of each daily backup somewhere other than this PC, encrypted with your passphrase.",
         ["Open <b>System &amp; Backups</b> and turn on <b>Off-site backups</b>.", "Pick a folder: a USB drive, a network drive, or a OneDrive, Google Drive or Dropbox folder.", "Type a passphrase of at least 8 characters and write it down.", "To go back to a copy, restore it from the same page."],
         ["Without the passphrase the copies can't be opened, by anyone.", "A new passphrase is only used for new copies; older copies still need the old one."]),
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
        ("alwayson", "Always-on start", "Settings &gt; Auto start", "The Owner",
         "Starts Fleet Manager Pro when you sign in to Windows, so the phone app, tablet and Discord bot work even with no game open.",
         ["Open <b>Settings &gt; Auto start</b>.", "Turn on <b>Start when I sign in to Windows</b>."],
         ["Uninstalling closes every running copy and removes the Auto start entry."]),
        ("bringin", "Bring in your company from another copy", "First start of a new copy", "The Owner",
         "When a new copy starts with no company, the first screen lists the other copies on this PC that have one and brings the one you pick in with one click.",
         ["Start the new copy.", "Pick the copy to bring in and press <b>Bring it in</b>."],
         ["Your old copy is left untouched."]),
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
