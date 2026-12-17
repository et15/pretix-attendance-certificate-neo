"""Organizer-level variants of pretix's PDF editor templates.

pretix's layout editor templates (``pretixcontrol/pdf/index.html`` and
``pretixcontrol/pdf/placeholders.html``) are written for event pages: they
extend the event page layout and read a few things from ``request.event``.
Instead of keeping a copy that drifts from pretix, the templates are loaded
from pretix at runtime and exactly these spots are replaced. If pretix
changes one of them, :class:`TemplatePatchError` is raised (and the tests
fail), so the patch is noticed instead of silently breaking the editor.
"""

from functools import cache

from django.template import engines
from django.template.loader import get_template

EDITOR_TEMPLATE = "pretixcontrol/pdf/index.html"
PLACEHOLDERS_TEMPLATE = "pretixcontrol/pdf/placeholders.html"

# Page layout: organizer pages instead of event pages (organizer sidebar).
_EXTENDS = (
    '{% extends "pretixcontrol/event/base.html" %}',
    '{% extends "pretixcontrol/organizers/base.html" %}',
)
# Item attributes exist per event; the view passes those of all events.
_ITEM_META = (
    "request.event.item_meta_properties.all",
    "editor_item_meta_properties",
)

_REPLACEMENTS = {
    EDITOR_TEMPLATE: (
        _EXTENDS,
        # pretix also serves the editor's font CSS without an event.
        (
            '{% url "control:pdf.css" organizer=request.organizer.slug '
            "event=request.event.slug %}",
            '{% url "control:pdf.css" %}',
        ),
        _ITEM_META,
        # Languages of the multilingual text fields: the organizer's.
        ("request.event.settings.locales", "editor_locales"),
    ),
    PLACEHOLDERS_TEMPLATE: (_EXTENDS, _ITEM_META),
}

# Adds the client-side check of the template name (see editor.html).
_NAME_CHECK_JS = "pretix_attendance_certificate_neo/editor_name_check.js"
_ORGANIZER_EDITOR = """{% extends pretix_editor_base %}
{% load static %}
{% block content %}
    {{ block.super }}
    {{ name_check|json_script:"attendance-certificate-name-check" }}
    <script type="text/javascript" src="{% static "NAME_CHECK_JS" %}"></script>
{% endblock %}
""".replace("NAME_CHECK_JS", _NAME_CHECK_JS)


class TemplatePatchError(RuntimeError):
    """pretix's template no longer contains a spot that has to be replaced."""


def _engine():
    return engines["django"]


def patch_source(name, source):
    """Replace the event-bound spots of pretix's template `name` in `source`.
    Every spot has to occur exactly once."""
    for old, new in _REPLACEMENTS[name]:
        count = source.count(old)
        if count != 1:
            raise TemplatePatchError(
                f"Expected {old!r} exactly once in pretix's {name}, found it "
                f"{count} times. The organizer-level layout editor has to be "
                "adapted to this pretix version."
            )
        source = source.replace(old, new)
    return source


@cache
def organizer_template(name):
    """pretix's template `name`, patched for organizer pages."""
    source = get_template(name).template.source
    return _engine().from_string(patch_source(name, source))


@cache
def organizer_editor_template():
    """The organizer-level layout editor page. Its context needs
    `pretix_editor_base` (see :func:`organizer_template`)."""
    return _engine().from_string(_ORGANIZER_EDITOR)
