"""Settings loaded from the environment."""

import os

from pydantic import (
    BaseModel,
    Field,
)
# values come from SHOP_* variables
from pydantic_settings import BaseSettings  # moved in pydantic 2

__all__ = ["AppSettings", "BaseSettings", "Limits"]


class Limits(BaseModel):
    per_page: int = Field(20)


class AppSettings(BaseSettings):
    debug: bool = False
    region: str = os.environ.get("REGION", "eu")
