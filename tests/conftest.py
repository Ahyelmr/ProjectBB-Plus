from pathlib import Path
import sqlite3
import pytest


@pytest.fixture
def temp_project_root(tmp_path: Path) -> Path:
    """Create an isolated temporary project directory structure."""
    (tmp_path / "data").mkdir(parents=True, exist_ok=True)
    (tmp_path / "assets").mkdir(parents=True, exist_ok=True)
    return tmp_path


@pytest.fixture
def sample_inventory_csv(tmp_path: Path) -> Path:
    """Create a sample CSV file for testing inventory import."""
    csv_file = tmp_path / "inventory_import.csv"
    csv_file.write_text(
        "sku,name,category,price,stock\n"
        "SKU-001,Classic Burger,Meals,85.00,25\n"
        "SKU-002,Iced Tea,Drinks,35.00,40\n"
        "SKU-003,Cheese Fries,Sides,55.00,15\n",
        encoding="utf-8",
    )
    return csv_file


@pytest.fixture
def sqlite_conn(temp_project_root: Path):
    """Provide an isolated SQLite connection inside temp_project_root/data."""
    db_path = temp_project_root / "data" / "test_projectbb.db"
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
    finally:
        conn.close()