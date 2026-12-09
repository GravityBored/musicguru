"""Describe failed API calls the same way everywhere.

A log line for a failed call should say what actually happened: the HTTP status
and what it means, the service's own error message when it sends one, or the
exact network problem (no response in time, DNS failure, connection refused).
Not a guess ("timed out" for a rate limit) and not a silent "no result".

Secrets never reach the log: API keys and tokens in a URL or message are
replaced with "***".
"""
import json
import re
from http import HTTPStatus

import requests

# Query parameters / headers that carry credentials in the services we call.
_SECRET = re.compile(
    r"(?i)\b(api_key|api_sig|sk|token|x-plex-token|access_token|client_secret|password)"
    r"(=|%3D|:\s*)([^&\s'\",)]+)"
)


def redact(text) -> str:
    return _SECRET.sub(lambda m: f"{m.group(1)}{m.group(2)}***", str(text))


def _phrase(status: int) -> str:
    try:
        return HTTPStatus(status).phrase
    except ValueError:
        return ""


def _service_message(body: str) -> str:
    """The error text a service put in its body, if any. Handles the shapes our
    services use: Last.fm {"error": 33, "message": "..."}, MusicBrainz
    {"error": "..."}, and plain text/HTML (first line, tags stripped)."""
    body = (body or "").strip()
    if not body:
        return ""
    try:
        data = json.loads(body)
    except ValueError:
        data = None
    if isinstance(data, dict):
        code, msg = data.get("error"), data.get("message") or data.get("error_description")
        if msg and code not in (None, ""):
            return f"error {code}: {msg}"
        if isinstance(code, str):
            return code
        if msg:
            return str(msg)
        if isinstance(code, dict):  # {"error": {"status": .., "message": ..}}
            return str(code.get("message") or code)
    text = re.sub(r"<[^>]+>", " ", body)
    text = re.sub(r"\s+", " ", text).strip()
    return text[:160]


def describe_response(r) -> str:
    """'HTTP 503 Service Unavailable: <the service's message>'."""
    status = getattr(r, "status_code", None) or getattr(r, "status", None)
    out = f"HTTP {status}"
    phrase = _phrase(int(status)) if status else ""
    if phrase:
        out += f" {phrase}"
    try:
        body = r.text if isinstance(getattr(r, "text", None), str) else ""
    except Exception:
        body = ""
    msg = _service_message(body)
    if msg:
        out += f": {msg}"
    return redact(out)


def describe_exception(e: BaseException, timeout=None) -> str:
    """A request that raised instead of answering."""
    if isinstance(e, requests.HTTPError) and e.response is not None:
        return describe_response(e.response)
    if isinstance(e, requests.Timeout):
        what = "no response" if isinstance(e, requests.ReadTimeout) else "could not connect"
        return f"{what} within {timeout:g} s (timeout)" if timeout else f"{what} in time (timeout)"
    if isinstance(e, requests.ConnectionError):
        # requests buries the cause in "...Max retries exceeded... (Caused by X(...))".
        s = str(e)
        m = re.search(r"Caused by (\w+)\((.*)\)\)?$", s)
        cause = m.group(2) if m else s
        for needle, label in (("Name or service not known", "DNS lookup failed"),
                              ("Temporary failure in name resolution", "DNS lookup failed"),
                              ("Connection refused", "connection refused"),
                              ("Network is unreachable", "network unreachable"),
                              ("CERTIFICATE_VERIFY_FAILED", "TLS certificate not trusted")):
            if needle in s:
                return redact(f"could not connect: {label}")
        return redact(f"could not connect: {cause[:200]}")
    if isinstance(e, RuntimeError):  # raised by our own code with a ready description
        return redact(str(e))
    if isinstance(e, ValueError) and "JSON" in type(e).__name__ + str(e):
        return "response was not valid JSON"
    return redact(f"{type(e).__name__}: {e}")
