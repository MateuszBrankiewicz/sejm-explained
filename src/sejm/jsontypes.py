"""Type of parsed JSON, used instead of Any: callers have to narrow it with isinstance before use."""

type JSON = dict[str, JSON] | list[JSON] | str | int | float | bool | None
