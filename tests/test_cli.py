import pytest

from ortopol import __version__, cli


def test_version(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc:
        cli.main(["--version"])

    assert exc.value.code == 0
    assert __version__ in capsys.readouterr().out


def test_command_is_required() -> None:
    with pytest.raises(SystemExit) as exc:
        cli.main([])

    assert exc.value.code == 2


def test_serve_passes_options_to_uvicorn(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = []
    monkeypatch.setattr(
        cli.uvicorn, "run", lambda *args, **kwargs: calls.append((args, kwargs))
    )

    assert cli.main(["serve", "--host", "0.0.0.0", "--port", "9000", "--reload"]) == 0

    ((args, kwargs),) = calls
    assert args == ("ortopol.api:create_app",)
    assert kwargs == {
        "factory": True,
        "host": "0.0.0.0",
        "port": 9000,
        "log_level": "info",
        "reload": True,
    }
