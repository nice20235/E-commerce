import logging
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession
from app.db.database import get_db
from app.auth.dependencies import get_current_user
from app.schemas.cart import (
    CartItemCreate,
    CartItemUpdate,
    CartTotalOut,
    CartAddItemRequest,
    CartItemPublic,
    CartPublicData,
    CartPublicResponse,
)
from app.crud.cart import (
    get_or_create_cart,
    add_item,
    update_item,
    remove_item,
    clear_cart,
    get_cart,
    get_cart_totals,
)
from app.core.cache import invalidate_cache_pattern

logger = logging.getLogger(__name__)

# Use a single, consistently-capitalized tag name to avoid duplicate sections in the docs
router = APIRouter(prefix="/cart", tags=["Cart"])


def _serialize_public(cart) -> CartPublicResponse:
    """Serialize cart into the public structure required by the spec.

    All monetary values are in UZS (not tiyin).
    """

    items: list[CartItemPublic] = []
    total_amount_uzs: float = 0.0

    unavailable_items: list[dict] = []

    for ci in cart.items:
        slipper = getattr(ci, "slipper", None)
        if slipper is None:
            # Product was deleted — surface it to the user rather than silently
            # dropping it, so they know why their cart total may be wrong.
            unavailable_items.append({
                # Expose cart_item_id so the client can remove the orphaned line
                # (its product was deleted) and proceed to checkout.
                "cart_item_id": ci.id,
                "product_id": ci.slipper_id,
                "name": "Product no longer available",
                "price": 0,
                "quantity": ci.quantity,
                "unavailable": True,
            })
            continue

        # slipper.price is Decimal (Numeric column); cast to float so arithmetic
        # with the float accumulator does not raise TypeError.
        price = float(slipper.price or 0)
        subtotal = price * ci.quantity
        total_amount_uzs += subtotal

        items.append(
            CartItemPublic(
                cart_item_id=ci.id,
                product_id=ci.slipper_id,
                name=slipper.name,
                price=price,
                quantity=ci.quantity,
                subtotal=subtotal,
                image=slipper.image or None,
            )
        )

    data = CartPublicData(
        id=f"cart_{cart.id}",
        items=items,
        total_amount=total_amount_uzs,
        currency="UZS",
        items_count=len(items),
        unavailable_items=unavailable_items,
    )

    return CartPublicResponse(status="success", data=data)

@router.get("", response_model=CartPublicResponse)
async def get_my_cart(user=Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    """Get the current user's cart in public format.

    Returns the same structure as POST /cart/items so that frontend
    always works with a stable public contract (cart_id like "cart_1").
    """
    cart = await get_or_create_cart(db, user.id)
    return _serialize_public(cart)

@router.get("/total", response_model=CartTotalOut)
async def get_my_cart_total(user=Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    """Return only the totals for the current user's cart."""
    total_items, total_quantity, total_amount = await get_cart_totals(db, user.id)
    return CartTotalOut(total_items=total_items, total_quantity=total_quantity, total_amount=total_amount)

@router.post("/items", response_model=CartPublicResponse)
async def add_cart_item(payload: CartAddItemRequest, user=Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    # Validate quantity
    if payload.quantity <= 0:
        raise HTTPException(status_code=400, detail="Quantity must be greater than 0")

    # Map external product_id to internal slipper_id
    internal_item = CartItemCreate(slipper_id=payload.product_id, quantity=payload.quantity)

    try:
        # Perform the mutation first
        await add_item(db, user.id, internal_item)
    except ValueError as e:
        msg = str(e)
        status_code = 404 if "not found" in msg.lower() else 400
        raise HTTPException(status_code=status_code, detail=msg)

    # Re-load the cart in the same way as GET /cart so the
    # response always reflects the latest persisted state.
    cart = await get_cart(db, user.id)
    if cart is None:
        # Should not normally happen, but guard against edge cases
        raise HTTPException(status_code=500, detail="Cart not found after update")

    # Invalidate cached cart reads
    await invalidate_cache_pattern("orders:")
    return _serialize_public(cart)

@router.put("/items/{cart_item_id}", response_model=CartPublicResponse)
async def update_cart_item(cart_item_id: int, payload: CartItemUpdate, user=Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    try:
        await update_item(db, user.id, cart_item_id, payload)
    except ValueError as e:
        msg = str(e)
        status_code = 404 if "not found" in msg.lower() else 400
        raise HTTPException(status_code=status_code, detail=msg)

    cart = await get_cart(db, user.id)
    if cart is None:
        raise HTTPException(status_code=500, detail="Cart not found after update")
    await invalidate_cache_pattern("orders:")
    return _serialize_public(cart)

@router.delete("/items/{cart_item_id}", response_model=CartPublicResponse)
async def delete_cart_item(cart_item_id: int, user=Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    try:
        await remove_item(db, user.id, cart_item_id)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))

    cart = await get_cart(db, user.id)
    if cart is None:
        raise HTTPException(status_code=500, detail="Cart not found after update")
    await invalidate_cache_pattern("orders:")
    return _serialize_public(cart)

@router.delete("/clear", response_model=CartPublicResponse)
async def clear_my_cart(user=Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    await clear_cart(db, user.id)
    cart = await get_cart(db, user.id)
    # If cart is missing, create it (clearing should not delete the cart itself)
    if cart is None:
        cart = await get_or_create_cart(db, user.id)
    await invalidate_cache_pattern("orders:")
    return _serialize_public(cart)

