# pyright: reportPrivateImportUsage=false
import factory
from factory import fuzzy
from factory.django import DjangoModelFactory

from .models import User


class UserFactory(DjangoModelFactory):
    first_name = factory.Faker("first_name")
    last_name = factory.Faker("last_name")
    email = factory.Sequence(lambda n: f"{n}@xyz.com")
    slack_user_id = factory.Sequence(lambda n: f"u-slack-user-id-{n}")

    class Meta:  # type: ignore[override]
        model = User
        skip_postgeneration_save = True

    @factory.post_generation
    def password(obj, create, password, **_):
        if not create:
            return
        password_text = password or fuzzy.FuzzyText(length=15).fuzz()
        obj.set_password(password_text)  # type: ignore[reportAttributeAccessIssue]
        obj.password_text = password_text
        obj.save()  # type: ignore[reportAttributeAccessIssue]


def group_member(*group_names: str, **kwargs) -> User:
    """
    Staff user in the named groups
    """
    from django.contrib.auth.models import Group

    user = UserFactory.create(is_staff=True, **kwargs)
    user.groups.add(*Group.objects.filter(name__in=group_names))
    assert user.groups.count() == len(group_names), group_names
    return user
