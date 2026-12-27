import strawberry

from utils.strawberry.enums import get_enum_name_from_django_field

from .models import ProjectRepository, ProjectSlackChannel

ProjectRepositoryPurposeEnum = strawberry.enum(ProjectRepository.Purpose, name="ProjectRepositoryPurposeEnum")
ProjectSlackChannelPurposeEnum = strawberry.enum(ProjectSlackChannel.Purpose, name="ProjectSlackChannelPurposeEnum")


enum_map = {
    get_enum_name_from_django_field(field): enum
    for field, enum in (
        (ProjectRepository.purpose, ProjectRepositoryPurposeEnum),
        (ProjectSlackChannel.purpose, ProjectSlackChannelPurposeEnum),
    )
}
