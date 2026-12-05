"""Fetch documented employer feeds and prepare a bounded batch for human review."""
import re
from dataclasses import dataclass
from html import unescape
from html.parser import HTMLParser
from threading import Event, Lock, Thread
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import httpx

from .db import database
from .workflow import build_package, profile, save_new_package, web_url

SOURCE_KINDS = ("Greenhouse", "Lever", "Lever EU", "LinkedIn", "Indeed", "HiringCafe", "University / other")
FEEDS = SOURCE_KINDS[:3]
BATCH_SIZE = 4
STOP_WORDS = set("about and build data for from have into more our role the their this using with you your".split())


@dataclass(frozen=True)
class Posting:
    key: str
    title: str
    organization: str
    url: str
    description: str
    location: str


class PostingText(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts = []

    def handle_starttag(self, tag, attrs):
        if tag in {"p", "br", "li", "h2", "h3", "div"}:
            self.parts.append("\n")
        if tag == "a":
            href = web_url(dict(attrs).get("href"))
            if href:
                self.parts.extend((" ", href, " "))

    def handle_endtag(self, tag):
        if tag in {"p", "li", "h2", "h3", "div"}:
            self.parts.append("\n")

    def handle_data(self, data):
        self.parts.append(data)


def plain_text(markup):
    parser = PostingText()
    parser.feed(unescape(markup or ""))
    return "\n".join(line.strip() for line in "".join(parser.parts).splitlines() if line.strip())


def fetch_postings(source, client):
    # The board slug only fills a fixed provider URL. Manual source links are opened by the user.
    kind, board = source["kind"], source["board"]
    if kind == "Greenhouse":
        response = client.get(
            f"https://boards-api.greenhouse.io/v1/boards/{board}/jobs", params={"content": "true"},
        )
        response.raise_for_status()
        for item in response.json()["jobs"]:
            yield Posting(
                f"{kind}:{board}:{item['id']}", item["title"], source["organization"],
                item["absolute_url"], plain_text(item.get("content")), item.get("location", {}).get("name", ""),
            )
        return

    host = "api.eu.lever.co" if kind == "Lever EU" else "api.lever.co"
    response = client.get(f"https://{host}/v0/postings/{board}", params={"mode": "json"})
    response.raise_for_status()
    for item in response.json():
        yield Posting(
            f"{kind}:{board}:{item['id']}", item["text"], source["organization"],
            item.get("applyUrl") or item.get("hostedUrl", ""),
            "\n\n".join(filter(None, [
                item.get("descriptionPlain"), plain_text(item.get("additional")),
                *[part["text"] + "\n" + plain_text(part.get("content")) for part in item.get("lists", [])],
            ])),
            item.get("categories", {}).get("location", ""),
        )


def canonical_url(value):
    if not web_url(value):
        return ""
    link = urlsplit(value)
    query = urlencode(sorted(
        (key, part) for key, part in parse_qsl(link.query)
        if not key.lower().startswith("utm_") and key.lower() not in {"source", "ref"}
    ))
    return urlunsplit((link.scheme.lower(), link.netloc.lower(), link.path.rstrip("/"), query, ""))


def job_matches(posting, settings, facts):
    if settings["location"] and settings["location"].casefold() not in (
        posting.location + " " + posting.description
    ).casefold():
        return []
    terms = [term.strip().casefold() for term in re.split(r"[,\n]+", settings["search_terms"]) if term.strip()]
    if not terms:
        # Without explicit phrases, use profile vocabulary against the job title.
        words = re.findall(r"[^\W\d_]{4,}", " ".join(fact["statement"] for fact in facts).casefold())
        terms = sorted(set(words) - STOP_WORDS)
        haystack = posting.title.casefold()
    else:
        haystack = f"{posting.title} {posting.description}".casefold()
    return [term for term in terms if re.search(rf"(?<!\w){re.escape(term)}(?!\w)", haystack)]


def import_posting(connection, posting, matches, known_links):
    row = connection.execute(
        "SELECT job_id FROM imported_jobs WHERE source_key = ?", (posting.key,),
    ).fetchone()
    if row:
        return row["job_id"], False
    link = canonical_url(posting.url)
    job_id = known_links.get(link) if link else None
    created = job_id is None
    if created:
        job_id = connection.execute(
            "INSERT INTO jobs (title, organization, source_url, description) VALUES (?, ?, ?, ?)",
            (posting.title, posting.organization, web_url(posting.url), posting.description),
        ).lastrowid
    connection.execute(
        "INSERT INTO imported_jobs (source_key, job_id, matched_terms) VALUES (?, ?, ?)",
        (posting.key, job_id, ", ".join(matches)),
    )
    if link:
        known_links[link] = job_id
    return job_id, created


class Discovery:
    def __init__(self, path, model):
        self.path = path
        self.model = model
        self.lock = Lock()
        self.stop_event = Event()

    def start(self):
        # The request returns while a daemon thread runs. A lock keeps schedule and button
        # clicks from launching two searches in the same local server process.
        if self.stop_event.is_set() or not self.lock.acquire(blocking=False):
            return False
        Thread(target=self.run, name="job-discovery", daemon=True).start()
        return True

    def schedule(self, minutes):
        if minutes > 0:
            Thread(target=self.wait_and_search, args=(minutes,), daemon=True).start()

    def wait_and_search(self, minutes):
        while not self.stop_event.wait(minutes * 60):
            self.start()

    def run(self):
        report = []
        run_id = None
        try:
            with database(self.path) as connection:
                run_id = connection.execute("INSERT INTO search_runs DEFAULT VALUES").lastrowid
                sources = connection.execute(
                    "SELECT * FROM search_sources WHERE enabled = 1 ORDER BY id"
                ).fetchall()
                settings, facts = profile(connection)
            if not any(source["kind"] in FEEDS for source in sources):
                report.append("Add an enabled Greenhouse or Lever employer board to search automatically.")
            if not settings["search_terms"] and not facts:
                report.append("Add search phrases or approved profile facts first.")
                return

            imported = 0
            with httpx.Client(timeout=18, follow_redirects=False) as client:
                for source in sources:
                    if source["kind"] not in FEEDS or self.stop_event.is_set():
                        continue
                    try:
                        postings = list(fetch_postings(source, client))
                    except (httpx.HTTPError, ValueError, KeyError, TypeError) as error:
                        report.append(f"{source['organization']}: feed unavailable ({type(error).__name__}).")
                        continue
                    matches = 0
                    with database(self.path) as connection:
                        # Take the database write lock before reading keys used for deduplication.
                        connection.execute("BEGIN IMMEDIATE")
                        known_links = {
                            canonical_url(row["source_url"]): row["id"]
                            for row in connection.execute("SELECT id, source_url FROM jobs")
                            if row["source_url"]
                        }
                        for posting in postings:
                            matched_terms = job_matches(posting, settings, facts)
                            if matched_terms and posting.description:
                                _, created = import_posting(connection, posting, matched_terms, known_links)
                                matches += 1
                                imported += int(created)
                    report.append(f"{source['organization']}: checked {len(postings)}, matched {matches}.")
            report.append(f"Imported {imported} new postings.")
            if not self.model or not facts:
                report.append("Drafting needs a local model and approved profile facts.")
                return

            # An interrupted or failed draft is eligible on a later run. A saved package wins.
            with database(self.path) as connection:
                candidates = connection.execute(
                    """SELECT DISTINCT jobs.id, jobs.title
                       FROM jobs JOIN imported_jobs ON imported_jobs.job_id = jobs.id
                       LEFT JOIN applications ON applications.job_id = jobs.id
                       LEFT JOIN preparation_attempts ON preparation_attempts.job_id = jobs.id
                       WHERE applications.job_id IS NULL
                       ORDER BY preparation_attempts.attempted_at, jobs.id LIMIT ?""",
                    (BATCH_SIZE,),
                ).fetchall()
            prepared = 0
            for job in candidates:
                if self.stop_event.is_set():
                    break
                try:
                    # Untried jobs sort before failures from an earlier batch.
                    with database(self.path) as connection:
                        connection.execute(
                            """INSERT INTO preparation_attempts (job_id) VALUES (?)
                               ON CONFLICT(job_id) DO UPDATE SET attempted_at = CURRENT_TIMESTAMP""",
                            (job["id"],),
                        )
                    package = build_package(self.path, self.model, job["id"])
                    with database(self.path) as connection:
                        save_new_package(connection, job["id"], package)
                    prepared += 1
                except (httpx.HTTPError, KeyError, TypeError, ValueError) as error:
                    report.append(f"{job['title']}: needs manual preparation ({type(error).__name__}).")
            report.append(f"Prepared {prepared} packages for review.")
        except Exception as error:
            report.append(f"Search stopped ({type(error).__name__}).")
        finally:
            try:
                if run_id is not None:
                    with database(self.path) as connection:
                        connection.execute(
                            "UPDATE search_runs SET finished_at = CURRENT_TIMESTAMP, report = ? WHERE id = ?",
                            ("\n".join(report), run_id),
                        )
            finally:
                self.lock.release()
