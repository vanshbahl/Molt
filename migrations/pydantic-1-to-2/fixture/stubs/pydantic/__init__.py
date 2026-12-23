"""Synthetic stand-in for pydantic 2.x, for offline tests only.

It reproduces one probed behaviour (experiments/probes/pydantic_imports.py):
``from pydantic import BaseSettings`` raises an ImportError subclass.
It is not evidence about the real library.
"""


class PydanticImportError(ImportError):
    pass


class BaseModel:
    pass


def Field(default):
    return default


def __getattr__(name):
    if name == "BaseSettings":
        raise PydanticImportError("`BaseSettings` has been moved to the `pydantic-settings` package.")
    raise AttributeError(name)
