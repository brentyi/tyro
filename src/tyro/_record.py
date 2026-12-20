"""Lightweight stand-in for `dataclasses.dataclass`.

Each `@dataclass` decorator generates and compiles code at import time. For tyro's
internal classes, this adds up to a significant portion of total runtime."""

from __future__ import annotations

from typing import Any, Callable, ClassVar, Generic, TypeVar

from typing_extensions import dataclass_transform

_RecordT = TypeVar("_RecordT", bound="Record")
_OutT = TypeVar("_OutT")


class lazy_property(Generic[_OutT]):
    """Attribute that's computed the first time it's accessed.

    This is the same idea as `functools.cached_property`, which acquires a lock in older
    versions of Python."""

    def __init__(self, func: Callable[[Any], _OutT]) -> None:
        self._func = func
        self._name = func.__name__
        self.__doc__ = func.__doc__

    def __get__(self, instance: Any, owner: Any = None) -> _OutT:
        # Once this is set: lookups will skip this descriptor entirely.
        out = self._func(instance)
        instance.__dict__[self._name] = out
        return out


@dataclass_transform()
class Record:
    """Base class for records. Fields are defined using annotations, like a dataclass.
    Equality is identity-based."""

    _record_fields: ClassVar[tuple[str, ...]]

    def __init_subclass__(cls) -> None:
        cls._record_fields = tuple(getattr(cls, "__annotations__", ()))

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        if args:
            kwargs.update(zip(self._record_fields, args))
        self.__dict__.update(kwargs)

    def __repr__(self) -> str:
        fields = ", ".join(f"{k}={getattr(self, k)!r}" for k in self._record_fields)
        return f"{type(self).__qualname__}({fields})"

    def replace(self: _RecordT, **changes: Any) -> _RecordT:
        """Make a shallow copy with some attributes changed."""
        fields = {k: getattr(self, k) for k in self._record_fields}
        return type(self)(**{**fields, **changes})


class ValueRecord(Record):
    """Record with value-based equality and hashing, like a frozen dataclass."""

    def _astuple(self) -> tuple[Any, ...]:
        return tuple(getattr(self, k) for k in self._record_fields)

    def __eq__(self, other: object) -> bool:
        if other.__class__ is not self.__class__:
            return NotImplemented
        return self._astuple() == other._astuple()  # type: ignore

    def __hash__(self) -> int:
        return hash(self._astuple())
