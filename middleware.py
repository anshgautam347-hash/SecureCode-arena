"""Security middleware for SecureCode Arena."""
from django.conf import settings


class ContentSecurityPolicyMiddleware:
    """Attach a strict Content-Security-Policy header compatible with the frontend.

    Public and exam routes forbid inline scripts and styles (only 'self' and Google Fonts).
    Django's built-in admin (/admin/) relies on inline scripts/styles, so it receives a
    scoped admin policy while still blocking framing, plugins, and external scripts.
    """

    PUBLIC_POLICY = (
        "default-src 'self'; "
        "script-src 'self'; "
        "style-src 'self' https://fonts.googleapis.com; "
        "font-src 'self' https://fonts.gstatic.com; "
        "img-src 'self' data:; "
        "connect-src 'self'; "
        "frame-ancestors 'none'; "
        "base-uri 'self'; "
        "form-action 'self'; "
        "object-src 'none'"
    )

    ADMIN_POLICY = (
        "default-src 'self'; "
        "script-src 'self' 'unsafe-inline'; "
        "style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data:; "
        "connect-src 'self'; "
        "frame-ancestors 'none'; "
        "base-uri 'self'; "
        "form-action 'self'; "
        "object-src 'none'"
    )

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        if "Content-Security-Policy" not in response:
            admin_prefix = getattr(settings, "ADMIN_URL_PREFIX", "/admin/")
            if request.path.startswith(admin_prefix):
                response["Content-Security-Policy"] = self.ADMIN_POLICY
            else:
                response["Content-Security-Policy"] = self.PUBLIC_POLICY
        return response
