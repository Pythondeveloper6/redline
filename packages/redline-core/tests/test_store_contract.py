"""The store contract kit (``redline_core.testing.store_contract``) run against SQLiteStore."""

from __future__ import annotations

import pytest

from redline_core.storage import SQLiteStore
from redline_core.testing.store_contract import StoreRunContract


class TestSQLiteRunContract(StoreRunContract):
    @pytest.fixture
    def store(self, tmp_path):
        s = SQLiteStore(str(tmp_path / "contract.db"), background=False)
        yield s
        s.close()
