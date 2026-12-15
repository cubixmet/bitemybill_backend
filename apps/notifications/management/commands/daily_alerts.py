from django.core.management.base import BaseCommand, CommandError

from apps.notifications.daily import check_all
from apps.notifications.push import deliver_waiting


class Command(BaseCommand):
    help = "Make today's bills and statements, and send the reminders. For servers that use cron and not Celery beat."

    def handle(self, *args, **options):
        failed = check_all()
        deliver_waiting()
        if failed:
            raise CommandError(f"Some checks failed, see the log: {failed}")
        self.stdout.write("Done")
