import django.core.validators
import django.db.models.deletion
from django.db import migrations, models


def link_contracts(apps, _):
    ContractChange = apps.get_model("track", "ContractChange")
    # A change of 0 hours changes nothing, and a constraint rejects it
    ContractChange.objects.filter(hours=0).delete()
    ContractChange.objects.filter(hours__gt=0).update(to_contract=models.F("contract"))
    ContractChange.objects.filter(hours__lt=0).update(from_contract=models.F("contract"), hours=-models.F("hours"))


class Migration(migrations.Migration):

    # PostgreSQL can't alter a table that has pending foreign key checks from the same transaction
    atomic = False

    dependencies = [
        ("track", "0035_task_epic_code"),
    ]

    operations = [
        migrations.RenameField(
            model_name="contract",
            old_name="contracted_hours",
            new_name="actual_hours",
        ),
        migrations.AlterField(
            model_name="contract",
            name="actual_hours",
            field=models.FloatField(blank=True, help_text="Hours in the signed contract. Hours moved later go in the hour changes, not here.", null=True, validators=[django.core.validators.MinValueValidator(0)]),
        ),
        migrations.RenameField(
            model_name="contractchange",
            old_name="reason",
            new_name="description",
        ),
        migrations.AddField(
            model_name="contractchange",
            name="from_contract",
            field=models.ForeignKey(blank=True, help_text="Empty when the client added the hours.", null=True, on_delete=django.db.models.deletion.PROTECT, related_name="hours_moved_out", to="track.contract"),
        ),
        migrations.AddField(
            model_name="contractchange",
            name="to_contract",
            field=models.ForeignKey(blank=True, help_text="Empty when the client removed the hours.", null=True, on_delete=django.db.models.deletion.PROTECT, related_name="hours_moved_in", to="track.contract"),
        ),
        # Not reversible: a change between two contracts doesn't fit the old table
        migrations.RunPython(link_contracts),
        migrations.RemoveField(
            model_name="contractchange",
            name="contract",
        ),
        migrations.AlterField(
            model_name="contractchange",
            name="hours",
            field=models.FloatField(),
        ),
        migrations.AddConstraint(
            model_name="contractchange",
            constraint=models.CheckConstraint(check=models.Q(("from_contract__isnull", False), ("to_contract__isnull", False), _connector="OR"), name="contract_change_has_a_contract", violation_error_message="Set the contract the hours come from, the one they go to, or both."),
        ),
        migrations.AddConstraint(
            model_name="contractchange",
            constraint=models.CheckConstraint(check=models.Q(("from_contract", models.F("to_contract")), _negated=True), name="contract_change_between_two_contracts", violation_error_message="Hours can't move from a contract to itself."),
        ),
        migrations.AddConstraint(
            model_name="contractchange",
            constraint=models.CheckConstraint(check=models.Q(("hours__gt", 0)), name="contract_change_positive_hours", violation_error_message="Hours have to be more than 0. The contracts give the direction."),
        ),
    ]
