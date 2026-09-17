"""
Admin routes for managing Official Gazette PDFs: upload, replace, delete,
download, and list what's currently in the database.

Gated by admin_required (see auth.py) -- a plain logged-in user gets a 403.
To make your own account an admin, open MongoDB Atlas -> Browse Collections
-> <your db> -> users -> find your user document -> edit it and add:
    "is_admin": true
then log out and back in (is_admin is only loaded into the session at
login time).
"""
import io
import logging

from flask import Blueprint, render_template, request, redirect, url_for, send_file, flash

import gazette
import firms
import auth_email
from auth import admin_required

logger = logging.getLogger("itegeko.admin")

admin_bp = Blueprint("admin", __name__, url_prefix="/admin")


@admin_bp.route("/documents", methods=["GET"])
@admin_required
def list_documents():
    docs = gazette.list_documents()
    return render_template("admin_documents.html", docs=docs)


@admin_bp.route("/documents/upload", methods=["POST"])
@admin_required
def upload_document():
    title = (request.form.get("title") or "").strip()
    act_number = (request.form.get("act_number") or "").strip()
    category = (request.form.get("category") or "").strip()
    language = (request.form.get("language") or "").strip()
    tags_raw = (request.form.get("tags") or "").strip()
    tags = [t.strip() for t in tags_raw.split(",") if t.strip()]
    mode = request.form.get("mode", "create")  # "create" or "update"

    file = request.files.get("pdf_file")
    if not title or not file or file.filename == "":
        flash("Title and a PDF file are required.", "error")
        return redirect(url_for("admin.list_documents"))

    file_bytes = file.read()

    try:
        if mode == "update":
            gazette.update_pdf(title, file_bytes, file.filename, act_number, category, tags, language)
            flash(f"Updated '{title}'.", "success")
        else:
            gazette.store_pdf(file_bytes, file.filename, title, act_number, category, tags, language)
            flash(f"Added '{title}'.", "success")
    except ValueError as e:
        logger.warning("Gazette upload rejected: %s", e)
        flash(str(e), "error")
    except Exception:
        logger.exception("Gazette upload failed")
        flash("Upload failed -- check the server logs for details.", "error")

    return redirect(url_for("admin.list_documents"))


@admin_bp.route("/documents/delete", methods=["POST"])
@admin_required
def delete_document():
    title = request.form.get("title", "")
    if title:
        gazette.delete_document(title)
    return redirect(url_for("admin.list_documents"))


@admin_bp.route("/documents/download/<file_id>", methods=["GET"])
@admin_required
def download_document(file_id):
    from bson import ObjectId
    from bson.errors import InvalidId
    try:
        object_id = ObjectId(file_id)
    except InvalidId:
        return "File not found", 404
    grid_out = gazette.get_pdf_file(object_id)
    if grid_out is None:
        return "File not found", 404
    return send_file(
        io.BytesIO(grid_out.read()),
        mimetype="application/pdf",
        as_attachment=True,
        download_name=grid_out.filename or "document.pdf",
    )


# ---------------------------------------------------------------------------
# Law firm / lawyer directory -- shown publicly at /lawyers. Admin can add
# and remove entries; there's no public submission path.
# ---------------------------------------------------------------------------

@admin_bp.route("/firms", methods=["GET"])
@admin_required
def list_firms():
    return render_template("admin_firms.html", firms_list=firms.list_firms())


@admin_bp.route("/firms/add", methods=["POST"])
@admin_required
def add_firm():
    try:
        firms.add_firm(
            name=request.form.get("name"),
            phone=request.form.get("phone"),
            address=request.form.get("address"),
            email=request.form.get("email"),
            website=request.form.get("website"),
            specialty=request.form.get("specialty"),
            description=request.form.get("description"),
        )
        flash(f"Added '{request.form.get('name')}'.", "success")
    except ValueError as e:
        flash(str(e), "error")
    except Exception:
        logger.exception("Adding a firm failed")
        flash("Couldn't save that firm -- check the server logs for details.", "error")
    return redirect(url_for("admin.list_firms"))


@admin_bp.route("/firms/delete", methods=["POST"])
@admin_required
def delete_firm():
    firm_id = request.form.get("firm_id", "")
    if firm_id:
        firms.delete_firm(firm_id)
    return redirect(url_for("admin.list_firms"))


# ---------------------------------------------------------------------------
# Email diagnostics -- lets an admin actually see why SMTP isn't working
# instead of only finding out via server logs. Password reset/verification
# deliberately never reveal send failures to the end user (security), so
# this is the one place a real error message surfaces at all.
# ---------------------------------------------------------------------------

@admin_bp.route("/email", methods=["GET"])
@admin_required
def email_diagnostics():
    return render_template(
        "admin_email.html",
        email_configured=auth_email.is_email_configured(),
        smtp_host=auth_email.SMTP_HOST,
        smtp_port=auth_email.SMTP_PORT,
        smtp_user=auth_email.SMTP_USER,
        smtp_from=auth_email.SMTP_FROM,
    )


@admin_bp.route("/email/test", methods=["POST"])
@admin_required
def send_test_email():
    to_email = (request.form.get("to_email") or "").strip()
    ctx = dict(
        email_configured=auth_email.is_email_configured(),
        smtp_host=auth_email.SMTP_HOST,
        smtp_port=auth_email.SMTP_PORT,
        smtp_user=auth_email.SMTP_USER,
        smtp_from=auth_email.SMTP_FROM,
    )
    if not to_email:
        return render_template("admin_email.html", test_error="Enter an email address to send the test to.", **ctx)
    if not auth_email.is_email_configured():
        return render_template("admin_email.html", test_error="SMTP isn't configured (SMTP_HOST/SMTP_USER/SMTP_PASS missing).", **ctx)
    try:
        auth_email._send_email(
            to_email,
            "Itegeko SMTP test",
            "<p>If you're reading this, your SMTP configuration works.</p>",
        )
    except Exception as e:
        # Deliberately shown in full to the admin (not to end users) --
        # this is exactly the error smtplib raised, e.g. authentication
        # failure, wrong port, connection refused/timeout, etc.
        logger.exception("Test email failed")
        return render_template("admin_email.html", test_error=f"{type(e).__name__}: {e}", **ctx)
    return render_template("admin_email.html", test_success=f"Test email sent to {to_email}. Check its inbox (and spam folder).", **ctx)
