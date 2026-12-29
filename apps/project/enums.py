import strawberry

from utils.strawberry.enums import get_enum_name_from_django_field

from .models import ProjectRepository

ProjectRepositoryPurposeEnum = strawberry.enum(ProjectRepository.Purpose, name="ProjectRepositoryPurposeEnum")


enum_map = {
    get_enum_name_from_django_field(field): enum
    for field, enum in ((ProjectRepository.purpose, ProjectRepositoryPurposeEnum),)
}
