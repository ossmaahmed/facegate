"""Manager flags on a day, and a five minute default grace.

The two flag fields are how a day that broke a rule reaches the dashboard: a break that
ran past its window or was never ended, and a check-out nobody made.
"""
from django.db import migrations, models


def five_minute_grace(apps, schema_editor):
    """Grace was zero before the rule set; the agreed default is five minutes."""
    Schedule = apps.get_model("attendance", "Schedule")
    Schedule.objects.filter(grace_minutes=0).update(grace_minutes=5)


class Migration(migrations.Migration):

    dependencies = [
        ("attendance", "0006_default_schedule"),
    ]

    operations = [
        migrations.AddField(
            model_name="attendancerecord",
            name="flag",
            field=models.CharField(
                blank=True,
                choices=[
                    ("break_long", "Break ran past the window"),
                    ("break_not_ended", "Break was never ended"),
                    ("no_check_out", "No check-out"),
                ],
                default="",
                max_length=24,
            ),
        ),
        migrations.AddField(
            model_name="attendancerecord",
            name="flag_minutes",
            field=models.PositiveSmallIntegerField(default=0),
        ),
        migrations.AlterField(
            model_name="schedule",
            name="grace_minutes",
            field=models.PositiveSmallIntegerField(default=5),
        ),
        migrations.AlterField(
            model_name="attendancerecord",
            name="grace_minutes",
            field=models.PositiveSmallIntegerField(default=5),
        ),
        migrations.RunPython(five_minute_grace, migrations.RunPython.noop),
    ]
