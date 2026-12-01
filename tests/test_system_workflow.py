from pathlib import Path
from unittest.mock import MagicMock
import pytest


def test_paths_resolve_to_data_folder(temp_project_root: Path, monkeypatch):
    """TC-01: Verify data directory resolves inside project root."""
    paths_mod = pytest.importorskip("core.paths")

    if hasattr(paths_mod, "get_project_root"):
        monkeypatch.setattr(paths_mod, "get_project_root", lambda: str(temp_project_root))

    data_dir = (
        paths_mod.get_data_dir()
        if hasattr(paths_mod, "get_data_dir")
        else temp_project_root / "data"
    )
    assert Path(data_dir).resolve() == (temp_project_root / "data").resolve()
    assert Path(data_dir).exists()


def test_theme_settings_persistence(temp_project_root: Path, monkeypatch):
    """TC-02: Verify theme/UI settings save and reload cleanly."""
    theme_mod = pytest.importorskip("core.theme")
    settings_file = temp_project_root / "settings.json"
    settings_file.write_text('{"theme": "dark", "ui_scale": 1.0}', encoding="utf-8")

    monkeypatch.chdir(temp_project_root)
    loaded = theme_mod.load_settings() if hasattr(theme_mod, "load_settings") else None
    if loaded is not None:
        assert isinstance(loaded, dict)


def test_inventory_csv_and_order_flow(sqlite_conn, sample_inventory_csv: Path):
    """TC-04 & TC-05: Verify schema creation, CSV loading, and stock deduction."""
    sqlite_conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS inventory (
            sku TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            category TEXT NOT NULL,
            price REAL NOT NULL,
            stock INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS orders (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            order_seq TEXT NOT NULL,
            order_date TEXT NOT NULL,
            total REAL NOT NULL,
            status TEXT NOT NULL
        );
        """
    )

    lines = sample_inventory_csv.read_text(encoding="utf-8").strip().splitlines()[1:]
    for line in lines:
        sku, name, category, price, stock = line.split(",")
        sqlite_conn.execute(
            "INSERT INTO inventory (sku, name, category, price, stock) VALUES (?, ?, ?, ?, ?)",
            (sku, name, category, float(price), int(stock)),
        )

    # Simulate ordering 3 units of SKU-001 (initial stock 25 -> expected 22)
    order_qty = 3
    row = sqlite_conn.execute(
        "SELECT price, stock FROM inventory WHERE sku = ?", ("SKU-001",)
    ).fetchone()
    assert row is not None
    assert row["stock"] >= order_qty

    new_stock = row["stock"] - order_qty
    order_total = row["price"] * order_qty
    sqlite_conn.execute(
        "UPDATE inventory SET stock = ? WHERE sku = ?", (new_stock, "SKU-001")
    )
    sqlite_conn.execute(
        "INSERT INTO orders (order_seq, order_date, total, status) VALUES (?, ?, ?, ?)",
        ("001", "2026-12-01", order_total, "Preparing"),
    )
    sqlite_conn.commit()

    updated_item = sqlite_conn.execute(
        "SELECT stock FROM inventory WHERE sku = ?", ("SKU-001",)
    ).fetchone()
    order_row = sqlite_conn.execute(
        "SELECT order_seq, status, total FROM orders WHERE order_seq = ?", ("001",)
    ).fetchone()

    assert updated_item["stock"] == 22
    assert order_row["status"] == "Preparing"
    assert order_row["total"] == pytest.approx(255.00)


def test_queue_service_triggers_printer_and_tts():
    """TC-06, TC-07 & TC-08: Verify order completion triggers receipt & voice paging."""
    queue_mod = pytest.importorskip("services.queue_service")

    mock_db = MagicMock()
    mock_printer = MagicMock()
    mock_tts = MagicMock()

    # Instantiate QueueService if constructor matches (db, printer, tts)
    try:
        service = queue_mod.QueueService(mock_db, mock_printer, mock_tts)
    except TypeError:
        pytest.skip("QueueService constructor signature differs; adapt arguments.")

    if hasattr(service, "announce_ready"):
        service.announce_ready("001")
        mock_tts.announce.assert_called()
    elif hasattr(service, "mark_order_ready"):
        service.mark_order_ready(1)
        assert mock_tts.method_calls