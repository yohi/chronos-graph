"""integration fixture が製品用・レガシーの接続変数を参照しないことを固定する。

以前は POSTGRES_* / PG_* への fallback を仕様として固定していたが、本番設定を
引き継ぐ原因だったため、TEST_* のみを読む契約へ置き換えた。
"""

from __future__ import annotations

import importlib

from tests import safety


def test_conftest_exposes_no_connection_constants(monkeypatch):
    for prefix in ("POSTGRES", "PG"):
        monkeypatch.setenv(f"{prefix}_HOST", "legacy-host")
        monkeypatch.setenv(f"{prefix}_PASSWORD", "legacy_password")

    conftest = importlib.reload(importlib.import_module("tests.integration.conftest"))

    assert not [n for n in vars(conftest) if n.startswith(("PG_", "NEO4J_", "REDIS_"))]


def test_dedicated_test_settings_take_precedence_over_product_settings():
    product = {
        "POSTGRES_HOST": "db.production.invalid",
        "POSTGRES_DB": "context_store",
        "PG_HOST": "legacy-host",
        "PG_PASSWORD": "legacy_password",
    }
    dedicated = {
        "TEST_DB_HOST": "localhost",
        "TEST_DB_PORT": "5435",
        "TEST_DB_NAME": "context_store_test",
        "TEST_DB_USER": "context_store_test",
        "TEST_DB_PASSWORD": "test_only_password",
    }

    target = safety.postgres_target(safety.capture_environment({**product, **dedicated}))

    assert (target.host, target.port) == ("localhost", 5435)
    assert (target.database, target.user) == ("context_store_test", "context_store_test")
    assert target.password.get_secret_value() == "test_only_password"
