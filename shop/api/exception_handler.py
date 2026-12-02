import logging

from rest_framework import exceptions, status
from rest_framework.response import Response
from rest_framework.views import exception_handler as drf_default

from shop.errors import DomainError

logger = logging.getLogger(__name__)

DRF_CODES = {
    exceptions.ParseError: "MALFORMED_REQUEST",
    exceptions.UnsupportedMediaType: "UNSUPPORTED_MEDIA_TYPE",
    exceptions.MethodNotAllowed: "METHOD_NOT_ALLOWED",
    exceptions.NotFound: "NOT_FOUND",
    exceptions.NotAcceptable: "NOT_ACCEPTABLE",
    exceptions.Throttled: "RATE_LIMITED",
}


def error_response(status_code: int, code: str, message: str, details: dict | None = None) -> Response:
    return Response({"error": {"code": code, "message": message, "details": details or {}}}, status=status_code)


def handle(exc, context):
    if isinstance(exc, DomainError):
        return error_response(exc.status, exc.code, exc.message, exc.details)

    if isinstance(exc, exceptions.ValidationError):
        return error_response(
            status.HTTP_400_BAD_REQUEST, "VALIDATION_ERROR", "Request body is invalid.", {"fields": exc.detail}
        )

    response = drf_default(exc, context)
    if response is not None:
        code = next((c for cls, c in DRF_CODES.items() if isinstance(exc, cls)), "REQUEST_ERROR")
        message = exc.detail if isinstance(getattr(exc, "detail", None), str) else str(exc)
        wrapped = error_response(response.status_code, code, str(message))
        if "Retry-After" in response:
            wrapped["Retry-After"] = response["Retry-After"]
        return wrapped

    logger.exception("Unhandled error", exc_info=exc)
    return error_response(status.HTTP_500_INTERNAL_SERVER_ERROR, "INTERNAL_ERROR", "Unexpected server error.")
