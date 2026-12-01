"""Award-level fictional project briefs and role-specific questions for Grant's rehearsal."""

from __future__ import annotations

import hashlib
import sqlite3
from dataclasses import dataclass
from datetime import date, timedelta


@dataclass(frozen=True)
class Project:
    """A fixture work package and three buying decisions suited to its recipient roles."""

    site_type: str
    work: str
    fact: str
    operator: str
    lead: str
    executive: str


PROJECTS = {
    "School district": (
        Project(
            "Elementary",
            "visitor check-in",
            "Families check in at the school office before classroom visits.",
            "Would you put check-in at the vestibule or keep it at the office desk?",
            "Would you test check-in on an ordinary school morning or during a family event?",
            "What would the board need to see from a pilot before extending it to another school?",
        ),
        Project(
            "Arts Campus",
            "after-school entry",
            "Community groups use the auditorium after classes.",
            "Could auditorium guests use a separate entrance without staff having to open the classroom wing?",
            "Who should set the changeover time between the school day and evening programs?",
            "Would you want a separate estimate for evening access before the district decides the scope?",
        ),
        Project(
            "Learning Center",
            "staff badges",
            "The award describes employees moving between instructional sites.",
            "Would one badge across sites save staff from checking in twice?",
            "Would substitutes need the same access window as permanent staff?",
            "What would make a badge pilot worth expanding districtwide?",
        ),
    ),
    "City": (
        Project(
            "Permit Hall",
            "permit counter access",
            "The permit counter serves walk-ins and scheduled appointments.",
            "Would separate check-in for appointments help the permit counter, or add another step?",
            "Would you trial the new entry process on a walk-in day before setting the layout?",
            "What would council want to know about wait times before approving the next phase?",
        ),
        Project(
            "Civic Pavilion",
            "meeting room entry",
            "Public meetings continue after the service desks close.",
            "Can meeting attendees reach their room without reopening the service desks?",
            "Who should set evening access hours when two departments share the space?",
            "Would separate pricing for evening access help with the council review?",
        ),
        Project(
            "Field Office",
            "contractor badges",
            "Contractors check in for work orders at the field office.",
            "Would temporary badges tied to a work order simplify check-in for contractors?",
            "Would Public Works or the front desk own the return of temporary badges?",
            "Which would matter more in a pilot review: shorter check-in or fewer unreturned badges?",
        ),
    ),
    "Faith community": (
        Project(
            "Parish Hall",
            "event check-in",
            "Volunteers welcome guests at community suppers.",
            "Would a staffed welcome table work better for supper guests than a self-service check-in?",
            "What would volunteers need to learn before trying a new check-in process at a supper?",
            "How would you judge whether the change still feels welcoming to first-time guests?",
        ),
        Project(
            "Gathering House",
            "shared room access",
            "Community partners book rooms outside regular office hours.",
            "Would giving each partner a time-limited entry pass cut down on key handoffs?",
            "Who would adjust a partner’s access when a room booking changes?",
            "Would a pilot with one partner give you enough information to decide on broader use?",
        ),
        Project(
            "Welcome Center",
            "volunteer entry",
            "The project brief calls for volunteer check-in during weekend programs.",
            "Would volunteers benefit more from reusable badges or a staffed sign-in?",
            "Could a weekend coordinator handle badge changes, or would that fall to the office?",
            "What feedback would you want from volunteers before changing weekend entry?",
        ),
    ),
    "Nonprofit": (
        Project(
            "Resource Center",
            "intake desk check-in",
            "Staff handle scheduled intake appointments alongside drop-in visits.",
            "Would one check-in line work for both groups, or do appointments need a separate path?",
            "Who would train intake staff if the check-in process changes?",
            "Would a short pilot help you see whether the change improves access for drop-in visitors?",
        ),
        Project(
            "Youth Center",
            "program pickup",
            "The grant describes sign-out at the end of youth programs.",
            "Would staff want pickup authorization at the entry desk or in the program room?",
            "Which team would maintain the pickup list across different programs?",
            "What would families need to see before you adopt a new sign-out process?",
        ),
        Project(
            "Volunteer Hub",
            "shift check-in",
            "Volunteer teams arrive in groups at shift change.",
            "Could volunteers check in as a team, or do you need an individual arrival record?",
            "Would a single shift be a useful first test of the new check-in process?",
            "Which result would justify expanding beyond the first volunteer shift?",
        ),
    ),
    "Library": (
        Project(
            "Branch Library",
            "staff-room access",
            "Branch staff share workrooms with visiting library teams.",
            "Should visiting staff use their home-branch badge to enter the workroom?",
            "Would one access policy fit every branch, or should each manager set workroom hours?",
            "What would make a branch trial worth rolling out across the library district?",
        ),
        Project(
            "Reading Room",
            "evening room access",
            "Book clubs use the meeting room after the circulation desk closes.",
            "Could a room reservation also give a club host entry for just that evening?",
            "Who would handle a last-minute room change once the circulation desk closes?",
            "Would opening the meeting room independently be a useful measure of success?",
        ),
        Project(
            "Learning Library",
            "shared service desk",
            "The project covers staff access during rotating desk assignments.",
            "Would a badge follow the librarian’s assignment or the service desk they cover?",
            "Would you test the change with rotating staff before updating the branch policy?",
            "What evidence would you want before funding the same change at other desks?",
        ),
    ),
    "County": (
        Project(
            "Services Annex",
            "appointment check-in",
            "Several county programs share a public reception desk.",
            "Could one check-in direct visitors to the right program without a second sign-in?",
            "Which program should test shared check-in first?",
            "Would a joint pilot give the county enough information to budget for other sites?",
        ),
        Project(
            "Records Center",
            "research room entry",
            "The public research room has a separate appointment schedule.",
            "Would linking visitor entry to the research appointment help the records team?",
            "Who would handle same-day appointment changes once a pass has been issued?",
            "What would you need in the pilot results before funding permanent changes?",
        ),
        Project(
            "Field Services Hub",
            "field-team entry",
            "Mobile county teams return to the building at different times.",
            "Should field staff keep the same entry permissions when their assigned shift changes?",
            "Would one department be a practical place to test shift-based access?",
            "Would a one-department estimate help you compare a pilot with a countywide rollout?",
        ),
    ),
}

SITE_NAMES = (
    "Juniper",
    "Orchard",
    "Laurel",
    "Summit",
    "Riverstone",
    "Maple",
    "Cedar",
    "Grove",
    "Meadow",
    "Linden",
    "Aspen",
    "Willow",
    "Alder",
    "Birch",
    "Hazel",
    "Sycamore",
)
MILESTONES = (
    "the first design review",
    "the budget workshop",
    "the scope review",
    "the planning meeting",
    "the pilot review",
    "the next project briefing",
)


def choices(award_id: str) -> bytes:
    """Stable independent choices keep site, scope, timing and phrasing reproducible."""
    return hashlib.sha256(award_id.encode()).digest()


def fixture_brief(award: sqlite3.Row) -> dict:
    """Create one clearly fictional exhibit as part of the provider record, before research."""
    seed = choices(award["id"])
    option = seed[0] % len(PROJECTS[award["sector"]])
    item = PROJECTS[award["sector"]][option]
    review = date.fromisoformat(award["published"]) + timedelta(days=35 + seed[7] % 42)
    while review.weekday() >= 5:
        review += timedelta(days=1)
    other = SITE_NAMES[
        (seed[1] + 1 + seed[8] % (len(SITE_NAMES) - 1)) % len(SITE_NAMES)
    ]
    return {
        "comparison_site": f"{other} {item.site_type}" if seed[9] % 3 == 0 else "",
        "site": f"{SITE_NAMES[seed[1] % len(SITE_NAMES)]} {item.site_type}",
        "work": item.work,
        "context": item.fact,
        "milestone": f"{MILESTONES[seed[2] % len(MILESTONES)]} on {review:%B} {review.day}",
    }


def write_wave(
    award: sqlite3.Row, proof: dict, contacts: list[dict], index: int
) -> tuple[str, str]:
    """Ask about a documented site's operating decision, followed by planning and approval."""
    project = next(
        (p for p in PROJECTS.get(award["sector"], ()) if p.work == proof.get("work")),
        None,
    )
    if (
        not project
        or project.fact != proof.get("context")
        or not proof.get("site")
        or not proof.get("milestone")
    ):
        raise ValueError("Incomplete project evidence for a rehearsal draft.")
    seed = choices(award["id"])
    site, work, milestone = proof["site"], proof["work"], proof["milestone"]
    first = contacts[index]["name"].split()[0]
    number, entity, amount = award["id"], award["entity"], f"${award['amount']:,}"
    original = contacts[0]["name"].split()[0]
    if index == 0:
        lead = (
            f"I saw {site} in {entity}’s {amount} award. {project.fact}",
            f"{project.fact} I saw that detail in {entity}’s plan for {site}.",
            f"Your {work} project at {site} caught my eye. {project.fact}",
            f"I came across {site} while reading {entity}’s {work} proposal. {project.fact}",
            f"{site} is listed in the {amount} {award['program']} award for {entity}. {project.fact}",
        )[seed[3] % 5]
        if award["applicant"] == contacts[0]["name"] and seed[4] % 2:
            lead = f"The award names you as the contact for {work} at {site}. {project.fact}"
        question = project.operator
        subject = f"{site} · {work}"
    elif index == 1:
        lead = (
            f"I’m copying {original} on the {work} project at {site}.",
            f"How you phase {work} at {site} may matter for {milestone}. I’ve copied {original}.",
            f"I’ve copied {original} because this is about the {work} plan for {site}.",
            f"I’m including {original} as you look at {work} for {site} under award {number}.",
        )[seed[5] % 4]
        question = project.lead
        subject = f"{site} · planning for {work}"
    else:
        names = f"{original} and {contacts[1]['name'].split()[0]}"
        lead = (
            f"{entity}’s {amount} award lists {work} at {site} for {milestone}. I’ve copied {names}.",
            f"The {site} project is up for {milestone}. {names} are copied so you have the same context.",
            f"I’ve copied {names} about {entity}’s {amount} award and the proposed work at {site}.",
            f"I have one question about {site} before {milestone}. I’ve copied {names}.",
        )[seed[6] % 4]
        question = project.executive
        subject = f"{site} · {milestone.removeprefix('the ')}"
    peer = proof.get("comparison_site")
    if peer and index == 0:
        lead = (
            f"The {number} proposal pairs {site} and {peer} for {work}. {project.fact}"
        )
        question = (
            f"Would you try the same approach at both sites, or does {site} need a different setup?"
            if seed[10] % 2
            else project.operator
        )
    elif peer and index == 1:
        lead = f"I’ve copied {original} about the proposed {work} trial at {site} and {peer}."
        question = (
            f"Would comparing the two sites help at {milestone}, or should you start with just one?"
            if seed[11] % 2
            else project.lead
        )
    elif peer and index == 2 and seed[12] % 2:
        question = f"Would you want results from both {site} and {peer} before approving the next phase?"
    sender = award["sender"].split("@")[0].title()
    return (
        f"{subject} | {number}",
        f"Hi {first},\n\n{lead}\n\n{question}\n\n{sender}\nMonarch Connected",
    )
