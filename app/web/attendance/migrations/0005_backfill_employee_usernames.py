import re

from django.db import migrations


def backfill_usernames(apps, schema_editor):
    """Give every employee that has no username one built from their name.

    The username column arrived with employee sign-in, and it was added empty. Anyone
    on the staff list from before that point could never sign in, and a password reset
    only handed them a password: the reset window showed an empty username next to it.
    """
    Employee = apps.get_model("attendance", "Employee")
    taken = set()
    for employee in Employee.objects.all().order_by("id"):
        existing = (employee.username or "").strip()
        if existing:
            taken.add(existing.lower())
            continue
        base = re.sub(r"[^a-z0-9]+", ".", (employee.name or "").strip().lower()).strip(".")[:40] or "employee"
        candidate = base
        suffix = 1
        while candidate.lower() in taken:
            suffix += 1
            candidate = f"{base}{suffix}"
        Employee.objects.filter(pk=employee.pk).update(username=candidate)
        taken.add(candidate.lower())


class Migration(migrations.Migration):

    dependencies = [
        ("attendance", "0004_employee_deleted_at"),
    ]

    operations = [
        migrations.RunPython(backfill_usernames, migrations.RunPython.noop),
    ]
