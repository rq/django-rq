"""URL configuration for the standalone dashboard with `--auth link`.

Only the admin URL names the dashboard templates reverse are kept. The full admin isn't mounted:
its login, password change and model pages need user and session tables this mode doesn't have.
"""

from django.contrib.auth.views import LogoutView
from django.urls import include, path
from django.views.decorators.http import require_POST
from django.views.generic import RedirectView

admin_patterns = (
    [
        # Every page's "Home" breadcrumb points here; admin/index.html would query LogEntry.
        path('', RedirectView.as_view(url='/'), name='index'),
        # Django 4.2's LogoutView still accepts GET.
        path('logout/', require_POST(LogoutView.as_view(next_page='/')), name='logout'),
    ],
    'admin',
)

urlpatterns = [
    path('admin/', include(admin_patterns)),
    path('', include('django_rq.urls')),
]
