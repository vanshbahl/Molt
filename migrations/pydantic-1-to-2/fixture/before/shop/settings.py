"""Settings loaded from the environment."""

import os

from pydantic import (
    BaseModel,
    # values come from SHOP_* variables
    BaseSettings,  # moved in pydantic 2
    Field,
)

__all__ = ["AppSettings", "BaseSettings", "Limits"]


class Limits(BaseModel):
    per_page: int = Field(20)


class AppSettings(BaseSettings):
    debug: bool = False
    region: str = os.environ.get("REGION", "eu")
