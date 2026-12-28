import dataclasses
import sys

import pytest

import tyro


@dataclasses.dataclass
class Args:
    x: int


def _helptext(capsys: pytest.CaptureFixture[str], **kwargs: object) -> str:
    with pytest.raises(SystemExit):
        tyro.cli(Args, args=["--help"], **kwargs)  # type: ignore
    return capsys.readouterr().out


def test_default_prog_uses_script_basename(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(sys, "argv", ["/some/long/path/demo.py"])
    helptext = _helptext(capsys)
    assert "demo.py" in helptext
    assert "/some/long/path" not in helptext


def test_explicit_prog_is_kept(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(sys, "argv", ["/some/long/path/demo.py"])
    helptext = _helptext(capsys, prog="/custom/prog")
    assert "/custom/prog" in helptext


def test_default_prog_in_parse_error(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(sys, "argv", ["/some/long/path/demo.py"])
    with pytest.raises(SystemExit):
        tyro.cli(Args, args=[])
    assert "/some/long/path" not in capsys.readouterr().err
