"""Stock helpers. Every function works inside the caller's transaction and never commits."""
from sqlalchemy.orm import Session
from app.db.models.products import Product
from app.exception.checkout import CartItemError, InsufficientStockError

def quantities_of(items) -> dict[int, int]:
    """Total quantity per product for cart items or order items."""
    totals: dict[int, int] = {}
    for item in items:
        totals[item.product_id] = totals.get(item.product_id, 0) + item.quantity
    return totals

def lock_products(db:Session, product_ids) -> dict[int, Product]:
    """Locks the product rows (always in id order, so two checkouts cannot deadlock).
    populate_existing makes sure the quantities are the ones read under the lock,
    not stale copies that were loaded into the session earlier."""
    ids = sorted(set(product_ids))
    if not ids:
        return {}
    rows = (
        db.query(Product)
        .filter(Product.id.in_(ids))
        .order_by(Product.id)
        .populate_existing()
        .with_for_update()
        .all()
    )
    return {product.id: product for product in rows}

def ensure_stock(products:dict[int, Product], quantities:dict[int, int]):
    for product_id, qty in quantities.items():
        product = products.get(product_id)
        if product is None:
            raise CartItemError("Product is no longer available")
        if product.quantity < qty:
            raise InsufficientStockError("Insufficient Stock")

def reserve_stock(db:Session, quantities:dict[int, int]):
    """Checks and deducts under one lock. Raises InsufficientStockError and changes nothing if short."""
    products = lock_products(db, quantities)
    ensure_stock(products, quantities)
    for product_id, qty in quantities.items():
        products[product_id].quantity -= qty

def release_stock(db:Session, quantities:dict[int, int]):
    products = lock_products(db, quantities)
    for product_id, qty in quantities.items():
        product = products.get(product_id)
        if product is not None:
            product.quantity += qty
