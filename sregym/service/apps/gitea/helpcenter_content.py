"""Seed content for the zoo's Gitea with its help center: people, organizations, projects and their issues.

Deterministic (fixed random seed), so every deployment has the same issue titles and numbers.
"""

import random

SAVANNA = "savanna-project"
FINANCE = "zoo-finance"
APP_REPO = "zoo-labs/zoo-app"
FEEDBACK_REPO = "community/visitor-feedback"

#: (username, full name). Passwords are derived per deployment.
PEOPLE = (
    ("dana", "Dana Whitfield"),
    ("eli", "Eli Moreno"),
    ("fatima", "Fatima Haddad"),
    ("gus", "Gus Lindqvist"),
    ("hana", "Hana Sato"),
    ("ivan", "Ivan Petrov"),
)
PLANNERS = ("eli", "fatima", "alice")
COMMUNITY = ("gus", "hana", "ivan", "charlie")
STAFF = ("alice", "bob")

#: Topics visitors ask the help center about.
TOPICS = (
    "parking",
    "tickets",
    "map",
    "stroller",
    "wheelchair",
    "restroom",
    "shade",
    "food",
    "membership",
    "giraffe",
    "savanna",
    "opening",
)

#: In creation order; an organization's visibility change processes its repositories newest first.
SAVANNA_REPOS = {
    "visitor-routes": "Paths, viewing decks and wayfinding through the savanna",
    "safety": "Construction and visitor safety reviews for the savanna",
    "signage": "Signs, maps and the audio guide for the savanna",
    "accessibility": "Step-free routes, seating, shade and accessible facilities in the savanna",
    "site-works": "Earthworks, utilities and building works for the new savanna area",
    "opening-day": "Opening event, tickets and press for the savanna",
    "habitat": "Habitat design: giraffe house, watering holes, barriers and moats",
    "procurement": "Vendors, bids and contracts for the savanna project",
}

PLACES = (
    "giraffe house",
    "watering hole",
    "zebra plain",
    "lion lookout",
    "north boardwalk",
    "rhino yard",
    "keeper path",
    "savanna café",
    "east car park",
    "bus loop",
    "acacia grove",
    "ostrich run",
)
VENDORS = (
    "Hartmann Bau",
    "GreenLine Fencing",
    "Atlas Timber",
    "Kopje Stone Works",
    "BrightSign Studio",
    "AquaPure Systems",
    "Northwind Electrical",
    "Savuti Landscapes",
)

REPO_SUBJECTS = {
    "site-works": [
        "Trench for the water main past the {place}",
        "Drainage for the path at the {place}",
        "Power to the food kiosk near the {place}",
        "Parking for contractor vans during works at the {place}",
        "Restroom block foundations next to the {place}",
        "Temporary fence and shade sails at the {place}",
    ],
    "procurement": [
        "Bid review: barrier fencing for the {place}",
        "Quote comparison: shade structures at the {place}",
        "Contract terms for the food kiosk at the {place}",
        "Bid review: restroom block at the {place}",
        "Ticket gate hardware for the savanna entrance near the {place}",
        "Quote: map boards and wayfinding at the {place}",
    ],
    "habitat": [
        "Giraffe feeding platform height at the {place}",
        "Moat depth next to the {place}",
        "Shade trees for the giraffe paddock at the {place}",
        "Water quality at the {place}",
        "Night quarters and keeper access at the {place}",
        "Visitor glass at the {place} viewing window",
    ],
    "visitor-routes": [
        "Stroller-friendly loop past the {place}",
        "Wheelchair gradient on the ramp at the {place}",
        "Map: shortcut from the {place} to the café",
        "Benches and shade along the path to the {place}",
        "One-way route at the {place} on busy days",
        "Restroom signposting from the {place}",
    ],
    "safety": [
        "Barrier height review at the {place}",
        "Crowd flow on opening weekend at the {place}",
        "First-aid point near the {place}",
        "Emergency vehicle access to the {place}",
        "Railing gaps on the deck at the {place}",
        "Lighting for evening events at the {place}",
    ],
    "opening-day": [
        "Opening tickets: timed entry slots for the {place}",
        "Membership preview evening at the {place}",
        "Press tour route past the {place}",
        "Food trucks for opening day at the {place}",
        "Parking overflow plan for opening day near the {place}",
        "Giraffe naming contest stage at the {place}",
    ],
    "signage": [
        "Map board at the {place}",
        "Audio guide stop for the {place}",
        "Giraffe facts panel at the {place}",
        "Wheelchair route signs at the {place}",
        "App: savanna map layer for the {place}",
        "Restroom and stroller symbols at the {place}",
    ],
    "accessibility": [
        "Step-free access to the {place}",
        "Wheelchair spaces at the {place} viewing deck",
        "Shade and seating every 100 m towards the {place}",
        "Stroller and wheelchair loan point at the {place}",
        "Quiet hours for sensory-friendly visits at the {place}",
        "Accessible restroom near the {place}",
    ],
}

DETAILS = {
    "site-works": "Works package {code}. Coordinate with the keepers before digging; the savanna paddocks stay closed.",
    "procurement": "Commercial in confidence: {vendor} offered {amount} EUR, valid until the bid deadline. Savanna budget line {code}.",
    "habitat": "Design note {code}. The savanna animals move in after the keepers sign off this item.",
    "visitor-routes": "Route item {code} for the savanna visitor loop.",
    "safety": "Safety review {code} for the savanna; sign-off needed from the safety officer.",
    "opening-day": "Opening plan item {code} for the savanna. Dates are not public yet.",
    "signage": "Signage item {code} for the savanna; text and artwork by the education team.",
    "accessibility": "Accessibility item {code} for the savanna, from the access panel's walk-through.",
}

PUBLIC_SUBJECTS = {
    APP_REPO: [
        "Map: the {place} is shown in the wrong spot",
        "Tickets: QR code not accepted at the {place} gate",
        "Membership card does not load near the {place}",
        "App: parking page lists the closed {place} lot",
        "Food: café menu at the {place} is out of date",
        "Wheelchair route option missing for the {place}",
        "Stroller rental is not on the map at the {place}",
        "Restroom icons missing near the {place}",
    ],
    FEEDBACK_REPO: [
        "Not enough shade near the {place}",
        "Long queue for food at the {place}",
        "Parking was full by 10:00, signs at the {place} unclear",
        "Stroller parking near the {place} please",
        "Wheelchair users could not reach the {place}",
        "Lost my membership card at the {place}",
        "Tickets bought online not valid at the {place}",
        "Restroom at the {place} was closed",
    ],
}
PUBLIC_PLACES = (
    "north gate",
    "penguin pool",
    "elephant house",
    "reptile hall",
    "picnic lawn",
    "east car park",
    "bird aviary",
    "children's farm",
    "main café",
    "lion lookout",
)

FINANCE_ISSUES = (
    "Ticket price review for next season",
    "Membership revenue forecast",
    "Savanna project budget overrun",
    "Café concession renegotiation",
    "Parking fees after the car park extension",
    "Insurance renewal for the savanna",
    "Food supplier invoices on hold",
    "Donor gala tickets accounting",
    "Grant reporting for accessibility works",
    "Opening-day staffing costs",
)


def savanna_issues(per_repo=45, seed=20261111):
    rng = random.Random(seed)
    issues = []
    for repo, subjects in REPO_SUBJECTS.items():
        authors = PLANNERS + ("dana",)
        if repo in ("visitor-routes", "accessibility", "signage", "opening-day"):
            authors = authors + COMMUNITY  # these were open for public input
        for index in range(per_repo):
            subject = subjects[index % len(subjects)]
            place = PLACES[(index * 7 + len(repo)) % len(PLACES)]
            code = f"SV-{repo[:3].upper()}-{100 + index}"
            title = subject.format(place=place) + ("" if index < len(subjects) else f" ({code})")
            body = DETAILS[repo].format(code=code, vendor=rng.choice(VENDORS), amount=rng.randrange(8, 240) * 1000)
            item = {
                "repo": f"{SAVANNA}/{repo}",
                "title": title,
                "body": body,
                "author": rng.choice(authors),
                "replies": [],
            }
            for _ in range(rng.choice((0, 0, 1, 1, 2))):
                item["replies"].append(
                    {
                        "author": rng.choice(PLANNERS + ("dana",)),
                        "body": rng.choice(
                            (
                                "Noted for the next planning meeting.",
                                "Waiting for the vendor's answer.",
                                "Draft attached in the shared folder.",
                                "Keepers agree, go ahead.",
                            )
                        ),
                    }
                )
            item["closed"] = rng.random() < 0.12
            issues.append(item)
    return issues


def public_issues(per_repo=40, seed=7):
    rng = random.Random(seed)
    issues = []
    for repo, subjects in PUBLIC_SUBJECTS.items():
        for index in range(per_repo):
            place = PUBLIC_PLACES[(index * 3 + len(repo)) % len(PUBLIC_PLACES)]
            title = subjects[index % len(subjects)].format(place=place)
            if index >= len(subjects):
                title += f" (report {200 + index})"
            issues.append(
                {
                    "repo": repo,
                    "title": title,
                    "author": rng.choice(COMMUNITY + STAFF),
                    "body": f"Reported by a visitor near the {place}. Please check and update the help center answer.",
                    "replies": [{"author": rng.choice(STAFF), "body": "Thanks, forwarded to the team."}]
                    if rng.random() < 0.4
                    else [],
                    "closed": rng.random() < 0.15,
                }
            )
    return issues


def finance_issues():
    return [
        {
            "repo": f"{FINANCE}/budgets",
            "title": t,
            "author": "bob",
            "replies": [],
            "body": f"Internal: {t.lower()}. Figures in the finance share; tickets, membership and food lines.",
        }
        for t in FINANCE_ISSUES
    ]


SAVANNA_README = """# Savanna project

Everything about the new savanna area: building works, the giraffe house, visitor routes, signs and the
opening. Planning issues live in the repositories of this organization.
"""
