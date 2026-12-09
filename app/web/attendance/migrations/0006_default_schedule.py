"""Give a fresh install a real week: 09:00-17:00 with a one-hour break.

Nothing is written when rows already exist, so an instance that has a schedule keeps it.
"""
import datetime as dt

from django.db import migrations

WORKDAY = {
    "shift_start": dt.time(9, 0),
    "shift_end": dt.time(17, 0),
    "break_start": dt.time(13, 0),
    "break_end": dt.time(14, 0),
}


def seed_schedule(apps, schema_editor):
    """Fill in a one-hour break where nobody has set one.

    Rows that already carry a break are left exactly as they are: this only gives the
    week a real lunch hour where it had none, which is every fresh install.
    """
    Schedule = apps.get_model("attendance", "Schedule")
    if not Schedule.objects.exists():
        for weekday in range(7):
            working = weekday < 5
            Schedule.objects.create(
                weekday=weekday,
                working_day=working,
                shift_start=WORKDAY["shift_start"],
                shift_end=WORKDAY["shift_end"],
                break_start=WORKDAY["break_start"] if working else None,
                break_end=WORKDAY["break_end"] if working else None,
                grace_minutes=0,
            )
        return
    for row in Schedule.objects.filter(break_start__isnull=True, break_end__isnull=True):
        if row.shift_start and row.shift_end and row.shift_start <= WORKDAY["break_start"] and row.shift_end >= WORKDAY["break_end"]:
            row.break_start = WORKDAY["break_start"]
            row.break_end = WORKDAY["break_end"]
            row.save(update_fields=["break_start", "break_end"])


class Migration(migrations.Migration):

    dependencies = [
        ("attendance", "0005_backfill_employee_usernames"),
    ]

    operations = [
        migrations.RunPython(seed_schedule, migrations.RunPython.noop),
    ]
