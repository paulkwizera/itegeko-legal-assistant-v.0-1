"""
login_required / admin_required guards, split out from auth.py into their
own module so other blueprints -- auth_email.py (email verification),
account.py (profile/settings) -- can use them without importing auth.py
itself, which would create a circular import now that auth.py sends
verification email via auth_email.py.
"""
from functools import wraps
from flask import request, redirect, url_for, session, jsonify


def login_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if not session.get("user_id"):
            if request.path.startswith("/chat"):
                return jsonify({"error": "Please log in to continue."}), 401
            return redirect(url_for("auth.login"))
        return view(*args, **kwargs)
    return wrapped


def _is_admin_in_db(user_id):
    """Re-reads is_admin from the database, so removing someone's admin
    rights takes effect on their very next request, not at their next login.
    Returns None when there is no database to check against."""
    import db
    from bson import ObjectId
    from bson.errors import InvalidId
    if db.users is None:
        return None
    try:
        user = db.users.find_one({"_id": ObjectId(user_id)}, {"is_admin": 1})
    except (InvalidId, TypeError):
        return False
    return bool(user and user.get("is_admin", False))


def admin_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if not session.get("user_id"):
            return redirect(url_for("auth.login"))
        is_admin = _is_admin_in_db(session["user_id"])
        if is_admin is None:
            is_admin = bool(session.get("is_admin"))
        session["is_admin"] = is_admin
        if not is_admin:
            return jsonify({"error": "Admin access required."}), 403
        return view(*args, **kwargs)
    return wrapped
