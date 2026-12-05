"""Shared application rules used by the browser and the discovery worker."""
import json
import re
from datetime import date, datetime
from pathlib import Path
from urllib.parse import urlsplit

from .ai import draft_application, extract_job_requirements
from .db import database

TRACKER_STATUSES = ("Applied", "Waiting", "Interview", "Offer", "Rejected", "Hired", "Withdrawn")
PACKAGE_FIELDS = (
    "cv", "letter", "extra_title", "extra_document", "answers", "portal_url",
    "recipient", "subject", "email_body",
)
SETTINGS_DEFAULTS = dict(name="", contact="", summary="", search_terms="", location="")
SUPPORTED_CHANNELS = ("Email", "Portal", "Other")


class WorkflowError(ValueError):
    """A problem the user can correct from the workspace."""


def profile(connection):
    # Settings are optional and live in a single row. Facts can exist before settings.
    row = connection.execute("SELECT * FROM candidate_settings WHERE id = 1").fetchone()
    facts = [
        dict(fact) for fact in connection.execute(
            "SELECT id, category, statement FROM facts ORDER BY id"
        )
    ]
    return dict(row) if row else SETTINGS_DEFAULTS.copy(), facts


def job_details(connection, job_id):
    return connection.execute(
        """SELECT jobs.*, job_requirements.deadline, job_requirements.required_documents,
                  job_requirements.submission_instructions
           FROM jobs LEFT JOIN job_requirements ON job_requirements.job_id = jobs.id
           WHERE jobs.id = ?""",
        (job_id,),
    ).fetchone()


def web_url(value):
    # Validate links separately from escaping HTML. An escaped javascript: URL is still unsafe.
    try:
        parts = urlsplit(value or "")
        if parts.scheme in {"http", "https"} and parts.hostname and not parts.username and not parts.password:
            return value
    except ValueError:
        pass
    return ""


def deadline_date(text):
    """Recognize unambiguous date spellings and keep everything else for human review."""
    formats = (
        (r"\b\d{4}-\d{2}-\d{2}\b", ("%Y-%m-%d",)),
        (r"\b\d{1,2}\.\d{1,2}\.\d{4}\b", ("%d.%m.%Y",)),
        (r"\b\d{1,2} [A-Za-z]+ \d{4}\b", ("%d %B %Y", "%d %b %Y")),
        (r"\b[A-Za-z]+ \d{1,2},? \d{4}\b", ("%B %d %Y", "%b %d %Y")),
    )
    dates = set()
    for pattern, date_formats in formats:
        for match in re.findall(pattern, " ".join((text or "").split())):
            for date_format in date_formats:
                try:
                    dates.add(datetime.strptime(match.replace(",", ""), date_format).date())
                except ValueError:
                    continue
    return next(iter(dates)) if len(dates) == 1 else None


def build_package(path: Path, model: str, job_id: int):
    with database(path) as connection:
        row = job_details(connection, job_id)
        if row is None:
            raise WorkflowError("Job posting not found.")
        settings, facts = profile(connection)
    if not facts:
        raise WorkflowError("Add at least one approved profile fact in the document vault.")
    if not model:
        raise WorkflowError("Start the app with JOB_ASSISTANT_MODEL set.")

    job = dict(row)
    if job["deadline"] is None:
        # Store AI requirements only when no review exists. A human edit that
        # arrives during extraction wins the insert race.
        requirements = extract_job_requirements(model, job["description"])
        with database(path) as connection:
            connection.execute(
                """INSERT INTO job_requirements
                   (job_id, deadline, required_documents, submission_instructions)
                   VALUES (?, ?, ?, ?) ON CONFLICT(job_id) DO NOTHING""",
                (job_id, requirements.deadline or "", "\n".join(requirements.required_documents),
                 "\n".join(requirements.submission_instructions)),
            )
            job = dict(job_details(connection, job_id))
    result = draft_application(model, job, facts)
    facts_by_id = {fact["id"]: fact for fact in facts}

    # The model selects facts by ID. The CV uses the approved wording from SQLite.
    sections = {}
    for fact_id in dict.fromkeys(result.cv_fact_ids):
        fact = facts_by_id[fact_id]
        sections.setdefault(fact["category"], []).append(fact["statement"])
    name = settings["name"] or "[Your name]"
    cv = [name, settings["contact"] or "[Your contact details]"]
    for category, statements in sections.items():
        cv.extend(("", category, *("- " + statement for statement in statements)))
    letter = result.cover_letter.replace("[Your name]", name)
    letter_facts = [facts_by_id[item]["statement"] for item in dict.fromkeys(result.cover_letter_fact_ids)]
    instructions = job["submission_instructions"] or ""
    # Prefer the employer's extracted instructions. The posting is a fallback for routing hints.
    routing = instructions or job["description"]
    emails = list(dict.fromkeys(re.findall(r"(?<![\w.+-])[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}", instructions)))
    links = re.findall(r"https?://[^\s<>]+", routing)
    portal = web_url(links[0].rstrip(".,);")) if instructions and links else web_url(job["source_url"])
    return {
        "cv": "\n".join(cv), "letter": letter,
        "extra_title": result.extra_title, "extra_document": result.extra_document,
        "answers": result.portal_answers or "\n".join(
            [f"Name: {name}", f"Contact: {settings['contact']}", "", "Relevant experience:", *letter_facts]
        ),
        "portal_url": portal, "recipient": emails[0] if len(emails) == 1 else "",
        "subject": f"Application for {job['title']}",
        "email_body": (
            f"Dear {job['organization']} hiring team,\n\n"
            f"Please find my application for the {job['title']} position attached. "
            f"Thank you for considering my application.\n\nBest regards,\n{name}"
        ),
        "attachments": [], "letter_facts": letter_facts,
    }


def save_new_package(connection, job_id, package):
    # An automatic run or a repeated click can arrive late. Preserve the existing review.
    connection.execute(
        "INSERT INTO applications (job_id, package) VALUES (?, ?) ON CONFLICT(job_id) DO NOTHING",
        (job_id, json.dumps(package, ensure_ascii=False)),
    )


def inbox_items(connection):
    rows = connection.execute(
        """SELECT jobs.id, jobs.title, jobs.organization, job_requirements.deadline,
                  applications.saved_at
           FROM applications JOIN jobs ON jobs.id = applications.job_id
           LEFT JOIN job_requirements ON job_requirements.job_id = jobs.id
           WHERE applications.state IN ('review', 'approved')"""
    )
    items = [dict(row) for row in rows]
    for item in items:
        item["due"] = deadline_date(item["deadline"])
        item["expired"] = bool(item["due"] and item["due"] < date.today())
    # Known upcoming deadlines come first. Unknown and past dates remain visible.
    return sorted(items, key=lambda item: (
        item["expired"], item["due"] is None, item["due"] or date.max, item["id"],
    ))
