"""The import is local, aliased and shares a function with unrelated code."""


def load(BaseModel=None):
    from pydantic_settings import BaseSettings as Base

    class WorkerSettings(Base):
        queue: str = "default"

    return WorkerSettings()
