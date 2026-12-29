# pyright: reportPrivateImportUsage=false
import factory
from factory.django import DjangoModelFactory

from .models import Client, Contractor, Project


class ClientFactory(DjangoModelFactory):
    name = factory.Sequence(lambda n: f"Client-{n}")

    class Meta:  # type: ignore[override]
        model = Client


class ContractorFactory(DjangoModelFactory):
    name = factory.Sequence(lambda n: f"Contractor-{n}")

    class Meta:  # type: ignore[override]
        model = Contractor


class ProjectFactory(DjangoModelFactory):
    name = factory.Sequence(lambda n: f"Project-{n}")
    short_name = factory.Sequence(lambda n: f"P-{n}")

    class Meta:  # type: ignore[override]
        model = Project
