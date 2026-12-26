import strawberry


@strawberry.input(name="DjangoModelFilterInput")
class PkFilterInput:
    """
    Filter on a related object by its pk, e.g. `{task: {pk: 1}}`.

    strawberry_django's own `DjangoModelFilterInput` (what `strawberry.auto` gives a foreign key in a filter) declares
    `pk` through a resolver, so strawberry can't build it from an argument value and the request fails. Filters
    declare foreign keys with this type instead.
    """

    pk: strawberry.ID
