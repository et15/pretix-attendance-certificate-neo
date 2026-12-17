import importlib

import pytest
from django.apps import apps
from django.utils.timezone import now
from django_scopes import scopes_disabled
from pretix.base.models import Event, Organizer

PLUGIN = "pretix_attendance_certificate_neo"
migration = importlib.import_module(
    "pretix_attendance_certificate_neo.migrations.0010_enable_for_organizers"
)


def _organizer(slug, organizer_plugins, *event_plugins):
    organizer = Organizer.objects.create(
        name=slug, slug=slug, plugins=organizer_plugins
    )
    for index, plugins in enumerate(event_plugins):
        Event.objects.create(
            organizer=organizer,
            name=f"{slug}{index}",
            slug=f"{slug}{index}",
            date_from=now(),
            plugins=plugins,
        )
    return organizer


@pytest.mark.django_db
def test_enables_plugin_for_organizers_that_use_it_in_an_event():
    with scopes_disabled():
        using = _organizer("using", "", "pretix.plugins.banktransfer", PLUGIN)
        keeps = _organizer("keeps", "pretix.plugins.banktransfer", PLUGIN)
        unused = _organizer("unused", "", "pretix.plugins.banktransfer")
        similar = _organizer("similar", "", PLUGIN + "_other")
        already = _organizer("already", PLUGIN, PLUGIN)

        migration.enable_for_organizers(apps, None)

        for organizer in (using, keeps, unused, similar, already):
            organizer.refresh_from_db()
    assert using.plugins == PLUGIN
    assert keeps.plugins == "pretix.plugins.banktransfer," + PLUGIN
    assert unused.plugins == ""
    assert similar.plugins == ""
    assert already.plugins == PLUGIN
