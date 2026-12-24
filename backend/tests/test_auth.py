"""
Tests for API keys: validation rules, the key management command and the
database migrations that create the tables the keys live in.
"""

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from sqlalchemy import create_engine, inspect
from sqlalchemy.orm import sessionmaker

from app.core.auth import (
    APIKey,
    create_api_key,
    find_valid_api_key,
    get_rate_limits,
    hash_api_key,
    list_api_keys,
    revoke_api_key,
    validate_api_key,
)
from app.core.config import settings
from app.core.database import Base

BACKEND_DIR = Path(__file__).resolve().parent.parent

VALID_SOL = "pragma solidity ^0.8.0; contract Safe { uint256 public x; }"


def _reload(db_session, key_id):
    """Read a key back from the database, as a later request would see it."""
    db_session.expire_all()
    return db_session.get(APIKey, key_id)


# ---------------------------------------------------------------------------
# Storage
# ---------------------------------------------------------------------------


class TestKeyStorage:
    def test_raw_key_is_not_stored(self, db_session):
        raw_key, model = create_api_key(db_session, name="storage")
        assert model.key_hash == hash_api_key(raw_key)
        assert raw_key not in (model.key_hash, model.key_prefix, model.name)
        assert len(model.key_hash) == 64

    def test_key_has_configured_prefix_and_is_long(self, db_session):
        raw_key, model = create_api_key(db_session, name="format")
        assert raw_key.startswith(settings.API_KEY_PREFIX)
        assert len(raw_key) >= 40
        assert raw_key.startswith(model.key_prefix)

    def test_keys_are_unique(self, db_session):
        first, _ = create_api_key(db_session, name="one")
        second, _ = create_api_key(db_session, name="two")
        assert first != second


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------


class TestValidation:
    def test_valid_key_is_accepted_and_use_is_recorded(self, db_session):
        raw_key, model = create_api_key(db_session, name="valid")
        assert model.total_requests == 0

        validated = validate_api_key(db_session, raw_key)

        assert validated is not None
        assert validated.id == model.id
        reloaded = _reload(db_session, model.id)
        assert reloaded.total_requests == 1
        assert reloaded.last_used_at is not None

    def test_lookup_without_recording_use(self, db_session):
        raw_key, model = create_api_key(db_session, name="readonly")
        assert find_valid_api_key(db_session, raw_key).id == model.id
        assert _reload(db_session, model.id).total_requests == 0

    @pytest.mark.parametrize("candidate", ["", "bsc_unknown", "' OR '1'='1", "null"])
    def test_unknown_key_is_rejected(self, db_session, candidate):
        create_api_key(db_session, name="other")
        assert validate_api_key(db_session, candidate) is None

    def test_key_hash_is_not_accepted_as_a_key(self, db_session):
        """Someone who reads the table must not be able to use what is in it."""
        _raw_key, model = create_api_key(db_session, name="hash")
        assert validate_api_key(db_session, model.key_hash) is None

    def test_revoked_key_is_rejected(self, db_session):
        raw_key, model = create_api_key(db_session, name="revoked")
        assert revoke_api_key(db_session, model.id) is True
        assert validate_api_key(db_session, raw_key) is None

    def test_revoking_unknown_id_reports_failure(self, db_session):
        assert revoke_api_key(db_session, 10_000_000) is False

    def test_inactive_key_is_rejected(self, db_session):
        raw_key, model = create_api_key(db_session, name="inactive")
        model.is_active = False
        db_session.commit()
        assert validate_api_key(db_session, raw_key) is None

    def test_unexpired_key_read_back_from_the_database_is_accepted(self, db_session):
        """
        Regression: ``expires_at`` comes back from the database without a
        time zone, and comparing it with an aware ``now`` raised TypeError,
        so every key with an expiry date caused a 500.
        """
        raw_key, model = create_api_key(db_session, name="expiring", expires_in_days=7)
        reloaded = _reload(db_session, model.id)
        assert reloaded.expires_at.tzinfo is None

        assert validate_api_key(db_session, raw_key) is not None

    def test_expired_key_is_rejected(self, db_session):
        raw_key, model = create_api_key(db_session, name="expired", expires_in_days=7)
        model.expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
        db_session.commit()
        db_session.expire_all()
        assert validate_api_key(db_session, raw_key) is None

    def test_aware_expiry_value_is_handled(self, db_session):
        raw_key, model = create_api_key(db_session, name="aware")
        model.expires_at = datetime.now(timezone.utc) + timedelta(hours=1)
        assert find_valid_api_key(db_session, raw_key) is not None
        model.expires_at = datetime.now(timezone.utc) - timedelta(hours=1)
        assert find_valid_api_key(db_session, raw_key) is None


class TestAddressAllowList:
    def test_key_without_allow_list_works_from_any_address(self, db_session):
        raw_key, _ = create_api_key(db_session, name="anywhere")
        assert validate_api_key(db_session, raw_key, "203.0.113.5") is not None
        assert validate_api_key(db_session, raw_key, None) is not None

    def test_allowed_address_is_accepted(self, db_session):
        raw_key, _ = create_api_key(
            db_session, name="pinned", allowed_ips=["203.0.113.5", "203.0.113.6"]
        )
        assert validate_api_key(db_session, raw_key, "203.0.113.6") is not None

    def test_other_address_is_rejected(self, db_session):
        raw_key, _ = create_api_key(db_session, name="pinned", allowed_ips=["203.0.113.5"])
        assert validate_api_key(db_session, raw_key, "198.51.100.1") is None

    def test_unknown_address_is_rejected_when_a_list_is_set(self, db_session):
        """Previously the allow-list was skipped whenever no address was passed."""
        raw_key, _ = create_api_key(db_session, name="pinned", allowed_ips=["203.0.113.5"])
        assert validate_api_key(db_session, raw_key, None) is None

    def test_allow_list_is_enforced_on_requests(self, client, db_session):
        """The endpoint passes the client address; the test client's is not on the list."""
        raw_key, _ = create_api_key(db_session, name="pinned", allowed_ips=["203.0.113.5"])
        response = client.get("/api/v1/scans", headers={"X-API-Key": raw_key})
        assert response.status_code == 401


class TestTierLimits:
    def test_anonymous_limits_come_from_settings(self):
        assert get_rate_limits(None) == {
            "per_minute": settings.RATE_LIMIT_PER_MINUTE,
            "per_hour": settings.RATE_LIMIT_PER_HOUR,
            "per_day": settings.RATE_LIMIT_PER_DAY,
        }

    def test_free_tier_limits_come_from_settings(self):
        assert get_rate_limits("free")["per_minute"] == settings.API_KEY_RATE_LIMIT_PER_MINUTE

    def test_paid_tiers(self):
        assert get_rate_limits("pro") == {"per_minute": 100, "per_hour": 1000, "per_day": 10000}
        assert get_rate_limits("enterprise")["per_minute"] == 500

    def test_unknown_tier_gets_free_limits(self):
        assert get_rate_limits("platinum") == get_rate_limits("free")


# ---------------------------------------------------------------------------
# HTTP behaviour
# ---------------------------------------------------------------------------


class TestKeyOnRequests:
    def test_valid_key_is_accepted(self, client, api_key_headers):
        assert client.get("/api/v1/scans", headers=api_key_headers).status_code == 200

    def test_unknown_key_is_refused_not_treated_as_anonymous(self, client):
        response = client.get("/api/v1/scans", headers={"X-API-Key": "bsc_not_a_real_key"})
        assert response.status_code == 401
        assert response.headers["www-authenticate"] == "ApiKey"

    def test_expired_key_is_refused_without_a_server_error(self, client, db_session):
        raw_key, model = create_api_key(db_session, name="expired", expires_in_days=1)
        model.expires_at = datetime.now(timezone.utc) - timedelta(minutes=1)
        db_session.commit()
        response = client.get("/api/v1/scans", headers={"X-API-Key": raw_key})
        assert response.status_code == 401

    def test_key_with_future_expiry_is_accepted(self, client, db_session):
        raw_key, _ = create_api_key(db_session, name="expiring", expires_in_days=1)
        db_session.expire_all()
        response = client.get("/api/v1/scans", headers={"X-API-Key": raw_key})
        assert response.status_code == 200

    def test_key_is_never_echoed_back(self, client, api_key):
        raw_key, _ = api_key
        response = client.post(
            "/api/v1/scan",
            json={"source_code": VALID_SOL, "contract_name": "Echo"},
            headers={"X-API-Key": raw_key},
        )
        assert response.status_code == 200
        assert raw_key not in response.text
        assert raw_key not in str(response.headers)


# ---------------------------------------------------------------------------
# Key management command
# ---------------------------------------------------------------------------


@pytest.fixture
def manage(test_engine, test_tables, monkeypatch):
    """Run ``python -m app.manage`` in-process against the test database."""
    import app.manage as manage_module

    monkeypatch.setattr(
        manage_module,
        "SessionLocal",
        sessionmaker(autocommit=False, autoflush=False, bind=test_engine),
    )
    return manage_module.main


def _printed_key(output):
    for line in output.splitlines():
        if line.startswith("key:"):
            return line.split(":", 1)[1].strip()
    raise AssertionError(f"no key in output: {output!r}")


class TestManageCommand:
    def test_create_key_prints_a_key_that_validates(self, manage, db_session, capsys):
        assert manage(["create-key", "--name", "cli-test"]) == 0
        raw_key = _printed_key(capsys.readouterr().out)

        validated = validate_api_key(db_session, raw_key)
        assert validated is not None
        assert validated.name == "cli-test"
        assert validated.tier == "free"
        assert validated.expires_at is None

    def test_create_key_options_are_stored(self, manage, db_session, capsys):
        code = manage(
            [
                "create-key",
                "--name",
                "cli-options",
                "--tier",
                "pro",
                "--expires-in-days",
                "30",
                "--allowed-ip",
                "203.0.113.5",
                "--allowed-ip",
                "203.0.113.6",
            ]
        )
        assert code == 0
        raw_key = _printed_key(capsys.readouterr().out)

        model = find_valid_api_key(db_session, raw_key, "203.0.113.6")
        assert model.tier == "pro"
        assert model.allowed_ips == "203.0.113.5,203.0.113.6"
        assert model.expires_at > datetime.now() + timedelta(days=29)
        assert find_valid_api_key(db_session, raw_key, "198.51.100.1") is None

    def test_created_key_works_on_the_api(self, manage, client, capsys):
        manage(["create-key", "--name", "cli-api"])
        raw_key = _printed_key(capsys.readouterr().out)
        assert client.get("/api/v1/scans", headers={"X-API-Key": raw_key}).status_code == 200

    def test_non_positive_expiry_is_refused(self, manage, capsys):
        assert manage(["create-key", "--name", "bad", "--expires-in-days", "0"]) == 2
        assert "key:" not in capsys.readouterr().out

    def test_unknown_tier_is_refused(self, manage):
        with pytest.raises(SystemExit):
            manage(["create-key", "--name", "bad", "--tier", "root"])

    def test_list_keys_does_not_print_keys_or_hashes(self, manage, db_session, capsys):
        manage(["create-key", "--name", "cli-listed"])
        raw_key = _printed_key(capsys.readouterr().out)

        assert manage(["list-keys"]) == 0
        listing = capsys.readouterr().out
        assert "cli-listed" in listing
        assert raw_key not in listing
        assert hash_api_key(raw_key) not in listing

    def test_revoke_key(self, manage, db_session, capsys):
        manage(["create-key", "--name", "cli-revoked"])
        raw_key = _printed_key(capsys.readouterr().out)
        key_id = find_valid_api_key(db_session, raw_key).id

        assert manage(["revoke-key", str(key_id)]) == 0
        db_session.expire_all()
        assert validate_api_key(db_session, raw_key) is None

        assert manage(["list-keys"]) == 0
        assert "cli-revoked" not in capsys.readouterr().out
        assert manage(["list-keys", "--include-revoked"]) == 0
        assert "cli-revoked" in capsys.readouterr().out

    def test_revoke_unknown_key_fails(self, manage, capsys):
        assert manage(["revoke-key", "10000000"]) == 1

    def test_list_api_keys_helper_hides_revoked_by_default(self, db_session):
        _raw, model = create_api_key(db_session, name="helper-revoked")
        revoke_api_key(db_session, model.id)
        assert model.id not in [key.id for key in list_api_keys(db_session)]
        assert model.id in [key.id for key in list_api_keys(db_session, include_revoked=True)]


# ---------------------------------------------------------------------------
# Migrations
# ---------------------------------------------------------------------------


def _alembic_config(database_url):
    from alembic.config import Config

    config = Config(str(BACKEND_DIR / "alembic.ini"))
    config.set_main_option("script_location", str(BACKEND_DIR / "alembic"))
    config.set_main_option("sqlalchemy.url", database_url)
    return config


@pytest.fixture
def migrated_database(tmp_path, monkeypatch):
    """A fresh SQLite database built only by ``alembic upgrade head``."""
    from alembic import command

    database_url = f"sqlite:///{tmp_path / 'migrated.db'}"
    # alembic/env.py prefers DATABASE_URL over the value in the config object.
    monkeypatch.setenv("DATABASE_URL", database_url)
    config = _alembic_config(database_url)
    command.upgrade(config, "head")
    engine = create_engine(database_url)
    yield engine, config
    engine.dispose()


class TestMigrations:
    def test_migrations_create_every_model_table_and_column(self, migrated_database):
        """
        Regression: no migration created ``api_keys``, so a database built
        from the shipped migrations could not authenticate any key.
        """
        engine, _config = migrated_database
        inspector = inspect(engine)
        migrated_tables = set(inspector.get_table_names()) - {"alembic_version"}

        assert migrated_tables == set(Base.metadata.tables)
        for name, table in Base.metadata.tables.items():
            migrated_columns = {column["name"] for column in inspector.get_columns(name)}
            assert migrated_columns == {column.name for column in table.columns}, name

    def test_key_created_in_migrated_database_validates(self, migrated_database):
        engine, _config = migrated_database
        session = sessionmaker(bind=engine)()
        try:
            raw_key, _model = create_api_key(session, name="migrated", expires_in_days=1)
            session.expire_all()
            assert validate_api_key(session, raw_key) is not None
        finally:
            session.close()

    def test_scans_reference_api_keys(self, migrated_database):
        engine, _config = migrated_database
        foreign_keys = inspect(engine).get_foreign_keys("scans")
        assert [(fk["constrained_columns"], fk["referred_table"]) for fk in foreign_keys] == [
            (["api_key_id"], "api_keys")
        ]

    def test_downgrade_and_upgrade_round_trip(self, migrated_database):
        from alembic import command

        engine, config = migrated_database
        command.downgrade(config, "base")
        assert set(inspect(engine).get_table_names()) - {"alembic_version"} == set()
        command.upgrade(config, "head")
        assert "api_keys" in inspect(engine).get_table_names()
