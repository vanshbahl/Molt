"""Uses pydantic, but nothing the rule covers."""

from pydantic import BaseModel


class BaseSettings:
    """An unrelated local class with the same name."""


class Order(BaseModel):
    number: int = 0
