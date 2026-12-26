import contextlib
import io
import pathlib
import sys
from typing import cast

import pytest
from helptext_utils import get_helptext_with_checks
from pydantic import BaseModel, Field, v1
from typing_extensions import Annotated

import tyro
import tyro._strings


def test_pydantic() -> None:
    class ManyTypesA(BaseModel):
        i: int
        s: str = "hello"
        f: float = Field(default_factory=lambda: 3.0)
        p: pathlib.Path
        ignored: float = Field(default_factory=lambda: 3.0, init_var=False)

    # We can directly pass a dataclass to `tyro.cli()`:
    assert tyro.cli(
        ManyTypesA,
        args=[
            "--i",
            "5",
            "--p",
            "~",
        ],
    ) == ManyTypesA(i=5, s="hello", f=3.0, p=pathlib.Path("~"))


@pytest.mark.skipif(
    sys.version_info >= (3, 14), reason="Pydantic v1 does not support Python 3.14"
)
def test_pydantic_v1() -> None:
    class ManyTypesA(v1.BaseModel):
        i: int
        s: str = "hello"
        f: float = v1.Field(default_factory=lambda: 3.0)
        p: pathlib.Path

    # We can directly pass a dataclass to `tyro.cli()`:
    assert tyro.cli(
        ManyTypesA,
        args=[
            "--i",
            "5",
            "--p",
            "~",
        ],
    ) == ManyTypesA(i=5, s="hello", f=3.0, p=pathlib.Path("~"))


@pytest.mark.skipif(
    sys.version_info >= (3, 14), reason="Pydantic v1 does not support Python 3.14"
)
def test_pydantic_v1_conf() -> None:
    class ManyTypesA(v1.BaseModel):
        i: int
        """This is a docstring."""
        s: tyro.conf.Suppress[str] = "hello"
        f: float = v1.Field(default_factory=lambda: 3.0)

    class ManyTypesB(ManyTypesA):
        p: pathlib.Path

    # We can directly pass a dataclass to `tyro.cli()`:
    assert tyro.cli(
        ManyTypesB,
        args=[
            "--i",
            "5",
            "--p",
            "~",
        ],
    ) == ManyTypesB(i=5, s="hello", f=3.0, p=pathlib.Path("~"))
    helptext = get_helptext_with_checks(ManyTypesB)
    assert "--s" not in helptext
    assert "--i" in helptext

    # This doesn't work when combining older versions of Python with older
    # versions of pydantic. The root cause may be in the docstring_parser
    # dependency.
    if sys.version_info >= (3, 10):
        assert "This is a docstring" in helptext


def test_pydantic_helptext() -> None:
    class Helptext(BaseModel):
        """This docstring should be printed as a description."""

        x: int = Field(description="Documentation 1")

        y: int = Field(description="Documentation 2")

        z: int = Field(description="Documentation 3")

    f = io.StringIO()
    with pytest.raises(SystemExit):
        with contextlib.redirect_stdout(f):
            tyro.cli(Helptext, args=["--help"])
    helptext = f.getvalue()
    assert tyro._strings.strip_ansi_sequences(cast(str, Helptext.__doc__)) in helptext

    assert "Documentation 1" in helptext
    assert "Documentation 2" in helptext
    assert "Documentation 3" in helptext


def test_pydantic_suppress_base_model_helptext() -> None:
    class Helptext(BaseModel):
        x: int = Field(description="Documentation 1")

        y: int = Field(description="Documentation 2")

        z: int = Field(description="Documentation 3")

    f = io.StringIO()
    with pytest.raises(SystemExit):
        with contextlib.redirect_stdout(f):
            tyro.cli(Helptext, args=["--help"])
    helptext = f.getvalue()

    assert "Create a new model by parsing and validating" not in helptext
    assert "Documentation 1" in helptext
    assert "Documentation 2" in helptext
    assert "Documentation 3" in helptext


class HelptextWithFieldDocstring(BaseModel):
    """This docstring should be printed as a description."""

    x: int
    """Documentation 1"""

    y: int = Field(description="Documentation 2")

    z: int = Field(description="Documentation 3")


def test_pydantic_field_helptext_from_docstring() -> None:
    f = io.StringIO()
    with pytest.raises(SystemExit):
        with contextlib.redirect_stdout(f):
            tyro.cli(HelptextWithFieldDocstring, args=["--help"])
    helptext = f.getvalue()
    assert (
        tyro._strings.strip_ansi_sequences(
            cast(str, HelptextWithFieldDocstring.__doc__)
        )
        in helptext
    )

    assert "Documentation 1" in helptext
    assert "Documentation 2" in helptext
    assert "Documentation 3" in helptext


def test_pydantic_positional_annotation() -> None:
    class AnnotatedAsPositional(BaseModel):
        name: tyro.conf.Positional[str]
        """This is annotated as a positional argument."""

    result = tyro.cli(AnnotatedAsPositional, args=["myname"])
    assert isinstance(result, AnnotatedAsPositional)


def test_pydantic_alias() -> None:
    class AliasCfg(BaseModel):
        alias: Annotated[str, tyro.conf.arg(aliases=["-a"])]

    assert tyro.cli(AliasCfg, args=["--alias", "3"]) == AliasCfg(alias="3")
    assert tyro.cli(AliasCfg, args=["-a", "3"]) == AliasCfg(alias="3")


def test_pydantic_default_instance() -> None:
    class Inside(BaseModel):
        x: int = 1

    class Outside(BaseModel):
        i: Inside = Inside(x=2)

    assert tyro.cli(Outside, args=[]).i.x == 2, (
        "Expected x value from the default instance",
    )
    assert tyro.cli(Outside, args=["--i.x", "3"]).i.x == 3


def test_pydantic_nested_default_instance() -> None:
    class Inside(BaseModel):
        x: int = 1

    class Middle(BaseModel):
        i: Inside

    class Outside(BaseModel):
        m: Middle = Middle(i=Inside(x=2))

    assert tyro.cli(Outside, args=[]).m.i.x == 2, (
        "Expected x value from the default instance",
    )
    assert tyro.cli(Outside, args=["--m.i.x", "3"]).m.i.x == 3


# Updating forward references in Pydantic v1 requires that these classes are global.


class InsideV1(v1.BaseModel):
    x: int = 1


class MiddleV1(v1.BaseModel):
    i: InsideV1


@pytest.mark.skipif(
    sys.version_info >= (3, 14), reason="Pydantic v1 does not support Python 3.14"
)
def test_pydantic_v1_nested_default_instance() -> None:
    class Outside(v1.BaseModel):
        m: MiddleV1 = MiddleV1(i=InsideV1(x=2))

    assert tyro.cli(Outside, args=[]).m.i.x == 2, (
        "Expected x value from the default instance",
    )
    assert tyro.cli(Outside, args=["--m.i.x", "3"]).m.i.x == 3


def test_pydantic_dataclass_init_false_with_default_instance() -> None:
    """Test that init=False fields in Pydantic dataclasses preserve values from default instance (issue #390)."""
    from pydantic import Field
    from pydantic.dataclasses import dataclass as pydantic_dataclass

    @pydantic_dataclass
    class PydanticDataclassConfig:
        in_channel: int = Field(default=0, init=False)
        out_channel: int = 3

    # Create a default instance and set the init=False field.
    default = PydanticDataclassConfig()
    default.in_channel = 10

    # The init=False field should preserve its value from the default instance.
    config = tyro.cli(
        PydanticDataclassConfig, default=default, args=["--out-channel", "5"]
    )
    assert config.in_channel == 10
    assert config.out_channel == 5

    # Test with no args (should use default values).
    config2 = tyro.cli(PydanticDataclassConfig, default=default, args=[])
    assert config2.in_channel == 10
    assert config2.out_channel == 3

    # Test with falsy value (0) to ensure we don't skip None check incorrectly.
    default_falsy = PydanticDataclassConfig()
    default_falsy.in_channel = 0
    config3 = tyro.cli(
        PydanticDataclassConfig, default=default_falsy, args=["--out-channel", "7"]
    )
    assert config3.in_channel == 0
    assert config3.out_channel == 7


def test_root_model_validation_error_rendered() -> None:
    """Validation errors from a root model should be rendered as CLI usage
    errors, not raw tracebacks. https://github.com/brentyi/tyro/issues/482"""
    from pydantic import field_validator

    class ValidatedModel(BaseModel):
        b: int

        @field_validator("b")
        @classmethod
        def check_b(cls, v: int) -> int:
            if v < 0:
                raise ValueError("b must be positive")
            return v

    target = io.StringIO()
    with pytest.raises(SystemExit), contextlib.redirect_stderr(target):
        tyro.cli(ValidatedModel, args=["--b", "-1"])
    error = tyro._strings.strip_ansi_sequences(target.getvalue())
    assert "Value error" in error
    assert "b must be positive" in error


def test_nested_model_docstring_as_group_description() -> None:
    """Class docstrings of nested models should be used as the default group
    description. https://github.com/brentyi/tyro/issues/483"""

    class DownsamplingConfig(BaseModel):
        """Settings related to downsampling."""

        ksize: int = 25
        depth: int = 100

    class Workflow(BaseModel):
        indir: pathlib.Path = pathlib.Path("/tmp")
        down: DownsamplingConfig = DownsamplingConfig()

    helptext = get_helptext_with_checks(Workflow)
    assert "Settings related to downsampling." in helptext


def test_pydantic_missing_propagation() -> None:
    """tyro.MISSING should propagate into Pydantic v2 models and override field defaults."""
    import dataclasses

    class Leaf(BaseModel):
        a: int = 1
        b: str = Field(default_factory=lambda: "hello")

    class Mid(BaseModel):
        leaf: Leaf = Leaf()
        c: float = 2.5

    class ParentModel(BaseModel):
        child: Leaf = tyro.MISSING

    @dataclasses.dataclass
    class ParentDataclass:
        mid: Mid = tyro.MISSING

    # Direct default=tyro.MISSING makes all fields required.
    with pytest.raises(SystemExit):
        tyro.cli(Leaf, default=tyro.MISSING, args=[])
    with pytest.raises(SystemExit):
        tyro.cli(Leaf, default=tyro.MISSING, args=["--a", "10"])
    assert tyro.cli(
        Leaf, default=tyro.MISSING, args=["--a", "10", "--b", "world"]
    ) == Leaf(a=10, b="world")

    # MISSING_NONPROP preserves field defaults.
    assert tyro.cli(Leaf, default=tyro.MISSING_NONPROP, args=[]) == Leaf(a=1, b="hello")

    # tyro.MISSING as a field default on a Pydantic model propagates to child.
    with pytest.raises(SystemExit):
        tyro.cli(ParentModel, args=[])
    assert tyro.cli(
        ParentModel, args=["--child.a", "7", "--child.b", "ok"]
    ) == ParentModel(child=Leaf(a=7, b="ok"))

    # Multi-level propagation through nested Pydantic models.
    with pytest.raises(SystemExit):
        tyro.cli(ParentDataclass, args=[])
    with pytest.raises(SystemExit):
        tyro.cli(ParentDataclass, args=["--mid.c", "3.0", "--mid.leaf.a", "2"])
    assert tyro.cli(
        ParentDataclass,
        args=["--mid.c", "3.0", "--mid.leaf.a", "2", "--mid.leaf.b", "nested"],
    ) == ParentDataclass(mid=Mid(leaf=Leaf(a=2, b="nested"), c=3.0))


@pytest.mark.skipif(
    sys.version_info >= (3, 14), reason="Pydantic v1 does not support Python 3.14"
)
def test_pydantic_v1_missing_propagation() -> None:
    """tyro.MISSING should propagate into Pydantic v1 models and override field defaults."""
    with pytest.raises(SystemExit):
        tyro.cli(InsideV1, default=tyro.MISSING, args=[])
    assert tyro.cli(InsideV1, default=tyro.MISSING, args=["--x", "42"]) == InsideV1(
        x=42
    )
    assert tyro.cli(InsideV1, default=tyro.MISSING_NONPROP, args=[]) == InsideV1(x=1)

    with pytest.raises(SystemExit):
        tyro.cli(MiddleV1, default=tyro.MISSING, args=[])
    assert tyro.cli(MiddleV1, default=tyro.MISSING, args=["--i.x", "9"]) == MiddleV1(
        i=InsideV1(x=9)
    )
