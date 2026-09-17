import os
import uuid
import json
import logging
import threading
import time
from datetime import datetime, timezone, timedelta

from dotenv import load_dotenv

# Must run before any local module import (db, gazette, payments, auth_email)
# -- several of them read os.environ at import time (MONGODB_URI, SMTP_*,
# etc.), so loading .env after importing them silently leaves those values
# unset for local development. In production this was masked because
# Render injects real env vars before the process starts at all, so only
# .env-based local dev ever hit it.
load_dotenv()

from flask import Flask, render_template, request, jsonify, session, redirect, url_for, Response, stream_with_context, flash
from google import genai
from google.genai import types
from google.genai.errors import APIError, ClientError, ServerError
from bson import ObjectId
from bson.errors import InvalidId

import db
import gazette
import plans
import payments
import firms
from extensions import csrf, limiter
from auth import auth_bp, login_required
from auth_email import email_bp
from account import account_bp
from admin import admin_bp

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("itegeko")

app = Flask(__name__)
app.secret_key = os.environ.get("FLASK_SECRET_KEY", os.urandom(24))
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
app.config["SESSION_COOKIE_SECURE"] = os.environ.get("FLASK_ENV") == "production"
app.config["PERMANENT_SESSION_LIFETIME"] = timedelta(days=7)
app.config["WTF_CSRF_TIME_LIMIT"] = 3600  # 1-hour CSRF token validity
# Gazette PDFs are the only file uploads in the app (admin-only); 30MB
# comfortably covers even a large scanned gazette while still bounding
# memory use -- upload_document() reads the whole file into memory, and
# without this Flask has no server-side cap on request body size at all.
app.config["MAX_CONTENT_LENGTH"] = 30 * 1024 * 1024

csrf.init_app(app)     # protects every plain HTML <form> POST; JSON-only
                       # endpoints below opt out explicitly with @csrf.exempt
limiter.init_app(app)  # in-memory, single-process rate limiting

app.register_blueprint(auth_bp)
app.register_blueprint(email_bp)
app.register_blueprint(account_bp)
app.register_blueprint(admin_bp)


@app.after_request
def set_security_headers(response):
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["X-XSS-Protection"] = "1; mode=block"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    # Cache static assets for a year -- safe because asset_version() below
    # busts the cache with a ?v= query string whenever the file changes.
    if request.path.startswith("/static/"):
        response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
    return response


_asset_version_cache = {}


def asset_version(rel_path):
    """Returns the file's mtime (as an int) for use as a cache-busting
    query string, e.g. style.css?v=1735689600 -- so browsers/CDNs can
    cache static assets aggressively without ever serving a stale one
    after a deploy. Cached in-process so this doesn't re-stat on every
    request; safe because static files don't change while the app runs."""
    if rel_path not in _asset_version_cache:
        full_path = os.path.join(app.static_folder, rel_path)
        try:
            _asset_version_cache[rel_path] = int(os.path.getmtime(full_path))
        except OSError:
            _asset_version_cache[rel_path] = 0
    return _asset_version_cache[rel_path]


app.jinja_env.globals["asset_version"] = asset_version


@app.errorhandler(413)
def handle_too_large(e):
    if request.path.startswith("/admin"):
        flash("That file is too large (30MB max). Try a smaller or re-compressed PDF.", "error")
        return redirect(url_for("admin.list_documents"))
    return jsonify({"error": "The upload was too large."}), 413

API_KEY = os.environ.get("GEMINI_API_KEY")

client = genai.Client(api_key=API_KEY) if API_KEY else None
if not API_KEY:
    logger.warning("GEMINI_API_KEY not set. The chat UI will run, but AI responses will be unavailable.")

# ---------------------------------------------------------------------------
# Model fallback chain (unchanged from before) -- see previous version's
# comments if you're looking at this for the first time. Short version: if
# the primary Gemini model returns a persistent 503 overload, we swap to the
# next model in this list for the rest of that conversation.
# ---------------------------------------------------------------------------
_primary_model = os.environ.get("GEMINI_MODEL", "gemini-3.5-flash")
_backup_models = ["gemini-2.5-flash", "gemini-3.5-flash-lite"]
FALLBACK_MODELS = [_primary_model] + [m for m in _backup_models if m != _primary_model]

_active_model_lock = threading.Lock()
_active_model_index = 0


def _get_active_model_index():
    with _active_model_lock:
        return _active_model_index


def _advance_active_model_index(new_index):
    global _active_model_index
    with _active_model_lock:
        if new_index > _active_model_index:
            _active_model_index = new_index

SYSTEM_INSTRUCTION = (
    "You are Itegeko, a professional AI legal assistant specializing exclusively in the laws and "
    "legal system of Rwanda. You have deep expertise in Rwandan legislation, constitutional law, "
    "criminal law, civil law, family law, land law, commercial law, labor law, and the judicial "
    "system of Rwanda. Always cite the relevant Rwandan law, act, or article where applicable. "
    "Be precise, professional, and objective. Format answers in a clear structure with headings "
    "and bullet points when helpful. Always recommend consulting a licensed Rwandan advocate for "
    "personal legal matters. Each question below may come with its own instructions about how to "
    "use (or not use) any gazette excerpts provided -- follow those instructions exactly."
)

# If true (the default -- you asked for this), Itegeko only answers from what's
# actually been uploaded to the gazette collection, and says so plainly when
# nothing matches, instead of falling back to its general training knowledge.
# Set STRICT_GAZETTE_ONLY=false in the environment for a hybrid mode instead
# (use gazette matches when found, general knowledge otherwise).
STRICT_GAZETTE_ONLY = os.environ.get("STRICT_GAZETTE_ONLY", "true").lower() == "true"

# ---------------------------------------------------------------------------
# Chat attachments -- a photo, PDF, or audio file (e.g. a contract to review,
# or a voice note describing a situation) sent alongside a message. Gemini
# reads these natively as multimodal input, so there's no separate
# OCR/transcription step: the raw bytes go straight into the same
# send_message() call as the text. Free/guest usage gets a small lifetime
# allowance (see plans.py); Pro is effectively unlimited.
# ---------------------------------------------------------------------------
ATTACHMENT_MIME_KINDS = {
    "image/jpeg": "image", "image/png": "image", "image/webp": "image",
    "image/heic": "image", "image/heif": "image",
    "application/pdf": "pdf",
    "audio/mpeg": "audio", "audio/mp3": "audio", "audio/wav": "audio",
    "audio/x-wav": "audio", "audio/mp4": "audio", "audio/m4a": "audio",
    "audio/x-m4a": "audio", "audio/aac": "audio", "audio/ogg": "audio",
    "audio/flac": "audio", "audio/webm": "audio",
}
# Separate from (and tighter than) the global MAX_CONTENT_LENGTH, which
# mainly exists for admin-only gazette PDF uploads -- chat attachments are
# reachable by every visitor, not just trusted admins, so a smaller ceiling
# here keeps one request from tying up an AI call for too long.
MAX_CHAT_ATTACHMENT_SIZE = 15 * 1024 * 1024


def _read_chat_attachment(file_storage):
    """Validates an uploaded chat attachment and reads it into memory.
    Returns (bytes, mime_type, kind, filename), or raises ValueError with
    a message that's safe to show the user directly."""
    mime_type = file_storage.mimetype or ""
    kind = ATTACHMENT_MIME_KINDS.get(mime_type)
    if not kind:
        raise ValueError("That file type isn't supported. Please attach a photo (JPEG/PNG/WebP), a PDF, or an audio file (MP3/WAV/M4A/AAC/OGG).")
    file_bytes = file_storage.read()
    if not file_bytes:
        raise ValueError("That file appears to be empty.")
    if len(file_bytes) > MAX_CHAT_ATTACHMENT_SIZE:
        raise ValueError("That file is too large (15MB max for chat attachments).")
    return file_bytes, mime_type, kind, file_storage.filename


def _attachment_instruction(kind, filename):
    if kind == "audio":
        return (
            f"The user has attached an audio file ({filename}). Listen to it and respond to what is "
            "said as you would to a typed question -- if it describes a legal situation, analyze it "
            "under Rwandan law as usual, citing relevant law where applicable."
        )
    return (
        f"The user has attached a document ({filename}) for you to review -- likely a contract, notice, "
        "or similar. Read its actual content carefully and: (1) summarize what it is and its main terms, "
        "(2) assess whether it appears legally viable/enforceable under Rwandan law and flag any risks, "
        "one-sided clauses, missing elements, or unclear terms, (3) cite the relevant Rwandan law or "
        "article where applicable. Always make clear this is general guidance, not a substitute for "
        "review by a licensed Rwandan advocate."
    )


def _build_message_content(user_message, attachment=None):
    """Returns (content, sources). content is a plain string for text-only
    messages (unchanged fast path), or a list of parts (grounded text +
    attachment-specific instruction + the file itself) when a file is
    attached -- chat.send_message()/send_message_stream() accept either."""
    if attachment:
        file_bytes, mime_type, kind, filename = attachment
        effective_message = user_message or (
            "Please review the attached document and assess whether it is legally viable under Rwandan law."
            if kind != "audio" else "Please listen to the attached audio and respond."
        )
        message_to_send, sources = _build_grounded_message(effective_message)
        part = types.Part.from_bytes(data=file_bytes, mime_type=mime_type)
        return [message_to_send, _attachment_instruction(kind, filename), part], sources

    return _build_grounded_message(user_message)


def _make_config():
    return types.GenerateContentConfig(
        system_instruction=SYSTEM_INSTRUCTION,
        temperature=0.7,
        thinking_config=types.ThinkingConfig(thinking_level="low"),
    )


def _create_chat(model_name, history=None):
    return client.chats.create(model=model_name, config=_make_config(), history=history)


# ---------------------------------------------------------------------------
# Conversation storage.
#
# Source of truth for chat history is MongoDB (db.messages), scoped by
# user_id + conversation_id -- that's what survives a restart and what
# /chat/history reads from. The live Gemini `Chat` object itself can't be
# serialized into Mongo, so we keep a small in-memory cache of *active*
# chat objects keyed by conversation_id, and rebuild one from the persisted
# Mongo history whenever it's missing (first message after a restart, after
# a model swap, etc.) via `history=` on chats.create -- no extra API calls.
# ---------------------------------------------------------------------------
_active_chats = {}  # conversation_id -> {"chat", "model_index", "last_used"}
ACTIVE_CHAT_TTL = timedelta(hours=2)
MAX_ACTIVE_CHATS = 500

RETRY_ATTEMPTS = 3
RETRY_BACKOFF_SECONDS = [1, 2, 4]


def _cleanup_active_chats():
    now = datetime.now(timezone.utc)
    expired = [cid for cid, s in _active_chats.items() if now - s["last_used"] > ACTIVE_CHAT_TTL]
    for cid in expired:
        del _active_chats[cid]
    if len(_active_chats) > MAX_ACTIVE_CHATS:
        by_age = sorted(_active_chats.items(), key=lambda kv: kv[1]["last_used"])
        for cid, _ in by_age[: len(_active_chats) - MAX_ACTIVE_CHATS]:
            del _active_chats[cid]


def _load_history_from_db(user_id, conversation_id):
    if db.messages is None:
        return []
    return list(
        db.messages.find({"user_id": user_id, "conversation_id": conversation_id}).sort("created_at", 1)
    )


def _reconstruct_gemini_history(db_messages):
    """Turn our stored {role, text} documents back into the Content objects
    chats.create(history=...) expects, so a rebuilt chat has full context
    without replaying every turn through the API again. Note: we don't keep
    the original attachment bytes anywhere (see /chat), so a message that
    had a file attached is reconstructed as a text note about it rather
    than the actual image/PDF/audio -- Gemini can only "see" an attachment
    again on the live turn it was uploaded in, not after the in-memory chat
    session has been rebuilt from history (e.g. after a restart)."""
    history = []
    for m in db_messages:
        text = m["text"]
        attachment = m.get("attachment")
        if attachment:
            note = f"[The user attached a file: {attachment.get('filename', 'file')}]"
            text = f"{note}\n\n{text}" if text else note
        history.append(types.Content(role=m["role"], parts=[types.Part(text=text)]))
    return history


def get_active_conversation(storage_user_id):
    """Returns the active conversation entry for storage_user_id, creating or
    rebuilding it as needed. Requires session['conversation_id'] to already
    be set (see ensure_conversation). storage_user_id is either a Mongo user
    _id string (logged-in) or "guest:<uuid>" (anonymous)."""
    _cleanup_active_chats()
    conversation_id = session["conversation_id"]
    entry = _active_chats.get(conversation_id)

    if entry is None:
        model_index = _get_active_model_index()
        db_messages = _load_history_from_db(storage_user_id, conversation_id)
        history = _reconstruct_gemini_history(db_messages)
        chat = _create_chat(FALLBACK_MODELS[model_index], history=history or None)
        entry = {"chat": chat, "model_index": model_index, "last_used": datetime.now(timezone.utc)}
        _active_chats[conversation_id] = entry
    else:
        entry["last_used"] = datetime.now(timezone.utc)

    return entry


def ensure_conversation():
    if "conversation_id" not in session:
        session["conversation_id"] = str(uuid.uuid4())


def current_identity():
    """Returns (storage_user_id, is_guest). Logged-in users get their Mongo
    _id string; anonymous visitors get a per-browser-session guest id that
    lets them chat -- and keep chat history -- without an account, right up
    until they sign up (at which point that history is claimed by the new
    account, see auth._claim_guest_history)."""
    if session.get("user_id"):
        return session["user_id"], False
    if "guest_id" not in session:
        session["guest_id"] = str(uuid.uuid4())
        session["guest_count"] = 0
        session["guest_prompt_shown"] = False
    return f"guest:{session['guest_id']}", True


def _save_message(user_id, conversation_id, role, text, attachment=None):
    if db.messages is None:
        return
    doc = {
        "user_id": user_id,
        "conversation_id": conversation_id,
        "role": role,
        "text": text,
        "created_at": datetime.now(timezone.utc),
    }
    if attachment:
        doc["attachment"] = attachment
    db.messages.insert_one(doc)
    # Create or update the conversation document
    if db.conversations is not None and role == "user":
        now = datetime.now(timezone.utc)
        existing = db.conversations.find_one({"conversation_id": conversation_id, "user_id": user_id})
        if not existing:
            title_source = text or (f"Attached: {attachment['filename']}" if attachment else "New conversation")
            title = title_source[:60].strip()
            if len(title_source) > 60:
                title = title.rsplit(" ", 1)[0] + "…"
            db.conversations.insert_one({
                "user_id": user_id,
                "conversation_id": conversation_id,
                "title": title,
                "created_at": now,
                "updated_at": now,
            })
        else:
            db.conversations.update_one(
                {"_id": existing["_id"]},
                {"$set": {"updated_at": now}},
            )


def _is_overload_error(e):
    message = str(e)
    return "503" in message or "UNAVAILABLE" in message


SAFETY_FINISH_REASONS = {
    types.FinishReason.SAFETY,
    types.FinishReason.PROHIBITED_CONTENT,
    types.FinishReason.BLOCKLIST,
    types.FinishReason.SPII,
}


def _is_safety_blocked(response_or_chunk):
    """True if a response/chunk was withheld by Gemini's own safety systems
    rather than genuinely having no content yet. response.text silently
    returns None for a safety block -- no exception, nothing that looks
    like an error -- so without this check it's indistinguishable from
    "no response was received" on the frontend. Covers both prompt-level
    blocks (the question itself was rejected before generation started)
    and output-level blocks (generation started but the result was
    filtered)."""
    prompt_feedback = getattr(response_or_chunk, "prompt_feedback", None)
    if prompt_feedback is not None and getattr(prompt_feedback, "block_reason", None):
        return True
    candidates = getattr(response_or_chunk, "candidates", None)
    if candidates:
        finish_reason = getattr(candidates[0], "finish_reason", None)
        if finish_reason in SAFETY_FINISH_REASONS:
            return True
    return False


SAFETY_BLOCK_MESSAGE = (
    "This question touches on content Itegeko's safety systems won't generate a "
    "response for. If you're working on an actual case, please consult directly "
    "with a licensed Rwandan advocate or the relevant court."
)


def _send_with_backoff(chat, message_text):
    last_error = None
    for attempt in range(RETRY_ATTEMPTS):
        try:
            return chat.send_message(message_text)
        except ServerError as e:
            last_error = e
            if not _is_overload_error(e) or attempt == RETRY_ATTEMPTS - 1:
                raise
            delay = RETRY_BACKOFF_SECONDS[min(attempt, len(RETRY_BACKOFF_SECONDS) - 1)]
            logger.warning("Model overloaded (attempt %d/%d), retrying in %ds", attempt + 1, RETRY_ATTEMPTS, delay)
            time.sleep(delay)
    raise last_error


def send_message_with_fallback(entry, message_text):
    while True:
        try:
            return _send_with_backoff(entry["chat"], message_text)
        except ServerError as e:
            if not _is_overload_error(e):
                raise
            next_index = entry["model_index"] + 1
            if next_index >= len(FALLBACK_MODELS):
                raise
            prior_history = entry["chat"].get_history()
            new_model = FALLBACK_MODELS[next_index]
            logger.warning("%s still overloaded -- switching to %s", FALLBACK_MODELS[entry["model_index"]], new_model)
            entry["chat"] = _create_chat(new_model, history=prior_history)
            entry["model_index"] = next_index
            _advance_active_model_index(next_index)


@app.route("/")
def home():
    ensure_conversation()
    storage_user_id, is_guest = current_identity()
    plan = "free" if is_guest else plans.get_plan(storage_user_id)
    # Default True (already seen) when the session doesn't have this key at
    # all -- that covers every account that existed before this feature was
    # added, so returning users never suddenly see a "first time" tour.
    # New signups explicitly set it False, which is what actually triggers it.
    show_tutorial = (not is_guest) and not session.get("tutorial_seen", True)
    return render_template(
        "index.html",
        user_name=session.get("user_name", ""),
        user_email=session.get("user_email", ""),
        is_guest=is_guest,
        plan=plan,
        is_admin=bool(session.get("is_admin")),
        guest_popup_after=plans.GUEST_POPUP_AFTER,
        show_tutorial=show_tutorial,
    )


@app.route("/api/tutorial/complete", methods=["POST"])
@csrf.exempt
def complete_tutorial():
    """Called once the first-run tutorial is finished or skipped -- either
    way it shouldn't show again, so it's recorded the same way regardless
    of which button ended it."""
    user_id, is_guest = current_identity()
    session["tutorial_seen"] = True
    if not is_guest and db.users is not None:
        try:
            db.users.update_one({"_id": ObjectId(user_id)}, {"$set": {"tutorial_seen": True}})
        except (InvalidId, TypeError):
            pass
    return jsonify({"ok": True})


def _parse_chat_request():
    """Parses either a JSON body ({"message": ...}, the normal case) or a
    multipart form (message + optional file, used only when the frontend
    has a file to attach) -- so plain text messages keep using the
    lighter JSON path unchanged. Returns (user_message, attachment) where
    attachment is None or (bytes, mime_type, kind, filename). Raises
    ValueError with a message that's safe to show the user directly."""
    if request.content_type and request.content_type.startswith("multipart/form-data"):
        user_message = (request.form.get("message") or "").strip()
        uploaded_file = request.files.get("file")
    else:
        data = request.get_json(silent=True) or {}
        user_message = (data.get("message") or "").strip()
        uploaded_file = None

    attachment = None
    if uploaded_file and uploaded_file.filename:
        attachment = _read_chat_attachment(uploaded_file)  # raises ValueError on bad type/size

    if not user_message and not attachment:
        raise ValueError("Please enter a question before sending.")
    if user_message and len(user_message) > 4000:
        raise ValueError("That message is too long (4000 character limit).")

    return user_message, attachment


def _check_attachment_limit(user_id, is_guest):
    """Returns an error dict for a 403 response if the lifetime attachment
    allowance is used up, or None if this upload is allowed."""
    if session.get("is_admin"):
        return None
    plan = "free" if is_guest else plans.get_plan(user_id)
    if plans.attachments_used(user_id) < plans.attachment_limit_for(plan):
        return None
    return {
        "error": "You've used all 3 free document uploads."
                 + (" Sign up and upgrade to Itegeko Pro for unlimited uploads." if is_guest
                    else " Upgrade to Itegeko Pro for unlimited uploads."),
        "limit_reached": True,
        "limit_type": "attachment",
        "upgrade_url": url_for("pricing"),
        "signup_url": url_for("auth.signup"),
    }


@app.route("/chat", methods=["POST"])
@csrf.exempt
@limiter.limit("30 per minute")
def chat_endpoint():
    ensure_conversation()
    try:
        user_message, attachment = _parse_chat_request()
    except ValueError as e:
        return jsonify({"error": str(e)}), 400

    if client is None:
        return jsonify({"error": "The AI service is not configured yet. Please set GEMINI_API_KEY to enable responses."}), 503

    user_id, is_guest = current_identity()
    conversation_id = session["conversation_id"]

    # Usage limits: guests get a soft popup at GUEST_POPUP_AFTER and a hard
    # stop at GUEST_MESSAGE_LIMIT; logged-in Free/Pro accounts get a daily cap.
    if is_guest:
        if session.get("guest_count", 0) >= plans.GUEST_MESSAGE_LIMIT:
            return jsonify({
                "error": "You've reached today's guest limit. Create a free account to keep chatting and save your history.",
                "limit_reached": True,
                "signup_url": url_for("auth.signup"),
            }), 403
    elif not session.get("is_admin"):
        user_plan = plans.get_plan(user_id)
        daily_limit = plans.daily_limit_for(user_plan)
        weekly_limit = plans.weekly_limit_for(user_plan)
        if plans.messages_used_today(user_id) >= daily_limit:
            return jsonify({
                "error": "You've reached today's free prompt limit."
                         + ("" if user_plan == "pro" else " Upgrade to Itegeko Pro for unlimited prompts."),
                "limit_reached": True,
                "limit_type": "daily",
                "upgrade_url": url_for("pricing"),
            }), 403
        if plans.messages_used_this_week(user_id) >= weekly_limit:
            return jsonify({
                "error": "You've reached your weekly free limit."
                         + ("" if user_plan == "pro" else " Upgrade to Itegeko Pro for unlimited prompts."),
                "limit_reached": True,
                "limit_type": "weekly",
                "upgrade_url": url_for("pricing"),
            }), 403

    if attachment:
        limit_error = _check_attachment_limit(user_id, is_guest)
        if limit_error:
            return jsonify(limit_error), 403

    entry = get_active_conversation(user_id)
    message_to_send, sources = _build_message_content(user_message, attachment)

    try:
        response = send_message_with_fallback(entry, message_to_send)
        reply_text = response.text

        if not reply_text:
            message = SAFETY_BLOCK_MESSAGE if _is_safety_blocked(response) else "No response was received. Please try again."
            return jsonify({"error": message}), 502

        attachment_meta = None
        if attachment:
            file_bytes, mime_type, kind, filename = attachment
            attachment_meta = {"filename": filename, "mime_type": mime_type, "kind": kind}
            if db.attachments is not None:
                db.attachments.insert_one({
                    "user_id": user_id, "conversation_id": conversation_id,
                    "filename": filename, "mime_type": mime_type, "kind": kind,
                    "size_bytes": len(file_bytes), "created_at": datetime.now(timezone.utc),
                })

        _save_message(user_id, conversation_id, "user", user_message, attachment=attachment_meta)
        _save_message(user_id, conversation_id, "model", reply_text)

        extra = {}
        if is_guest:
            session["guest_count"] = session.get("guest_count", 0) + 1
            if session["guest_count"] >= plans.GUEST_POPUP_AFTER and not session.get("guest_prompt_shown"):
                session["guest_prompt_shown"] = True
                extra["show_signup_prompt"] = True

        return jsonify({"response": reply_text, "sources": sources, "conversation_id": conversation_id, **extra})

    except ClientError as e:
        status = getattr(e, "code", None) or getattr(e, "status_code", None)
        message = str(e)
        logger.warning("Gemini ClientError (status=%s): %s", status, message)

        if status == 429 or "RESOURCE_EXHAUSTED" in message or "quota" in message.lower():
            return jsonify({
                "error": (
                    "Itegeko has hit its API rate/quota limit. This is a limit on the "
                    "underlying Gemini API key, not a bug in the app -- please wait a "
                    "minute and try again, or check your Google AI Studio quota/billing."
                )
            }), 429
        if status == 400 or "API key not valid" in message:
            return jsonify({"error": "There's a configuration problem with the API key. Please contact the site administrator."}), 400
        return jsonify({"error": "The legal assistant service returned an error. Please try again."}), 502

    except ServerError as e:
        logger.error("All models in the fallback chain are overloaded: %s", e)
        return jsonify({
            "error": "All available Gemini models are experiencing high demand right now, even after "
                     "retrying and switching models automatically. Please try again in a few minutes."
        }), 503

    except APIError as e:
        logger.error("Gemini APIError: %s", e)
        return jsonify({"error": "The legal assistant is temporarily unavailable. Please try again shortly."}), 503

    except Exception:
        logger.exception("Unexpected error in /chat")
        return jsonify({"error": "Something went wrong on our end. Please try again."}), 500


def _build_grounded_message(user_message):
    """Build the actual prompt sent to Gemini, including gazette grounding.
    Returns (message_to_send, sources) where sources is a list of
    {"title", "act_number"} dicts for whatever gazette entries were used --
    surfaced back to the client so every grounded answer can show its
    source documents explicitly, not just rely on the model mentioning
    them in prose."""
    grounding, sources = gazette.search_and_ground(user_message, limit=3)

    if grounding:
        if STRICT_GAZETTE_ONLY:
            instruction = (
                "Answer using ONLY the gazette excerpts above. Cite the specific act/title. "
                "If the excerpts don't fully answer the question, say plainly what's missing "
                "rather than filling the gap from general knowledge."
            )
        else:
            instruction = (
                "Use the gazette excerpts above as primary grounding and cite them directly; "
                "you may supplement with general knowledge only where they don't cover the question."
            )
        return f"{grounding}\n\n{instruction}\n\nQuestion: {user_message}", sources
    elif STRICT_GAZETTE_ONLY:
        return (
            "No matching Official Gazette document was found in the database for this question. "
            "Reply that you don't have an official document on file covering this yet, and don't "
            f"answer from general knowledge. Question: {user_message}"
        ), sources
    else:
        return user_message, sources


@app.route("/chat/stream", methods=["POST"])
@csrf.exempt
@limiter.limit("30 per minute")
def chat_stream_endpoint():
    """SSE streaming version of /chat. Sends tokens as they arrive from Gemini."""
    ensure_conversation()
    try:
        user_message, attachment = _parse_chat_request()
    except ValueError as e:
        return jsonify({"error": str(e)}), 400

    if client is None:
        return jsonify({"error": "The AI service is not configured yet."}), 503

    user_id, is_guest = current_identity()
    conversation_id = session["conversation_id"]

    # Check limits (same as /chat)
    if is_guest:
        if session.get("guest_count", 0) >= plans.GUEST_MESSAGE_LIMIT:
            return jsonify({"error": "You've reached today's guest limit.", "limit_reached": True}), 403
    elif not session.get("is_admin"):
        user_plan = plans.get_plan(user_id)
        if plans.messages_used_today(user_id) >= plans.daily_limit_for(user_plan):
            return jsonify({"error": "You've reached today's free prompt limit.", "limit_reached": True, "limit_type": "daily", "upgrade_url": url_for("pricing")}), 403
        if plans.messages_used_this_week(user_id) >= plans.weekly_limit_for(user_plan):
            return jsonify({"error": "You've reached your weekly free limit.", "limit_reached": True, "limit_type": "weekly", "upgrade_url": url_for("pricing")}), 403

    if attachment:
        limit_error = _check_attachment_limit(user_id, is_guest)
        if limit_error:
            return jsonify(limit_error), 403

    entry = get_active_conversation(user_id)
    message_to_send, sources = _build_message_content(user_message, attachment)

    def generate():
        full_reply = []
        blocked = False
        try:
            chat = entry["chat"]
            for chunk in chat.send_message_stream(message_to_send):
                token = chunk.text
                if token:
                    full_reply.append(token)
                    yield f"data: {json.dumps({'token': token})}\n\n"
                elif _is_safety_blocked(chunk):
                    blocked = True

            reply_text = "".join(full_reply)

            if not reply_text:
                # Gemini returned nothing -- either its own safety systems
                # withheld the response (silently: no exception, no error,
                # response.text is just None), or some other empty-response
                # edge case. Either way, tell the user clearly rather than
                # letting this fall through to a generic "no response was
                # received" on the frontend with no explanation, and don't
                # save a blank exchange to history or charge it against
                # their daily/weekly limit -- it's not something they could
                # have controlled by retrying the same question.
                message = SAFETY_BLOCK_MESSAGE if blocked else "No response was received. Please try again."
                yield f"data: {json.dumps({'error': message})}\n\n"
                return

            attachment_meta = None
            if attachment:
                file_bytes, mime_type, kind, filename = attachment
                attachment_meta = {"filename": filename, "mime_type": mime_type, "kind": kind}
                if db.attachments is not None:
                    db.attachments.insert_one({
                        "user_id": user_id, "conversation_id": conversation_id,
                        "filename": filename, "mime_type": mime_type, "kind": kind,
                        "size_bytes": len(file_bytes), "created_at": datetime.now(timezone.utc),
                    })

            _save_message(user_id, conversation_id, "user", user_message, attachment=attachment_meta)
            _save_message(user_id, conversation_id, "model", reply_text)

            # Guest prompt tracking
            extra = {}
            if is_guest:
                session["guest_count"] = session.get("guest_count", 0) + 1
                if session["guest_count"] >= plans.GUEST_POPUP_AFTER and not session.get("guest_prompt_shown"):
                    session["guest_prompt_shown"] = True
                    extra["show_signup_prompt"] = True

            yield f"data: {json.dumps({'done': True, 'sources': sources, 'conversation_id': conversation_id, **extra})}\n\n"

        except (ClientError, ServerError, APIError) as e:
            logger.error("Streaming error: %s", e)
            yield f"data: {json.dumps({'error': 'The AI service encountered an error. Please try again.'})}\n\n"
        except Exception:
            logger.exception("Unexpected streaming error")
            yield f"data: {json.dumps({'error': 'Something went wrong. Please try again.'})}\n\n"

    return Response(stream_with_context(generate()), mimetype="text/event-stream",
                    headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.route("/chat/history", methods=["GET"])
def chat_history():
    ensure_conversation()
    user_id, _ = current_identity()
    db_messages = _load_history_from_db(user_id, session["conversation_id"])
    history = [
        {
            "role": "user" if m["role"] == "user" else "assistant",
            "text": m["text"],
            "time": m["created_at"].strftime("%H:%M"),
            "attachment": m.get("attachment"),
        }
        for m in db_messages
    ]
    return jsonify({"history": history, "conversation_id": session["conversation_id"]})


@app.route("/api/usage", methods=["GET"])
def api_usage():
    """Return current usage stats for the dashboard."""
    user_id, is_guest = current_identity()
    if is_guest:
        guest_count = session.get("guest_count", 0)
        return jsonify({
            "plan": "guest",
            "daily_used": guest_count,
            "daily_limit": plans.GUEST_MESSAGE_LIMIT,
            "weekly_used": guest_count,
            "weekly_limit": plans.GUEST_MESSAGE_LIMIT,
            "attachments_used": plans.attachments_used(user_id),
            "attachments_limit": plans.attachment_limit_for("free"),
        })
    user_plan = plans.get_plan(user_id)
    return jsonify({
        "plan": user_plan,
        "daily_used": plans.messages_used_today(user_id),
        "daily_limit": plans.daily_limit_for(user_plan),
        "weekly_used": plans.messages_used_this_week(user_id),
        "weekly_limit": plans.weekly_limit_for(user_plan),
        "attachments_used": plans.attachments_used(user_id),
        "attachments_limit": plans.attachment_limit_for(user_plan),
    })


@app.route("/chat/new", methods=["POST"])
@csrf.exempt
def new_chat():
    old_conversation_id = session.get("conversation_id")
    if old_conversation_id and old_conversation_id in _active_chats:
        del _active_chats[old_conversation_id]
    session["conversation_id"] = str(uuid.uuid4())
    return jsonify({"ok": True, "conversation_id": session["conversation_id"]})


@app.route("/api/conversations", methods=["GET"])
def api_conversations():
    """List the user's conversation history, most recent first, paginated
    -- the sidebar shows a short first page (5, by default) with a "Show
    more" action to page through the rest, rather than dumping everything
    the account has ever had into one scrollable box."""
    user_id, is_guest = current_identity()
    if db.conversations is None:
        return jsonify({"conversations": [], "has_more": False})

    try:
        limit = int(request.args.get("limit", 5))
    except ValueError:
        limit = 5
    try:
        offset = int(request.args.get("offset", 0))
    except ValueError:
        offset = 0
    limit = max(1, min(limit, 50))
    offset = max(0, offset)

    # Fetch one extra row so we can tell whether another page exists
    # without a second count() round-trip.
    convos = list(
        db.conversations.find(
            {"user_id": user_id},
            {"conversation_id": 1, "title": 1, "updated_at": 1, "_id": 0},
        )
        .sort("updated_at", -1)
        .skip(offset)
        .limit(limit + 1)
    )
    has_more = len(convos) > limit
    convos = convos[:limit]
    for c in convos:
        if c.get("updated_at"):
            c["updated_at"] = c["updated_at"].isoformat()
    return jsonify({"conversations": convos, "has_more": has_more})


@app.route("/api/conversations/<conversation_id>/rename", methods=["POST"])
@csrf.exempt
def rename_conversation(conversation_id):
    user_id, _ = current_identity()
    data = request.get_json(silent=True) or {}
    new_title = (data.get("title") or "").strip()[:100]
    if not new_title:
        return jsonify({"error": "Title is required."}), 400
    if db.conversations is not None:
        result = db.conversations.update_one(
            {"conversation_id": conversation_id, "user_id": user_id},
            {"$set": {"title": new_title}},
        )
        if result.matched_count == 0:
            return jsonify({"error": "Conversation not found."}), 404
    return jsonify({"ok": True})


@app.route("/api/conversations/<conversation_id>/delete", methods=["POST"])
@csrf.exempt
def delete_conversation(conversation_id):
    user_id, _ = current_identity()
    if db.conversations is not None:
        db.conversations.delete_one({"conversation_id": conversation_id, "user_id": user_id})
    if db.messages is not None:
        db.messages.delete_many({"conversation_id": conversation_id, "user_id": user_id})
    if conversation_id in _active_chats:
        del _active_chats[conversation_id]
    # If we just deleted the active conversation, start a fresh one
    if session.get("conversation_id") == conversation_id:
        session["conversation_id"] = str(uuid.uuid4())
    return jsonify({"ok": True})


@app.route("/api/conversations/search", methods=["GET"])
def search_conversations():
    user_id, _ = current_identity()
    query = (request.args.get("q") or "").strip()
    if not query or db.conversations is None:
        return jsonify({"conversations": []})
    import re
    safe_query = re.escape(query)
    convos = list(
        db.conversations.find(
            {"user_id": user_id, "title": {"$regex": safe_query, "$options": "i"}},
            {"conversation_id": 1, "title": 1, "updated_at": 1, "_id": 0},
        )
        .sort("updated_at", -1)
        .limit(20)
    )
    for c in convos:
        if c.get("updated_at"):
            c["updated_at"] = c["updated_at"].isoformat()
    return jsonify({"conversations": convos})


@app.route("/chat/load/<conversation_id>", methods=["POST"])
@csrf.exempt
def load_conversation(conversation_id):
    """Switch to an existing conversation."""
    user_id, _ = current_identity()
    # Verify the conversation belongs to this user
    if db.conversations is not None:
        convo = db.conversations.find_one({"conversation_id": conversation_id, "user_id": user_id})
        if not convo:
            return jsonify({"error": "Conversation not found."}), 404
    # Clean up old active chat
    old_cid = session.get("conversation_id")
    if old_cid and old_cid in _active_chats:
        del _active_chats[old_cid]
    session["conversation_id"] = conversation_id
    return jsonify({"ok": True})


@app.route("/pricing")
def pricing():
    is_guest = not bool(session.get("user_id"))
    plan = "free" if is_guest else plans.get_plan(session["user_id"])
    return render_template(
        "pricing.html",
        logged_in=not is_guest,
        plan=plan,
        free_limit=plans.FREE_PLAN_DAILY_LIMIT,
        pro_limit=plans.PRO_PLAN_DAILY_LIMIT,
        price_label=payments.PRO_PRICE_LABEL,
        payments_configured=payments.is_configured(),
    )


@app.route("/lawyers")
def lawyers():
    """Public directory of real law firms -- Itegeko only gives general
    information, this is where people go for actual representation."""
    return render_template("lawyers.html", firms_list=firms.list_firms())


@app.route("/vault")
def vault():
    """The law library, searchable directly -- independent of the AI chat.
    Public: no login needed, no message-quota cost (it's a database search,
    not an AI call)."""
    query = (request.args.get("q") or "").strip()
    language = (request.args.get("lang") or "").strip()
    results = gazette.search_public(query, language=language or None, limit=20)
    return render_template(
        "vault.html",
        query=query,
        language=language,
        results=results,
        languages=gazette.list_languages(),
    )


@app.route("/api/vault/search")
def api_vault_search():
    query = (request.args.get("q") or "").strip()
    language = (request.args.get("lang") or "").strip()
    results = gazette.search_public(query, language=language or None, limit=20)
    for r in results:
        r.pop("_id", None)  # ObjectId isn't JSON-serializable; "id" (str) already covers it
        r.pop("full_text", None)  # snippet is enough for the results list
    return jsonify({"results": results})


@app.route("/law/<doc_id>")
def read_law(doc_id):
    """Full-text reading view for one gazette entry -- what a citation chip
    in the chat, or a vault search result, links to."""
    doc = gazette.get_document(doc_id)
    if not doc:
        return render_template("law_read.html", doc=None), 404
    return render_template("law_read.html", doc=doc)


@app.route("/terms")
def terms():
    return render_template("terms.html", updated_date=datetime.now(timezone.utc).strftime("%B %Y"))


@app.route("/privacy")
def privacy():
    return render_template("privacy.html", updated_date=datetime.now(timezone.utc).strftime("%B %Y"))


@app.route("/upgrade", methods=["POST"])
@login_required
def upgrade():
    if not payments.is_configured():
        return render_template("pricing.html", logged_in=True, plan="free",
                                free_limit=plans.FREE_PLAN_DAILY_LIMIT, pro_limit=plans.PRO_PLAN_DAILY_LIMIT,
                                price_label=payments.PRO_PRICE_LABEL, payments_configured=False,
                                error="Payments aren't configured yet. Please contact the site administrator.")

    if db.users is None:
        return redirect(url_for("pricing"))

    try:
        user = db.users.find_one({"_id": ObjectId(session["user_id"])})
    except InvalidId:
        return redirect(url_for("pricing"))
    if not user:
        return redirect(url_for("auth.login"))

    try:
        checkout = payments.create_checkout(user, url_for("payment_callback", _external=True))
    except Exception:
        logger.exception("Failed to create Flutterwave checkout")
        return render_template("pricing.html", logged_in=True, plan="free",
                                free_limit=plans.FREE_PLAN_DAILY_LIMIT, pro_limit=plans.PRO_PLAN_DAILY_LIMIT,
                                price_label=payments.PRO_PRICE_LABEL, payments_configured=True,
                                error="Couldn't start checkout. Please try again shortly.")

    if db.payments is not None:
        db.payments.insert_one({
            "user_id": session["user_id"],
            "tx_ref": checkout["tx_ref"],
            "status": "pending",
            "created_at": datetime.now(timezone.utc),
        })

    return redirect(checkout["checkout_url"])


@app.route("/payment/callback")
@login_required
def payment_callback():
    status = request.args.get("status")
    transaction_id = request.args.get("transaction_id")
    tx_ref = request.args.get("tx_ref")

    def render_pricing(**kwargs):
        plan = plans.get_plan(session["user_id"])
        return render_template("pricing.html", logged_in=True, plan=plan,
                                free_limit=plans.FREE_PLAN_DAILY_LIMIT, pro_limit=plans.PRO_PLAN_DAILY_LIMIT,
                                price_label=payments.PRO_PRICE_LABEL, payments_configured=payments.is_configured(),
                                **kwargs)

    if status != "successful" or not transaction_id:
        return render_pricing(error="Payment was not completed.")

    try:
        ok, tx = payments.verify_transaction(transaction_id)
    except Exception:
        logger.exception("Flutterwave verification request failed")
        return render_pricing(error="We couldn't verify that payment right now. If you were charged, contact support.")

    if not ok:
        return render_pricing(error="We couldn't verify that payment. If you were charged, contact support.")

    pro_until = datetime.now(timezone.utc) + timedelta(days=payments.SUBSCRIPTION_DAYS)
    if db.users is not None:
        db.users.update_one({"_id": ObjectId(session["user_id"])}, {"$set": {"plan": "pro", "pro_until": pro_until}})
    if db.payments is not None and tx_ref:
        db.payments.update_one(
            {"tx_ref": tx_ref},
            {"$set": {"status": "successful", "verified_at": datetime.now(timezone.utc), "flw_transaction_id": transaction_id}},
        )
    session["plan"] = "pro"
    return render_pricing(success="Payment successful — you're now on Itegeko Pro!")


@app.route("/health")
def health():
    return jsonify({
        "status": "ok",
        "gemini_configured": client is not None,
        "db_configured": db.db is not None,
        "strict_gazette_only": STRICT_GAZETTE_ONLY,
        "fallback_chain": FALLBACK_MODELS,
        "active_model": FALLBACK_MODELS[_get_active_model_index()],
        "active_chats": len(_active_chats),
    })


if __name__ == "__main__":
    debug_mode = os.environ.get("FLASK_DEBUG", "false").lower() == "true"
    app.run(debug=debug_mode)
