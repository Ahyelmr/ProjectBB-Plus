import sqlite3
import pytest

from database.inventory_repo import InventoryRepository
from database.user_repo import UserRepository


class _RepoConnWrapper:
    """Wraps a single sqlite3.Connection for repositories expecting `with self._conn.get_connection() as conn:`."""

    def __init__(self, conn: sqlite3.Connection, db_path: str = ":memory:"):
        self._conn = conn
        self.db_path = db_path

    def get_connection(self):
        return self._conn


@pytest.fixture
def repo_db_conn(tmp_path):
    """Creates an isolated SQLite database with the tables used by InventoryRepository and UserRepository."""
    db_file = tmp_path / "test_repo.db"
    conn = sqlite3.connect(db_file)
    conn.row_factory = sqlite3.Row
    conn.executescript(
        """
        CREATE TABLE inventory (
            sku TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            price REAL NOT NULL,
            category TEXT NOT NULL,
            image_path TEXT DEFAULT '',
            is_active INTEGER NOT NULL DEFAULT 1
        );

        CREATE TABLE order_items (
            item_id INTEGER PRIMARY KEY AUTOINCREMENT,
            order_id INTEGER NOT NULL,
            sku TEXT NOT NULL,
            quantity INTEGER NOT NULL,
            price_per_unit REAL NOT NULL
        );

        CREATE TABLE users (
            user_id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT NOT NULL UNIQUE,
            password_hash TEXT NOT NULL,
            role TEXT NOT NULL
        );
        """
    )
    conn.commit()
    try:
        yield conn, str(db_file)
    finally:
        conn.close()


@pytest.fixture
def inventory_repo(repo_db_conn):
    conn, db_path = repo_db_conn
    return InventoryRepository(_RepoConnWrapper(conn, db_path))


@pytest.fixture
def user_repo(repo_db_conn):
    conn, db_path = repo_db_conn
    return UserRepository(_RepoConnWrapper(conn, db_path))


# --- InventoryRepository Assertions ---


def test_add_item_validation_and_upsert(inventory_repo):
    # Missing required fields and invalid prices fail cleanly
    ok, msg = inventory_repo.add_item("", "Burger", 85.0, "Meals")
    assert ok is False
    assert "SKU" in msg

    ok, msg = inventory_repo.add_item("SKU1", "   ", 85.0, "Meals")
    assert ok is False
    assert "name" in msg.lower()

    ok, msg = inventory_repo.add_item("SKU1", "Burger", 85.0, "")
    assert ok is False
    assert "Category" in msg

    ok, msg = inventory_repo.add_item("SKU1", "Burger", -10.0, "Meals")
    assert ok is False
    assert "negative" in msg.lower()

    ok, msg = inventory_repo.add_item("SKU1", "Burger", "not-a-number", "Meals")
    assert ok is False
    assert "valid number" in msg.lower()

    # Valid insert normalizes SKU to uppercase and trims fields
    ok, _ = inventory_repo.add_item("  sku-01 ", "  Classic Burger  ", 85.0, "  Meals  ", "assets/burger.png")
    assert ok is True
    assert inventory_repo.sku_exists("SKU-01") is True
    assert inventory_repo.sku_exists("sku-01") is True

    # Upsert on same SKU updates fields in place
    ok, _ = inventory_repo.add_item("SKU-01", "Double Burger", 120.0, "Meals", "assets/double.png")
    assert ok is True
    items = inventory_repo.get_menu_items()
    assert len(items) == 1
    assert items[0]["name"] == "Double Burger"
    assert items[0]["price"] == pytest.approx(120.0)
    assert items[0]["image_path"] == "assets/double.png"


def test_menu_filtering_sorting_and_categories(inventory_repo):
    inventory_repo.add_item("S02", "Cheese Fries", 55.0, "Sides")
    inventory_repo.add_item("S01", "Apple Pie", 45.0, "Desserts")
    inventory_repo.add_item("S03", "Burger Combo", 130.0, "Meals")

    assert inventory_repo.get_categories() == ["Desserts", "Meals", "Sides"]

    by_price_asc = inventory_repo.get_menu_items(sort_by="Price (Asc)")
    assert [row["sku"] for row in by_price_asc] == ["S01", "S02", "S03"]

    by_price_desc = inventory_repo.get_menu_items(sort_by="Price (Desc)")
    assert [row["sku"] for row in by_price_desc] == ["S03", "S02", "S01"]

    by_sku = inventory_repo.get_menu_items(sort_by="SKU Number")
    assert [row["sku"] for row in by_sku] == ["S01", "S02", "S03"]

    filtered = inventory_repo.get_menu_items(category="Meals", search_query="combo")
    assert len(filtered) == 1
    assert filtered[0]["sku"] == "S03"


def test_delete_item_hard_vs_soft_delete(inventory_repo, repo_db_conn):
    conn, _ = repo_db_conn

    # Unreferenced item is hard-deleted from inventory
    inventory_repo.add_item("TEMP1", "Temp Item", 50.0, "Snacks")
    ok, _ = inventory_repo.delete_item("TEMP1")
    assert ok is True
    assert inventory_repo.sku_exists("TEMP1") is False
    remaining = conn.execute("SELECT 1 FROM inventory WHERE sku = 'TEMP1'").fetchone()
    assert remaining is None

    # Item referenced in order_items is soft-deleted (is_active = 0) to preserve order history
    inventory_repo.add_item("HIST1", "Past Order Item", 90.0, "Meals")
    conn.execute(
        "INSERT INTO order_items (order_id, sku, quantity, price_per_unit) VALUES (1, 'HIST1', 2, 90.0)"
    )
    conn.commit()

    ok, _ = inventory_repo.delete_item("HIST1")
    assert ok is True
    assert inventory_repo.sku_exists("HIST1") is False
    assert [r["sku"] for r in inventory_repo.get_menu_items()] == []

    row = conn.execute("SELECT is_active FROM inventory WHERE sku = 'HIST1'").fetchone()
    assert row is not None
    assert row["is_active"] == 0


def test_import_from_csv_with_bom_and_upsert(inventory_repo, tmp_path):
    csv_path = tmp_path / "menu_import.csv"
    csv_path.write_text(
        "SKU,Name,Price,Category,Image Path\n"
        "M01,Tapsilog,120.00,Breakfast Meals,assets/tapsilog.png\n"
        "M02,Invalid Price Row,abc,Breakfast Meals,\n"
        "M03,Garlic Wings,150.00,Chicken Wings,\n",
        encoding="utf-8-sig",
    )

    inventory_repo.import_from_csv(str(csv_path))

    assert inventory_repo.sku_exists("M01") is True
    assert inventory_repo.sku_exists("M02") is False
    assert inventory_repo.sku_exists("M03") is True
    assert len(inventory_repo.get_menu_items()) == 2


# --- UserRepository Assertions ---


def test_password_hashing_and_verification(user_repo):
    pw_hash = user_repo.hash_password("SecretPass123")
    assert pw_hash.startswith("pbkdf2_sha256$")
    assert "SecretPass123" not in pw_hash

    assert user_repo.verify_password(pw_hash, "SecretPass123") is True
    assert user_repo.verify_password(pw_hash, "WrongPassword") is False
    assert user_repo.verify_password("malformed_hash", "SecretPass123") is False


def test_create_user_validation_duplicates_and_authentication(user_repo):
    # Validation checks
    ok, _ = user_repo.create_user("ab", "pass123", "Staff")
    assert ok is False

    ok, _ = user_repo.create_user("bad user", "pass123", "Staff")
    assert ok is False

    ok, _ = user_repo.create_user("validuser", "12345", "Staff")
    assert ok is False

    ok, _ = user_repo.create_user("validuser", "pass123", "Manager")
    assert ok is False

    # Valid Admin & Staff creation
    ok, _ = user_repo.create_user("owner1", "AdminPass123", "admin")
    assert ok is True

    ok, _ = user_repo.create_user("cashier1", "StaffPass123", "staff")
    assert ok is True

    # Duplicate username rejected
    ok, msg = user_repo.create_user("cashier1", "AnotherPass123", "Staff")
    assert ok is False
    assert "already taken" in msg.lower()

    # Authentication checks
    assert user_repo.authenticate_user("owner1", "AdminPass123") == "Admin"
    assert user_repo.authenticate_user("cashier1", "StaffPass123") == "Staff"
    assert user_repo.authenticate_user("cashier1", "WrongPass") is None
    assert user_repo.authenticate_user("unknown_user", "StaffPass123") is None