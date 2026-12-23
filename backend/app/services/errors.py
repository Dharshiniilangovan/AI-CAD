from __future__ import annotations


class ServiceError(Exception):
    """Base for business-rule errors; mapped to HTTP responses in app.main."""

    status_code = 500


class NotFound(ServiceError):
    status_code = 404


class Conflict(ServiceError):
    status_code = 409


class Invalid(ServiceError):
    status_code = 422


class BadGateway(ServiceError):
    """A service we depend on answered, but with something unusable."""

    status_code = 502


class Unavailable(ServiceError):
    status_code = 503
