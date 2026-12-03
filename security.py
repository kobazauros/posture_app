"""Token encoding and session registry helpers for posture app auth."""

import os
import time
import base64
import hmac
import secrets
import json
from threading import Lock
from dotenv import load_dotenv

# Заставляем Python прочитать файл .env в текущей директории
load_dotenv()

# Вытаскиваем секретный ключ.
SECRET_WEB_TOKEN = os.getenv("SECRET_WEB_TOKEN", "")

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
SESSION_REGISTRY_PATH = os.path.join(BASE_DIR, "results", "session_registry.json")
_REGISTRY_LOCK = Lock()

def encode_token(user_id, lifetime_sec=None):
    """Issue a random, unguessable one-time link token for a user.

    The token carries no information: it is only valid if it matches the one
    registered for the user (see register_token / find_user_by_token).
    `user_id` and `lifetime_sec` are kept for call compatibility.
    """
    return secrets.token_urlsafe(32)


def find_user_by_token(token):
    """Return the user id the bot issued this token to, or None."""
    if not token or not isinstance(token, str):
        return None
    registry = load_session_registry()
    for user_id, entry in registry.items():
        if token_matches(entry, token):
            return user_id
    return None


def close_session_by_session_id(session_id):
    """Close and remove a session by its `session_id` from the registry.

    Returns True when an entry was removed, False otherwise.
    """
    if not session_id:
        return False
    registry = load_session_registry()
    for user_id, entry in list(registry.items()):
        if isinstance(entry, dict) and entry.get("session_id") == session_id:
            registry.pop(user_id, None)
            save_session_registry(registry)
            return True
    return False


def close_session_by_client_id(client_id):
    """Close and remove a session by `client_id` as a fallback.

    Returns True when an entry was removed, False otherwise.
    """
    if not client_id:
        return False
    registry = load_session_registry()
    for user_id, entry in list(registry.items()):
        if isinstance(entry, dict) and entry.get("client_id") == client_id:
            registry.pop(user_id, None)
            save_session_registry(registry)
            return True
    return False


def _ensure_registry_dir():
    """Create the session registry directory if needed."""
    os.makedirs(os.path.dirname(SESSION_REGISTRY_PATH), exist_ok=True)


def load_session_registry():
    """Load the session registry as a dictionary."""
    _ensure_registry_dir()
    try:
        with open(SESSION_REGISTRY_PATH, "r", encoding="utf-8") as file_handle:
            data = json.load(file_handle)
            return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_session_registry(registry):
    """Persist the session registry to disk."""
    _ensure_registry_dir()
    with _REGISTRY_LOCK:
        with open(SESSION_REGISTRY_PATH, "w", encoding="utf-8") as file_handle:
            json.dump(registry, file_handle, ensure_ascii=False, indent=2)


def register_token(user_id, token):
    """Store a newly issued token for a user id."""
    registry = load_session_registry()
    existing = registry.get(str(user_id)) if isinstance(registry, dict) else None
    # Preserve any existing claimed/session information for the same user_id
    # to avoid invalidating an active session when a new token is issued
    # (e.g., user pressed /start again). We only update the token value.
    if isinstance(existing, dict):
        if existing.get('token') != token:
            existing['token'] = token
            existing['claimed'] = False
        registry[str(user_id)] = existing
    else:
        registry[str(user_id)] = {
            "token": token,
            "claimed": False,
            "session_id": None,
            "client_id": None,
            "claimed_at": None,
        }
    save_session_registry(registry)


def token_matches(entry, token):
    """Return True only if `token` is exactly the token the bot issued for this entry.

    A token is trusted only when it matches the registered one.
    """
    issued = entry.get("token") if isinstance(entry, dict) else None
    if not issued or not token:
        return False
    return hmac.compare_digest(str(issued), str(token))


def is_strong_client_id(client_id):
    """A client id restores a session on its own, so only accept long random ids
    (UUID or 32+ hex chars from the browser's crypto API), never the old
    guessable `client_<time>_<random>` format."""
    return (
        isinstance(client_id, str)
        and 32 <= len(client_id) <= 64
        and not client_id.startswith("client_")
    )


def claim_token(token, client_id=None):
    """Mark a token as claimed and create a new session id."""
    if not is_strong_client_id(client_id):
        client_id = None
    user_id = find_user_by_token(token)
    if not user_id:
        return None, None

    registry = load_session_registry()
    entry = registry.get(user_id)
    if not entry or not token_matches(entry, token) or entry.get("claimed"):
        return None, None

    session_id = base64.urlsafe_b64encode(os.urandom(24)).decode().rstrip("=")
    entry["claimed"] = True
    entry["session_id"] = session_id
    if client_id:
        entry["client_id"] = client_id
        # Remove this client_id from any other user's session to prevent account collision in the same browser
        for other_id, other_entry in list(registry.items()):
            if other_id != user_id and isinstance(other_entry, dict) and other_entry.get("client_id") == client_id:
                other_entry["client_id"] = None
                registry[other_id] = other_entry

    entry["claimed_at"] = int(time.time())
    registry[user_id] = entry
    save_session_registry(registry)
    return user_id, session_id


def restore_session(client_id):
    """Restore a claimed session for a known client id."""
    if not is_strong_client_id(client_id):
        return None, None

    registry = load_session_registry()
    for user_id, entry in registry.items():
        if not isinstance(entry, dict):
            continue
        if entry.get("client_id") != client_id or not entry.get("claimed"):
            continue

        session_id = base64.urlsafe_b64encode(os.urandom(24)).decode().rstrip("=")
        entry["session_id"] = session_id
        entry["claimed_at"] = int(time.time())
        registry[user_id] = entry
        save_session_registry(registry)
        return user_id, session_id

    return None, None


def validate_session(session_id):
    """Validate a session id against the registry."""
    if not session_id:
        return None

    registry = load_session_registry()
    for user_id, entry in registry.items():
        if isinstance(entry, dict) and entry.get("session_id") == session_id:
            return user_id
    return None
