from django.db import migrations, models
from ulid import ULID

import utils.ulid

CHUNK_SIZE = 1000


def fill_client_ids(apps, _schema_editor):
    """
    Give every quote a new ULID, in chunks of ids, starting from the lowest id
    """
    model = apps.get_model("standup", "Quote")
    last_pk = None
    while True:
        queryset = model.objects.order_by("pk").only("pk")
        if last_pk is not None:
            queryset = queryset.filter(pk__gt=last_pk)
        rows = list(queryset[:CHUNK_SIZE])
        if not rows:
            break
        for row in rows:
            row.client_id = str(ULID())
        model.objects.bulk_update(rows, ["client_id"])
        last_pk = rows[-1].pk
    missing = model.objects.filter(client_id__isnull=True).count()
    if missing:
        raise RuntimeError(f"{missing} quotes have no client id")


def client_id_field(**kwargs):
    return models.CharField(
        max_length=26,
        help_text='ULID. Clients use it to match the records they create',
        **kwargs,
    )


class Migration(migrations.Migration):

    dependencies = [
        ('standup', '0005_quote_auto_select_and_more'),
    ]

    operations = [
        migrations.AddField(
            model_name='quote',
            name='client_id',
            field=client_id_field(null=True),
        ),
        migrations.RunPython(fill_client_ids, migrations.RunPython.noop),
        migrations.AlterField(
            model_name='quote',
            name='client_id',
            field=client_id_field(default=utils.ulid.generate_ulid, unique=True, validators=[utils.ulid.validate_ulid]),
        ),
        migrations.AddConstraint(
            model_name='quote',
            constraint=models.CheckConstraint(check=models.Q(('client_id', ''), _negated=True), name='standup_quote_client_id_not_blank'),
        ),
    ]
