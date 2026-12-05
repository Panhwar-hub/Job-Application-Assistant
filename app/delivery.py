"""Render local application files and deliver a reviewed email when configured."""
import mimetypes
import os
import re
import smtplib
import ssl
from email.message import EmailMessage
from email.policy import SMTP
from email.utils import formatdate, make_msgid
from functools import lru_cache
from io import BytesIO
from pathlib import Path
from xml.sax.saxutils import escape
from zipfile import ZIP_DEFLATED, ZipFile

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer

from .workflow import WorkflowError

EMAIL_PATTERN = re.compile(r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")


def safe_filename(value):
    name = re.sub(r"[^\w.-]+", "-", value, flags=re.UNICODE).strip(".-")
    return name[:120] or "application"


@lru_cache(maxsize=1)
def document_font():
    # Embed a local Unicode font so the PDF preserves accents and searchable text.
    for font_path in (
        Path("/System/Library/Fonts/Supplemental/Arial.ttf"),
        Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"),
        Path("/Library/Fonts/Arial.ttf"),
    ):
        if font_path.is_file():
            pdfmetrics.registerFont(TTFont("ApplicationText", str(font_path)))
            return "ApplicationText"
    return "Helvetica"


def make_pdf(title, content):
    result = BytesIO()
    font = document_font()
    heading = ParagraphStyle("Heading", fontName=font, fontSize=17, leading=24, spaceAfter=16)
    body = ParagraphStyle("Body", fontName=font, fontSize=10.5, leading=15, textColor=colors.HexColor("#242337"))
    # User and model text are plain text. Escape ReportLab's inline markup characters.
    flow = [Paragraph(escape(title), heading)]
    for line in content.splitlines():
        flow.append(Paragraph(escape(line), body) if line.strip() else Spacer(1, 8))
    SimpleDocTemplate(
        result, pagesize=A4, title=title, leftMargin=48, rightMargin=48, topMargin=46, bottomMargin=46,
    ).build(flow)
    return result.getvalue()


def package_files(connection, package):
    yield "CV.pdf", "application/pdf", make_pdf("Curriculum vitae", package["cv"])
    yield "Cover-letter.pdf", "application/pdf", make_pdf("Cover letter", package["letter"])
    if package["extra_title"] and package["extra_document"]:
        yield (
            "Additional-" + safe_filename(package["extra_title"]) + ".pdf", "application/pdf",
            make_pdf(package["extra_title"], package["extra_document"]),
        )
    for document_id in package["attachments"]:
        row = connection.execute(
            "SELECT name, content FROM documents WHERE id = ?", (document_id,),
        ).fetchone()
        if row:
            name = safe_filename(Path(row["name"].replace("\\", "/")).name)
            media = mimetypes.guess_type(name)[0] or "application/octet-stream"
            yield f"Attachment-{document_id}-{name}", media, row["content"]


def bundle(files, package, job):
    buffer = BytesIO()
    with ZipFile(buffer, "w", compression=ZIP_DEFLATED) as archive:
        for name, _, data in files:
            archive.writestr(name, data)
        archive.writestr("Portal-answers.txt", package["answers"])
        archive.writestr(
            "Submission-checklist.txt",
            f"{job['title']} — {job['organization']}\n\n"
            f"Deadline: {job['deadline'] or 'Check posting'}\n"
            f"Portal: {package['portal_url']}\n\n"
            f"Required documents\n{job['required_documents'] or 'Check posting'}\n\n"
            f"Instructions\n{job['submission_instructions'] or 'Check posting'}\n",
        )
    return buffer.getvalue()


def email_message(package, files, sender=""):
    recipient = package["recipient"]
    subject = package["subject"]
    if not EMAIL_PATTERN.fullmatch(recipient) or not subject or "\r" in subject or "\n" in subject:
        raise WorkflowError("Save a valid recipient and a single-line subject before preparing the email.")
    if not package["email_body"].strip():
        raise WorkflowError("Save an email body before preparing the email.")

    message = EmailMessage(policy=SMTP)
    message["To"] = recipient
    message["Subject"] = subject
    message["Date"] = formatdate(localtime=True)
    message["Message-ID"] = make_msgid()
    if sender:
        message["From"] = sender
    message.set_content(package["email_body"])
    for filename, media, content in files:
        maintype, subtype = media.split("/", 1)
        message.add_attachment(content, maintype=maintype, subtype=subtype, filename=filename)
    return message


def smtp_sender():
    sender = os.getenv("JOB_ASSISTANT_SMTP_FROM", "")
    return sender if os.getenv("JOB_ASSISTANT_SMTP_HOST") and EMAIL_PATTERN.fullmatch(sender) else ""


def send_email(message):
    # Credentials are read from the process environment and never saved in SQLite.
    host = os.environ["JOB_ASSISTANT_SMTP_HOST"]
    user = os.getenv("JOB_ASSISTANT_SMTP_USER", "")
    password = os.getenv("JOB_ASSISTANT_SMTP_PASSWORD", "")
    context = ssl.create_default_context()
    if os.getenv("JOB_ASSISTANT_SMTP_STARTTLS") == "1":
        port = int(os.getenv("JOB_ASSISTANT_SMTP_PORT", "587"))
        with smtplib.SMTP(host, port, timeout=25) as client:
            client.starttls(context=context)
            if user:
                client.login(user, password)
            client.send_message(message)
    else:
        port = int(os.getenv("JOB_ASSISTANT_SMTP_PORT", "465"))
        with smtplib.SMTP_SSL(host, port, timeout=25, context=context) as client:
            if user:
                client.login(user, password)
            client.send_message(message)
