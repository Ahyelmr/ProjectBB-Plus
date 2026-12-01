import sqlite3
from unittest.mock import MagicMock
import pytest

from database.connection import DatabaseConnection
from database.user_repo import UserRepository


@pytest.fixture
def patched_default_db_path(tmp_path, monkeypatch):
    """Points get_db_path() at an isolated temp database file when db_path=None."""
    target_db = tmp_path / "data" / "projectbb.db"
    target_db.parent.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr("database.connection.get_db_path", lambda: str(target_db))
    return target_db


def test_fresh_init_creates_schema_and_seeds_users(tmp_path):
    db_file = tmp_path / "fresh.db"
    db_conn = DatabaseConnection(db_path=str(db_file))

    with db_conn.get_connection() as conn:
        tables = {
            row["name"]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }
        assert {
            "users",
            "discounts",
            "inventory",
            "daily_sequence",
            "orders",
            "order_items",
        }.issubset(tables)

        users = {
            row["username"]: row
            for row in conn.execute(
                "SELECT username, password_hash, role FROM users"
            ).fetchall()
        }
        assert set(users.keys()) == {"admin", "staff"}
        assert users["admin"]["role"] == "Admin"
        assert users["staff"]["role"] == "Staff"
        assert users["admin"]["password_hash"].startswith("pbkdf2_sha256$")
        assert users["staff"]["password_hash"].startswith("pbkdf2_sha256$")
        assert UserRepository.verify_password(users["admin"]["password_hash"], "admin123")
        assert UserRepository.verify_password(users["staff"]["password_hash"], "staff123")


def test_migrations_order_type_normalization_sequence_reconcile_and_password_upgrade(
    tmp_path,
):
    db_file = tmp_path / "legacy.db"
    seed_conn = sqlite3.connect(db_file)
    seed_conn.row_factory = sqlite3.Row

    # Simulate pre-migration schema: legacy daily_sequence PK, orders without order_type/payment cols,
    # inventory without is_active, and a legacy plaintext password on a user.
    seed_conn.executescript(
        """
        CREATE TABLE users (
            user_id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT UNIQUE NOT NULL,
            password_hash TEXT NOT NULL,
            role TEXT CHECK(role IN ('Admin', 'Staff')) NOT NULL
        );

        CREATE TABLE discounts (
            code TEXT PRIMARY KEY,
            percentage REAL NOT NULL,
            status TEXT CHECK(status IN ('ACTIVE', 'INACTIVE')) DEFAULT 'ACTIVE'
        );

        CREATE TABLE inventory (
            sku TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            price REAL NOT NULL,
            category TEXT NOT NULL,
            image_path TEXT
        );

        CREATE TABLE daily_sequence (
            date_str TEXT PRIMARY KEY,
            last_sequence INTEGER NOT NULL
        );

        CREATE TABLE orders (
            order_id INTEGER PRIMARY KEY AUTOINCREMENT,
            sequence_number INTEGER NOT NULL,
            order_date TEXT NOT NULL,
            total_amount REAL NOT NULL,
            discount_applied TEXT,
            status TEXT DEFAULT 'PENDING'
        );

        CREATE TABLE order_items (
            item_id INTEGER PRIMARY KEY AUTOINCREMENT,
            order_id INTEGER NOT NULL,
            sku TEXT NOT NULL,
            quantity INTEGER NOT NULL,
            price_per_unit REAL NOT NULL
        );

        INSERT INTO users (username, password_hash, role)
        VALUES ('legacy_cashier', 'PlaintextPass99', 'Staff');

        INSERT INTO inventory (sku, name, price, category, image_path)
        VALUES ('ITEM-1', 'Burger', 90.0, 'Meals', '');

        INSERT INTO orders (sequence_number, order_date, total_amount, discount_applied, status)
        VALUES
            (1, '2026-12-01 10:00:00', 90.0, 'None', 'COMPLETED'),
            (2, '2026-12-01 10:05:00', 180.0, 'None', 'PREPARING');
        """
    )
    # Add a variant order_type column before running DatabaseConnection to verify normalization
    seed_conn.execute("ALTER TABLE orders ADD COLUMN order_type TEXT")
    seed_conn.execute("UPDATE orders SET order_type = 'to-go' WHERE order_id = 2")
    seed_conn.commit()
    seed_conn.close()

    db_conn = DatabaseConnection(db_path=str(db_file))

    with db_conn.get_connection() as conn:
        order_cols = {
            row["name"] for row in conn.execute("PRAGMA table_info(orders)").fetchall()
        }
        assert {"order_type", "amount_tendered", "change_amount"}.issubset(order_cols)

        inv_cols = {
            row["name"] for row in conn.execute("PRAGMA table_info(inventory)").fetchall()
        }
        assert "is_active" in inv_cols
        inv_row = conn.execute(
            "SELECT is_active FROM inventory WHERE sku = 'ITEM-1'"
        ).fetchone()
        assert inv_row["is_active"] == 1

        # amount_tendered defaults to total_amount when column was added
        o1 = conn.execute(
            "SELECT order_type, amount_tendered, change_amount FROM orders WHERE order_id = 1"
        ).fetchone()
        assert o1["order_type"] == "DINE IN"
        assert o1["amount_tendered"] == pytest.approx(90.0)
        assert o1["change_amount"] == pytest.approx(0.0)

        # Variant order_type ('to-go') normalized to 'TAKE OUT'
        o2 = conn.execute(
            "SELECT order_type FROM orders WHERE order_id = 2"
        ).fetchone()
        assert o2["order_type"] == "TAKE OUT"

        # daily_sequence reconciled per (date_str, order_type)
        seq_rows = conn.execute(
            "SELECT date_str, order_type, last_sequence FROM daily_sequence ORDER BY order_type"
        ).fetchall()
        assert [(r["date_str"], r["order_type"], r["last_sequence"]) for r in seq_rows] == [
            ("2026-12-01", "DINE IN", 1),
            ("2026-12-01", "TAKE OUT", 2),
        ]

        # Legacy plaintext password upgraded to PBKDF2-SHA256
        user_row = conn.execute(
            "SELECT password_hash FROM users WHERE username = 'legacy_cashier'"
        ).fetchone()
        assert user_row["password_hash"].startswith("pbkdf2_sha256$")
        assert UserRepository.verify_password(user_row["password_hash"], "PlaintextPass99")


def test_frozen_pyinstaller_seeds_bundled_db_once(tmp_path, monkeypatch):
    # Prepare a fake bundled starter DB in sys._MEIPASS/data/projectbb.db
    meipass_dir = tmp_path / "meipass"
    bundled_db = meipass_dir / "data" / "projectbb.db"
    bundled_db.parent.mkdir(parents=True, exist_ok=True)

    starter_conn = sqlite3.connect(bundled_db)
    starter_conn.executescript(
        """
        CREATE TABLE inventory (
            sku TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            price REAL NOT NULL,
            category TEXT NOT NULL,
            image_path TEXT,
            is_active INTEGER NOT NULL DEFAULT 1
        );
        INSERT INTO inventory (sku, name, price, category, image_path, is_active)
        VALUES ('SEED-01', 'Preloaded Item', 125.0, 'Specials', '', 1);
        """
    )
    starter_conn.commit()
    starter_conn.close()

    writable_db = tmp_path / "writable" / "data" / "projectbb.db"
    monkeypatch.setattr("database.connection.get_db_path", lambda: str(writable_db))
    monkeypatch.setattr("database.connection.sys.frozen", True, raising=False)
    monkeypatch.setattr("database.connection.sys._MEIPASS", str(meipass_dir), raising=False)

    # First launch copies bundled DB and runs init_db
    db_conn = DatabaseConnection()
    assert writable_db.exists()

    with db_conn.get_connection() as conn:
        seeded_item = conn.execute(
            "SELECT name, price FROM inventory WHERE sku = 'SEED-01'"
        ).fetchone()
        assert seeded_item is not None
        assert seeded_item["name"] == "Preloaded Item"
        assert seeded_item["price"] == pytest.approx(125.0)

        # Mutate a row to verify second launch does not overwrite existing DB
        conn.execute("UPDATE inventory SET price = 999.0 WHERE sku = 'SEED-01'")
        conn.commit()

    monkeypatch.setattr(
        "database.connection.shutil.copy2",
        MagicMock(side_effect=AssertionError("Should not overwrite existing DB")),
    )
    db_conn_second = DatabaseConnection()
    with db_conn_second.get_connection() as conn:
        row = conn.execute(
            "SELECT price FROM inventory WHERE sku = 'SEED-01'"
        ).fetchone()
        assert row["price"] == pytest.approx(999.0)