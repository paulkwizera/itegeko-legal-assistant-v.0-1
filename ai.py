"""
AI providers for Itegeko.

Claude (Anthropic) is the primary provider. Gemini is the fallback: it answers
when ANTHROPIC_API_KEY is not set yet, when a Claude request fails (outage,
bad key, no credit, rate limit...), and for attachments Claude can't read
(audio, HEIC photos).

Conversation history is passed in as a plain list of {"role": "user"|"model",
"text": str} turns, so app.py doesn't depend on any provider's chat objects.
"""

import base64
import logging
import os
import threading
import time

logger = logging.getLogger("itegeko.ai")

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------
ANTHROPIC_API_KEY = os.environ.get("ANTHROPIC_API_KEY")
CLAUDE_MODEL = os.environ.get("ANTHROPIC_MODEL", "claude-opus-5-5")
CLAUDE_EFFORT = os.environ.get("ANTHROPIC_EFFORT", "medium")  # low | medium | high
CLAUDE_MAX_TOKENS = 16000

GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY")
_primary_gemini = os.environ.get("GEMINI_MODEL", "gemini-3.5-flash")
_backup_gemini = ["gemini-2.5-flash", "gemini-3.5-flash-lite"]
GEMINI_MODELS = [_primary_gemini] + [m for m in _backup_gemini if m != _primary_gemini]

MAX_HISTORY_TURNS = 30

# What Claude can read directly. Everything else (audio, HEIC) goes to Gemini.
CLAUDE_IMAGE_TYPES = {"image/jpeg", "image/png", "image/webp", "image/gif"}
CLAUDE_DOCUMENT_TYPES = {"application/pdf"}

SAFETY_BLOCK_MESSAGE = (
    "This question touches on content Itegeko's safety systems won't generate a "
    "response for. If you're working on an actual case, please consult directly "
    "with a licensed Rwandan advocate or the relevant court."
)


class AIError(Exception):
    """Base class. str(e) is always safe to show the user."""


class AINotConfigured(AIError):
    pass


class AIRateLimited(AIError):
    pass


class AISafetyBlocked(AIError):
    pass


class AIUnavailable(AIError):
    pass


# ---------------------------------------------------------------------------
# Clients (created once at import)
# ---------------------------------------------------------------------------
claude_client = None
if ANTHROPIC_API_KEY:
    import anthropic

    claude_client = anthropic.Anthropic(timeout=120.0)

gemini_client = None
if GEMINI_API_KEY:
    from google import genai
    from google.genai import types as gtypes
    from google.genai.errors import APIError as GeminiAPIError
    from google.genai.errors import ClientError as GeminiClientError
    from google.genai.errors import ServerError as GeminiServerError

    gemini_client = genai.Client(api_key=GEMINI_API_KEY)

if not claude_client and not gemini_client:
    logger.warning("Neither ANTHROPIC_API_KEY nor GEMINI_API_KEY is set. "
                   "The chat UI will run, but AI responses will be unavailable.")
elif not claude_client:
    logger.info("ANTHROPIC_API_KEY not set -- using Gemini only.")


def is_configured():
    return claude_client is not None or gemini_client is not None


def status():
    """Small summary for the /health endpoint."""
    return {
        "claude_configured": claude_client is not None,
        "claude_model": CLAUDE_MODEL if claude_client else None,
        "gemini_configured": gemini_client is not None,
        "gemini_fallback_chain": GEMINI_MODELS if gemini_client else [],
        "gemini_active_model": GEMINI_MODELS[_get_gemini_index()] if gemini_client else None,
    }


def _claude_can_read(attachment):
    if not attachment:
        return True
    mime_type = attachment[1]
    return mime_type in CLAUDE_IMAGE_TYPES or mime_type in CLAUDE_DOCUMENT_TYPES


def _trim_history(history):
    history = [t for t in (history or []) if t.get("text")]
    return history[-MAX_HISTORY_TURNS:]


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------
def generate(system, history, text_parts, attachment=None):
    """Returns the full reply text. text_parts is a list of strings that make
    up the new user turn; attachment is None or (bytes, mime, kind, filename)."""
    chunks = list(stream(system, history, text_parts, attachment))
    return "".join(chunks)


def stream(system, history, text_parts, attachment=None):
    """Yields reply text as it arrives. Raises AIError subclasses."""
    if not is_configured():
        raise AINotConfigured("The AI service is not configured yet.")

    history = _trim_history(history)
    use_claude = claude_client is not None and _claude_can_read(attachment)

    if use_claude:
        started = False
        try:
            for token in _claude_stream(system, history, text_parts, attachment):
                started = True
                yield token
            return
        except AIError:
            raise
        except Exception as e:
            # Fall back to Gemini only if nothing was sent to the user yet.
            if started or gemini_client is None:
                raise _claude_error(e) from e
            logger.warning("Claude unavailable (%s) -- falling back to Gemini", type(e).__name__)

    if gemini_client is None:
        raise AIUnavailable(
            "Audio files and HEIC photos aren't supported yet. Please attach a JPEG/PNG photo or a PDF."
        )
    yield from _gemini_stream(system, history, text_parts, attachment)


# ---------------------------------------------------------------------------
# Claude
# ---------------------------------------------------------------------------
def _claude_messages(history, text_parts, attachment):
    messages = []
    for turn in history:
        role = "user" if turn["role"] == "user" else "assistant"
        messages.append({"role": role, "content": turn["text"]})
    # The conversation must start with a user turn.
    while messages and messages[0]["role"] != "user":
        messages.pop(0)

    content = []
    if attachment:
        file_bytes, mime_type, _kind, _filename = attachment
        data = base64.standard_b64encode(file_bytes).decode("utf-8")
        block_type = "document" if mime_type in CLAUDE_DOCUMENT_TYPES else "image"
        content.append({
            "type": block_type,
            "source": {"type": "base64", "media_type": mime_type, "data": data},
        })
    for part in text_parts:
        if part:
            content.append({"type": "text", "text": part})
    messages.append({"role": "user", "content": content})
    return messages


def _claude_stream(system, history, text_parts, attachment):
    with claude_client.beta.messages.stream(
        model=CLAUDE_MODEL,
        max_tokens=CLAUDE_MAX_TOKENS,
        system=[{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}],
        messages=_claude_messages(history, text_parts, attachment),
        output_config={"effort": CLAUDE_EFFORT},
        # On a policy decline, the API retries on a fallback Claude model in the same call.
        betas=["server-side-fallback-2026-07-01"],
        fallbacks="default",
    ) as s:
        for text in s.text_stream:
            if text:
                yield text
        final = s.get_final_message()

    if final.stop_reason == "refusal":
        raise AISafetyBlocked(SAFETY_BLOCK_MESSAGE)
    if final.stop_reason == "max_tokens":
        yield "\n\n*(The answer was cut short. Ask me to continue.)*"


def _claude_error(e):
    import anthropic

    if isinstance(e, anthropic.RateLimitError):
        return AIRateLimited("Itegeko is getting too many requests right now. Please wait a minute and try again.")
    if isinstance(e, (anthropic.AuthenticationError, anthropic.PermissionDeniedError)):
        logger.error("Claude API key problem: %s", e)
        return AIUnavailable("There's a configuration problem with the AI service. Please contact the site administrator.")
    if isinstance(e, anthropic.APIStatusError):
        logger.error("Claude API error %s: %s", e.status_code, e.message)
        return AIUnavailable("The legal assistant service returned an error. Please try again.")
    if isinstance(e, anthropic.APIConnectionError):
        logger.error("Could not reach Claude: %s", e)
        return AIUnavailable("The legal assistant is temporarily unavailable. Please try again shortly.")
    logger.exception("Unexpected Claude error")
    return AIUnavailable("Something went wrong on our end. Please try again.")


# ---------------------------------------------------------------------------
# Gemini (fallback) -- keeps the previous overload retry + model-swap chain
# ---------------------------------------------------------------------------
_gemini_lock = threading.Lock()
_gemini_index = 0
RETRY_BACKOFF_SECONDS = [1, 2, 4]

SAFETY_FINISH_REASON_NAMES = {"SAFETY", "PROHIBITED_CONTENT", "BLOCKLIST", "SPII"}


def _get_gemini_index():
    with _gemini_lock:
        return _gemini_index


def _advance_gemini_index(new_index):
    global _gemini_index
    with _gemini_lock:
        if new_index > _gemini_index:
            _gemini_index = new_index


def _is_overload_error(e):
    message = str(e)
    return "503" in message or "UNAVAILABLE" in message


def _is_safety_blocked(chunk):
    prompt_feedback = getattr(chunk, "prompt_feedback", None)
    if prompt_feedback is not None and getattr(prompt_feedback, "block_reason", None):
        return True
    candidates = getattr(chunk, "candidates", None)
    if candidates:
        reason = getattr(candidates[0], "finish_reason", None)
        name = getattr(reason, "name", str(reason))
        if name in SAFETY_FINISH_REASON_NAMES:
            return True
    return False


def _gemini_contents(history, text_parts, attachment):
    contents = []
    for turn in history:
        role = "user" if turn["role"] == "user" else "model"
        contents.append(gtypes.Content(role=role, parts=[gtypes.Part(text=turn["text"])]))
    parts = [gtypes.Part(text=p) for p in text_parts if p]
    if attachment:
        file_bytes, mime_type, _kind, _filename = attachment
        parts.append(gtypes.Part.from_bytes(data=file_bytes, mime_type=mime_type))
    contents.append(gtypes.Content(role="user", parts=parts))
    return contents


def _gemini_stream(system, history, text_parts, attachment):
    contents = _gemini_contents(history, text_parts, attachment)
    config = gtypes.GenerateContentConfig(
        system_instruction=system,
        temperature=0.7,
        thinking_config=gtypes.ThinkingConfig(thinking_level="low"),
    )

    index = _get_gemini_index()
    while True:
        model = GEMINI_MODELS[index]
        started = False
        blocked = False
        try:
            for attempt, delay in enumerate(RETRY_BACKOFF_SECONDS + [None]):
                try:
                    for chunk in gemini_client.models.generate_content_stream(
                        model=model, contents=contents, config=config
                    ):
                        token = chunk.text
                        if token:
                            started = True
                            yield token
                        elif _is_safety_blocked(chunk):
                            blocked = True
                    break
                except GeminiServerError as e:
                    if started or not _is_overload_error(e) or delay is None:
                        raise
                    logger.warning("%s overloaded (attempt %d), retrying in %ds", model, attempt + 1, delay)
                    time.sleep(delay)
            if not started:
                if blocked:
                    raise AISafetyBlocked(SAFETY_BLOCK_MESSAGE)
                raise AIUnavailable("No response was received. Please try again.")
            return
        except GeminiServerError as e:
            if started or not _is_overload_error(e) or index + 1 >= len(GEMINI_MODELS):
                logger.error("Gemini server error: %s", e)
                raise AIUnavailable(
                    "All available AI models are experiencing high demand right now. "
                    "Please try again in a few minutes."
                ) from e
            index += 1
            logger.warning("%s still overloaded -- switching to %s", model, GEMINI_MODELS[index])
            _advance_gemini_index(index)
        except GeminiClientError as e:
            code = getattr(e, "code", None)
            message = str(e)
            logger.warning("Gemini ClientError (status=%s): %s", code, message)
            if code == 429 or "RESOURCE_EXHAUSTED" in message or "quota" in message.lower():
                raise AIRateLimited(
                    "Itegeko has hit its AI rate/quota limit. Please wait a minute and try again."
                ) from e
            if code in (400, 401, 403) or "API key not valid" in message:
                raise AIUnavailable(
                    "There's a configuration problem with the AI service. Please contact the site administrator."
                ) from e
            raise AIUnavailable("The legal assistant service returned an error. Please try again.") from e
        except GeminiAPIError as e:
            logger.error("Gemini APIError: %s", e)
            raise AIUnavailable("The legal assistant is temporarily unavailable. Please try again shortly.") from e
