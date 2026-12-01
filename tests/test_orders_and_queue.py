from datetime import datetime
import sqlite3
from unittest.mock import MagicMock
import pytest

from database.order_repo import OrderRepository
from services.queue_service import QueueService


@pytest.fixture
def order_db_conn(tmp_path):
    """Create an isolated SQLite connection with the tables used by OrderRepository."""
    db_file = tmp_path / "test_orders.db"
    conn = sqlite3.connect(db_file)
    conn.row_factory = sqlite3.Row
    conn.executescript(
        """
        CREATE TABLE inventory (
            sku TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            category TEXT NOT NULL,
            price REAL NOT NULL
        );

        CREATE TABLE orders (
            order_id INTEGER PRIMARY KEY AUTOINCREMENT,
            sequence_number INTEGER NOT NULL,
            order_type TEXT NOT NULL DEFAULT 'DINE IN',
            order_date TEXT NOT NULL,
            total_amount REAL NOT NULL,
            amount_tendered REAL,
            change_amount REAL,
            discount_applied TEXT DEFAULT 'None',
            status TEXT NOT NULL DEFAULT 'PREPARING'
        );

        CREATE TABLE order_items (
            item_id INTEGER PRIMARY KEY AUTOINCREMENT,
            order_id INTEGER NOT NULL,
            sku TEXT NOT NULL,
            quantity INTEGER NOT NULL,
            price_per_unit REAL NOT NULL
        );

        CREATE TABLE daily_sequence (
            date_str TEXT NOT NULL,
            order_type TEXT NOT NULL,
            last_sequence INTEGER NOT NULL,
            PRIMARY KEY (date_str, order_type)
        );

        INSERT INTO inventory (sku, name, category, price) VALUES
            ('SKU-BURGER', 'Classic Burger', 'Meals', 85.00),
            ('SKU-TEA', 'Iced Tea', 'Drinks', 35.00);
        """
    )
    conn.commit()
    try:
        yield conn
    finally:
        conn.close()


class _ConnAdapter:
    """Adapts a single sqlite3.Connection to OrderRepository's `with self._conn.get_connection() as conn:` pattern."""

    def __init__(self, conn: sqlite3.Connection):
        self._conn = conn

    def get_connection(self):
        return self._conn


@pytest.fixture
def order_repo(order_db_conn):
    return OrderRepository(_ConnAdapter(order_db_conn))


def test_order_type_normalization_and_formatting(order_repo):
    assert order_repo.normalize_order_type("takeout") == "TAKE OUT"
    assert order_repo.normalize_order_type("to-go") == "TAKE OUT"
    assert order_repo.normalize_order_type(None) == "DINE IN"
    assert order_repo.format_order_code("take out", 1) == "TO 001"
    assert order_repo.format_order_code("DINE IN", 12) == "DI 012"


def test_independent_dine_in_and_take_out_sequences(order_repo):
    cart = {
        "SKU-BURGER": {"name": "Classic Burger", "qty": 1, "price": 85.00},
    }

    di_seq_1, di_id_1 = order_repo.create_order(cart, 85.00, order_type="DINE IN")
    to_seq_1, to_id_1 = order_repo.create_order(cart, 85.00, order_type="TAKEOUT")
    di_seq_2, di_id_2 = order_repo.create_order(cart, 85.00, order_type="DINE IN")

    assert (di_seq_1, di_id_1) == (1, 1)
    assert (to_seq_1, to_id_1) == (1, 2)
    assert (di_seq_2, di_id_2) == (2, 3)


def test_create_order_receipt_active_queue_and_daily_tally(order_repo):
    cart = {
        "SKU-BURGER": {"name": "Classic Burger", "qty": 2, "price": 85.00},
        "SKU-TEA": {"name": "Iced Tea", "qty": 1, "price": 35.00},
    }
    seq_num, order_id = order_repo.create_order(
        cart_items=cart,
        total_amount=205.00,
        discount_applied="None",
        amount_tendered=250.00,
        change_amount=45.00,
        order_type="TO",
    )

    assert seq_num == 1
    assert order_id == 1

    # Order starts as PREPARING and appears in active orders with formatted code
    active = order_repo.get_active_orders(include_category=True)
    assert len(active) == 1
    assert active[0]["order_code"] == "TO 001"
    assert active[0]["order_type"] == "TAKE OUT"
    assert active[0]["status"] == "PREPARING"
    assert active[0]["items"] == [
        (2, "Classic Burger", "Meals"),
        (1, "Iced Tea", "Drinks"),
    ]

    # Receipt payload includes line items and payment details
    receipt = order_repo.get_order_for_receipt(order_id)
    assert receipt is not None
    assert receipt["order_code"] == "TO 001"
    assert receipt["total_amount"] == pytest.approx(205.00)
    assert receipt["amount_tendered"] == pytest.approx(250.00)
    assert receipt["change_amount"] == pytest.approx(45.00)
    assert len(receipt["items"]) == 2

    # Daily item tally only counts COMPLETED orders
    today_str = datetime.now().strftime("%Y-%m-%d")
    assert order_repo.get_daily_item_tally(today_str) == []

    order_repo.update_order_status(order_id, "COMPLETED")
    tally = order_repo.get_daily_item_tally(today_str)
    assert tally == [
        ("Classic Burger", 2, pytest.approx(170.00)),
        ("Iced Tea", 1, pytest.approx(35.00)),
    ]


def test_queue_service_checkout_ready_reprint_and_complete(order_repo, order_db_conn):
    mock_printer = MagicMock()
    mock_printer.printer_name = "POS-58"
    mock_printer.print_receipt.return_value = True
    mock_tts = MagicMock()

    # Lightweight facade exposing _get_connection() and OrderRepository methods used by QueueService
    db_facade = MagicMock(wraps=order_repo)
    db_facade._get_connection = lambda: order_db_conn

    service = QueueService(
        db_manager=db_facade,
        printer_service=mock_printer,
        tts_service=mock_tts,
        printer_name="POS-58",
    )

    cart = {"SKU-BURGER": {"name": "Classic Burger", "qty": 1, "price": 85.00}}
    seq_num, order_id = service.process_new_transaction(
        cart_items=cart,
        total_amount=85.00,
        discount_applied="None",
        amount_tendered=100.00,
        change_amount=15.00,
        order_type="TAKE OUT",
    )

    assert seq_num == 1
    mock_printer.print_receipt.assert_called_once()
    assert mock_printer.print_receipt.call_args.kwargs["order_type"] == "TAKE OUT"
    mock_tts.announce_order.assert_not_called()

    # mark_order_ready without explicit seq_num/order_type looks them up from orders table
    service.mark_order_ready(order_id)
    mock_tts.announce_order.assert_called_once_with(1, order_type="TAKE OUT")

    row = order_db_conn.execute(
        "SELECT status FROM orders WHERE order_id = ?", (order_id,)
    ).fetchone()
    assert row["status"] == "READY"

    # reprint_order fetches saved order and passes is_reprint=True
    ok, msg = service.reprint_order(order_id)
    assert ok is True
    assert "TO 001" in msg
    assert mock_printer.print_receipt.call_args.kwargs["is_reprint"] is True

    # complete_order transitions order to COMPLETED and removes it from active orders
    service.complete_order(order_id)
    assert order_repo.get_active_orders() == []