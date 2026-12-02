from django.contrib.auth.decorators import login_not_required
from django.db import connection
from django.http import HttpRequest, HttpResponse, JsonResponse
from django.shortcuts import render
from django.utils.dateparse import parse_date
from django.utils.translation import gettext_lazy as _
from django.views.decorators.http import require_GET
from django.views.generic import TemplateView

from . import cockpit, dashboard, navigation

CASH_VIEW = ("view", "period", "from", "to")  # asked for the cash dashboard


@require_GET
def home(request: HttpRequest) -> HttpResponse:
    """Finance and the director: the company on one screen (cockpit.py). Everyone else — and they too, by «Денежный
    вид» — the cash dashboard: money, sales, production and plans for a chosen period."""
    if request.user.has_perm("reporting.view_reportline") and not any(key in request.GET for key in CASH_VIEW):
        try:
            day = parse_date(request.GET.get("day", ""))
        except ValueError:  # a date that doesn't exist (31.02)
            day = None
        return render(request, "core/home_finance.html", {"cockpit": cockpit.build(request.user, day)})
    period = dashboard.period_from(request.GET)
    return render(request, "core/home.html", dashboard.build(request.user, period))


class ComingSoonView(TemplateView):
    """Stand-in page for an ERP module that has a menu entry but no implementation yet."""

    template_name = "core/coming_soon.html"

    def get_context_data(self, **kwargs):
        section, item = navigation.find(self.request.resolver_match.view_name)
        return super().get_context_data(
            title=item.label if item else _("Coming soon"),
            section=section.label if section else "",
            **kwargs,
        )


@login_not_required
@require_GET
def health(request: HttpRequest) -> JsonResponse:
    """Liveness/readiness probe for load balancers and uptime monitors."""
    with connection.cursor() as cursor:
        cursor.execute("SELECT 1")
    return JsonResponse({"status": "ok"})


def setup_transfer_page(request: HttpRequest) -> HttpResponse:
    """«Перенос настроек» (the superuser): download this copy's setup, or load one from another copy (local → server).
    A dry run first shows what would change; nothing is ever deleted."""
    from django.core.exceptions import PermissionDenied

    from . import setup_transfer

    if not request.user.is_superuser:
        raise PermissionDenied
    if request.method == "GET" and request.GET.get("download"):
        response = HttpResponse(setup_transfer.dumps(setup_transfer.export()), content_type="application/json")
        response["Content-Disposition"] = 'attachment; filename="setup.json"'
        return response
    report = error = None
    if request.method == "POST":
        upload = request.FILES.get("file")
        if upload is None:
            error = _("Choose the setup file.")
        elif upload.size > 20 * 1024 * 1024:
            error = _("The file is too large.")
        else:
            try:
                package = setup_transfer.read(upload.read())
            except setup_transfer.SetupError as problem:
                error = str(problem)
            else:
                report = setup_transfer.load(package, dry_run="dry_run" in request.POST)
    return render(request, "core/setup_transfer.html", {"report": report, "error": error})
