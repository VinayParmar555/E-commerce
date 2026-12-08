"""Checkout transaction tests. They need a real Postgres (row locks)."""
import threading
import uuid
from unittest.mock import patch

import pytest

from test.conftest import fake_redis  # noqa: F401  (patches redis)
from main import app  # noqa: F401  (registers all models)
from app.db.session import session
from app.db.models.cart import Cart
from app.db.models.order import Order, OrderItem
from app.db.models.payment import Payment
from app.db.models.products import Product
from app.db.models.shipping import ShippingAddress, ShippingStatus
from app.db.models.user import Users
from app.schema.payment import PaymentCreate, PaymentGateway
from app.schema.shipping import ShippingStatus as SchemaShippingStatus
from app.services.order_service import (
    cancel_placed_order, checkout, update_shipping_status
)
from app.services.payment_service import process_razorpay_webhook

PRICE = 100


@pytest.fixture
def shop():
    """Creates products and buyers, and removes everything afterwards."""
    user_ids, product_ids = [], []

    def product(stock):
        with session() as db:
            p = Product(name="t", price=PRICE, description="t", quantity=stock)
            db.add(p)
            db.commit()
            product_ids.append(p.id)
            return p.id

    def buyer(product_id, quantity=1):
        with session() as db:
            u = Users(name="t", email=f"{uuid.uuid4().hex}@example.com", hashed_password="x")
            db.add(u)
            db.flush()
            a = ShippingAddress(user_id=u.id, address_line1="x", city="x",
                                postal_code=400001, state="x", country="x")
            db.add(a)
            db.add(Cart(user_id=u.id, product_id=product_id, quantity=quantity,
                        price=PRICE, total_price=PRICE * quantity))
            db.commit()
            user_ids.append(u.id)
            return u.id, a.id

    yield product, buyer

    with session() as db:
        order_ids = [o.id for o in db.query(Order).filter(Order.user_id.in_(user_ids))]
        for model, column, ids in (
            (Payment, Payment.order_id, order_ids),
            (OrderItem, OrderItem.order_id, order_ids),
            (ShippingStatus, ShippingStatus.order_id, order_ids),
            (Order, Order.id, order_ids),
            (Cart, Cart.user_id, user_ids),
            (ShippingAddress, ShippingAddress.user_id, user_ids),
            (Users, Users.id, user_ids),
            (Product, Product.id, product_ids),
        ):
            db.query(model).filter(column.in_(ids)).delete(synchronize_session=False)
        db.commit()


def place(user_id, address_id, quantity=1, succeed=True, gateway=PaymentGateway.mock):
    """Does what the router does: checkout, then commit or roll back."""
    data = PaymentCreate(amount=PRICE * quantity, shipping_address_id=address_id,
                         gateway=gateway, simulate_succ=succeed)
    with session() as db:
        try:
            checkout(db, user_id, data)
            db.commit()
            return "ok"
        except Exception as e:
            db.rollback()
            return type(e).__name__


def state(product_id, user_id):
    with session() as db:
        return {
            "stock": db.get(Product, product_id).quantity,
            "cart": db.query(Cart).filter(Cart.user_id == user_id).count(),
            "orders": db.query(Order).filter(Order.user_id == user_id).count(),
            "payments": db.query(Payment).filter(Payment.user_id == user_id).count(),
        }


def order_id_of(user_id):
    with session() as db:
        return db.query(Order).filter(Order.user_id == user_id).one().id


def run_together(calls):
    barrier = threading.Barrier(len(calls))
    results = []

    def worker(call):
        barrier.wait()
        results.append(call())

    threads = [threading.Thread(target=worker, args=(c,), daemon=True) for c in calls]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    assert len(results) == len(calls), "a checkout hung"
    return results


def test_successful_checkout(shop):
    product, buyer = shop
    pid = product(5)
    uid, aid = buyer(pid, 2)
    assert place(uid, aid, 2) == "ok"
    assert state(pid, uid) == {"stock": 3, "cart": 0, "orders": 1, "payments": 1}


def test_failed_payment_keeps_stock_and_cart(shop):
    product, buyer = shop
    pid = product(5)
    uid, aid = buyer(pid)
    place(uid, aid, succeed=False)
    result = state(pid, uid)
    assert (result["stock"], result["cart"]) == (5, 1)


def test_crash_after_payment_rolls_back_everything(shop):
    product, buyer = shop
    pid = product(5)
    uid, aid = buyer(pid)
    with patch("app.services.order_service.OrderItem", side_effect=RuntimeError):
        assert place(uid, aid) == "RuntimeError"
    assert state(pid, uid) == {"stock": 5, "cart": 1, "orders": 0, "payments": 0}


def test_concurrent_buyers_cannot_oversell(shop):
    product, buyer = shop
    pid = product(1)
    buyers = [buyer(pid) for _ in range(5)]
    results = run_together([lambda b=b: place(*b) for b in buyers])
    assert sorted(results) == ["InsufficientStockError"] * 4 + ["ok"]
    assert state(pid, buyers[0][0])["stock"] == 0


def test_double_submit_creates_one_order(shop):
    product, buyer = shop
    pid = product(5)
    uid, aid = buyer(pid)
    run_together([lambda: place(uid, aid)] * 2)
    assert state(pid, uid) == {"stock": 4, "cart": 0, "orders": 1, "payments": 1}


def test_cancel_restocks_only_once(shop):
    product, buyer = shop
    pid = product(5)
    uid, aid = buyer(pid, 2)
    place(uid, aid, 2)
    oid = order_id_of(uid)

    def cancel():
        with session() as db:
            return bool(cancel_placed_order(db, uid, oid))

    assert sorted(run_together([cancel, cancel])) == [False, True]
    assert state(pid, uid)["stock"] == 5


def test_admin_cancel_restocks(shop):
    product, buyer = shop
    pid = product(5)
    uid, aid = buyer(pid)
    place(uid, aid)
    with session() as db:
        update_shipping_status(db, SchemaShippingStatus.cancelled, order_id_of(uid))
    assert state(pid, uid)["stock"] == 5


@patch("app.services.payment_service._razorpay_client")
def test_razorpay_webhooks_keep_stock_correct(client, shop):
    product, buyer = shop
    pid = product(5)
    uid, aid = buyer(pid)
    rz_id = f"order_{uuid.uuid4().hex}"
    client.order.create.return_value = {"id": rz_id}
    assert place(uid, aid, gateway=PaymentGateway.razorpay) == "ok"

    def webhook(event):
        payload = {"event": event, "payload": {"payment": {"entity": {
            "order_id": rz_id, "id": f"pay_{uuid.uuid4().hex}"}}}}
        with session() as db:
            process_razorpay_webhook(db, payload, "sig")

    assert state(pid, uid)["stock"] == 4   # reserved
    webhook("payment.failed")
    webhook("payment.failed")              # duplicate delivery
    assert state(pid, uid)["stock"] == 5   # released once
    webhook("payment.captured")            # customer retried and paid
    webhook("payment.captured")
    assert state(pid, uid)["stock"] == 4
    webhook("payment.failed")              # late event must not undo a paid order
    assert state(pid, uid)["stock"] == 4
