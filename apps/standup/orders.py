import strawberry
import strawberry_django

from .models import Quote


@strawberry_django.ordering.order(Quote)
class QuoteOrder:
    id: strawberry.auto
    author: strawberry.auto
    last_viewed: strawberry.auto
