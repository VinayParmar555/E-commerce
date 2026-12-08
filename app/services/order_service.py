from sqlalchemy.orm import Session, selectinload
from app.db.models.cart import Cart
from app.db.models.order import Order, OrderItem
from app.db.models.shipping import ShippingAddress
from app.schema.order import OrderStatus
from app.schema.shipping import ShippingStatus as SchemaShippingStatus
from app.schema.payment import PaymentCreate, PaymentStatus
from app.services.payment_service import create_payment
from app.services.stock_service import ensure_stock, lock_products, quantities_of, release_stock, reserve_stock
from app.exception.checkout import AddressIdError, CartItemError, PaymentAmountMismatch, RazorpayPaymentFailed

def checkout(db:Session, user_id:int, payment_data:PaymentCreate):
    """Order, payment, order items, stock and cart all change in the caller's transaction.
    Nothing is committed here: the router commits on success and rolls back on any error."""
    # Locking the cart rows first means a double submit waits for the first checkout and then finds an empty cart.
    cart_items = db.query(Cart).filter(Cart.user_id==user_id).populate_existing().with_for_update().all()
    if not cart_items:
        raise CartItemError("No item in cart")

    quantities = quantities_of(cart_items)
    # Product rows stay locked until the transaction ends, so the check below is still true when stock is deducted.
    ensure_stock(lock_products(db, quantities), quantities)
    total_amount = sum(item.total_price for item in cart_items)

    address =  (db
               .query(ShippingAddress)
               .filter(
                   payment_data.shipping_address_id==ShippingAddress.id, 
                   ShippingAddress.user_id==user_id
                )
               .first()
    )
    if not address:
        raise AddressIdError("Invalid address id!")
    if payment_data.amount!=total_amount:
        raise PaymentAmountMismatch("Payment amount does not match cart total!")

    order = Order(user_id=user_id, shipping_address_id=payment_data.shipping_address_id, total_price=float(total_amount))
    db.add(order)
    db.flush()

    payment_res = create_payment(db, user_id, order, payment_data)
    if not payment_res:
        raise RazorpayPaymentFailed("Unsupported payment gateway!")

    for item in cart_items:
        order_item = OrderItem(
            order_id=order.id, 
            product_id=item.product_id, 
            quantity=item.quantity, 
            price=item.price
        )
        db.add(order_item)

    # A failed payment cancels the order but must not cost the customer their cart or the shop its stock.
    if payment_res.payment.status != PaymentStatus.failed:
        reserve_stock(db, quantities)
        db.query(Cart).filter(Cart.user_id==user_id).delete()

    return {
        "payment" : payment_res.payment,
        "rz_data" : payment_res.rz_data
    }

def fetch_placed_order(db:Session, user_id:int):
    order = (
        db.query(Order)
        .filter(Order.user_id==user_id)
        .options(selectinload(Order.items), selectinload(Order.items).selectinload(OrderItem.order_product))
        .all()
    )
    return order

def fetch_single_placed_order(db:Session, user_id:int, order_id:int):
    order = (
        db.query(Order)
        .filter(Order.id==order_id, Order.user_id==user_id)
        .options(selectinload(Order.items))
        .first()
    )
    if not order:
        return False
    return order

def _lock_order(db:Session, order_id:int, user_id:int|None=None):
    """Fetches the order under a row lock; a second cancel waits here and then sees the first one's result."""
    query = db.query(Order).filter(Order.id==order_id)
    if user_id is not None:
        query = query.filter(Order.user_id==user_id)
    return query.populate_existing().with_for_update().first()

def cancel_placed_order(db:Session, user_id:int, order_id:int):
    order = _lock_order(db, order_id, user_id)
    if not order:
        return None
    if not order.shippingstatus or order.shippingstatus.status not in (SchemaShippingStatus.pending, SchemaShippingStatus.processing):
        return False
    order.status = OrderStatus.cancelled
    order.shippingstatus.status = SchemaShippingStatus.cancelled
    release_stock(db, quantities_of(order.items))
    db.commit()
    db.refresh(order)
    return order

def get_user_shipping_status(db:Session, user_id:int, order_id:int):
    ship_status = db.query(Order).filter(Order.user_id==user_id, Order.id==order_id).options(selectinload(Order.shippingstatus)).first()
    if not ship_status:
        return None
    return ship_status.shippingstatus

def update_shipping_status(db:Session, new_status:SchemaShippingStatus, order_id:int):
    order = _lock_order(db, order_id)
    order_shippingstatus = order.shippingstatus if order else None
    if not order_shippingstatus or order_shippingstatus.status == SchemaShippingStatus.cancelled:
        return None
    # stock is only given back for orders that have not left the warehouse yet
    was_reserved = order_shippingstatus.status in (SchemaShippingStatus.pending, SchemaShippingStatus.processing)
    order_shippingstatus.status = new_status
    if new_status == SchemaShippingStatus.cancelled:
        order.status = OrderStatus.cancelled
        if was_reserved:
            release_stock(db, quantities_of(order.items))
    db.commit()
    db.refresh(order_shippingstatus)
    return order_shippingstatus