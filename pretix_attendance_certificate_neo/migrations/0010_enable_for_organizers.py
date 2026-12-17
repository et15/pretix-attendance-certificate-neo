# Adapted from pretix's own switch of the bank transfer plugin to hybrid level:
# pretix/plugins/banktransfer/migrations/0012_org_level_plugin.py
# (https://github.com/pretix/pretix, AGPLv3 with additional terms).

from django.db import migrations
from django.db.models import Exists, OuterRef

PLUGIN = "pretix_attendance_certificate_neo"


def enable_for_organizers(apps, schema_editor):
    """The plugin became a hybrid (event + organizer) plugin, which pretix only
    treats as active in an event if it is enabled for the organizer as well.
    Enable it for every organizer that already uses it in an event, so existing
    installations keep working after the update."""
    Event = apps.get_model("pretixbase", "Event")
    Organizer = apps.get_model("pretixbase", "Organizer")
    candidates = Organizer.objects.filter(
        Exists(
            Event.objects.filter(organizer_id=OuterRef("pk"), plugins__contains=PLUGIN)
        )
    )
    for organizer in candidates:
        # plugins__contains also matches names that merely contain ours.
        if not Event.objects.filter(organizer=organizer).filter(
            plugins__regex=rf"(^|,){PLUGIN}(,|$)"
        ).exists():
            continue
        plugins = [p for p in organizer.plugins.split(",") if p]
        if PLUGIN not in plugins:
            organizer.plugins = ",".join([*plugins, PLUGIN])
            organizer.save(update_fields=["plugins"])


class Migration(migrations.Migration):
    dependencies = [
        ("pretix_attendance_certificate_neo", "0009_remove_layout_default"),
        ("pretixbase", "0287_organizer_plugins"),
    ]

    operations = [
        migrations.RunPython(enable_for_organizers, migrations.RunPython.noop),
    ]
