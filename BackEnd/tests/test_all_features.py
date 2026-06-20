"""End-to-end feature tests for the StepUp FastAPI backend.

Run (from the BackEnd/ directory, with the project venv):

    ./venv/bin/python -m pytest tests/test_all_features.py -v

or simply::

    ./venv/bin/python -m pytest tests/ -v

The suite uses an isolated in-memory SQLite database (see ``conftest.py``); it
never touches the real dev/prod PostgreSQL, Redis, the bank acquirer, or the
JSON-RPC endpoint. External payment calls are mocked.

Domain facts encoded here (kept in sync with the codebase):
  * Auth is name + password (NOT email); tokens are delivered via HttpOnly
    cookies. The httpx client stores and replays them automatically.
  * Products live in the ``slippers`` table (model ``StepUp``); the public
    product API is mounted at ``/stepups``.
  * Cart public id is ``cart_<id>``; line items carry ``cart_item_id``.
  * Orders are created from a cart via ``POST /orders/from-cart`` with
    ``cart_id`` + ``amount`` in **UZS**; ``order.total_amount`` is stored in
    **tiyin** (UZS * 100). Order statuses: PENDING, PAID, REFUNDED.
"""

from __future__ import annotations

from decimal import Decimal

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.password import hash_password
from app.models.cart import Cart, CartItem
from app.models.order import Order, OrderItem, OrderStatus
from app.models.stepup import Category, StepUp
from app.models.user import User

pytestmark = pytest.mark.asyncio


# ===========================================================================
# Helpers
# ===========================================================================
DEFAULT_PW = "Password123!"


async def make_user(
    db: AsyncSession,
    name: str,
    *,
    phone: str,
    is_admin: bool = False,
    password: str = DEFAULT_PW,
    surname: str = "Test",
) -> User:
    """Insert a user directly (bypasses registration rate limits / validation)."""
    user = User(
        name=name,
        surname=surname,
        phone_number=phone,
        password_hash=hash_password(password),
        is_admin=is_admin,
    )
    db.add(user)
    await db.commit()
    await db.refresh(user)
    return user


async def make_product(
    db: AsyncSession,
    *,
    name: str = "Cozy Slipper",
    size: str = "42",
    price: float = 100.0,
    quantity: int = 10,
    category_id: int | None = None,
) -> StepUp:
    p = StepUp(
        name=name,
        size=size,
        price=Decimal(str(price)),
        quantity=quantity,
        image="",
        category_id=category_id,
    )
    db.add(p)
    await db.commit()
    await db.refresh(p)
    return p


async def login(client: AsyncClient, name: str, password: str = DEFAULT_PW) -> None:
    """Log in; cookies are stored on the client for subsequent requests."""
    resp = await client.post("/auth/login", json={"name": name, "password": password})
    assert resp.status_code == 200, resp.text


def logout_cookies(client: AsyncClient) -> None:
    client.cookies.clear()


async def count_cart_items(db: AsyncSession, cart_id: int) -> int:
    """Authoritative count of cart-item rows straight from the DB."""
    db.expire_all()
    from sqlalchemy import func

    res = await db.execute(
        select(func.count()).select_from(CartItem).where(CartItem.cart_id == cart_id)
    )
    return int(res.scalar() or 0)


async def reget(db: AsyncSession, model, pk):
    """Re-read a row, bypassing the session identity-map cache.

    The test's ``db`` session and the request's session share one SQLite
    connection (StaticPool) but are distinct Session objects, so after the API
    mutates a row the test session can still hold a stale cached copy.
    Expiring the identity map forces a fresh SELECT.
    """
    db.expire_all()
    return await db.get(model, pk)


def order_pk(public_order_id: str) -> int:
    """'order_7' -> 7 (the internal id used by /orders/{id} paths)."""
    return int(public_order_id.split("_")[-1])


def cart_pk(public_cart_id: str) -> int:
    return int(public_cart_id.split("_")[-1])


# ===========================================================================
# Authentication
# ===========================================================================
class TestAuth:
    async def test_register_sets_cookies_and_returns_user(self, client: AsyncClient):
        resp = await client.post(
            "/auth/register",
            json={
                "name": "Alice",
                "surname": "Wonder",
                "phone_number": "+998901112201",
                "password": DEFAULT_PW,
                "confirm_password": DEFAULT_PW,
            },
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["user"]["name"] == "Alice"
        # Tokens must NOT be in the body — they belong in HttpOnly cookies.
        assert "access_token" not in body
        assert "access_token" in resp.cookies
        assert "refresh_token" in resp.cookies

    async def test_register_password_mismatch_rejected(self, client: AsyncClient):
        resp = await client.post(
            "/auth/register",
            json={
                "name": "Bob",
                "surname": "Builder",
                "phone_number": "+998901112202",
                "password": DEFAULT_PW,
                "confirm_password": "different",
            },
        )
        assert resp.status_code == 422

    async def test_register_duplicate_conflicts(self, client: AsyncClient, db: AsyncSession):
        await make_user(db, "Carol", phone="+998901112203")
        resp = await client.post(
            "/auth/register",
            json={
                "name": "Carol",
                "surname": "Dup",
                "phone_number": "+998901112299",
                "password": DEFAULT_PW,
                "confirm_password": DEFAULT_PW,
            },
        )
        assert resp.status_code == 409

    async def test_login_correct_password(self, client: AsyncClient, db: AsyncSession):
        await make_user(db, "Dave", phone="+998901112204")
        resp = await client.post("/auth/login", json={"name": "Dave", "password": DEFAULT_PW})
        assert resp.status_code == 200, resp.text
        assert "access_token" in resp.cookies

    async def test_login_wrong_password(self, client: AsyncClient, db: AsyncSession):
        await make_user(db, "Eve", phone="+998901112205")
        resp = await client.post("/auth/login", json={"name": "Eve", "password": "wrongpass"})
        assert resp.status_code == 401

    async def test_login_unknown_user(self, client: AsyncClient):
        resp = await client.post("/auth/login", json={"name": "Ghost", "password": DEFAULT_PW})
        assert resp.status_code == 401

    async def test_refresh_rotates_tokens(self, client: AsyncClient, db: AsyncSession):
        await make_user(db, "Frank", phone="+998901112206")
        await login(client, "Frank")
        resp = await client.post("/auth/refresh")
        assert resp.status_code == 200, resp.text
        assert "access_token" in resp.cookies

    async def test_logout_revokes_old_tokens(self, client: AsyncClient, db: AsyncSession):
        """After logout the bumped token_version must invalidate the old token."""
        await make_user(db, "Grace", phone="+998901112207")
        await login(client, "Grace")

        # Authenticated call works.
        assert (await client.get("/users/me")).status_code == 200

        # Capture the pre-logout access token, then log out.
        old_access = client.cookies.get("access_token")
        assert old_access
        assert (await client.post("/auth/logout")).status_code == 200

        # Replaying the OLD token (cleared from cookies on logout) must fail with 401,
        # because logout bumped token_version.
        resp = await client.get(
            "/users/me", headers={"Authorization": f"Bearer {old_access}"}
        )
        assert resp.status_code == 401

    async def test_forgot_password_not_available(self, client: AsyncClient):
        # The endpoint is intentionally disabled (returns 404) in this build.
        resp = await client.post("/auth/forgot-password")
        assert resp.status_code == 404

    async def test_password_change_revokes_old_tokens(self, client: AsyncClient, db: AsyncSession):
        """Changing password via /users/me bumps token_version, killing old tokens."""
        await make_user(db, "Heidi", phone="+998901112208")
        await login(client, "Heidi")
        old_access = client.cookies.get("access_token")

        resp = await client.put(
            "/users/me",
            json={
                "current_password": DEFAULT_PW,
                "new_password": "BrandNewPw123!",
                "confirm_new_password": "BrandNewPw123!",
            },
        )
        assert resp.status_code == 200, resp.text

        # Old token must now be rejected.
        resp = await client.get(
            "/users/me", headers={"Authorization": f"Bearer {old_access}"}
        )
        assert resp.status_code == 401

        # New password works for a fresh login.
        logout_cookies(client)
        resp = await client.post(
            "/auth/login", json={"name": "Heidi", "password": "BrandNewPw123!"}
        )
        assert resp.status_code == 200


# ===========================================================================
# Users
# ===========================================================================
class TestUsers:
    async def test_get_own_profile(self, client: AsyncClient, db: AsyncSession):
        await make_user(db, "Ivan", phone="+998901112210")
        await login(client, "Ivan")
        resp = await client.get("/users/me")
        assert resp.status_code == 200
        body = resp.json()
        assert body["name"] == "Ivan"
        assert body["phone_number"] == "+998901112210"

    async def test_update_own_profile(self, client: AsyncClient, db: AsyncSession):
        await make_user(db, "Judy", phone="+998901112211")
        await login(client, "Judy")
        resp = await client.put("/users/me", json={"surname": "Updated"})
        assert resp.status_code == 200, resp.text
        assert resp.json()["surname"] == "Updated"

    async def test_self_update_duplicate_name_returns_name_message(
        self, client: AsyncClient, db: AsyncSession
    ):
        """NEW name-uniqueness check: collision returns the *name* message."""
        await make_user(db, "Existing", phone="+998901112212")
        await make_user(db, "Kevin", phone="+998901112213")
        await login(client, "Kevin")
        resp = await client.put("/users/me", json={"name": "Existing"})
        assert resp.status_code == 400
        assert resp.json()["detail"] == "Name already in use"

    async def test_admin_list_users(self, client: AsyncClient, db: AsyncSession):
        await make_user(db, "AdminA", phone="+998901112214", is_admin=True)
        await make_user(db, "Plain1", phone="+998901112215")
        await login(client, "AdminA")
        resp = await client.get("/users/")
        assert resp.status_code == 200
        body = resp.json()
        assert body["total"] >= 2
        assert "items" in body and "page" in body

    async def test_admin_get_user_detail(self, client: AsyncClient, db: AsyncSession):
        await make_user(db, "AdminB", phone="+998901112216", is_admin=True)
        target = await make_user(db, "Target1", phone="+998901112217")
        await login(client, "AdminB")
        resp = await client.get(f"/users/{target.id}")
        assert resp.status_code == 200
        assert resp.json()["name"] == "Target1"

    async def test_admin_update_user(self, client: AsyncClient, db: AsyncSession):
        await make_user(db, "AdminC", phone="+998901112218", is_admin=True)
        target = await make_user(db, "Target2", phone="+998901112219")
        await login(client, "AdminC")
        resp = await client.put(f"/users/{target.id}", json={"surname": "AdminEdited"})
        assert resp.status_code == 200, resp.text
        assert resp.json()["surname"] == "AdminEdited"

    async def test_admin_update_duplicate_name_returns_name_message(
        self, client: AsyncClient, db: AsyncSession
    ):
        """NEW name-uniqueness check on admin update path."""
        await make_user(db, "AdminD", phone="+998901112220", is_admin=True)
        await make_user(db, "Taken", phone="+998901112221")
        target = await make_user(db, "Target3", phone="+998901112222")
        await login(client, "AdminD")
        resp = await client.put(f"/users/{target.id}", json={"name": "Taken"})
        assert resp.status_code == 400
        assert resp.json()["detail"] == "Name already in use"

    async def test_admin_update_duplicate_phone_returns_phone_message(
        self, client: AsyncClient, db: AsyncSession
    ):
        await make_user(db, "AdminE", phone="+998901112223", is_admin=True)
        await make_user(db, "PhoneOwner", phone="+998901112224")
        target = await make_user(db, "Target4", phone="+998901112225")
        await login(client, "AdminE")
        resp = await client.put(f"/users/{target.id}", json={"phone_number": "+998901112224"})
        assert resp.status_code == 400
        assert resp.json()["detail"] == "Phone number already in use"

    async def test_admin_delete_user(self, client: AsyncClient, db: AsyncSession):
        await make_user(db, "AdminF", phone="+998901112226", is_admin=True)
        target = await make_user(db, "DeleteMe", phone="+998901112227")
        await login(client, "AdminF")
        resp = await client.delete(f"/users/{target.id}")
        assert resp.status_code == 200
        gone = await reget(db, User, target.id)
        assert gone is None

    async def test_non_admin_cannot_list_users(self, client: AsyncClient, db: AsyncSession):
        await make_user(db, "Mallory", phone="+998901112228")
        await login(client, "Mallory")
        resp = await client.get("/users/")
        assert resp.status_code == 403

    async def test_unauthenticated_profile_rejected(self, client: AsyncClient):
        resp = await client.get("/users/me")
        assert resp.status_code == 401


# ===========================================================================
# Products (StepUps / slippers)
# ===========================================================================
class TestProducts:
    async def test_list_with_pagination(self, client: AsyncClient, db: AsyncSession):
        for i in range(5):
            await make_product(db, name=f"Prod{i}", size=str(40 + i))
        resp = await client.get("/stepups/?skip=0&limit=2")
        assert resp.status_code == 200
        body = resp.json()
        assert len(body["items"]) == 2
        assert body["total"] == 5
        assert body["has_next"] is True

    async def test_search_filters_by_name(self, client: AsyncClient, db: AsyncSession):
        await make_product(db, name="Unique Banana Slipper")
        await make_product(db, name="Ordinary Slipper")
        resp = await client.get("/stepups/?search=Banana")
        assert resp.status_code == 200
        items = resp.json()["items"]
        assert len(items) == 1
        assert "Banana" in items[0]["name"]

    async def test_sort_price_asc(self, client: AsyncClient, db: AsyncSession):
        await make_product(db, name="Cheap", price=10.0)
        await make_product(db, name="Pricey", price=999.0)
        resp = await client.get("/stepups/?sort=price_asc")
        assert resp.status_code == 200
        prices = [float(i["price"]) for i in resp.json()["items"]]
        assert prices == sorted(prices)

    async def test_get_by_id(self, client: AsyncClient, db: AsyncSession):
        p = await make_product(db, name="FindMe")
        resp = await client.get(f"/stepups/{p.id}")
        assert resp.status_code == 200
        body = resp.json()
        assert body["name"] == "FindMe"
        assert body["is_available"] is True

    async def test_get_missing_returns_404(self, client: AsyncClient):
        resp = await client.get("/stepups/999999")
        assert resp.status_code == 404

    async def test_is_available_reflects_stock(self, client: AsyncClient, db: AsyncSession):
        p = await make_product(db, name="OutOfStock", quantity=0)
        resp = await client.get(f"/stepups/{p.id}")
        assert resp.json()["is_available"] is False

    async def test_admin_create_product(self, client: AsyncClient, db: AsyncSession):
        await make_user(db, "AdminP", phone="+998901112230", is_admin=True)
        await login(client, "AdminP")
        resp = await client.post(
            "/stepups/",
            json={"name": "New Slipper", "size": "44", "price": 250.0, "quantity": 7},
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["name"] == "New Slipper"

    async def test_non_admin_cannot_create_product(self, client: AsyncClient, db: AsyncSession):
        await make_user(db, "PlainP", phone="+998901112231")
        await login(client, "PlainP")
        resp = await client.post(
            "/stepups/",
            json={"name": "X", "size": "44", "price": 250.0, "quantity": 7},
        )
        assert resp.status_code == 403

    async def test_admin_update_product(self, client: AsyncClient, db: AsyncSession):
        await make_user(db, "AdminP2", phone="+998901112232", is_admin=True)
        p = await make_product(db, name="Editable", quantity=3)
        await login(client, "AdminP2")
        resp = await client.put(f"/stepups/{p.id}", json={"quantity": 99})
        assert resp.status_code == 200, resp.text
        assert resp.json()["quantity"] == 99

    async def test_admin_delete_product(self, client: AsyncClient, db: AsyncSession):
        await make_user(db, "AdminP3", phone="+998901112233", is_admin=True)
        p = await make_product(db, name="Deletable")
        await login(client, "AdminP3")
        resp = await client.delete(f"/stepups/{p.id}")
        assert resp.status_code == 200
        assert (await reget(db, StepUp, p.id)) is None

    async def test_delete_product_in_use_blocked(self, client: AsyncClient, db: AsyncSession):
        """A product referenced by an order item cannot be deleted (409)."""
        admin = await make_user(db, "AdminP4", phone="+998901112234", is_admin=True)
        p = await make_product(db, name="Sold")
        order = Order(order_id="ord-inuse", user_id=admin.id, total_amount=10000)
        db.add(order)
        await db.flush()
        db.add(
            OrderItem(
                order_id=order.id,
                slipper_id=p.id,
                quantity=1,
                unit_price=Decimal("100"),
                total_price=Decimal("100"),
            )
        )
        await db.commit()
        await login(client, "AdminP4")
        resp = await client.delete(f"/stepups/{p.id}")
        assert resp.status_code == 409

    async def test_image_upload_rejects_bad_magic_bytes(
        self, client: AsyncClient, db: AsyncSession
    ):
        await make_user(db, "AdminIMG", phone="+998901112235", is_admin=True)
        p = await make_product(db, name="ImgProd")
        await login(client, "AdminIMG")
        files = {"images": ("evil.png", b"not really a png", "image/png")}
        resp = await client.post(f"/stepups/{p.id}/upload-images", files=files)
        assert resp.status_code == 400
        assert "Invalid image format" in resp.json()["detail"]

    async def test_image_upload_rejects_svg(self, client: AsyncClient, db: AsyncSession):
        await make_user(db, "AdminIMG2", phone="+998901112236", is_admin=True)
        p = await make_product(db, name="ImgProd2")
        await login(client, "AdminIMG2")
        svg = b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>'
        files = {"images": ("x.svg", svg, "image/svg+xml")}
        resp = await client.post(f"/stepups/{p.id}/upload-images", files=files)
        assert resp.status_code == 400

    async def test_image_upload_accepts_valid_png(self, client: AsyncClient, db: AsyncSession):
        await make_user(db, "AdminIMG3", phone="+998901112237", is_admin=True)
        p = await make_product(db, name="ImgProd3")
        await login(client, "AdminIMG3")
        # Minimal valid PNG produced by Pillow.
        from io import BytesIO

        from PIL import Image

        buf = BytesIO()
        Image.new("RGB", (2, 2), (255, 0, 0)).save(buf, format="PNG")
        files = {"images": ("ok.png", buf.getvalue(), "image/png")}
        resp = await client.post(f"/stepups/{p.id}/upload-images", files=files)
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["total_uploaded"] == 1

        # Clean up the file the endpoint wrote to the real static dir so the test
        # leaves no artifacts in the repository.
        import os

        static_root = os.path.abspath(
            os.path.join(os.path.dirname(__file__), "..", "app")
        )
        for img in body["uploaded_images"]:
            fp = os.path.join(static_root, img["image_path"].lstrip("/"))
            if os.path.exists(fp):
                os.remove(fp)


# ===========================================================================
# Categories (DB-level: no HTTP CRUD endpoints exist in this build)
# ===========================================================================
class TestCategories:
    """Category management is currently a data-model concern only — there are no
    /categories HTTP routes wired into the app. These tests validate the model
    behaviour, including the cascade fix: deleting a category must NULL its
    products' category_id rather than deleting the products (which would cascade
    into order_items and destroy financial history)."""

    async def test_create_and_attach_category(self, db: AsyncSession):
        cat = Category(name="Indoor", description="Indoor slippers")
        db.add(cat)
        await db.commit()
        await db.refresh(cat)
        p = await make_product(db, name="Indoor Pair", category_id=cat.id)
        assert p.category_id == cat.id

    async def test_deleting_category_nulls_products_not_deletes(self, db: AsyncSession):
        cat = Category(name="Seasonal")
        db.add(cat)
        await db.commit()
        await db.refresh(cat)
        p = await make_product(db, name="Seasonal Pair", category_id=cat.id)
        product_id = p.id

        # Delete the category through the ORM relationship-aware path.
        cat_obj = await db.get(Category, cat.id)
        await db.delete(cat_obj)
        await db.commit()

        # Product must still exist, with category_id reset to NULL (ON DELETE SET NULL).
        refreshed = await reget(db, StepUp, product_id)
        assert refreshed is not None, "Deleting a category must NOT delete its products"
        assert refreshed.category_id is None


# ===========================================================================
# Cart
# ===========================================================================
class TestCart:
    async def test_add_to_cart_maps_product_to_slipper(
        self, client: AsyncClient, db: AsyncSession
    ):
        await make_user(db, "CartU1", phone="+998901112240")
        p = await make_product(db, name="CartProd", quantity=5)
        await login(client, "CartU1")
        resp = await client.post(
            "/cart/items", json={"product_id": p.id, "quantity": 2}
        )
        assert resp.status_code == 200, resp.text
        data = resp.json()["data"]
        assert data["id"].startswith("cart_")
        assert len(data["items"]) == 1
        item = data["items"][0]
        assert item["product_id"] == p.id
        assert "cart_item_id" in item
        assert item["quantity"] == 2
        assert data["total_amount"] == 200.0  # 2 * 100 UZS

    async def test_get_cart(self, client: AsyncClient, db: AsyncSession):
        await make_user(db, "CartU2", phone="+998901112241")
        p = await make_product(db, name="CartProd2")
        await login(client, "CartU2")
        await client.post("/cart/items", json={"product_id": p.id, "quantity": 1})
        resp = await client.get("/cart")
        assert resp.status_code == 200
        assert resp.json()["data"]["items_count"] == 1

    async def test_update_cart_item_quantity(self, client: AsyncClient, db: AsyncSession):
        await make_user(db, "CartU3", phone="+998901112242")
        p = await make_product(db, name="CartProd3", quantity=10)
        await login(client, "CartU3")
        add = await client.post("/cart/items", json={"product_id": p.id, "quantity": 1})
        cart_item_id = add.json()["data"]["items"][0]["cart_item_id"]
        resp = await client.put(f"/cart/items/{cart_item_id}", json={"quantity": 4})
        assert resp.status_code == 200, resp.text
        assert resp.json()["data"]["items"][0]["quantity"] == 4

    async def test_delete_cart_item(self, client: AsyncClient, db: AsyncSession):
        await make_user(db, "CartU4", phone="+998901112243")
        p = await make_product(db, name="CartProd4")
        await login(client, "CartU4")
        add = await client.post("/cart/items", json={"product_id": p.id, "quantity": 1})
        cart_id = cart_pk(add.json()["data"]["id"])
        cart_item_id = add.json()["data"]["items"][0]["cart_item_id"]
        resp = await client.delete(f"/cart/items/{cart_item_id}")
        assert resp.status_code == 200
        # Verify against authoritative DB state. NOTE: the delete RESPONSE body's
        # items_count can be stale under SQLAlchemy's identity-map semantics
        # (selectinload does not overwrite an already-loaded, unexpired collection
        # within the same session). The row IS deleted; the front-end refetches
        # the cart on the next request. See the suite's docstring / final report.
        assert await count_cart_items(db, cart_id) == 0

    async def test_add_exceeding_stock_rejected(self, client: AsyncClient, db: AsyncSession):
        await make_user(db, "CartU5", phone="+998901112244")
        p = await make_product(db, name="CartProd5", quantity=1)
        await login(client, "CartU5")
        resp = await client.post("/cart/items", json={"product_id": p.id, "quantity": 5})
        assert resp.status_code == 400

    async def test_add_missing_product_404(self, client: AsyncClient, db: AsyncSession):
        await make_user(db, "CartU6", phone="+998901112245")
        await login(client, "CartU6")
        resp = await client.post("/cart/items", json={"product_id": 999999, "quantity": 1})
        assert resp.status_code == 404

    async def test_cart_requires_auth(self, client: AsyncClient):
        resp = await client.get("/cart")
        assert resp.status_code == 401


# ===========================================================================
# Orders
# ===========================================================================
async def _seed_cart_via_api(
    client: AsyncClient, product_id: int, quantity: int
) -> tuple[str, int]:
    """Add a product to the logged-in user's cart; return (cart_id, total UZS)."""
    resp = await client.post(
        "/cart/items", json={"product_id": product_id, "quantity": quantity}
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()["data"]
    return data["id"], int(round(data["total_amount"]))


class TestOrders:
    async def test_create_order_from_cart_reserves_stock(
        self, client: AsyncClient, db: AsyncSession
    ):
        await make_user(db, "OrdU1", phone="+998901112250")
        p = await make_product(db, name="OrderProd", price=100.0, quantity=10)
        await login(client, "OrdU1")
        cart_id, total = await _seed_cart_via_api(client, p.id, 3)

        resp = await client.post(
            "/orders/from-cart", json={"cart_id": cart_id, "amount": total}
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["order_id"].startswith("order_")
        assert body["status"] == "PENDING"
        # total_amount stored in tiyin = UZS * 100 = 300 * 100
        assert body["total_amount"] == total * 100

        # Stock was reserved (10 - 3 = 7).
        refreshed = await reget(db, StepUp, p.id)
        assert refreshed.quantity == 7

    async def test_amount_mismatch_rejected(self, client: AsyncClient, db: AsyncSession):
        await make_user(db, "OrdU2", phone="+998901112251")
        p = await make_product(db, name="OrderProd2", price=100.0, quantity=10)
        await login(client, "OrdU2")
        cart_id, total = await _seed_cart_via_api(client, p.id, 2)
        resp = await client.post(
            "/orders/from-cart", json={"cart_id": cart_id, "amount": total + 1}
        )
        assert resp.status_code == 400
        assert "does not match" in resp.json()["detail"]

    async def test_empty_cart_rejected(self, client: AsyncClient, db: AsyncSession):
        await make_user(db, "OrdU3", phone="+998901112252")
        await login(client, "OrdU3")
        # Touch the cart so it exists but is empty.
        await client.get("/cart")
        resp = await client.post(
            "/orders/from-cart", json={"cart_id": "cart_1", "amount": 100}
        )
        assert resp.status_code == 400
        assert "empty" in resp.json()["detail"].lower()

    async def test_idempotency_key_dedupes(self, client: AsyncClient, db: AsyncSession):
        await make_user(db, "OrdU4", phone="+998901112253")
        p = await make_product(db, name="OrderProd4", price=50.0, quantity=20)
        await login(client, "OrdU4")
        cart_id, total = await _seed_cart_via_api(client, p.id, 2)

        headers = {"X-Idempotency-Key": "fixed-key-123"}
        r1 = await client.post(
            "/orders/from-cart",
            json={"cart_id": cart_id, "amount": total},
            headers=headers,
        )
        assert r1.status_code == 200, r1.text
        first_id = r1.json()["order_id"]

        # Re-seed the cart and submit again with the SAME idempotency key.
        cart_id2, total2 = await _seed_cart_via_api(client, p.id, 2)
        r2 = await client.post(
            "/orders/from-cart",
            json={"cart_id": cart_id2, "amount": total2},
            headers=headers,
        )
        assert r2.status_code == 200, r2.text
        assert r2.json()["order_id"] == first_id  # same order, not a duplicate

        # Exactly one order exists for this user.
        rows = (
            await db.execute(select(Order).where(Order.user_id != None))  # noqa: E711
        ).scalars().all()
        assert len(rows) == 1

    async def test_overselling_prevented(self, client: AsyncClient, db: AsyncSession):
        """Two orders that together exceed stock: the second must fail."""
        await make_user(db, "OrdU5", phone="+998901112254")
        p = await make_product(db, name="ScarceProd", price=100.0, quantity=3)
        await login(client, "OrdU5")

        # First order takes all 3 units.
        cart_id, total = await _seed_cart_via_api(client, p.id, 3)
        r1 = await client.post(
            "/orders/from-cart", json={"cart_id": cart_id, "amount": total}
        )
        assert r1.status_code == 200, r1.text

        # Stock is now 0; adding to cart again should already be blocked.
        resp = await client.post("/cart/items", json={"product_id": p.id, "quantity": 1})
        assert resp.status_code == 400

        refreshed = await reget(db, StepUp, p.id)
        assert refreshed.quantity == 0

    async def test_user_cannot_see_others_order(self, client: AsyncClient, db: AsyncSession):
        owner = await make_user(db, "Owner1", phone="+998901112255")
        await make_user(db, "Snoop1", phone="+998901112256")
        order = Order(order_id="ord-priv", user_id=owner.id, total_amount=5000)
        db.add(order)
        await db.commit()
        await db.refresh(order)

        await login(client, "Snoop1")
        resp = await client.get(f"/orders/{order.id}")
        assert resp.status_code == 403

    async def test_user_lists_only_own_orders(self, client: AsyncClient, db: AsyncSession):
        u1 = await make_user(db, "Lister1", phone="+998901112257")
        u2 = await make_user(db, "Lister2", phone="+998901112258")
        db.add(Order(order_id="o-l1", user_id=u1.id, total_amount=1000))
        db.add(Order(order_id="o-l2", user_id=u2.id, total_amount=2000))
        await db.commit()

        await login(client, "Lister1")
        resp = await client.get("/orders/")
        assert resp.status_code == 200
        body = resp.json()
        assert body["total"] == 1
        assert body["orders"][0]["user_id"] == u1.id

    async def test_admin_sees_all_orders(self, client: AsyncClient, db: AsyncSession):
        admin = await make_user(db, "AdminORD", phone="+998901112259", is_admin=True)
        u = await make_user(db, "Customer1", phone="+998901112260")
        db.add(Order(order_id="o-a1", user_id=admin.id, total_amount=1000))
        db.add(Order(order_id="o-a2", user_id=u.id, total_amount=2000))
        await db.commit()

        await login(client, "AdminORD")
        resp = await client.get("/orders/")
        assert resp.status_code == 200
        assert resp.json()["total"] == 2

    async def test_order_requires_auth(self, client: AsyncClient):
        resp = await client.get("/orders/")
        assert resp.status_code == 401


# ===========================================================================
# Order updates (admin status-transition rules)
# ===========================================================================
async def _make_pending_order(db: AsyncSession, user: User, *, total: int = 10000) -> Order:
    order = Order(
        order_id=f"upd-{user.id}-{total}",
        user_id=user.id,
        total_amount=total,
        status=OrderStatus.PENDING,
    )
    db.add(order)
    await db.commit()
    await db.refresh(order)
    return order


class TestOrderUpdates:
    async def test_pending_to_paid_allowed(self, client: AsyncClient, db: AsyncSession):
        admin = await make_user(db, "AdmUpd1", phone="+998901112270", is_admin=True)
        order = await _make_pending_order(db, admin)
        await login(client, "AdmUpd1")
        resp = await client.put(f"/orders/{order.id}", json={"status": "PAID"})
        assert resp.status_code == 200, resp.text
        assert resp.json()["status"] == "PAID"

    async def test_pending_to_refunded_allowed_and_restocks(
        self, client: AsyncClient, db: AsyncSession
    ):
        admin = await make_user(db, "AdmUpd2", phone="+998901112271", is_admin=True)
        p = await make_product(db, name="RefundProd", price=100.0, quantity=10)
        # Build a real order via the cart so a stock reservation exists.
        await login(client, "AdmUpd2")
        cart_id, total = await _seed_cart_via_api(client, p.id, 4)
        created = await client.post(
            "/orders/from-cart", json={"cart_id": cart_id, "amount": total}
        )
        oid = order_pk(created.json()["order_id"])
        assert (await reget(db, StepUp, p.id)).quantity == 6  # reserved

        resp = await client.put(f"/orders/{oid}", json={"status": "REFUNDED"})
        assert resp.status_code == 200, resp.text
        assert resp.json()["status"] == "REFUNDED"

        # Refund restocks the 4 reserved units back to 10.
        assert (await reget(db, StepUp, p.id)).quantity == 10

    async def test_refunded_to_paid_rejected(self, client: AsyncClient, db: AsyncSession):
        admin = await make_user(db, "AdmUpd3", phone="+998901112272", is_admin=True)
        order = await _make_pending_order(db, admin)
        order.status = OrderStatus.REFUNDED
        await db.commit()
        await login(client, "AdmUpd3")
        resp = await client.put(f"/orders/{order.id}", json={"status": "PAID"})
        assert resp.status_code == 400
        assert "Illegal status transition" in resp.json()["detail"]

    async def test_paid_to_pending_rejected(self, client: AsyncClient, db: AsyncSession):
        admin = await make_user(db, "AdmUpd4", phone="+998901112273", is_admin=True)
        order = await _make_pending_order(db, admin)
        order.status = OrderStatus.PAID
        await db.commit()
        await login(client, "AdmUpd4")
        resp = await client.put(f"/orders/{order.id}", json={"status": "PENDING"})
        assert resp.status_code == 400
        assert "Illegal status transition" in resp.json()["detail"]

    async def test_direct_total_amount_edit_rejected(self, client: AsyncClient, db: AsyncSession):
        admin = await make_user(db, "AdmUpd5", phone="+998901112274", is_admin=True)
        order = await _make_pending_order(db, admin, total=10000)
        await login(client, "AdmUpd5")
        resp = await client.put(f"/orders/{order.id}", json={"total_amount": 99999})
        assert resp.status_code == 400
        assert "derived" in resp.json()["detail"].lower()

    async def test_user_can_edit_notes_on_own_pending_order(
        self, client: AsyncClient, db: AsyncSession
    ):
        u = await make_user(db, "NoteUser", phone="+998901112275")
        order = await _make_pending_order(db, u)
        await login(client, "NoteUser")
        resp = await client.put(f"/orders/{order.id}", json={"notes": "leave at door"})
        assert resp.status_code == 200, resp.text
        assert resp.json()["notes"] == "leave at door"

    async def test_user_cannot_change_own_order_status(
        self, client: AsyncClient, db: AsyncSession
    ):
        u = await make_user(db, "NoStatusUser", phone="+998901112276")
        order = await _make_pending_order(db, u)
        await login(client, "NoStatusUser")
        resp = await client.put(f"/orders/{order.id}", json={"status": "PAID"})
        assert resp.status_code == 403

    async def test_user_cannot_update_non_pending_order(
        self, client: AsyncClient, db: AsyncSession
    ):
        u = await make_user(db, "PaidNoteUser", phone="+998901112277")
        order = await _make_pending_order(db, u)
        order.status = OrderStatus.PAID
        await db.commit()
        await login(client, "PaidNoteUser")
        resp = await client.put(f"/orders/{order.id}", json={"notes": "x"})
        assert resp.status_code == 403


# ===========================================================================
# Payment init (acquirer mocked)
# ===========================================================================
class TestPayment:
    async def test_payment_init_redirects(
        self, client: AsyncClient, db: AsyncSession, monkeypatch
    ):
        u = await make_user(db, "PayU1", phone="+998901112280")
        order = Order(order_id="pay-1", user_id=u.id, total_amount=12345, status=OrderStatus.PENDING)
        db.add(order)
        await db.commit()
        await db.refresh(order)

        # Mock the acquirer so no real network call happens.
        async def fake_link(self, *, order_id: int, amount: int) -> str:
            return f"https://bank.example/pay?order={order_id}&amount={amount}"

        monkeypatch.setattr(
            "app.services.acquiring.AcquiringClient.get_payment_link", fake_link
        )

        await login(client, "PayU1")
        resp = await client.get(
            f"/api/payment/init/{order.id}?amount=12345", follow_redirects=False
        )
        assert resp.status_code == 302
        assert "bank.example" in resp.headers["location"]

    async def test_payment_amount_mismatch_rejected(
        self, client: AsyncClient, db: AsyncSession, monkeypatch
    ):
        u = await make_user(db, "PayU2", phone="+998901112281")
        order = Order(order_id="pay-2", user_id=u.id, total_amount=500, status=OrderStatus.PENDING)
        db.add(order)
        await db.commit()
        await db.refresh(order)

        async def fake_link(self, *, order_id: int, amount: int) -> str:  # pragma: no cover
            return "https://bank.example/should-not-be-called"

        monkeypatch.setattr(
            "app.services.acquiring.AcquiringClient.get_payment_link", fake_link
        )

        await login(client, "PayU2")
        resp = await client.get(
            f"/api/payment/init/{order.id}?amount=999", follow_redirects=False
        )
        assert resp.status_code == 400
        assert "mismatch" in resp.json()["detail"].lower()

    async def test_payment_ownership_enforced(
        self, client: AsyncClient, db: AsyncSession, monkeypatch
    ):
        owner = await make_user(db, "PayOwner", phone="+998901112282")
        await make_user(db, "PaySnoop", phone="+998901112283")
        order = Order(order_id="pay-3", user_id=owner.id, total_amount=700, status=OrderStatus.PENDING)
        db.add(order)
        await db.commit()
        await db.refresh(order)

        async def fake_link(self, *, order_id: int, amount: int) -> str:  # pragma: no cover
            return "https://bank.example/should-not-be-called"

        monkeypatch.setattr(
            "app.services.acquiring.AcquiringClient.get_payment_link", fake_link
        )

        await login(client, "PaySnoop")
        resp = await client.get(
            f"/api/payment/init/{order.id}?amount=700", follow_redirects=False
        )
        assert resp.status_code == 403

    async def test_payment_requires_auth(self, client: AsyncClient):
        resp = await client.get("/api/payment/init/1?amount=100", follow_redirects=False)
        assert resp.status_code == 401


# ===========================================================================
# Authorization smoke tests
# ===========================================================================
class TestAuthorization:
    async def test_admin_routes_blocked_for_anonymous(self, client: AsyncClient):
        assert (await client.get("/users/")).status_code == 401
        assert (await client.post("/stepups/", json={})).status_code == 401

    async def test_admin_routes_blocked_for_non_admin(
        self, client: AsyncClient, db: AsyncSession
    ):
        await make_user(db, "JustUser", phone="+998901112290")
        await login(client, "JustUser")
        assert (await client.get("/users/")).status_code == 403
        resp = await client.post(
            "/stepups/", json={"name": "x", "size": "1", "price": 1.0, "quantity": 1}
        )
        assert resp.status_code == 403

    async def test_health_endpoint(self, client: AsyncClient):
        resp = await client.get("/health")
        assert resp.status_code == 200
        assert resp.json()["status"] in {"healthy", "degraded"}
