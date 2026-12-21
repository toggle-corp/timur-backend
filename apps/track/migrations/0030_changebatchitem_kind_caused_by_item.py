import django.db.models.deletion
from django.db import migrations, models

KIND_CHOICES = [(1, "Time entry"), (2, "Task"), (3, "Contract"), (4, "Deadline"), (5, "Event"), (6, "Quote")]


def fill_item_kinds(apps, schema_editor):
    """
    Every existing item is of its batch's kind
    """
    ChangeBatch = apps.get_model("track", "ChangeBatch")
    ChangeBatchItem = apps.get_model("track", "ChangeBatchItem")
    ChangeBatchItem.objects.update(
        kind=models.Subquery(ChangeBatch.objects.filter(pk=models.OuterRef("batch_id")).values("kind")[:1]),
    )


class Migration(migrations.Migration):

    dependencies = [
        ("track", "0029_changebatch_deadline_event_quote_kinds"),
    ]

    operations = [
        migrations.AddField(
            model_name="changebatchitem",
            name="kind",
            field=models.PositiveSmallIntegerField(choices=KIND_CHOICES, null=True),
        ),
        migrations.RunPython(fill_item_kinds, migrations.RunPython.noop),
        migrations.AlterField(
            model_name="changebatchitem",
            name="kind",
            field=models.PositiveSmallIntegerField(
                choices=KIND_CHOICES,
                help_text="Kind of the changed record. The batch's kind, except for follow-on items",
            ),
        ),
        migrations.AddField(
            model_name="changebatchitem",
            name="caused_by_item",
            field=models.ForeignKey(
                blank=True,
                help_text="For a follow-on item: the item of the batch that causes the change",
                null=True,
                on_delete=django.db.models.deletion.CASCADE,
                related_name="follow_on_items",
                to="track.changebatchitem",
            ),
        ),
        migrations.AddIndex(
            model_name="changebatchitem",
            index=models.Index(fields=["kind", "batch"], name="track_chang_kind_7daae9_idx"),
        ),
    ]
