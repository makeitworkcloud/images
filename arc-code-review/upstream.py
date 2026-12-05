"""Fixed OpenCode transport for an adapter in the same pod."""

from base64 import b64encode
from contextlib import suppress
from http.client import HTTPConnection, HTTPException
import json
from socket import SHUT_RDWR
from threading import Timer
from time import monotonic

from review import MAX_REPLY, Rejected


class OutcomeUnknown(Rejected):
    """OpenCode may still be processing the request. Do not retry."""


def stop_io(sock):
    with suppress(OSError):
        sock.shutdown(SHUT_RDWR)


def generate(payload, *, username, password, timeout=30):
    if not username or not password or timeout <= 0:
        raise Rejected("upstream configuration unavailable")
    body = json.dumps(payload).encode("utf-8")
    auth = b64encode(f"{username}:{password}".encode()).decode("ascii")
    deadline = monotonic() + timeout
    conn = HTTPConnection("127.0.0.1", 4096, timeout=timeout)
    try:
        try:
            conn.connect()
        except OSError:
            raise Rejected("upstream connection unavailable") from None
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise Rejected("upstream connection deadline exceeded")
        timer = Timer(remaining, stop_io, args=(conn.sock,))
        timer.start()
        try:
            conn.request("POST", "/api/experimental/generate", body, {
                "Authorization": f"Basic {auth}",
                "Content-Type": "application/json",
                "Connection": "close",
            })
            with conn.getresponse() as response:
                if response.status != 200:
                    raise OutcomeUnknown("upstream status was not successful")
                reply = response.read(MAX_REPLY + 1)
                if len(reply) > MAX_REPLY or response.length not in (0, None):
                    raise OutcomeUnknown("invalid upstream response size")
                if monotonic() >= deadline:
                    raise OutcomeUnknown("upstream response deadline exceeded")
                return reply
        except (OSError, HTTPException):
            raise OutcomeUnknown("upstream response unavailable") from None
        finally:
            timer.cancel()
            timer.join()
    finally:
        conn.close()
