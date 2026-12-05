"""Browser workflows for search, review, export and tracking."""
import json
import re
import smtplib
from threading import Lock
from urllib.parse import quote

import httpx
from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import RedirectResponse, Response

from .ai import suggest_search_profile
from .db import database
from .delivery import bundle, email_message, make_pdf, package_files, send_email, smtp_sender
from .discovery import FEEDS, SOURCE_KINDS
from .workflow import (
    PACKAGE_FIELDS, SUPPORTED_CHANNELS, TRACKER_STATUSES, WorkflowError, build_package,
    inbox_items, job_details, profile, save_new_package, web_url,
)


def workspace_router(path, model, templates, discovery, schedule_minutes):
    router = APIRouter()
    dispatch_lock = Lock()

    def redirect(request, name, **parameters):
        return RedirectResponse(str(request.url_for(name, **parameters)), status_code=303)

    def download(body, media, filename):
        return Response(body, media_type=media, headers={
            "Content-Disposition": f"attachment; filename*=UTF-8''{quote(filename, safe='')}"
        })

    def load_application(connection, job_id):
        job = job_details(connection, job_id)
        row = connection.execute("SELECT * FROM applications WHERE job_id = ?", (job_id,)).fetchone()
        if job is None or row is None:
            raise HTTPException(404, "Prepare an application package from Job postings first.")
        package = json.loads(row["package"])
        if row["state"] == "submitted":
            snapshot = connection.execute("SELECT package FROM submissions WHERE job_id = ?", (job_id,)).fetchone()
            if snapshot:
                package = json.loads(snapshot["package"])
                job = package.get("submitted_requirements", job)
        return job, row, package

    def render_application(request, job_id, *, error="", status=200):
        with database(path) as connection:
            job, row, package = load_application(connection, job_id)
            documents = connection.execute("SELECT id, name, category FROM documents ORDER BY id DESC").fetchall()
        return templates.TemplateResponse(request, "application_draft.html", {
            "job": job, "application": row, "package": package, "documents": documents,
            "smtp_available": bool(smtp_sender()), "error": error, "safe_portal": web_url(package["portal_url"]),
        }, status_code=status)

    def render_discovery(request, *, settings=None, error="", notice="", status=200):
        with database(path) as connection:
            saved, _ = profile(connection)
            sources = [dict(row) for row in connection.execute("SELECT * FROM search_sources ORDER BY id")]
            runs = connection.execute("SELECT * FROM search_runs ORDER BY id DESC LIMIT 6").fetchall()
        for source in sources:
            source["link"] = web_url(source["board"]) if source["kind"] not in FEEDS else ""
        return templates.TemplateResponse(request, "discovery.html", {
            "settings": settings if settings is not None else saved, "sources": sources,
            "kinds": SOURCE_KINDS, "runs": runs, "running": discovery.lock.locked(),
            "interval": schedule_minutes, "error": error, "notice": notice, "model": model,
        }, status_code=status)

    @router.get("/discovery")
    def discovery_page(request: Request):
        return render_discovery(request)

    @router.post("/discovery/profile")
    def save_search_profile(
        request: Request, name: str = Form(""), contact: str = Form(""), summary: str = Form(""),
        search_terms: str = Form(""), location: str = Form(""),
    ):
        with database(path) as connection:
            connection.execute(
                """INSERT INTO candidate_settings VALUES (1, ?, ?, ?, ?, ?)
                   ON CONFLICT(id) DO UPDATE SET name = excluded.name, contact = excluded.contact,
                   summary = excluded.summary, search_terms = excluded.search_terms, location = excluded.location""",
                (name.strip(), contact.strip(), summary.strip(), search_terms.strip(), location.strip()),
            )
        return redirect(request, "discovery_page")

    @router.post("/discovery/suggest")
    def suggest_profile(request: Request):
        with database(path) as connection:
            settings, facts = profile(connection)
        if not facts or not model:
            return render_discovery(request, error="Add approved profile facts and start Ollama first.", status=400)
        try:
            suggestion = suggest_search_profile(model, facts)
        except (httpx.HTTPError, ValueError, KeyError, TypeError):
            return render_discovery(request, error="Could not summarize the profile. Check Ollama and try again.", status=503)
        settings.update(summary=suggestion.summary, search_terms="\n".join(suggestion.terms))
        return render_discovery(request, settings=settings, notice="Review the suggestions and save your search profile.")

    @router.post("/discovery/sources")
    def add_source(request: Request, kind: str = Form(), organization: str = Form(), board: str = Form()):
        board, organization = board.strip(), organization.strip()
        # The source type controls whether a slug or a manual search link is accepted.
        valid_board = re.fullmatch(r"[a-zA-Z0-9._-]{1,100}", board) if kind in FEEDS else web_url(board)
        if kind not in SOURCE_KINDS or not valid_board or not organization:
            return render_discovery(request, error="Enter a source name and a valid board slug or search URL.", status=400)
        with database(path) as connection:
            connection.execute(
                """INSERT INTO search_sources (kind, organization, board) VALUES (?, ?, ?)
                   ON CONFLICT(kind, board) DO UPDATE SET organization = excluded.organization, enabled = 1""",
                (kind, organization, board),
            )
        return redirect(request, "discovery_page")

    @router.post("/discovery/sources/{source_id}/toggle")
    def toggle_source(request: Request, source_id: int):
        with database(path) as connection:
            connection.execute("UPDATE search_sources SET enabled = 1 - enabled WHERE id = ?", (source_id,))
        return redirect(request, "discovery_page")

    @router.post("/discovery/run")
    def run_discovery(request: Request):
        discovery.start()
        return redirect(request, "discovery_page")

    @router.get("/inbox")
    def review_inbox(request: Request):
        with database(path) as connection:
            items = inbox_items(connection)
            delivery_checks = connection.execute(
                """SELECT jobs.id, jobs.title, jobs.organization
                   FROM applications JOIN jobs ON jobs.id = applications.job_id
                   WHERE applications.state IN ('sending', 'send_unknown')"""
            ).fetchall()
        return templates.TemplateResponse(request, "inbox.html", {"items": items, "delivery_checks": delivery_checks})

    @router.post("/jobs/{job_id}/draft")
    def draft_job_application(request: Request, job_id: int):
        with database(path) as connection:
            already_prepared = connection.execute("SELECT 1 FROM applications WHERE job_id = ?", (job_id,)).fetchone()
        if already_prepared:
            return redirect(request, "application_page", job_id=job_id)
        try:
            package = build_package(path, model, job_id)
        except WorkflowError as error:
            return templates.TemplateResponse(request, "workspace_error.html", {"error": str(error)}, status_code=400)
        except (httpx.HTTPError, ValueError, KeyError, TypeError):
            return templates.TemplateResponse(
                request, "workspace_error.html", {"error": "Could not draft this application. Check the local model and try again."},
                status_code=503,
            )
        with database(path) as connection:
            save_new_package(connection, job_id, package)
        return redirect(request, "application_page", job_id=job_id)

    @router.get("/jobs/{job_id}/application")
    def application_page(request: Request, job_id: int):
        return render_application(request, job_id)

    @router.post("/jobs/{job_id}/application")
    async def save_application(request: Request, job_id: int):
        form = await request.form()
        with database(path) as connection:
            _, row, package = load_application(connection, job_id)
            if any(not isinstance(form.get(field), str) for field in PACKAGE_FIELDS):
                return render_application(request, job_id, error="Some form fields are missing. Reopen the package and try again.", status=400)
            changes = {field: form[field].strip() for field in PACKAGE_FIELDS}
            raw_attachments = form.getlist("attachments")
            if any(not isinstance(value, str) or not value.isascii() or not value.isdigit() or len(value) > 18 for value in raw_attachments):
                return render_application(request, job_id, error="Choose valid document attachments.", status=400)
            allowed = {item["id"] for item in connection.execute("SELECT id FROM documents")}
            attachments = list(dict.fromkeys(int(item) for item in raw_attachments))
            if not set(attachments).issubset(allowed):
                return render_application(request, job_id, error="Choose attachments from your document vault.", status=400)
            if ((changes["portal_url"] and not web_url(changes["portal_url"]))
                or bool(changes["extra_title"]) != bool(changes["extra_document"])):
                return render_application(request, job_id, error="Use an HTTP(S) portal link, and give any extra document both a title and text.", status=400)
            package.update(changes, attachments=attachments)
            # Revision protects edits from a stale browser tab. Changing any saved content
            # returns the package to review so the prior approval cannot authorize it.
            updated = connection.execute(
                """UPDATE applications SET package = ?, revision = revision + 1,
                   state = 'review', saved_at = CURRENT_TIMESTAMP
                   WHERE job_id = ? AND revision = ? AND state IN ('review', 'approved')""",
                (json.dumps(package, ensure_ascii=False), job_id, form.get("revision")),
            ).rowcount
        if not updated:
            return render_application(request, job_id, error="The package changed. Review the current version before editing.", status=409)
        return redirect(request, "application_page", job_id=job_id)

    @router.post("/jobs/{job_id}/approve")
    def approve_application(request: Request, job_id: int, revision: int = Form(), checked: bool = Form(False)):
        with database(path) as connection:
            _, _, package = load_application(connection, job_id)
            if not checked or not package["cv"] or not package["letter"]:
                return render_application(request, job_id, error="Save the CV and letter, then confirm that you reviewed the package.", status=400)
            updated = connection.execute(
                "UPDATE applications SET state = 'approved' WHERE job_id = ? AND revision = ? AND state = 'review'",
                (job_id, revision),
            ).rowcount
        if not updated:
            return render_application(request, job_id, error="This revision is no longer waiting for approval.", status=409)
        return redirect(request, "application_page", job_id=job_id)

    @router.get("/jobs/{job_id}/export/{asset}")
    def export_application(job_id: int, asset: str):
        with database(path) as connection:
            job, row, package = load_application(connection, job_id)
            texts = {
                "cv": ("Curriculum vitae", package["cv"], "CV.pdf"),
                "letter": ("Cover letter", package["letter"], "Cover-letter.pdf"),
                "extra": (package["extra_title"], package["extra_document"], "Additional-statement.pdf"),
            }
            if asset in texts and texts[asset][1]:
                title, content, filename = texts[asset]
                return download(make_pdf(title, content), "application/pdf", filename)
            if row["state"] not in {"approved", "submitted"}:
                raise HTTPException(409, "Approve the saved package before exporting a submission bundle.")
            files = list(package_files(connection, package))
            if asset == "bundle":
                return download(bundle(files, package, job), "application/zip", "Application-package.zip")
            if asset == "email":
                try:
                    message = email_message(package, files, smtp_sender())
                except WorkflowError as error:
                    raise HTTPException(400, str(error)) from error
                return download(message.as_bytes(), "message/rfc822", "Application.eml")
        raise HTTPException(404, "Application file not found.")

    def record_submission(connection, job_id, package, channel):
        # The snapshot is inserted in the same transaction that freezes the draft and
        # adds its first timeline entry. Tracker edits do not change submitted content.
        job = job_details(connection, job_id)
        snapshot = {
            **package,
            "submitted_requirements": {
                field: job[field] for field in (
                    "id", "title", "organization", "deadline", "required_documents", "submission_instructions",
                )
            },
        }
        connection.execute(
            "INSERT INTO submissions (job_id, package, channel, status) VALUES (?, ?, ?, 'Applied')",
            (job_id, json.dumps(snapshot, ensure_ascii=False), channel),
        )
        connection.execute("INSERT INTO tracker_events (job_id, status) VALUES (?, 'Applied')", (job_id,))
        connection.execute("UPDATE applications SET state = 'submitted' WHERE job_id = ?", (job_id,))

    @router.post("/jobs/{job_id}/submitted")
    def mark_submitted(request: Request, job_id: int, revision: int = Form(), channel: str = Form()):
        if channel not in SUPPORTED_CHANNELS:
            return render_application(request, job_id, error="Choose the submission method.", status=400)
        if not dispatch_lock.acquire(blocking=False):
            return render_application(request, job_id, error="An email send is still in progress.", status=409)
        try:
            with database(path) as connection:
                connection.execute("BEGIN IMMEDIATE")
                _, row, package = load_application(connection, job_id)
                if row["revision"] != revision or row["state"] not in {"approved", "send_unknown", "sending"}:
                    return render_application(request, job_id, error="Approve the current revision before recording submission.", status=409)
                if row["state"] in {"sending", "send_unknown"}:
                    channel = "Email"
                record_submission(connection, job_id, package, channel)
        finally:
            dispatch_lock.release()
        return redirect(request, "tracker_page")

    @router.post("/jobs/{job_id}/email/send")
    def send_application_email(request: Request, job_id: int, revision: int = Form()):
        sender = smtp_sender()
        if not sender:
            return render_application(request, job_id, error="SMTP is unavailable. Download the email draft to send it yourself.", status=400)
        if not dispatch_lock.acquire(blocking=False):
            return render_application(request, job_id, error="An email send is already in progress.", status=409)
        try:
            with database(path) as connection:
                job, row, package = load_application(connection, job_id)
                if row["state"] != "approved" or row["revision"] != revision:
                    return render_application(request, job_id, error="Approve the current revision before sending email.", status=409)
                try:
                    message = email_message(package, list(package_files(connection, package)), sender)
                except WorkflowError as error:
                    return render_application(request, job_id, error=str(error), status=400)
                claimed = connection.execute(
                    "UPDATE applications SET state = 'sending' WHERE job_id = ? AND revision = ? AND state = 'approved'",
                    (job_id, revision),
                ).rowcount
            if not claimed:
                return render_application(request, job_id, error="This package changed before it could be sent.", status=409)

            # SMTP happens outside SQLite. Any unresolved outcome requires a human check.
            # A second click cannot claim a package while it is sending or after submission.
            try:
                send_email(message)
            except (OSError, smtplib.SMTPException, ValueError):
                with database(path) as connection:
                    connection.execute("UPDATE applications SET state = 'send_unknown' WHERE job_id = ?", (job_id,))
                return render_application(request, job_id, error="Check your mail account for the outcome before sending again.", status=503)
            with database(path) as connection:
                record_submission(connection, job_id, package, "Email")
        finally:
            dispatch_lock.release()
        return redirect(request, "tracker_page")

    @router.post("/jobs/{job_id}/email/reset")
    def reset_send(request: Request, job_id: int, confirmed: bool = Form(False)):
        if not confirmed or not dispatch_lock.acquire(blocking=False):
            return render_application(request, job_id, error="Confirm that the earlier email did not go out after checking your mail account.", status=409)
        try:
            with database(path) as connection:
                connection.execute(
                    "UPDATE applications SET state = 'review', revision = revision + 1 WHERE job_id = ? AND state IN ('sending', 'send_unknown')",
                    (job_id,),
                )
        finally:
            dispatch_lock.release()
        return redirect(request, "application_page", job_id=job_id)

    @router.get("/tracker")
    def tracker_page(request: Request):
        with database(path) as connection:
            rows = connection.execute(
                """SELECT submissions.*, jobs.title, jobs.organization
                   FROM submissions JOIN jobs ON jobs.id = submissions.job_id
                   ORDER BY submitted_at DESC, job_id DESC"""
            ).fetchall()
            history = {}
            for entry in connection.execute("SELECT * FROM tracker_events ORDER BY id DESC"):
                history.setdefault(entry["job_id"], []).append(entry)
        return templates.TemplateResponse(request, "tracker.html", {
            "items": rows, "statuses": TRACKER_STATUSES, "history": history,
        })

    @router.post("/tracker/{job_id}")
    def update_tracker(request: Request, job_id: int, status: str = Form(), notes: str = Form("")):
        if status not in TRACKER_STATUSES:
            raise HTTPException(400, "Choose a tracker status.")
        with database(path) as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute("SELECT status FROM submissions WHERE job_id = ?", (job_id,)).fetchone()
            if row is None:
                raise HTTPException(404, "Tracked application not found.")
            connection.execute("UPDATE submissions SET status = ?, notes = ? WHERE job_id = ?", (status, notes.strip(), job_id))
            if row["status"] != status:
                connection.execute("INSERT INTO tracker_events (job_id, status) VALUES (?, ?)", (job_id, status))
        return redirect(request, "tracker_page")

    return router
