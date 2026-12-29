"""Sign-in link authentication for the standalone dashboard. Never used inside Django projects."""

import logging
import re
from collections.abc import Callable

from django.conf import settings
from django.http import HttpRequest, HttpResponse, HttpResponseForbidden, HttpResponseRedirect
from django.middleware.csrf import rotate_token
from django.utils.crypto import constant_time_compare, salted_hmac

from .auth import DashboardUser

SESSION_KEY = 'dashboard_token_fingerprint'

FORBIDDEN_PAGE = """<!doctype html>
<title>django-rq</title>
<p>Open the sign-in link printed in the terminal where you ran <code>django-rq run</code>.</p>
"""


def token_fingerprint(token: str) -> str:
    # The session cookie is signed, not encrypted, so it carries a keyed hash instead of the token.
    return salted_hmac('django_rq.dashboard.token', token).hexdigest()


class DashboardAuthMiddleware:
    """Let in browsers that opened the sign-in link; refuse everything else with a 403.

    Must come after AuthenticationMiddleware, whose `request.user` it replaces.
    """

    def __init__(self, get_response: Callable[[HttpRequest], HttpResponse]) -> None:
        self.get_response = get_response
        self.token = settings.DJANGO_RQ_TOKEN
        self.fingerprint = token_fingerprint(self.token)

    def __call__(self, request: HttpRequest) -> HttpResponse:
        # Only the printed link signs in: GET /?token=…, never a POST that could carry the token
        # into a state-changing view.
        if request.method == 'GET' and request.path == '/' and 'token' in request.GET:
            if constant_time_compare(request.GET['token'], self.token):
                # No cycle_key(): a signed-cookie session gets a new cookie value whenever its data
                # changes, so a cookie planted before sign-in never carries the fingerprint.
                rotate_token(request)
                request.session[SESSION_KEY] = self.fingerprint
            # Clears the token from the address bar. The browser may already have recorded the
            # original URL in its history.
            response = HttpResponseRedirect('/')
            response['Cache-Control'] = 'no-store'
            return response

        if constant_time_compare(request.session.get(SESSION_KEY, ''), self.fingerprint):
            request.user = DashboardUser()
            return self.get_response(request)

        return HttpResponseForbidden(FORBIDDEN_PAGE)


class RedactTokenFilter(logging.Filter):
    """Mask the token in runserver's request log lines."""

    pattern = re.compile(r'token=[^&\s"]+')

    def filter(self, record: logging.LogRecord) -> bool:
        record.msg = self.pattern.sub('token=***', record.getMessage())
        record.args = ()
        return True
