"""Register the incremental community-rebuild job in django-celery-beat.

The periodic task lives in the database so an operator can pause or change
its interval without a deployment. When django-celery-beat is not installed
(a local dev venv), settings keeps a static Celery beat schedule instead and
this command is a safe no-op.
"""

from django.apps import apps
from django.conf import settings
from django.core.management.base import BaseCommand


class Command(BaseCommand):
    help = "Register the community rebuild periodic task in django-celery-beat."

    def handle(self, *args, **options):
        if not apps.is_installed("django_celery_beat"):
            self.stdout.write(
                "django-celery-beat is not installed; using the static "
                "CELERY_BEAT_SCHEDULE from settings."
            )
            return

        IntervalSchedule = apps.get_model("django_celery_beat", "IntervalSchedule")
        PeriodicTask = apps.get_model("django_celery_beat", "PeriodicTask")

        minutes = max(1, getattr(settings, "COMMUNITY_REBUILD_MINUTES", 60))
        interval, _created = IntervalSchedule.objects.get_or_create(
            every=minutes,
            period=IntervalSchedule.MINUTES,
        )
        task, created = PeriodicTask.objects.update_or_create(
            name="Schedule community rebuilds",
            defaults={
                "task": "documents.schedule_community_rebuilds",
                "interval": interval,
                "enabled": True,
            },
        )

        self.stdout.write(
            f"{'Created' if created else 'Updated'} periodic task "
            f"\"{task.name}\" every {minutes} minute(s)."
        )
