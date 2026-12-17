import json
from pathlib import Path

import pytest
from django.contrib.staticfiles import finders
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client
from django.urls import reverse
from django_scopes import scopes_disabled
from pretix.base.models import (
    Event,
    ItemMetaProperty,
    LogEntry,
    Organizer,
    Question,
    Team,
    User,
)
from pretix.base.pdf import variables_from_questions

from pretix_attendance_certificate_neo.editor_template import (
    EDITOR_TEMPLATE,
    PLACEHOLDERS_TEMPLATE,
    TemplatePatchError,
    organizer_template,
    patch_source,
)
from pretix_attendance_certificate_neo.models import AttendanceCertificateLayout
from pretix_attendance_certificate_neo.views.editor import (
    _merge_labels,
    organizer_data_field_variables,
)

PREFIX = "plugins:pretix_attendance_certificate_neo:"


def _editor_url(layout, organizer=None):
    return reverse(
        PREFIX + "organizer.layouts.editor",
        kwargs={
            "organizer": (organizer or layout.organizer).slug,
            "layout": layout.pk,
        },
    )


def _background_url(organizer, cached_file_id):
    return reverse(
        PREFIX + "organizer.layouts.editor.background",
        kwargs={"organizer": organizer.slug, "filename": str(cached_file_id)},
    )


def _other_event(event, slug="other"):
    return Event.objects.create(
        organizer=event.organizer,
        name="Other",
        slug=slug,
        date_from=event.date_from,
        plugins="pretix_attendance_certificate_neo",
    )


def _question(event, identifier, text, type=Question.TYPE_STRING):
    # pretix master names questions by `internal_name` ("data fields") instead
    # of the `question` text of current releases.
    fields = {f.name for f in Question._meta.get_fields()}
    name = {"question": text} if "question" in fields else {"internal_name": text}
    return Question.objects.create(
        event=event, type=type, identifier=identifier, **name
    )


def _organizer_admin_client(organizer, email="second@dummy.dummy"):
    user = User.objects.create_user(email, "second")
    team = Team.objects.create(
        organizer=organizer, can_change_organizer_settings=True, all_events=True
    )
    team.members.add(user)
    client = Client()
    client.force_login(user)
    return client


# --- page and permissions ---------------------------------------------------


@pytest.mark.django_db
def test_editor_page_is_an_organizer_page(organizer_client, event, organizer_layout):
    response = organizer_client.get(_editor_url(organizer_layout))
    assert response.status_code == 200
    content = response.rendered_content
    assert 'id="toolbox-content"' in content
    # Organizer navigation, no event navigation.
    assert (
        reverse(PREFIX + "organizer.layouts", kwargs={"organizer": "dummy"}) in content
    )
    assert "/control/event/dummy/dummy/" not in content
    # The name check of the event editor is there, too.
    assert 'id="attendance-certificate-name-check"' in content


@pytest.mark.django_db
def test_editor_page_leaves_no_temporary_event(
    organizer_client, event, organizer_layout
):
    with scopes_disabled():
        before = list(Event.objects.values_list("pk", flat=True))
    organizer_client.get(_editor_url(organizer_layout))
    with scopes_disabled():
        assert list(Event.objects.values_list("pk", flat=True)) == before


@pytest.mark.django_db
def test_editor_works_without_plugin_enabled_event(
    organizer_client, event, organizer_layout
):
    with scopes_disabled():
        event.disable_plugin("pretix_attendance_certificate_neo")
        event.save()
    assert organizer_client.get(_editor_url(organizer_layout)).status_code == 200


@pytest.mark.django_db
def test_editor_requires_organizer_permission(
    logged_in_client, event, organizer_layout
):
    # logged_in_client only has event permissions.
    response = logged_in_client.get(_editor_url(organizer_layout))
    assert response.status_code == 403


@pytest.mark.django_db
def test_editor_requires_login(client, event, organizer_layout):
    response = client.get(_editor_url(organizer_layout))
    assert response.status_code != 200


@pytest.mark.django_db
def test_saving_requires_organizer_permission(
    logged_in_client, event, organizer_layout
):
    response = logged_in_client.post(
        _editor_url(organizer_layout), {"data": "[]", "name": "Hijacked"}
    )
    assert response.status_code == 403
    organizer_layout.refresh_from_db()
    assert organizer_layout.name == "Organizer-wide"
    assert organizer_layout.layout != "[]"


@pytest.mark.django_db
def test_editor_does_not_open_event_templates(organizer_client, event, layout):
    url = _editor_url(layout, organizer=event.organizer)
    assert organizer_client.get(url).status_code == 404


@pytest.mark.django_db
def test_editor_does_not_open_templates_of_other_organizers(organizer_client, event):
    other = Organizer.objects.create(name="Other", slug="other")
    foreign = AttendanceCertificateLayout.objects.create(organizer=other, name="X")
    url = _editor_url(foreign, organizer=event.organizer)
    assert organizer_client.get(url).status_code == 404


# --- saving -------------------------------------------------------------------


@pytest.mark.django_db
def test_save_changes_layout_and_name_and_logs(
    organizer_client, event, organizer_layout
):
    data = json.dumps([{"type": "textarea", "content": "attendee_name"}])
    response = organizer_client.post(
        _editor_url(organizer_layout), {"data": data, "name": "Renamed"}
    )
    assert response.json() == {"status": "ok"}
    organizer_layout.refresh_from_db()
    assert organizer_layout.layout == data
    assert organizer_layout.name == "Renamed"
    with scopes_disabled():
        assert LogEntry.objects.filter(
            object_id=organizer_layout.pk,
            action_type="pretix.plugins.pretix_attendance_certificate_neo.layout.changed",
        ).exists()


# --- offered fields ---------------------------------------------------------


@pytest.mark.django_db
def test_questions_of_all_events_are_offered_merged_by_identifier(event):
    with scopes_disabled():
        other = _other_event(event)
        q1 = _question(event, "DIET", "Diet")
        _question(other, "DIET", "Food preferences")
        _question(other, "ROLE", "Role")
        upload = _question(other, "CV", "CV", type=Question.TYPE_FILE)
        variables = organizer_data_field_variables(event.organizer)
        # what pretix itself offers in an event, to compare the key format
        expected_key = next(
            k
            for k, v in variables_from_questions(sender=event).items()
            if not v.get("hidden")
        )
    assert expected_key in variables
    diet = variables[expected_key]
    _, _, names = diet["label"].partition(": ")
    assert sorted(names.split(" | ")) == ["Diet", "Food preferences"]
    assert len([k for k in variables if "DIET" in k]) == 1
    assert any("ROLE" in k for k in variables)
    assert not any(upload.identifier in k for k in variables)
    # database ids never match in another event
    assert f"question_{q1.pk}" not in variables


@pytest.mark.django_db
def test_editor_offers_questions_and_item_attributes_of_other_events(
    organizer_client, event, organizer_layout
):
    with scopes_disabled():
        other = _other_event(event)
        _question(other, "ROLE", "Role")
        ItemMetaProperty.objects.create(event=other, name="Room")
    content = organizer_client.get(_editor_url(organizer_layout)).rendered_content
    assert "ROLE" in content
    assert 'value="itemmeta:Room"' in content


@pytest.mark.django_db
def test_editor_offers_organizer_languages(organizer_client, event, organizer_layout):
    event.organizer.settings.locales = ["en", "de"]
    content = organizer_client.get(_editor_url(organizer_layout)).rendered_content
    assert 'id="toolbox-content-other-de"' in content


@pytest.mark.django_db
def test_placeholder_help_lists_questions_of_other_events(
    organizer_client, event, organizer_layout
):
    with scopes_disabled():
        _question(_other_event(event), "ROLE", "Role")
        ItemMetaProperty.objects.create(event=event, name="Room")
    response = organizer_client.get(_editor_url(organizer_layout) + "?placeholders=1")
    assert response.status_code == 200
    content = response.content.decode()
    assert "ROLE" in content
    assert "itemmeta:Room" in content
    assert "/control/event/dummy/dummy/" not in content


# --- preview ------------------------------------------------------------------


@pytest.mark.django_db
def test_preview_renders_a_pdf_and_leaves_no_temporary_event(
    organizer_client, event, organizer_layout
):
    with scopes_disabled():
        question = _question(_other_event(event), "ROLE", "Role")
        key = next(
            k
            for k, v in variables_from_questions(sender=question.event).items()
            if not v.get("hidden")
        )
        before = Event.objects.count()
    layout = json.loads(organizer_layout.layout)
    layout.append({**layout[0], "content": key})
    response = organizer_client.post(
        _editor_url(organizer_layout),
        {"preview": "true", "data": json.dumps(layout), "background": ""},
    )
    assert response.status_code == 200
    assert response["Content-Type"] == "application/pdf"
    assert response.content.startswith(b"%PDF")
    with scopes_disabled():
        assert Event.objects.count() == before


@pytest.mark.django_db
def test_preview_requires_organizer_permission(
    logged_in_client, event, organizer_layout
):
    response = logged_in_client.post(
        _editor_url(organizer_layout), {"preview": "true", "data": "[]"}
    )
    assert response.status_code == 403


# --- background -------------------------------------------------------------


@pytest.mark.django_db
def test_empty_background_is_served_to_the_uploading_session_only(
    organizer_client, event, organizer_layout
):
    response = organizer_client.post(
        _editor_url(organizer_layout),
        {"emptybackground": "true", "width": "210", "height": "297"},
    )
    result = response.json()
    assert result["status"] == "ok"
    assert result["url"] == _background_url(event.organizer, result["id"])

    pdf = organizer_client.get(result["url"])
    assert pdf.status_code == 200
    assert b"".join(pdf.streaming_content).startswith(b"%PDF")

    other_session = _organizer_admin_client(event.organizer)
    assert other_session.get(result["url"]).status_code == 403


@pytest.mark.django_db
def test_background_url_requires_organizer_permission(logged_in_client, event, layout):
    # A background this session made in the editor of an event template, so
    # pretix's session check passes; the user has no organizer permission.
    event_editor = reverse(
        PREFIX + "edit",
        kwargs={"organizer": "dummy", "event": event.slug, "layout": layout.pk},
    )
    result = logged_in_client.post(
        event_editor, {"emptybackground": "true", "width": "210", "height": "297"}
    ).json()
    assert result["status"] == "ok"
    url = _background_url(event.organizer, result["id"])
    assert logged_in_client.get(url).status_code == 403


@pytest.mark.django_db
@pytest.mark.parametrize(
    "size",
    [
        {"width": "abc", "height": "297"},
        {"width": "210"},
        {"width": "-1", "height": "297"},
        {"width": "NaN", "height": "297"},
    ],
)
def test_empty_background_rejects_invalid_sizes(
    organizer_client, event, organizer_layout, size
):
    response = organizer_client.post(
        _editor_url(organizer_layout), {"emptybackground": "true", **size}
    )
    assert response.json()["status"] == "error"


@pytest.mark.django_db
def test_background_upload_then_save(organizer_client, event, organizer_layout):
    pdf = Path(
        finders.find(
            "pretix_attendance_certificate_neo/empty_attendance_certificate.pdf"
        )
    ).read_bytes()
    result = organizer_client.post(
        _editor_url(organizer_layout),
        {"background": SimpleUploadedFile("bg.pdf", pdf, "application/pdf")},
    ).json()
    assert result["status"] == "ok"
    assert result["url"] == _background_url(event.organizer, result["id"])

    response = organizer_client.post(
        _editor_url(organizer_layout),
        {"data": organizer_layout.layout, "background": result["id"]},
    )
    assert response.json() == {"status": "ok"}
    organizer_layout.refresh_from_db()
    assert organizer_layout.background.read() == pdf


@pytest.mark.django_db
def test_background_upload_rejects_broken_pdf(
    organizer_client, event, organizer_layout
):
    result = organizer_client.post(
        _editor_url(organizer_layout),
        {
            "background": SimpleUploadedFile(
                "bg.pdf", b"not a pdf at all", "application/pdf"
            )
        },
    ).json()
    assert result["status"] == "error"


# --- patching pretix's templates --------------------------------------------


@pytest.mark.parametrize("name", [EDITOR_TEMPLATE, PLACEHOLDERS_TEMPLATE])
def test_pretix_templates_can_be_patched(name):
    # Fails when pretix changes one of the replaced spots.
    source = organizer_template(name).template.source
    assert "request.event" not in source
    assert "pretixcontrol/organizers/base.html" in source


@pytest.mark.parametrize(
    "labels,merged",
    [
        (["Question: Diet"], "Question: Diet"),
        (["Question: Diet", "Question: Food"], "Question: Diet | Food"),
        (["Question: A: B", "Question: A: C"], "Question: A: B | A: C"),
        (["Question: Diet", "Data field: Diet"], "Question: Diet | Data field: Diet"),
        (["Diet", "Food"], "Diet | Food"),
    ],
)
def test_merge_labels(labels, merged):
    assert _merge_labels(labels) == merged


def test_patch_fails_loudly_when_a_spot_is_missing():
    with pytest.raises(TemplatePatchError):
        patch_source(PLACEHOLDERS_TEMPLATE, "{% load i18n %}")
