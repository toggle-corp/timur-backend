import typing

from django.core.management.base import BaseCommand, CommandError

from apps.user.groups import MissingPermissionsError, sync_groups


class Command(BaseCommand):
    help = "Make the admin groups and their permissions match apps/user/groups.py. Leaves user memberships alone"

    @typing.override
    def add_arguments(self, parser):
        parser.add_argument("--dry-run", action="store_true", help="Print the changes without making them")

    @typing.override
    def handle(self, *_, **options):
        dry_run = options["dry_run"]
        try:
            changes = sync_groups(dry_run=dry_run)
        except MissingPermissionsError as e:
            raise CommandError(str(e)) from e
        for change in changes:
            for line in change.lines():
                self.stdout.write(line)
        if not changes:
            self.stdout.write("The groups match the group map.")
        elif dry_run:
            self.stdout.write(self.style.WARNING("Dry run: nothing was changed."))
        else:
            self.stdout.write(self.style.SUCCESS("Synced the groups."))
