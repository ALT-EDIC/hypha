import datetime
from zoneinfo import ZoneInfo

from django.conf import settings
from django.db import migrations, models
from django.utils import timezone

import hypha.apply.funds.defaults


def migrate_end_dates_to_end_of_day(apps, schema_editor):
    RoundBase = apps.get_model("funds", "RoundBase")
    database = schema_editor.connection.alias
    utc = ZoneInfo("UTC")
    project_timezone = ZoneInfo(settings.TIME_ZONE)

    for round_page in (
        RoundBase.objects.using(database)
        .exclude(end_date__isnull=True)
        .iterator()
    ):
        old_end_date = round_page.end_date
        if timezone.is_aware(old_end_date):
            old_end_date = old_end_date.astimezone(utc)

        round_page.end_date = timezone.make_aware(
            datetime.datetime.combine(old_end_date.date(), datetime.time.max),
            project_timezone,
        )
        round_page.save(using=database, update_fields=["end_date"])


class Migration(migrations.Migration):
    dependencies = [
        ("funds", "0144_add_second_pic_application_field"),
    ]

    operations = [
        migrations.AlterField(
            model_name="roundbase",
            name="end_date",
            field=models.DateTimeField(
                blank=True,
                default=hypha.apply.funds.defaults.default_round_end_datetime,
                help_text="When no end date is provided the round will remain open indefinitely.",
                null=True,
                verbose_name="end date",
            ),
        ),
        migrations.RunPython(
            migrate_end_dates_to_end_of_day,
            migrations.RunPython.noop,
        ),
        migrations.AlterField(
            model_name="roundbase",
            name="start_date",
            field=models.DateField(
                blank=True,
                default=timezone.localdate,
                null=True,
                verbose_name="start date",
            ),
        ),
    ]
