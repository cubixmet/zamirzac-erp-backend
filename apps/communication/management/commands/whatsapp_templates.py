"""Show the approval status of the WhatsApp templates; --submit sends new ones to Meta for approval."""

import urllib.error

from django.core.management.base import BaseCommand, CommandError

from apps.communication.services.templates import submit_templates, sync_templates


class Command(BaseCommand):
    help = __doc__

    def add_arguments(self, parser):
        parser.add_argument("--submit", action="store_true")

    def handle(self, *args, **options):
        try:
            result = submit_templates() if options["submit"] else sync_templates()
        except urllib.error.HTTPError as err:
            raise CommandError(f"Meta answered {err.code}: {err.read().decode('utf-8', 'replace')[:500]}") from err
        except (RuntimeError, OSError) as err:
            raise CommandError(str(err)) from err
        for name, status in result.items():
            self.stdout.write(f"{name}: {status}")
