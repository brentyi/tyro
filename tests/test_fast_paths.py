"""Fast paths should always give the same result as the slow paths that they skip."""

import contextlib
import dataclasses
import enum
import pathlib
from typing import (
    Any,
    Callable,
    Dict,
    Generic,
    List,
    NamedTuple,
    NewType,
    Optional,
    Set,
    Tuple,
    Type,
    TypeVar,
    Union,
)

import pytest
from typing_extensions import Annotated, Literal, TypeAliasType, TypedDict

import tyro
from tyro import _fields, _resolver
from tyro.constructors import (
    ConstructorRegistry,
    PrimitiveConstructorSpec,
    PrimitiveTypeInfo,
    StructConstructorSpec,
    StructFieldSpec,
    StructTypeInfo,
)
from tyro.constructors._registry import check_default_instances_context

T = TypeVar("T")


class Color(enum.Enum):
    RED = "r"
    GREEN = "g"


class TupleEnum(tuple, enum.Enum):
    A = (1, 2)


@dataclasses.dataclass
class Config:
    x: int = 1


class ConfigSubclass(Config): ...


@dataclasses.dataclass
class GenericConfig(Generic[T]):
    x: T


@tyro.conf.configure(tyro.conf.FlagConversionOff)
@dataclasses.dataclass
class ConfiguredConfig:
    x: bool = False


class Point(NamedTuple):
    x: int = 1


class Movie(TypedDict):
    name: str


class PlainClass:
    def __init__(self, x: int = 1) -> None: ...


class PathSubclass(type(pathlib.Path())): ...  # type: ignore


def function(x: int = 1) -> int:
    return x


def color_from_int(x: int = 0) -> Color:
    return list(Color)[x]


@tyro.conf.configure(tyro.conf.arg(constructor=function))
def function_with_constructor(x: int) -> int:
    return x


UserId = NewType("UserId", int)
IntList = TypeAliasType("IntList", List[int])
PRIMITIVE_SPEC: Any = PrimitiveConstructorSpec(
    nargs=1,
    metavar="X",
    instance_from_str=lambda args: Config(),
    is_instance=lambda x: isinstance(x, Config),
    str_from_instance=lambda x: ["x"],
)
CONSTRUCTOR_CONFIG: Any = tyro.conf.arg(constructor=function)
SUBCOMMAND_CONFIG: Any = tyro.conf.subcommand(constructor=function)

ANNOTATIONS: List[Any] = [
    int,
    str,
    type(None),
    Any,
    Color,
    TupleEnum,
    Config,
    ConfigSubclass,
    GenericConfig,
    GenericConfig[int],
    GenericConfig[T],  # type: ignore
    ConfiguredConfig,
    Point,
    Movie,
    PlainClass,
    pathlib.Path,
    pathlib.PurePosixPath,
    PathSubclass,
    function,
    function_with_constructor,
    UserId,
    IntList,
    T,
    list,
    dict,
    tuple,
    List[int],
    List[Config],
    List[T],  # type: ignore
    List[UserId],
    List[IntList],
    Set[str],
    Dict[str, int],
    Dict[str, Config],
    Tuple[int, str],
    Tuple[Config, int],
    Tuple[int, ...],
    Optional[int],
    Optional[Config],
    Optional[T],  # type: ignore
    Union[int, str],
    Union[Config, PlainClass],
    Union[int, List[Config]],
    Literal[1, "a"],
    Literal[Color.RED],
    Type[int],
    Callable[[int], int],
    Annotated[int, "metadata"],
    Annotated[Config, "metadata"],
    Annotated[ConfiguredConfig, "metadata"],
    Annotated[List[T], "metadata"],  # type: ignore
    Annotated[Config, PRIMITIVE_SPEC],
    Annotated[int, CONSTRUCTOR_CONFIG],
    Annotated[Config, SUBCOMMAND_CONFIG],
    Annotated[Config, tyro.conf.subcommand("name", default=ConfigSubclass())],
    Annotated[int, tyro.conf.subcommand("name", default=3)],
    tyro.conf.FlagConversionOff[bool],
    tyro.conf.UseAppendAction[List[int]],
]
DEFAULTS: List[Any] = [
    tyro.MISSING,
    tyro.MISSING_NONPROP,
    None,
    3,
    "a",
    [],
    [1],
    [Config()],
    (1, "a"),
    {},
    {"a": Config()},
    Color.RED,
    Config(),
    ConfigSubclass(),
    GenericConfig(3),
    Point(),
    pathlib.Path("a"),
]


@pytest.mark.parametrize("strict", [False, True])
@pytest.mark.parametrize("typ", ANNOTATIONS)
@pytest.mark.filterwarnings("ignore")
def test_is_struct_type(
    typ: Any, strict: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    fast_path = _fields._is_struct_type_fast
    context = check_default_instances_context() if strict else contextlib.nullcontext()
    with context:
        for default in DEFAULTS:
            monkeypatch.setattr(_fields, "_is_struct_type_fast", fast_path)
            fast = fast_path(typ)
            if fast is None:
                continue
            monkeypatch.setattr(_fields, "_is_struct_type_fast", lambda typ: None)
            for in_union_context in (False, True):
                # Mismatched defaults are handled before we look for structs.
                if not strict and not _resolver.is_instance(typ, default):
                    continue
                slow = _fields.is_struct_type(typ, default, in_union_context)
                assert fast == slow, (typ, default)


def test_is_struct_type_fast_path_is_used() -> None:
    typ: Any
    for typ in (Config, ConfigSubclass, ConfiguredConfig, GenericConfig):
        assert _fields._is_struct_type_fast(typ) is True
    for typ in (int, Color, pathlib.Path, PathSubclass, Optional[int], Literal[1]):
        assert _fields._is_struct_type_fast(typ) is False
    for typ in (PlainClass, TupleEnum, List[int], Optional[Config]):
        assert _fields._is_struct_type_fast(typ) is None


@pytest.mark.parametrize("typ", ANNOTATIONS)
@pytest.mark.filterwarnings("ignore")
def test_is_closed(typ: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """Resolution should be a no-op for closed types."""
    if not _resolver.is_closed(typ):
        return
    # The result should be cached.
    assert _resolver.is_closed(typ)
    for assignments in ({}, {T: int}):
        monkeypatch.setattr(_resolver, "is_closed", lambda typ: False)
        with _resolver.TypeParamAssignmentContext(typ, assignments):  # type: ignore
            out = _resolver.TypeParamResolver.resolve_params_and_aliases(typ)
        assert out is typ or (out == typ and repr(out) == repr(typ))


def test_is_closed_fast_path_is_used() -> None:
    typ: Any
    for typ in (int, Config, List[int], Optional[Config], function):
        assert _resolver.is_closed(typ)
    for typ in (T, List[T], IntList, UserId, ConfiguredConfig):  # type: ignore
        assert not _resolver.is_closed(typ)
    assert not _resolver.is_closed(Annotated[int, CONSTRUCTOR_CONFIG])
    assert not _resolver.is_closed(Annotated[Config, SUBCOMMAND_CONFIG])
    assert not _resolver.is_closed(Annotated[ConfiguredConfig, "metadata"])
    assert not _resolver.is_closed(function_with_constructor)


def test_struct_rule_for_type_with_fast_path() -> None:
    """Custom rules should take precedence over fast paths."""
    registry = ConstructorRegistry()

    @registry.struct_rule
    def rule(info: StructTypeInfo) -> Optional[StructConstructorSpec]:
        if info.type is not Color:
            return None
        return StructConstructorSpec(
            instantiate=color_from_int,
            fields=(StructFieldSpec(name="x", type=int, default=0),),
        )

    def main(color: Color) -> Color:
        return color

    assert tyro.cli(main, args=["--color", "GREEN"]) == Color.GREEN
    with registry:
        assert tyro.cli(main, args=["--color.x", "1"]) == Color.GREEN
    assert tyro.cli(main, args=["--color", "GREEN"]) == Color.GREEN


def test_rules_added_to_default_registry() -> None:
    """Specifications for builtin types are cached, but rules can be added."""

    def main(x: str = "a") -> str:
        return x

    assert tyro.cli(main, args=["--x", "b"]) == "b"
    registry = ConstructorRegistry._active_registries[0]
    original = ConstructorRegistry.get_primitive_spec(
        PrimitiveTypeInfo.make(str, set())
    )
    assert isinstance(original, PrimitiveConstructorSpec)
    for prefix in ("X", "Y"):

        def instance_from_str(args: List[str], prefix: str = prefix) -> str:
            return prefix + args[0]

        spec = dataclasses.replace(original, instance_from_str=instance_from_str)

        @registry.primitive_rule
        def rule(
            info: PrimitiveTypeInfo, spec: Any = spec
        ) -> Optional[PrimitiveConstructorSpec]:
            return spec if info.type is str else None

        try:
            assert tyro.cli(main, args=["--x", "b"]) == prefix + "b"
        finally:
            registry._primitive_rules.pop()
        assert tyro.cli(main, args=["--x", "b"]) == "b"


def test_markers_are_not_shared_between_calls() -> None:
    def main(color: Color) -> Color:
        return color

    for _ in range(2):
        assert tyro.cli(main, args=["--color", "RED"]) == Color.RED
        assert (
            tyro.cli(
                main,
                args=["--color", "r"],
                config=(tyro.conf.EnumChoicesFromValues,),
            )
            == Color.RED
        )
