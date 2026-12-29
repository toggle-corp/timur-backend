from django.core.exceptions import ValidationError
from django.utils.translation import gettext
from ulid import ULID


def generate_ulid() -> str:
    """
    A new ULID in its canonical form: 26 uppercase Crockford base32 characters
    """
    return str(ULID())


def validate_ulid(value: str):
    """
    Accepts only canonical ULIDs, so lowercase is rejected
    """
    try:
        ULID.from_str(value)
    except ValueError as error:
        raise ValidationError(gettext("Must be a ULID.")) from error
