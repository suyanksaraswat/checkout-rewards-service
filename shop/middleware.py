"""Request correlation across containers.

Every response carries X-Request-ID (the caller's or the load balancer's id, else a new one) and X-Instance
(this container's hostname). The id is attached to every log line written while handling the request, so one
request can be followed through the logs of N containers."""

import contextvars
import logging
import socket
import uuid

INSTANCE = socket.gethostname()
request_id = contextvars.ContextVar("request_id", default="-")


class RequestContextMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        rid = (request.headers.get("X-Request-ID") or "")[:128] or uuid.uuid4().hex
        token = request_id.set(rid)
        try:
            response = self.get_response(request)
        finally:
            request_id.reset(token)
        response["X-Request-ID"] = rid
        response["X-Instance"] = INSTANCE
        return response


class RequestContextFilter(logging.Filter):
    def filter(self, record):
        record.request_id = request_id.get()
        record.instance = INSTANCE
        return True
