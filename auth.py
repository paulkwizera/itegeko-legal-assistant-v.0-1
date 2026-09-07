"""
Authentication: signup, login, logout, and a login_required guard.

Passwords are never stored in plain text -- werkzeug's generate_password_hash
salts and hashes them (PBKDF2 by default). The session cookie only ever holds
the user's Mongo _id as a string; no password or password hash ever touches
the session or gets sent back to the browser.
"""
import re
import logging
import os
from datetime import datetime, timezone

from flask import Blueprint, render_template, request, redirect, url_for, session
from werkzeug.security import generate_password_hash, check_password_hash
from pymongo.errors import DuplicateKeyError
from bson import ObjectId
from bson.errors import InvalidId

import db
import auth_email
from extensions import limiter
from auth_utils import login_required, admin_required  # re-exported for auth.py / admin.py callers

logger = logging.getLogger("itegeko.auth")

auth_bp = Blueprint("auth", __name__)

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

# "Sign in with Google" -- optional. Unset means the button just doesn't
# render (same graceful-degradation pattern as SMTP/payments elsewhere).
# Only a client ID is needed (no secret): Google Identity Services returns
# a signed ID token directly to the browser, which we verify server-side.
GOOGLE_CLIENT_ID = os.environ.get("GOOGLE_CLIENT_ID")

# Options offered on the post-signup onboarding questionnaire.
ONBOARDING_ROLES = [
    "Individual with a personal legal question",
    "Business owner / entrepreneur",
    "Student or researcher",
    "Lawyer or legal professional",
    "Other",
]
ONBOARDING_AREAS = [
    "Constitutional Law",
    "Criminal Law",
    "Land & Property Law",
    "Family Law",
    "Commercial Law",
    "Labour Law",
    "Judiciary & Court Procedure",
]


def _claim_guest_history(user_id):
    """If this browser had an anonymous guest session with chat history,
    fold it into the account that just logged in or signed up."""
    guest_id = session.pop("guest_id", None)
    session.pop("guest_count", None)
    session.pop("guest_prompt_shown", None)
    if guest_id:
        db.migrate_guest_messages(guest_id, user_id)


def _log_in_user(user):
    """Populate the session for a user document that's already been
    found/created and is ready to log in -- shared by password login and
    Google sign-in so the two don't duplicate this logic."""
    user_id = str(user["_id"])
    session.permanent = True
    session["user_id"] = user_id
    session["user_name"] = user.get("name", "")
    session["user_email"] = user.get("email", "")
    session["is_admin"] = bool(user.get("is_admin", False))
    session["plan"] = user.get("plan", "free")
    session["email_verified"] = bool(user.get("email_verified", False))
    # Default True (already seen) when absent -- only new signups explicitly
    # set this False; see home() in app.py for why that matters.
    session["tutorial_seen"] = bool(user.get("tutorial_seen", True))
    _claim_guest_history(user_id)
    return user_id


@auth_bp.route("/signup", methods=["GET", "POST"])
@limiter.limit("10 per minute")
def signup():
    if request.method == "GET":
        return render_template("signup.html", google_client_id=GOOGLE_CLIENT_ID)

    name = (request.form.get("name") or "").strip()
    email = (request.form.get("email") or "").strip().lower()
    password = request.form.get("password") or ""
    terms_accepted = request.form.get("terms_accepted") == "on"
    marketing_consent = request.form.get("marketing_consent") == "on"
    training_consent = request.form.get("training_consent") == "on"

    if db.users is None:
        return render_template("signup.html", error="Accounts aren't configured yet (no database connection).", google_client_id=GOOGLE_CLIENT_ID)

    if not name or not email or not password:
        return render_template("signup.html", error="Please fill in every field.", google_client_id=GOOGLE_CLIENT_ID)
    if not EMAIL_RE.match(email):
        return render_template("signup.html", error="That doesn't look like a valid email address.", google_client_id=GOOGLE_CLIENT_ID)
    if len(password) < 8:
        return render_template("signup.html", error="Password must be at least 8 characters.", google_client_id=GOOGLE_CLIENT_ID)
    if not terms_accepted:
        return render_template("signup.html", error="Please agree to the Terms of Service and Privacy Policy to continue.", google_client_id=GOOGLE_CLIENT_ID)

    try:
        result = db.users.insert_one({
            "name": name,
            "email": email,
            "password_hash": generate_password_hash(password),
            "google_id": None,
            "is_admin": False,
            "plan": "free",
            "pro_until": None,
            "onboarding_complete": False,
            "email_verified": False,
            "tutorial_seen": False,
            "profile": {},
            "created_at": datetime.now(timezone.utc),
            "terms_accepted_at": datetime.now(timezone.utc),
            "marketing_consent": marketing_consent,
            "training_consent": training_consent,
        })
    except DuplicateKeyError:
        return render_template("signup.html", error="An account with that email already exists.", google_client_id=GOOGLE_CLIENT_ID)

    user_id = str(result.inserted_id)
    session.permanent = True
    session["user_id"] = user_id
    session["user_name"] = name
    session["user_email"] = email
    session["is_admin"] = False
    session["plan"] = "free"
    session["email_verified"] = False
    session["tutorial_seen"] = False
    _claim_guest_history(user_id)

    if auth_email.is_email_configured():
        try:
            auth_email.send_verification_email(user_id, email, name)
        except Exception:
            logger.exception("Failed to send verification email at signup")

    return redirect(url_for("auth.onboarding"))


@auth_bp.route("/login", methods=["GET", "POST"])
@limiter.limit("15 per minute")
def login():
    if request.method == "GET":
        return render_template("login.html", google_client_id=GOOGLE_CLIENT_ID)

    email = (request.form.get("email") or "").strip().lower()
    password = request.form.get("password") or ""

    if db.users is None:
        return render_template("login.html", error="Accounts aren't configured yet (no database connection).", google_client_id=GOOGLE_CLIENT_ID)

    user = db.users.find_one({"email": email})
    if user and not user.get("password_hash"):
        return render_template("login.html", error="This account signs in with Google. Use the Google button below instead.", google_client_id=GOOGLE_CLIENT_ID)
    if not user or not check_password_hash(user["password_hash"], password):
        return render_template("login.html", error="Incorrect email or password.", google_client_id=GOOGLE_CLIENT_ID)

    _log_in_user(user)

    if not user.get("onboarding_complete"):
        return redirect(url_for("auth.onboarding"))
    return redirect(url_for("home"))


def _verify_google_token(credential):
    """Verifies a Google Identity Services ID token. Returns the decoded
    claims dict, or None if verification fails for any reason (expired,
    wrong audience, malformed, Google sign-in not configured, etc.).
    Imports google-auth lazily so a missing/broken install of it can't take
    the rest of auth.py down with it -- same graceful-degradation approach
    used for SMTP and payments elsewhere in this app."""
    if not GOOGLE_CLIENT_ID or not credential:
        return None
    try:
        from google.oauth2 import id_token as google_id_token
        from google.auth.transport import requests as google_auth_requests
        return google_id_token.verify_oauth2_token(credential, google_auth_requests.Request(), GOOGLE_CLIENT_ID)
    except Exception:
        logger.exception("Google ID token verification failed")
        return None


@auth_bp.route("/auth/google", methods=["POST"])
@limiter.limit("15 per minute")
def google_auth():
    """Called by the "Sign in with Google" button's JS callback with the ID
    token Google issued in the browser. An existing account (matched by
    email) logs straight in; a brand-new one is staged in the session and
    sent to /google-signup for one more step -- Google sign-up still needs
    to agree to the Terms/Privacy, same as a regular signup, it just skips
    the password field."""
    data = request.get_json(silent=True) or {}
    claims = _verify_google_token(data.get("credential", ""))
    if not claims or not claims.get("email"):
        return {"error": "Could not verify that Google account. Please try again."}, 400

    email = claims["email"].strip().lower()
    name = (claims.get("name") or email.split("@")[0]).strip()
    google_sub = claims.get("sub")

    if db.users is None:
        return {"error": "Accounts aren't configured yet (no database connection)."}, 503

    user = db.users.find_one({"email": email})
    if user:
        if not user.get("google_id"):
            db.users.update_one({"_id": user["_id"]}, {"$set": {"google_id": google_sub}})
        _log_in_user(user)
        redirect_to = url_for("auth.onboarding") if not user.get("onboarding_complete") else url_for("home")
        return {"redirect": redirect_to}

    session["google_pending"] = {"email": email, "name": name, "google_sub": google_sub}
    return {"redirect": url_for("auth.google_signup")}


@auth_bp.route("/google-signup", methods=["GET", "POST"])
def google_signup():
    """One-step completion page for a brand-new Google sign-in -- collects
    the same Terms/Privacy + marketing/training consent as regular signup,
    since Google only verified the email, not agreement to anything here."""
    pending = session.get("google_pending")
    if not pending:
        return redirect(url_for("auth.signup"))

    if request.method == "GET":
        return render_template("google_signup.html", email=pending["email"], name=pending["name"])

    terms_accepted = request.form.get("terms_accepted") == "on"
    marketing_consent = request.form.get("marketing_consent") == "on"
    training_consent = request.form.get("training_consent") == "on"

    if not terms_accepted:
        return render_template("google_signup.html", email=pending["email"], name=pending["name"],
                               error="Please agree to the Terms of Service and Privacy Policy to continue.")
    if db.users is None:
        return render_template("google_signup.html", email=pending["email"], name=pending["name"],
                               error="Accounts aren't configured yet (no database connection).")

    try:
        result = db.users.insert_one({
            "name": pending["name"],
            "email": pending["email"],
            "password_hash": None,  # Google-only account -- see login()'s check above
            "google_id": pending["google_sub"],
            "is_admin": False,
            "plan": "free",
            "pro_until": None,
            "onboarding_complete": False,
            "email_verified": True,  # Google already verified this address
            "tutorial_seen": False,
            "profile": {},
            "created_at": datetime.now(timezone.utc),
            "terms_accepted_at": datetime.now(timezone.utc),
            "marketing_consent": marketing_consent,
            "training_consent": training_consent,
        })
        user = db.users.find_one({"_id": result.inserted_id})
    except DuplicateKeyError:
        # Someone else raced to create this exact email in the meantime
        # (e.g. two tabs) -- just log the existing one in instead of erroring.
        user = db.users.find_one({"email": pending["email"]})
        if not user:
            return render_template("google_signup.html", email=pending["email"], name=pending["name"],
                                   error="Something went wrong creating your account. Please try again.")

    session.pop("google_pending", None)
    _log_in_user(user)
    return redirect(url_for("auth.onboarding"))


@auth_bp.route("/onboarding", methods=["GET", "POST"])
def onboarding():
    """One-time post-signup questionnaire so we know a little about who's
    asking -- what kind of user they are, what they came here for, and which
    legal areas they care about. Purely optional; users can skip it."""
    if not session.get("user_id"):
        return redirect(url_for("auth.login"))

    if request.method == "GET":
        return render_template("onboarding.html", roles=ONBOARDING_ROLES, areas=ONBOARDING_AREAS)

    if db.users is not None:
        try:
            user_oid = ObjectId(session["user_id"])
        except InvalidId:
            return redirect(url_for("home"))

        if request.form.get("skip"):
            db.users.update_one({"_id": user_oid}, {"$set": {"onboarding_complete": True}})
        else:
            profile = {
                "role": (request.form.get("role") or "").strip(),
                "reason": (request.form.get("reason") or "").strip()[:500],
                "interests": request.form.getlist("interests"),
            }
            db.users.update_one(
                {"_id": user_oid},
                {"$set": {"profile": profile, "onboarding_complete": True}},
            )

    return redirect(url_for("home"))


@auth_bp.route("/logout", methods=["POST"])
def logout():
    session.clear()
    return redirect(url_for("auth.login"))
