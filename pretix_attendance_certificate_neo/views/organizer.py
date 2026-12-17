from django.contrib import messages
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse
from django.utils.translation import gettext_lazy as _
from django.views.generic import CreateView, ListView, UpdateView
from pretix.control.permissions import OrganizerPermissionRequiredMixin
from pretix.control.views.organizer import OrganizerDetailViewMixin
from pretix.helpers.compat import CompatDeleteView

from pretix_attendance_certificate_neo.forms import OrganizerLayoutForm
from pretix_attendance_certificate_neo.models import AttendanceCertificateLayout


class OrganizerLayoutFormMixin:
    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["locales"] = self.request.organizer.settings.get("locales")
        return kwargs


class OrganizerLayoutListView(
    OrganizerDetailViewMixin, OrganizerPermissionRequiredMixin, ListView
):
    model = AttendanceCertificateLayout
    template_name = "pretix_attendance_certificate_neo/organizer_layout_list.html"
    permission = "organizer.settings.general:write"
    context_object_name = "layouts"

    def get_queryset(self):
        return self.request.organizer.attendance_certificate_layouts.filter(
            event__isnull=True
        ).order_by("name")

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        # Editing a template's content always happens through the per-event
        # editor (it needs a concrete event to anchor permissions/preview
        # data on) - any event of this organizer that has the plugin enabled
        # works equally well as that anchor.
        ctx["anchor_event"] = (
            self.request.organizer.events.filter(
                plugins__icontains="pretix_attendance_certificate_neo"
            )
            .order_by("date_from")
            .first()
        )
        ctx["layouts"] = [
            {"layout": layout, "active_events": list(layout.active_events.all())}
            for layout in ctx["layouts"]
        ]
        return ctx


class OrganizerLayoutCreateView(
    OrganizerLayoutFormMixin,
    OrganizerDetailViewMixin,
    OrganizerPermissionRequiredMixin,
    CreateView,
):
    model = AttendanceCertificateLayout
    template_name = "pretix_attendance_certificate_neo/organizer_layout_edit.html"
    permission = "organizer.settings.general:write"
    form_class = OrganizerLayoutForm

    def get_success_url(self):
        return reverse(
            "plugins:pretix_attendance_certificate_neo:organizer.layouts",
            kwargs={"organizer": self.request.organizer.slug},
        )

    def form_valid(self, form):
        form.instance.organizer = self.request.organizer
        messages.success(self.request, _("The template has been created."))
        ret = super().form_valid(form)
        form.instance.log_action(
            "pretix.plugins.pretix_attendance_certificate_neo.layout.changed",
            user=self.request.user,
            data={"name": form.instance.name},
        )
        return ret

    def form_invalid(self, form):
        messages.error(self.request, _("Your changes could not be saved."))
        return super().form_invalid(form)


class OrganizerLayoutUpdateView(
    OrganizerLayoutFormMixin,
    OrganizerDetailViewMixin,
    OrganizerPermissionRequiredMixin,
    UpdateView,
):
    model = AttendanceCertificateLayout
    template_name = "pretix_attendance_certificate_neo/organizer_layout_edit.html"
    permission = "organizer.settings.general:write"
    form_class = OrganizerLayoutForm
    context_object_name = "layout"

    def get_object(self, queryset=None):
        return get_object_or_404(
            AttendanceCertificateLayout,
            organizer=self.request.organizer,
            pk=self.kwargs.get("layout"),
        )

    def get_success_url(self):
        return reverse(
            "plugins:pretix_attendance_certificate_neo:organizer.layouts",
            kwargs={"organizer": self.request.organizer.slug},
        )

    def form_valid(self, form):
        messages.success(self.request, _("Your changes have been saved."))
        ret = super().form_valid(form)
        if form.has_changed():
            form.instance.log_action(
                "pretix.plugins.pretix_attendance_certificate_neo.layout.changed",
                user=self.request.user,
                data={k: str(form.cleaned_data.get(k)) for k in form.changed_data},
            )
        return ret

    def form_invalid(self, form):
        messages.error(self.request, _("Your changes could not be saved."))
        return super().form_invalid(form)


class OrganizerLayoutDeleteView(
    OrganizerDetailViewMixin, OrganizerPermissionRequiredMixin, CompatDeleteView
):
    model = AttendanceCertificateLayout
    template_name = "pretix_attendance_certificate_neo/organizer_layout_delete.html"
    permission = "organizer.settings.general:write"
    context_object_name = "layout"

    def get_object(self, queryset=None):
        return get_object_or_404(
            AttendanceCertificateLayout,
            organizer=self.request.organizer,
            pk=self.kwargs.get("layout"),
        )

    def get_success_url(self):
        return reverse(
            "plugins:pretix_attendance_certificate_neo:organizer.layouts",
            kwargs={"organizer": self.request.organizer.slug},
        )

    def post(self, request, *args, **kwargs):
        self.object = self.get_object()
        self.object.log_action(
            "pretix.plugins.pretix_attendance_certificate_neo.layout.deleted",
            user=self.request.user,
        )
        self.object.delete()
        messages.success(request, _("The template has been deleted."))
        return redirect(self.get_success_url())
