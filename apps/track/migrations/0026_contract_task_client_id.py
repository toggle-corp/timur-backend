from django.db import migrations, models
from ulid import ULID

import utils.ulid

CHUNK_SIZE = 1000


def fill_client_ids(apps, _schema_editor):
    """
    Give every contract and task a new ULID, in chunks of ids
    """
    for model_name in ("Contract", "Task"):
        model = apps.get_model("track", model_name)
        last_pk = 0
        while True:
            rows = list(model.objects.filter(pk__gt=last_pk).order_by("pk").only("pk")[:CHUNK_SIZE])
            if not rows:
                break
            for row in rows:
                row.client_id = str(ULID())
            model.objects.bulk_update(rows, ["client_id"])
            last_pk = rows[-1].pk


def client_id_field(**kwargs):
    return models.CharField(
        max_length=26,
        help_text='ULID. Clients use it to match the records they create',
        **kwargs,
    )


class Migration(migrations.Migration):

    dependencies = [
        ('track', '0025_timeentry_track_timee_date_867804_idx'),
    ]

    operations = [
        migrations.AddField(
            model_name='contract',
            name='client_id',
            field=client_id_field(null=True),
        ),
        migrations.AddField(
            model_name='task',
            name='client_id',
            field=client_id_field(null=True),
        ),
        migrations.RunPython(fill_client_ids, migrations.RunPython.noop),
        migrations.AlterField(
            model_name='contract',
            name='client_id',
            field=client_id_field(default=utils.ulid.generate_ulid, unique=True, validators=[utils.ulid.validate_ulid]),
        ),
        migrations.AlterField(
            model_name='task',
            name='client_id',
            field=client_id_field(default=utils.ulid.generate_ulid, unique=True, validators=[utils.ulid.validate_ulid]),
        ),
        migrations.AddConstraint(
            model_name='contract',
            constraint=models.CheckConstraint(check=models.Q(('client_id', ''), _negated=True), name='track_contract_client_id_not_blank'),
        ),
        migrations.AddConstraint(
            model_name='task',
            constraint=models.CheckConstraint(check=models.Q(('client_id', ''), _negated=True), name='track_task_client_id_not_blank'),
        ),
    ]
