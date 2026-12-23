import strawberry
import strawberry_django

from .models import Quote


@strawberry_django.filters.filter(Quote, lookups=True)
class QuoteFilter:
    id: strawberry.auto
    author: strawberry.auto
    auto_select: strawberry.auto
