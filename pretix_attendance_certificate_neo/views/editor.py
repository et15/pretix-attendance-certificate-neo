import json
from contextlib import contextmanager
from datetime import timedelta
from decimal import Decimal, InvalidOperation
from io import BytesIO

from django.contrib.staticfiles import finders
from django.core.exceptions import PermissionDenied
from django.core.files import File
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect
from django.template.response import TemplateResponse
from django.templatetags.static import static
from django.urls import reverse
from django.utils.crypto import get_random_string
from django.utils.functional import cached_property
from django.utils.timezone import now
from django.utils.translation import gettext_lazy as _
from pretix.base.models import CachedFile, ItemMetaProperty, OrderPosition
from pretix.base.pdf import Renderer, variables_from_questions
from pretix.control.permissions import EventPermissionRequiredMixin
from pretix.control.views.organizer import OrganizerDetailViewMixin
from pretix.control.views.pdf import BaseEditorView, PdfView
from pretix.helpers.database import rolledback_transaction
from pypdf import PdfReader, PdfWriter
from pypdf.errors import PdfReadError
from reportlab.lib import pagesizes
from reportlab.lib.units import mm
from reportlab.pdfgen import canvas

from pretix_attendance_certificate_neo.editor_template import (
    EDITOR_TEMPLATE,
    PLACEHOLDERS_TEMPLATE,
    organizer_editor_template,
    organizer_template,
)
from pretix_attendance_certificate_neo.models import (
    AttendanceCertificateLayout,
    name_conflict_error,
    taken_names,
)
from pretix_attendance_certificate_neo.render import MarkdownRenderer

PLUGIN = "pretix_attendance_certificate_neo"
ORGANIZER_PERMISSION = "organizer.settings.general:write"
# pretix's editor stores uploaded backgrounds as CachedFiles bound to the user
# session under this key and only accepts them on save if they are. It is
# pretix's key (not one of this plugin), so it has to stay as it is.
BACKGROUND_SESSION_KEY = "ticketoutput-pdf-background"


class LayoutEditorMixin:
    """What the event- and the organizer-level editor of a certificate
    template share. Needs `self.layout`."""

    def get_default_background(self):
        return static(f"{PLUGIN}/empty_attendance_certificate.pdf")

    def get_current_background(self):
        return (
            self.layout.background.url
            if self.layout and self.layout.background
            else self.get_default_background()
        )

    def post(self, request, *args, **kwargs):
        # Check a rename before BaseEditorView saves anything (background
        # included), so a rejected save leaves the template untouched.
        if "data" in request.POST and "name" in request.POST:
            error = name_conflict_error(self.layout, request.POST["name"])
            if error:
                return JsonResponse(
                    {"status": "error", "error_code": "name_taken", "error": str(error)}
                )
        return super().post(request, *args, **kwargs)

    def save_background(self, f: CachedFile):
        if (
            self.layout.background
            and AttendanceCertificateLayout.objects.filter(
                background=self.layout.background
            ).count()
            == 1
        ):
            self.layout.background.delete()
        self.layout.background.save("background.pdf", f.file)

    def save_layout(self):
        update_fields = ["layout"]
        self.layout.layout = self.request.POST.get("data")
        if "name" in self.request.POST:
            self.layout.name = self.request.POST.get("name")
            update_fields.append("name")
        self.layout.save(update_fields=update_fields)
        self.layout.log_action(
            action=f"pretix.plugins.{PLUGIN}.layout.changed",
            user=self.request.user,
            data={
                "layout": self.request.POST.get("data"),
                "name": self.request.POST.get("name"),
            },
        )

    def preview_variables(self):
        """Variables to add to the renderer for the preview only."""
        return {}

    def generate(
        self, op: OrderPosition, override_layout=None, override_background=None
    ):
        Renderer._register_fonts()

        buffer = BytesIO()
        if override_background:
            bgf = default_storage.open(override_background.name, "rb")
        elif isinstance(self.layout.background, File) and self.layout.background.name:
            bgf = default_storage.open(self.layout.background.name, "rb")
        else:
            bgf = open(  # noqa: SIM115 (the renderer reads it later)
                finders.find(f"{PLUGIN}/empty_attendance_certificate.pdf"), "rb"
            )
        r = MarkdownRenderer(
            self.request.event,
            override_layout or self.get_current_layout(),
            bgf,
        )
        for key, variable in self.preview_variables().items():
            r.variables.setdefault(key, variable)
        p = canvas.Canvas(buffer, pagesize=pagesizes.A4)
        r.draw_page(p, op.order, op)
        p.save()
        outbuffer = r.render_background(buffer, "Attendance Certificate")
        return "attendance-certificate.pdf", "application/pdf", outbuffer.read()

    def get_current_layout(self):
        return json.loads(self.layout.layout)

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx["name"] = self.layout.name
        ctx["name_check"] = {
            "taken": taken_names(self.layout),
            "message": str(
                _(
                    "Another active template of this event already uses this "
                    "name. Please choose a different name."
                )
                if self.layout.event_id
                else _(
                    "An event in which this template is active already has an "
                    "active template with this name. Please choose a different "
                    "name."
                )
            ),
        }
        return ctx

    @property
    def title(self):
        return _("Attendance Certificate layout")


def organizer_editor_url(layout):
    return reverse(
        f"plugins:{PLUGIN}:organizer.layouts.editor",
        kwargs={"organizer": layout.organizer.slug, "layout": layout.pk},
    )


class EditorView(LayoutEditorMixin, BaseEditorView):
    """Layout editor of an event's own template. Organizer-wide templates are
    edited in :class:`OrganizerEditorView`; their URLs here redirect there."""

    template_name = f"{PLUGIN}/editor.html"

    @classmethod
    def as_view(cls, **initkwargs):
        # Skip BaseEditorView's (= EventPermissionRequiredMixin's) hard-coded
        # event-only permission wrapping: whether an event- or organizer-level
        # permission is required depends on which layout is being targeted,
        # and that is only known once the `layout` kwarg (if any) is resolved
        # in dispatch() below.
        return super(EventPermissionRequiredMixin, cls).as_view(**initkwargs)

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            raise PermissionDenied()
        if self.layout.organizer_id:
            allowed = request.user.has_organizer_permission(
                request.organizer, ORGANIZER_PERMISSION, request=request
            )
        else:
            allowed = request.user.has_event_permission(
                request.organizer,
                request.event,
                "event.settings.general:write",
                request=request,
            )
        if not allowed:
            raise PermissionDenied(
                _("You do not have permission to view this content.")
            )
        if self.layout.organizer_id:
            return redirect(organizer_editor_url(self.layout))
        return super().dispatch(request, *args, **kwargs)

    @cached_property
    def layout(self):
        return get_object_or_404(
            AttendanceCertificateLayout.visible_to(self.request.event),
            pk=self.kwargs["layout"],
        )


def organizer_data_field_variables(organizer):
    """The question ("data field") variables of all events of `organizer`, as
    pretix offers them in an event's editor, merged by key.

    The key contains the question's identifier, which pretix resolves in the
    event a certificate is created for. An event without such a question
    prints nothing there. Keys that contain a question's database id
    (hidden in pretix's editor, kept for old layouts) are left out: they never
    match in another event."""
    merged = {}
    events = organizer.events.order_by("-date_from", "-pk").prefetch_related(
        "questions"
    )
    for event in events:
        for key, variable in variables_from_questions(sender=event).items():
            if variable.get("hidden"):
                continue
            entry = merged.setdefault(
                key,
                {
                    "editor_sample": variable["editor_sample"],
                    "labels": [],
                },
            )
            label = str(variable["label"])
            if label not in entry["labels"]:
                entry["labels"].append(label)
    return {
        key: {
            "label": _merge_labels(entry["labels"]),
            "editor_sample": entry["editor_sample"],
        }
        for key, entry in merged.items()
    }


def _merge_labels(labels):
    """One label for the same field in several events, e.g. "Question: Diet"
    and "Question: Food" -> "Question: Diet | Food"."""
    prefix = labels[0].partition(": ")[0] + ": "
    if len(labels) > 1 and all(label.startswith(prefix) for label in labels):
        return prefix + " | ".join(label[len(prefix) :] for label in labels)
    return " | ".join(labels)


def _sample_evaluator(sample):
    def evaluate(op, order, event):
        return str(sample)

    return evaluate


class OrganizerEditorView(LayoutEditorMixin, OrganizerDetailViewMixin, BaseEditorView):
    """Layout editor of an organizer-wide template, on an organizer page.

    pretix's editor needs an event for the variables, fonts and images it
    offers and for the preview's sample order. A temporary event of the
    organizer is created for that inside a transaction that is always rolled
    back (see :meth:`sandbox_event`), so nothing of it is ever saved.
    Questions are offered from all events of the organizer."""

    @classmethod
    def as_view(cls, **initkwargs):
        # Skip EventPermissionRequiredMixin: there is no event here.
        return super(EventPermissionRequiredMixin, cls).as_view(**initkwargs)

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated or not (
            request.user.has_organizer_permission(
                request.organizer, ORGANIZER_PERMISSION, request=request
            )
        ):
            raise PermissionDenied(
                _("You do not have permission to view this content.")
            )
        return super().dispatch(request, *args, **kwargs)

    @cached_property
    def layout(self):
        return get_object_or_404(
            AttendanceCertificateLayout,
            organizer=self.request.organizer,
            pk=self.kwargs["layout"],
        )

    _sandbox = None

    @contextmanager
    def sandbox_event(self):
        """A temporary event of the organizer, set as `request.event` while
        the block runs. Its database rows are rolled back afterwards."""
        if self._sandbox is not None:
            yield self._sandbox
            return
        organizer = self.request.organizer
        plugins = {PLUGIN}
        currency = None
        for event in organizer.events.order_by("-date_from").only(
            "plugins", "currency"
        ):
            plugins.update(p for p in (event.plugins or "").split(",") if p)
            currency = currency or event.currency
        with rolledback_transaction():
            event = organizer.events.create(
                name=str(_("Sample event")),
                slug=f"{PLUGIN[:20]}-{get_random_string(8).lower()}",
                date_from=now(),
                plugins=",".join(sorted(plugins)),
                **({"currency": currency} if currency else {}),
            )
            self._sandbox = self.request.event = event
            try:
                yield event
            finally:
                self._sandbox = None
                del self.request.event

    @cached_property
    def data_field_variables(self):
        return organizer_data_field_variables(self.request.organizer)

    def get_variables(self):
        with self.sandbox_event():
            variables = super().get_variables()
        for key, variable in self.data_field_variables.items():
            variables.setdefault(key, variable)
        return variables

    def preview_variables(self):
        # Show the sample answer instead of nothing: the preview's sample
        # order has no answers.
        return {
            key: {**variable, "evaluate": _sample_evaluator(variable["editor_sample"])}
            for key, variable in self.data_field_variables.items()
        }

    def get_context_data(self, **kwargs):
        with self.sandbox_event():
            ctx = super().get_context_data(**kwargs)
        ctx["pretix_editor_base"] = organizer_template(EDITOR_TEMPLATE)
        ctx["editor_item_meta_properties"] = self.item_meta_properties()
        ctx["editor_locales"] = self.request.organizer.settings.locales
        return ctx

    def item_meta_properties(self):
        """Item attributes of all events of the organizer, by name."""
        names = (
            ItemMetaProperty.objects.filter(event__organizer=self.request.organizer)
            .order_by("name")
            .values_list("name", flat=True)
            .distinct()
        )
        return [{"name": name} for name in names]

    def render_to_response(self, context, **response_kwargs):
        return TemplateResponse(
            self.request, organizer_editor_template(), context, **response_kwargs
        )

    def get_placeholders_help(self, request):
        ctx = {
            "variables": self.get_variables(),
            "editor_item_meta_properties": self.item_meta_properties(),
        }
        return HttpResponse(
            organizer_template(PLACEHOLDERS_TEMPLATE).render(ctx, request)
        )

    def post(self, request, *args, **kwargs):
        if "emptybackground" in request.POST:
            return self.empty_background()
        if "background" in request.FILES:
            return self.upload_background()
        if "preview" in request.POST:
            with self.sandbox_event():
                return super().post(request, *args, **kwargs)
        return super().post(request, *args, **kwargs)

    # pretix's handling of these two requests returns a URL that needs an
    # event, so they are handled here, with an organizer-level URL.

    def _background_response(self, cached_file):
        return JsonResponse(
            {
                "status": "ok",
                "id": cached_file.id,
                "url": reverse(
                    f"plugins:{PLUGIN}:organizer.layouts.editor.background",
                    kwargs={
                        "organizer": self.request.organizer.slug,
                        "filename": str(cached_file.id),
                    },
                ),
            }
        )

    def _cached_background(self):
        cached_file = CachedFile(
            web_download=True,
            expires=now() + timedelta(days=7),
            date=now(),
            filename="background_preview.pdf",
            type="application/pdf",
        )
        cached_file.bind_to_session(self.request, BACKGROUND_SESSION_KEY)
        return cached_file

    def empty_background(self):
        try:
            width, height = (
                Decimal(self.request.POST.get(key, "")) * Decimal(mm)
                for key in ("width", "height")
            )
        except InvalidOperation:
            width = height = None
        if not all(v is not None and v.is_finite() and v > 0 for v in (width, height)):
            return JsonResponse(
                {"status": "error", "error": str(_("Invalid height/width given."))}
            )
        writer = PdfWriter()
        writer.add_blank_page(
            width=width.quantize(Decimal("0.00001")),
            height=height.quantize(Decimal("0.00001")),
        )
        buffer = BytesIO()
        writer.write(buffer)
        cached_file = self._cached_background()
        cached_file.save()
        cached_file.file.save("empty.pdf", ContentFile(buffer.getvalue()))
        return self._background_response(cached_file)

    def upload_background(self):
        error, upload = self.process_upload()
        if error:
            return JsonResponse({"status": "error", "error": error})
        try:
            PdfReader(BytesIO(upload.read()), strict=False)
        except PdfReadError as e:
            return JsonResponse(
                {
                    "status": "error",
                    "error": _(
                        "Unfortunately, we were unable to process this PDF "
                        "file ({reason})."
                    ).format(reason=str(e)),
                }
            )
        upload.seek(0)
        cached_file = self._cached_background()
        cached_file.file = upload
        cached_file.save()
        return self._background_response(cached_file)


class OrganizerEditorBackgroundView(PdfView):
    """A background PDF uploaded (not yet saved) in the organizer-level editor.
    Like pretix's own view, only for the session that uploaded it."""

    def get(self, request, *args, **kwargs):
        if not request.user.is_authenticated or not (
            request.user.has_organizer_permission(
                request.organizer, ORGANIZER_PERMISSION, request=request
            )
        ):
            raise PermissionDenied()
        return super().get(request, *args, **kwargs)
