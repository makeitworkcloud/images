"""One review operation; the cluster-internal HTTP server is a separate concern."""

import json
import re
from threading import Lock

from review import MAX_REQUEST, Rejected, authorized, review
from upstream import OutcomeUnknown


def respond(start_response, status, data):
    body = json.dumps(data).encode("utf-8")
    start_response(status, [
        ("Content-Type", "application/json"),
        ("Content-Length", str(len(body))),
        ("Cache-Control", "no-store"),
    ])
    return [body]


def review_app(*, key, repository, policy, model, generate):
    slot = Lock()

    def app(environ, start_response):
        def error(status, message):
            return respond(start_response, status, {"error": message})

        if environ["PATH_INFO"] != "/review" or environ.get("QUERY_STRING"):
            return error("404 Not Found", "not found")
        if environ["REQUEST_METHOD"] != "POST":
            return error("405 Method Not Allowed", "use POST")

        scheme, _, credential = environ.get("HTTP_AUTHORIZATION", "").partition(" ")
        if scheme.lower() != "bearer" or not authorized(credential.encode("latin-1"), key):
            return error("401 Unauthorized", "unauthorized")
        if environ.get("CONTENT_TYPE") != "application/json":
            return error("415 Unsupported Media Type", "expected JSON")
        size = environ.get("CONTENT_LENGTH", "")
        if not re.fullmatch(r"[1-9][0-9]{0,8}", size):
            return error("400 Bad Request", "invalid content length")
        size = int(size)
        if size > MAX_REQUEST:
            return error("413 Content Too Large", "request too large")
        if not slot.acquire(blocking=False):
            return error("503 Service Unavailable", "review unavailable")

        try:
            body = environ["wsgi.input"].read(size)
        except OSError:
            body = b""
        if len(body) != size:
            slot.release()
            return error("400 Bad Request", "incomplete request")

        try:
            result = review(
                body, credential.encode("latin-1"), expected_key=key,
                repository=repository, policy=policy, model=model, generate=generate,
            )
        except OutcomeUnknown:
            # Do not free the slot while OpenCode may still be generating.
            return error("503 Service Unavailable", "upstream outcome unknown")
        except Rejected:
            slot.release()
            return error("422 Unprocessable Content", "no review verdict")
        slot.release()
        return respond(start_response, "200 OK", result)

    return app
