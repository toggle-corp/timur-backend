import datetime
import typing

from django.core.management import BaseCommand
from django.db import models, transaction
from django.utils import timezone

from apps.track.models import TimeEntry
from apps.user.models import User


class Command(BaseCommand):
    help = (
        "Move the join date of each person back to their first logged day when they logged before it, "
        "and set the leaving date of inactive people without one to their last logged day. Dry run unless --apply."
    )

    @typing.override
    def add_arguments(self, parser):
        parser.add_argument("--apply", action="store_true", help="Save the changes")

    @typing.override
    def handle(self, *_, apply: bool = False, **__):
        logged_range_map = {
            user_id: (first_date, last_date)
            for user_id, first_date, last_date in TimeEntry.get_logged_qs()
            .order_by()
            .values_list("user_id")
            .annotate(first_date=models.Min("date"), last_date=models.Max("date"))
        }
        changed_users = []
        for user in User.objects.order_by("pk"):
            first_date, last_date = logged_range_map.get(user.pk, (None, None))
            update_fields = []
            joined_date = timezone.localdate(user.date_joined)
            if first_date is not None and first_date < joined_date:
                user.date_joined = timezone.make_aware(datetime.datetime.combine(first_date, datetime.time.min))
                update_fields.append("date_joined")
                self.stdout.write(f"User {user.pk}: date_joined {joined_date} -> {first_date}")
            if not user.is_active and user.left_on is None:
                if last_date is None:
                    self.stdout.write(self.style.WARNING(f"User {user.pk}: inactive without logged days, left_on not set"))
                elif user.joined_on is not None and last_date < user.joined_on:
                    self.stdout.write(
                        self.style.WARNING(
                            f"User {user.pk}: last logged on {last_date}, before joining on {user.joined_on},"
                            " left_on not set",
                        ),
                    )
                else:
                    user.left_on = last_date
                    update_fields.append("left_on")
                    self.stdout.write(f"User {user.pk}: left_on -> {last_date}")
            if update_fields:
                changed_users.append((user, update_fields))

        if not apply:
            self.stdout.write(self.style.WARNING(f"Dry run: {len(changed_users)} users to change. Use --apply to save."))
            return
        with transaction.atomic():
            for user, update_fields in changed_users:
                # Skips User.save, which also rewrites the display name
                User.objects.filter(pk=user.pk).update(**{field: getattr(user, field) for field in update_fields})
        self.stdout.write(self.style.SUCCESS(f"{len(changed_users)} users changed"))
