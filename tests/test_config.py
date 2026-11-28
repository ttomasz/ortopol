import pytest

from ortopol.config import Settings


def test_database_url_is_read_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ORTOPOL_DATABASE_URL", "postgresql://u:p@db:5432/ortopol")

    assert Settings().database_url == "postgresql://u:p@db:5432/ortopol"
