"""Configuration parsing."""

import config


class TestResolveDbPath:
    def test_bare_path_passes_through(self):
        assert config.resolve_db_path("churn_signal.db") == "churn_signal.db"

    def test_empty_falls_back_to_default(self):
        assert config.resolve_db_path("") == config.DEFAULT_DB_PATH
        assert config.resolve_db_path("   ") == config.DEFAULT_DB_PATH

    def test_relative_sqlalchemy_url(self):
        assert config.resolve_db_path("sqlite:///./churn_signal.db") == "churn_signal.db"

    def test_absolute_sqlalchemy_url_keeps_leading_slash(self):
        # Regression: trimming "./" character-by-character ate the root slash and
        # silently created the database in the working directory instead.
        assert config.resolve_db_path("sqlite:////var/data/churn.db") == "/var/data/churn.db"

    def test_whitespace_is_stripped(self):
        assert config.resolve_db_path("  churn_signal.db  ") == "churn_signal.db"


class TestFloatEnv:
    def test_reads_valid_value(self, monkeypatch):
        monkeypatch.setenv("SOME_FLOAT", "12.5")
        assert config._float_env("SOME_FLOAT", 1.0) == 12.5

    def test_unset_uses_default(self, monkeypatch):
        monkeypatch.delenv("SOME_FLOAT", raising=False)
        assert config._float_env("SOME_FLOAT", 7.0) == 7.0

    def test_unparseable_falls_back_instead_of_crashing(self, monkeypatch):
        # A typo in DEFAULT_ALERT_THRESHOLD must not take the process down at import.
        monkeypatch.setenv("SOME_FLOAT", "seventy")
        assert config._float_env("SOME_FLOAT", 70.0) == 70.0


def test_insecure_default_secret_is_flagged(caplog):
    """The startup warning is the only thing standing between a deploy and a
    publicly-known signing key."""
    import logging

    with caplog.at_level(logging.WARNING):
        config.warn_on_insecure_config()

    if config.WEBHOOK_SECRET == config.INSECURE_DEFAULT_SECRET:
        assert any("WEBHOOK_SECRET" in r.message for r in caplog.records)
