"""Tests for runtime type checks, which are used to validate defaults."""

import collections
import dataclasses
import io
import pathlib
import sys
import warnings
from typing import (
    IO,
    Any,
    BinaryIO,
    Callable,
    ClassVar,
    Dict,
    FrozenSet,
    Generic,
    List,
    Mapping,
    NamedTuple,
    NewType,
    Optional,
    Sequence,
    Set,
    TextIO,
    Tuple,
    Type,
    TypeVar,
    Union,
)

import pytest
from typing_extensions import (
    Annotated,
    Literal,
    NotRequired,
    Protocol,
    Required,
    TypeAliasType,
    TypedDict,
)

import tyro
from tyro._resolver import is_instance

T = TypeVar("T")
BoundT = TypeVar("BoundT", bound=int)
ConstrainedT = TypeVar("ConstrainedT", int, str)
UserId = NewType("UserId", int)
IntList = TypeAliasType("IntList", List[int])


class Point(NamedTuple):
    x: int
    y: "str"


class Movie(TypedDict):
    name: str
    year: NotRequired[int]


class PartialMovie(TypedDict, total=False):
    name: Required[str]
    tags: List[int]


class StringMovie(TypedDict, total=False):
    name: "Required[str]"
    year: "int"


class Unresolvable(TypedDict):
    x: "DoesNotExist"  # type: ignore  # noqa: F821


class Runner(Protocol):
    name: str

    def run(self) -> None: ...


class HasInstanceAttribute(Protocol):
    name: str


class HasClassVar(Protocol):
    name: ClassVar[str]


class GoodRunner:
    name = "a"

    def run(self) -> None: ...


class BadRunner:
    name = 3

    def run(self) -> None: ...


class NotARunner:
    name = "a"
    run = 5


@dataclasses.dataclass
class Box(Generic[T]):
    x: T


def two_args(a, b): ...


def optional_arg(a, b=1): ...


def required_kwarg(*, a): ...


@pytest.mark.parametrize(
    "typ,value,expected",
    [
        (List[int], [], True),
        (List[int], [1, 2], True),
        (List[int], ["a"], False),
        (List[int], (1,), False),
        # Only the first element is checked.
        (List[int], [1, "a"], True),
        (Set[int], {1}, True),
        (Set[int], frozenset({1}), True),
        (Set[int], {"a"}, False),
        (FrozenSet[int], {1}, False),
        (Sequence[int], (1, 2), True),
        (Sequence[int], "a", False),
        (Dict[str, int], {}, True),
        (Dict[str, int], {"a": 1}, True),
        (Dict[str, int], {1: 1}, False),
        (Dict[str, int], {"a": "a"}, False),
        (Mapping[str, int], collections.OrderedDict(a=1), True),
        (Mapping[str, int], [1], False),
        (Tuple[int, str], (1, "a"), True),
        (Tuple[int, str], (1,), False),
        (Tuple[int, str], ("a", 1), False),
        (Tuple[int, ...], (), True),
        (Tuple[int, ...], (1, 2), True),
        (Tuple[int, ...], ("a",), False),
        (Tuple[()], (), True),
        (Tuple[()], (1,), False),
        (Tuple, (1, "a"), True),
        (List[tuple], [(1, "a")], True),
        (List[float], [1], True),
        (List[float], ["1"], False),
        (List[complex], [1.0], True),
        (List[bytes], [bytearray(b"a")], True),
        (List[bytes], ["a"], False),
        (List[Any], [object()], True),
        (List[None], [None], True),
        (List[None], [0], False),
        (Optional[List[int]], None, True),
        (List[Optional[int]], [None], True),
        (List[Union[int, str]], [b""], False),
        (List[Annotated[int, "metadata"]], ["a"], False),
        (List[Literal[1, "a"]], ["a"], True),
        (List[Literal[1, "a"]], [True], False),
        (List[UserId], [1], True),
        (List[UserId], ["a"], False),
        (IntList, [1], True),
        (IntList, ["a"], False),
        (List[T], ["a"], True),  # type: ignore
        (List[BoundT], ["a"], False),  # type: ignore
        (List[ConstrainedT], ["a"], True),  # type: ignore
        (List[ConstrainedT], [b"a"], False),  # type: ignore
        (List[Point], [Point(1, "a")], True),
        (List[Point], [Point("a", "a")], False),  # type: ignore
        (List[Point], [(1, "a")], False),
        (Movie, {"name": "a"}, True),
        (Movie, {"name": "a", "year": 1}, True),
        (Movie, {"name": "a", "year": "b"}, False),
        (Movie, {"year": 1}, False),
        (Movie, {"name": "a", "other": 1}, False),
        (Movie, [], False),
        (PartialMovie, {"name": "a"}, True),
        (PartialMovie, {"tags": [1]}, False),
        (PartialMovie, {"name": "a", "tags": ["b"]}, False),
        (StringMovie, {"name": "a"}, True),
        (StringMovie, {"year": 1}, False),
        (Unresolvable, {"x": 1}, True),
        (Unresolvable, {}, False),
        (Runner, GoodRunner(), True),
        (Runner, BadRunner(), False),
        (Runner, NotARunner(), False),
        (Runner, object(), False),
        (Box[int], Box("a"), True),
        (Box[int], 1, False),
        (Type[int], bool, True),
        (Type[int], str, False),
        (Type[int], 1, False),
        (Type[Union[int, str]], str, True),
        (Type[Any], str, True),
        (Type[BoundT], str, False),  # type: ignore
        (Type[ConstrainedT], str, True),  # type: ignore
        (Type[ConstrainedT], bytes, False),  # type: ignore
        (Type[T], str, True),  # type: ignore
        (Type[Any], 1, False),
        (Type[Runner], GoodRunner, True),
        (Type[Runner], int, False),
        # Classes need class variables, but not instance attributes.
        (Type[HasInstanceAttribute], int, True),
        (Type[HasClassVar], int, False),
        (Type[Box[int]], Box, True),
        (Type[Box[int]], Box[str], True),
        (Callable, two_args, True),
        (Callable, 1, False),
        (Callable[..., int], two_args, True),
        (Callable[[int, int], int], two_args, True),
        (Callable[[int], int], two_args, False),
        (Callable[[int, int, int], int], two_args, False),
        (Callable[[int], int], optional_arg, True),
        (Callable[[], int], required_kwarg, False),
        (Callable[[int], int], max, True),
        (List[TextIO], [io.StringIO()], True),
        (List[TextIO], [io.BytesIO()], False),
        (List[BinaryIO], [io.BytesIO()], True),
        (IO[str], io.StringIO(), True),
        (IO[bytes], io.StringIO(), False),
        (List[IO], [io.StringIO()], True),
        (List[IO], [1], False),
        (List[pathlib.Path], [pathlib.Path()], True),
        (List["int"], ["can't be evaluated"], True),
        (List[int], tyro.MISSING, True),
        (List[int], [tyro.MISSING], True),
    ],
)
def test_is_instance(typ: Any, value: Any, expected: bool) -> None:
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        assert is_instance(typ, value) is expected


@pytest.mark.skipif(sys.version_info < (3, 9), reason="Needs `list[]` syntax.")
def test_is_instance_generic_alias() -> None:
    # `None` isn't converted to `NoneType` here.
    assert is_instance(eval("list[None]"), [None])
    assert not is_instance(eval("list[None]"), [0])


def test_is_instance_invalid_type() -> None:
    # `issubclass()` will raise a TypeError.
    assert not is_instance(Type[Literal[1]], int)  # type: ignore


@pytest.mark.skipif(sys.version_info < (3, 10), reason="Needs `X | Y` syntax.")
def test_is_instance_union_type() -> None:
    assert is_instance(eval("List[int | None]"), [None])
    assert not is_instance(eval("List[int | None]"), ["a"])


def test_mismatched_default() -> None:
    default: Any = {"a": "b"}

    @dataclasses.dataclass
    class Args:
        x: Dict[str, int] = dataclasses.field(default_factory=lambda: default)

    with pytest.warns(UserWarning, match="annotated with type"):
        assert tyro.cli(Args, args=[]).x == default
