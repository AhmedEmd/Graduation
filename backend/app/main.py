from __future__ import annotations

from pathlib import Path
from typing import Any
import smtplib
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from datetime import datetime, timedelta
import json

import jwt
import stripe
from fastapi import Depends, FastAPI, Form, HTTPException, Request, Response
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import select
from sqlalchemy.orm import Session
from starlette.middleware.sessions import SessionMiddleware

from .db import db_session, engine
from .models import Base, Order, OrderItem, Product, User
from .security import hash_password, verify_password
from .settings import settings
from .utils import money_fmt, slugify


BASE_DIR = Path(__file__).resolve().parents[2]  # repo root
TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"


JWT_ALGORITHM = "HS256"
JWT_EXPIRE_HOURS = 2


def _create_token(user_id: int, is_admin: bool) -> str:
    payload = {
        "sub": str(user_id),
        "is_admin": is_admin,
        "exp": datetime.utcnow() + timedelta(hours=JWT_EXPIRE_HOURS),
    }
    return jwt.encode(payload, settings.secret_key, algorithm=JWT_ALGORITHM)


def _decode_token(token: str) -> dict | None:
    try:
        return jwt.decode(token, settings.secret_key, algorithms=[JWT_ALGORITHM])
    except jwt.PyJWTError:
        return None


def _set_token_cookie(response: Response, token: str) -> None:
    response.set_cookie(
        key="access_token",
        value=token,
        httponly=True,
        samesite="lax",
        secure=settings.cookie_secure,
        max_age=JWT_EXPIRE_HOURS * 3600,
    )


def _clear_token_cookie(response: Response) -> None:
    response.delete_cookie("access_token")


def _get_token_user(request: Request, db: Session) -> User | None:
    """Read JWT from cookie and return the matching User, or None."""
    token = request.cookies.get("access_token")
    if not token:
        return None
    payload = _decode_token(token)
    if not payload:
        return None
    try:
        uid = int(payload["sub"])
    except (KeyError, ValueError):
        return None
    return db.get(User, uid)


class _LoginRequired(Exception):
    """Sentinel: the caller should redirect to /login.html."""


def _require_login(request: Request, db: Session) -> User:
    """Return current user or raise _LoginRequired."""
    user = _get_token_user(request, db)
    if user is None:
        raise _LoginRequired()
    return user


def _require_admin(request: Request, db: Session) -> User:
    user = _require_login(request, db)
    if not user.is_admin:
        raise HTTPException(status_code=403)
    return user


app = FastAPI(title=settings.app_name)
app.add_middleware(
    SessionMiddleware,
    secret_key=settings.secret_key,
    same_site="lax",
    https_only=settings.cookie_secure,
)

templates = Jinja2Templates(directory=str(TEMPLATES_DIR))
templates.env.globals["money_fmt"] = money_fmt


def get_db() -> Session:
    with db_session() as db:
        yield db


def _get_cart(session: dict[str, Any]) -> dict[str, int]:
    cart = session.get("cart")
    if not isinstance(cart, dict):
        cart = {}
    normalized: dict[str, int] = {}
    for k, v in cart.items():
        try:
            pid = str(int(k))
            qty = int(v)
        except Exception:
            continue
        if qty > 0:
            normalized[pid] = min(qty, 99)
    session["cart"] = normalized
    return normalized


def _cart_count(session: dict[str, Any]) -> int:
    cart = _get_cart(session)
    return sum(cart.values())


def _flash(session: dict[str, Any]) -> str | None:
    msg = session.pop("flash", None)
    return msg if isinstance(msg, str) else None


def _template_ctx(request: Request, db: Session, **extra: Any) -> dict[str, Any]:
    return {
        "request": request,
        "title": extra.pop("title", settings.app_name),
        "cart_count": _cart_count(request.session),
        "flash": _flash(request.session),
        "current_user": _get_token_user(request, db),  # uses JWT now
        **extra,
    }


def _single_currency_or_none(products: list[Product]) -> str | None:
    currencies = {p.currency for p in products}
    if len(currencies) != 1:
        return None
    return next(iter(currencies))


@app.on_event("startup")
def startup() -> None:
    Base.metadata.create_all(bind=engine)

    with db_session() as db:
        admin = db.scalar(select(User).where(User.email == settings.admin_email))
        if admin is None:
            admin = User(
                email=settings.admin_email,
                password_hash=hash_password(settings.admin_password),
                is_admin=True,
            )
            db.add(admin)
            db.commit()
        else:
            admin.password_hash = hash_password(settings.admin_password)
            admin.is_admin = True
            db.commit()

        existing = db.scalar(select(Product.id).limit(1))
        if existing is None:
            seed = [
                (
                    "HAVIT HV-G92 Gamepad",
                    "Gaming",
                    "https://images.unsplash.com/photo-1628191010210-a59de33e5941?auto=format&fit=crop&q=80&w=600&h=600",
                    1200_00,
                ),
                (
                    "AK-900 Wired Keyboard",
                    "Gaming",
                    "https://images.unsplash.com/photo-1595225476474-87563907a212?auto=format&fit=crop&q=80&w=600&h=600",
                    5600_00,
                ),
                (
                    "IPS LCD Gaming Monitor",
                    "Electronics",
                    "https://images.unsplash.com/photo-1527443154391-507e9dc6c5cc?auto=format&fit=crop&q=80&w=600&h=600",
                    3700_00,
                ),
                (
                    "S-Series Comfort Chair",
                    "Home",
                    "https://images.unsplash.com/photo-1595514535402-da78c187b5a8?auto=format&fit=crop&q=80&w=600&h=600",
                    3750_00,
                ),
            ]
            for name, category, image_url, price_minor in seed:
                db.add(
                    Product(
                        name=name,
                        slug=slugify(name),
                        category=category,
                        image_url=image_url,
                        description="Demo product (you can replace with your real catalog).",
                        currency="EGP",
                        price_minor=price_minor,
                        stock_qty=50,
                        active=True,
                    )
                )
            db.commit()

    if settings.stripe_enabled and settings.stripe_secret_key:
        stripe.api_key = settings.stripe_secret_key


# ---------------------------------------------------------------------------
# Static assets
# ---------------------------------------------------------------------------

@app.get("/styles.css")
def styles_css() -> FileResponse:
    return FileResponse(str(BASE_DIR / "styles.css"))


@app.get("/favicon.ico")
def favicon() -> Response:
    raise HTTPException(status_code=404)


@app.get("/")
def root() -> RedirectResponse:
    return RedirectResponse(url="/index.html")


# ---------------------------------------------------------------------------
# Public pages
# ---------------------------------------------------------------------------

@app.get("/index.html", response_class=HTMLResponse)
def home(request: Request, db: Session = Depends(get_db)) -> HTMLResponse:
    products = list(db.scalars(select(Product).where(Product.active == True).limit(12)))
    return templates.TemplateResponse(
        "index.html",
        _template_ctx(request, db, title="Listables - Home", products=products),
    )


@app.get("/search.html", response_class=HTMLResponse)
def search(request: Request, q: str | None = None, db: Session = Depends(get_db)) -> HTMLResponse:
    stmt = select(Product).where(Product.active == True)
    if q:
        like = f"%{q.strip()}%"
        stmt = stmt.where(Product.name.ilike(like) | Product.description.ilike(like) | Product.category.ilike(like))
    products = list(db.scalars(stmt.limit(60)))
    return templates.TemplateResponse(
        "search.html",
        _template_ctx(request, db, title="Search - Listables", products=products, q=q),
    )


@app.get("/product-details.html", response_class=HTMLResponse)
def product_details(request: Request, slug: str, db: Session = Depends(get_db)) -> HTMLResponse:
    product = db.scalar(select(Product).where(Product.slug == slug))
    if product is None:
        return RedirectResponse(url="/404.html")
    return templates.TemplateResponse(
        "product-details.html",
        _template_ctx(request, db, title=f"{product.name} - Listables", product=product),
    )


@app.get("/cart.html", response_class=HTMLResponse)
def cart_page(request: Request, db: Session = Depends(get_db)) -> HTMLResponse:
    cart = _get_cart(request.session)
    ids = [int(pid) for pid in cart.keys()]
    products = {p.id: p for p in db.scalars(select(Product).where(Product.id.in_(ids)))}

    items: list[dict[str, Any]] = []
    subtotal_minor = 0
    currencies: set[str] = set()
    for pid_str, qty in cart.items():
        pid = int(pid_str)
        p = products.get(pid)
        if not p:
            continue
        currencies.add(p.currency)
        line_total = p.price_minor * qty
        subtotal_minor += line_total
        items.append({"product": p, "qty": qty, "line_total_minor": line_total})

    shipping_minor = 0
    total_minor = subtotal_minor + shipping_minor
    currency = next(iter(currencies)) if len(currencies) == 1 else "EGP"
    multi_currency = len(currencies) > 1
    return templates.TemplateResponse(
        "cart.html",
        _template_ctx(
            request,
            db,
            title="Listables - Cart",
            items=items,
            subtotal_minor=subtotal_minor,
            total_minor=total_minor,
            currency=currency,
            multi_currency=multi_currency,
        ),
    )


@app.post("/cart/add")
def cart_add(
    request: Request,
    product_id: int = Form(...),
    qty: int = Form(1),
    db: Session = Depends(get_db),
) -> RedirectResponse:
    p = db.get(Product, product_id)
    if p is None or not p.active:
        request.session["flash"] = "Product not found."
        return RedirectResponse(url="/index.html", status_code=303)
    cart = _get_cart(request.session)
    qty = max(1, min(int(qty), 99))
    cart[str(product_id)] = min(cart.get(str(product_id), 0) + qty, 99)
    request.session["cart"] = cart
    request.session["flash"] = "Added to cart."
    return RedirectResponse(url="/cart.html", status_code=303)


@app.post("/cart/update")
async def cart_update(request: Request) -> RedirectResponse:
    data = await request.form()
    cart = _get_cart(request.session)
    remove_product_id = data.get("remove_product_id")
    for k, v in data.items():
        if not k.startswith("qty_"):
            continue
        try:
            pid = int(k.removeprefix("qty_"))
            qty = int(v)
        except Exception:
            continue
        if qty <= 0:
            cart.pop(str(pid), None)
        else:
            cart[str(pid)] = min(max(qty, 1), 99)

    if remove_product_id:
        try:
            cart.pop(str(int(remove_product_id)), None)
        except Exception:
            pass
    request.session["cart"] = cart
    request.session["flash"] = "Cart updated."
    return RedirectResponse(url="/cart.html", status_code=303)


# ---------------------------------------------------------------------------
# Protected pages  (require valid JWT cookie)
# ---------------------------------------------------------------------------

@app.get("/checkout.html", response_class=HTMLResponse)
def checkout_page(request: Request, db: Session = Depends(get_db)) -> HTMLResponse:
    try:
        _require_login(request, db)
    except _LoginRequired:
        request.session["flash"] = "Please login to checkout."
        return RedirectResponse(url="/login.html", status_code=303)

    cart = _get_cart(request.session)
    ids = [int(pid) for pid in cart.keys()]
    products = {p.id: p for p in db.scalars(select(Product).where(Product.id.in_(ids)))}

    items: list[dict[str, Any]] = []
    subtotal_minor = 0
    currencies: set[str] = set()
    for pid_str, qty in cart.items():
        pid = int(pid_str)
        p = products.get(pid)
        if not p:
            continue
        currencies.add(p.currency)
        line_total = p.price_minor * qty
        subtotal_minor += line_total
        items.append({"product": p, "qty": qty, "line_total_minor": line_total})

    shipping_minor = max(10000, int(subtotal_minor * 0.01))
    total_minor = subtotal_minor + shipping_minor
    currency = next(iter(currencies)) if len(currencies) == 1 else "EGP"
    multi_currency = len(currencies) > 1
    return templates.TemplateResponse(
        "checkout.html",
        _template_ctx(
            request,
            db,
            title="Checkout - Listables",
            items=items,
            subtotal_minor=subtotal_minor,
            shipping_minor=shipping_minor,
            total_minor=total_minor,
            currency=currency,
            multi_currency=multi_currency,
        ),
    )


@app.post("/checkout/place-order")
def place_order(
    request: Request,
    first_name: str = Form(...),
    company: str = Form(""),
    address_line1: str = Form(...),
    address_line2: str = Form(""),
    city: str = Form(...),
    phone: str = Form(...),
    email: str = Form(...),
    payment_method: str = Form("cod"),
    db: Session = Depends(get_db),
) -> RedirectResponse:
    try:
        _require_login(request, db)
    except _LoginRequired:
        request.session["flash"] = "Please login to place an order."
        return RedirectResponse(url="/login.html", status_code=303)

    cart = _get_cart(request.session)
    if not cart:
        request.session["flash"] = "Your cart is empty."
        return RedirectResponse(url="/cart.html", status_code=303)

    ids = [int(pid) for pid in cart.keys()]
    products = {p.id: p for p in db.scalars(select(Product).where(Product.id.in_(ids)))}
    items: list[OrderItem] = []
    subtotal_minor = 0
    currencies: set[str] = set()
    for pid_str, qty in cart.items():
        pid = int(pid_str)
        p = products.get(pid)
        if not p:
            continue
        currencies.add(p.currency)
        line_total = p.price_minor * qty
        subtotal_minor += line_total
        items.append(
            OrderItem(
                product_id=p.id,
                product_name=p.name,
                image_url=p.image_url,
                unit_price_minor=p.price_minor,
                qty=qty,
                line_total_minor=line_total,
            )
        )
    if not items:
        request.session["flash"] = "Your cart is empty."
        return RedirectResponse(url="/cart.html", status_code=303)

    if len(currencies) != 1:
        request.session["flash"] = "Your cart has multiple currencies. Please checkout items in one currency at a time."
        return RedirectResponse(url="/cart.html", status_code=303)
    currency = next(iter(currencies))

    shipping_minor = max(10000, int(subtotal_minor * 0.01))
    total_minor = subtotal_minor + shipping_minor
    user = _get_token_user(request, db)

    order = Order(
        user_id=user.id if user else None,
        customer_first_name=first_name,
        customer_email=email,
        customer_phone=phone,
        address_line1=address_line1,
        address_line2=address_line2,
        city=city,
        company=company,
        currency=currency,
        subtotal_minor=subtotal_minor,
        shipping_minor=shipping_minor,
        total_minor=total_minor,
        status="pending",
    )
    order.items = items
    db.add(order)
    db.commit()
    db.refresh(order)


    order.status = "unidentified"
    db.commit()
    request.session["cart"] = {}
    return RedirectResponse(url=f"/order-confirmed.html?order_id={order.id}", status_code=303)


@app.get("/order-confirmed.html", response_class=HTMLResponse)
def order_confirmed(request: Request, order_id: int, db: Session = Depends(get_db)) -> HTMLResponse:
    try:
        _require_login(request, db)
    except _LoginRequired:
        request.session["flash"] = "Please login to view your order."
        return RedirectResponse(url="/login.html", status_code=303)

    order = db.get(Order, order_id)
    if order is None:
        return RedirectResponse(url="/404.html")

    if (
        order.status != "paid"
        and settings.stripe_enabled
        and settings.stripe_secret_key
        and order.stripe_checkout_session_id
    ):
        try:
            stripe.api_key = settings.stripe_secret_key
            session = stripe.checkout.Session.retrieve(order.stripe_checkout_session_id)
            if session and session.get("payment_status") == "paid":
                order.status = "paid"
                db.commit()
                request.session["cart"] = {}
        except Exception:
            pass

    if order.status == "paid":
        request.session["cart"] = {}
    return templates.TemplateResponse(
        "order-confirmed.html",
        _template_ctx(request, db, title="Listables - Order Confirmed", order=order),
    )


@app.get("/orders.html", response_class=HTMLResponse)
def my_orders(request: Request, db: Session = Depends(get_db)) -> HTMLResponse:
    try:
        user = _require_login(request, db)
    except _LoginRequired:
        request.session["flash"] = "Please login to view orders."
        return RedirectResponse(url="/login.html", status_code=303)
    orders = list(db.scalars(
        select(Order).where(Order.user_id == user.id).order_by(Order.id.desc()).limit(200)
    ))
    return templates.TemplateResponse(
        "orders.html",
        _template_ctx(request, db, title="My Orders - Listables", orders=orders),
    )


# ---------------------------------------------------------------------------
# Admin (requires JWT + is_admin)
# ---------------------------------------------------------------------------

@app.get("/admin/dashboard", response_class=HTMLResponse)
def admin_dashboard(request: Request, db: Session = Depends(get_db)) -> HTMLResponse:
    try:
        _require_admin(request, db)
    except _LoginRequired:
        request.session["flash"] = "Please login to access the admin panel."
        return RedirectResponse(url="/login.html", status_code=303)

    orders = list(db.scalars(select(Order).order_by(Order.id.desc()).limit(200)))
    orders_data = []
    for o in orders:
        orders_data.append({
            "order": o,
            "items_json": json.dumps([
                {
                    "product_name": item.product_name,
                    "qty": item.qty,
                    "image_url": item.image_url or "",
                    "line_total_fmt": money_fmt(o.currency, item.line_total_minor),
                }
                for item in o.items
            ])
        })
    return templates.TemplateResponse(
        "admin-dashboard.html",
        _template_ctx(request, db, title="Admin - All Orders", orders_data=orders_data),
    )


@app.get("/admin-dashboard.html", response_class=HTMLResponse)
def admin_dashboard_alias() -> RedirectResponse:
    return RedirectResponse(url="/admin/dashboard")


# ---------------------------------------------------------------------------
# Auth  — issue / revoke JWT cookie
# ---------------------------------------------------------------------------

@app.get("/login.html", response_class=HTMLResponse)
def login_page(request: Request, db: Session = Depends(get_db)) -> HTMLResponse:
    return templates.TemplateResponse("login.html", _template_ctx(request, db, title="Login - Listables"))


@app.get("/create-account.html", response_class=HTMLResponse)
def register_page(request: Request, db: Session = Depends(get_db)) -> HTMLResponse:
    return templates.TemplateResponse(
        "create-account.html", _template_ctx(request, db, title="Create account - Listables")
    )


@app.post("/auth/register")
def register(
    request: Request,
    email: str = Form(...),
    password: str = Form(...),
    role: str = Form("buyer"),
    db: Session = Depends(get_db),
) -> RedirectResponse:
    email = email.strip().lower()
    if len(password) < 6:
        request.session["flash"] = "Password must be at least 6 characters."
        return RedirectResponse(url="/create-account.html", status_code=303)
    existing = db.scalar(select(User).where(User.email == email))
    if existing:
        request.session["flash"] = "Email already registered."
        return RedirectResponse(url="/login.html", status_code=303)
    is_seller = role == "seller"
    u = User(email=email, password_hash=hash_password(password), is_admin=False, is_seller=is_seller)
    db.add(u)
    db.commit()
    db.refresh(u)
    token = _create_token(u.id, u.is_admin)
    response = RedirectResponse(url="/index.html", status_code=303)
    _set_token_cookie(response, token)
    request.session["flash"] = "Account created."
    return response

@app.get("/add-listings.html", response_class=HTMLResponse)
def add_listing_page(request: Request, db: Session = Depends(get_db)) -> HTMLResponse:
    try:
        user = _require_login(request, db)
    except _LoginRequired:
        request.session["flash"] = "Please login to add a listing."
        return RedirectResponse(url="/login.html", status_code=303)
    if not user.is_seller:
        return RedirectResponse(url="/index.html", status_code=303)
    return templates.TemplateResponse(
        "add-listings.html",
        _template_ctx(request, db, title="Add Listing - Listables"),
    )

@app.get("/category/{category_name}", response_class=HTMLResponse)
def category_page(category_name: str, request: Request, db: Session = Depends(get_db)) -> HTMLResponse:
    products = list(db.scalars(
        select(Product).where(
            Product.active == True,
            Product.category.ilike(f"%{category_name}%")
        ).limit(60)
    ))
    return templates.TemplateResponse(
        "search.html",
        _template_ctx(request, db, title=f"{category_name} - Listables", products=products, q=category_name),
    )

@app.get("/my-listings.html", response_class=HTMLResponse)
def my_listings(request: Request, db: Session = Depends(get_db)) -> HTMLResponse:
    try:
        user = _require_login(request, db)
    except _LoginRequired:
        request.session["flash"] = "Please login to view your listings."
        return RedirectResponse(url="/login.html", status_code=303)
    if not user.is_seller:
        return RedirectResponse(url="/index.html", status_code=303)
    listings = list(db.scalars(select(Product).where(Product.seller_id == user.id).order_by(Product.id.desc())))
    return templates.TemplateResponse(
        "my-listings.html",
        _template_ctx(request, db, title="My Listings - Listables", listings=listings),
    )


@app.post("/seller/listings/add")
def seller_add_listing(
    request: Request,
    name: str = Form(...),
    description: str = Form(...),
    price: float = Form(...),
    category: str = Form(...),
    stock_qty: int = Form(...),
    image_url: str = Form(...),
    db: Session = Depends(get_db),
) -> RedirectResponse:
    try:
        user = _require_login(request, db)
    except _LoginRequired:
        return RedirectResponse(url="/login.html", status_code=303)
    if not user.is_seller:
        return RedirectResponse(url="/index.html", status_code=303)
    price_minor = int(round(price * 100))
    product = Product(
        name=name,
        slug=slugify(name) + f"-{user.id}",
        description=description,
        category=category,
        image_url=image_url,
        currency="EGP",
        price_minor=price_minor,
        stock_qty=stock_qty,
        active=True,
        seller_id=user.id,
    )
    db.add(product)
    db.commit()
    request.session["flash"] = "Listing published!"
    return RedirectResponse(url="/my-listings.html", status_code=303)


@app.post("/seller/listings/{product_id}/delete")
def seller_delete_listing(
    product_id: int,
    request: Request,
    db: Session = Depends(get_db),
) -> RedirectResponse:
    try:
        user = _require_login(request, db)
    except _LoginRequired:
        return RedirectResponse(url="/login.html", status_code=303)
    product = db.get(Product, product_id)
    if product and product.seller_id == user.id:
        db.delete(product)
        db.commit()
        request.session["flash"] = "Listing deleted."
    return RedirectResponse(url="/my-listings.html", status_code=303)

@app.post("/auth/login")
def login(
    request: Request,
    email: str = Form(...),
    password: str = Form(...),
    db: Session = Depends(get_db),
) -> RedirectResponse:
    email = email.strip().lower()
    print(f"[LOGIN] email={repr(email)}")
    u = db.scalar(select(User).where(User.email == email))
    if not u or not verify_password(password, u.password_hash):
        print(f"[LOGIN] FAILED for {repr(email)}")
        request.session["flash"] = "Invalid email or password."
        return RedirectResponse(url="/login.html", status_code=303)

    token = _create_token(u.id, u.is_admin)
    redirect_url = "/admin/dashboard" if u.is_admin else "/index.html"
    response = RedirectResponse(url=redirect_url, status_code=303)
    _set_token_cookie(response, token)
    request.session["flash"] = "Logged in."
    print(f"[LOGIN] SUCCESS id={u.id} is_admin={u.is_admin}")
    return response


@app.post("/auth/logout")
def logout(request: Request) -> RedirectResponse:
    request.session.pop("user_id", None)
    request.session["flash"] = "Logged out."
    response = RedirectResponse(url="/index.html", status_code=303)
    _clear_token_cookie(response)
    return response


# ---------------------------------------------------------------------------
# Contact
# ---------------------------------------------------------------------------

@app.get("/contact.html", response_class=HTMLResponse)
def contact_page(request: Request, db: Session = Depends(get_db)) -> HTMLResponse:
    return templates.TemplateResponse(
        "contact.html",
        _template_ctx(request, db, title="Contact - Listables"),
    )


@app.post("/contact/send")
async def contact_send(request: Request, db: Session = Depends(get_db)) -> RedirectResponse:
    form = await request.form()
    name = form.get("name", "")
    email = form.get("email", "")
    phone = form.get("phone", "")
    message = form.get("message", "")

    if not name or not email or not message:
        request.session["flash"] = "Please fill in all required fields."
        return RedirectResponse(url="/contact.html", status_code=303)

    if settings.contact_email_from and settings.contact_email_password and settings.contact_email_to:
        try:
            msg = MIMEMultipart()
            msg["From"] = settings.contact_email_from
            msg["To"] = settings.contact_email_to
            msg["Subject"] = f"New Contact Message from {name}"
            body = f"""
New contact form submission:

Name:    {name}
Email:   {email}
Phone:   {phone}
Message:
{message}
            """
            msg.attach(MIMEText(body, "plain"))
            with smtplib.SMTP("smtp.gmail.com", 587) as server:
                server.starttls()
                server.login(settings.contact_email_from, settings.contact_email_password)
                server.sendmail(settings.contact_email_from, settings.contact_email_to, msg.as_string())
        except Exception as e:
            print(f"Email error: {e}")

    request.session["flash"] = f"Thanks {name}! Your message has been received. We'll get back to you within 24 hours."
    return RedirectResponse(url="/contact.html", status_code=303)


# ---------------------------------------------------------------------------
# Fallback static HTML
# ---------------------------------------------------------------------------

@app.get("/{page_name}.html")
def static_html(page_name: str) -> Response:
    allow = {
        "about",
        "faq",
        "wishlist",
        "chat",
        "electronics",
        "admin-dashboard",
        "admin-listings",
        "admin-users",
        "add-product",
        "become-seller",
        "my-account",
        "orders-selling",
        "404",
    }
    if page_name not in allow:
        raise HTTPException(status_code=404)
    path = BASE_DIR / f"{page_name}.html"
    if not path.exists():
        raise HTTPException(status_code=404)
    return FileResponse(str(path))

@app.post("/admin/orders/{order_id}/delete")
def admin_delete_order(order_id: int, request: Request, db: Session = Depends(get_db)) -> RedirectResponse:
    try:
        _require_admin(request, db)
    except _LoginRequired:
        return RedirectResponse(url="/login.html", status_code=303)
    order = db.get(Order, order_id)
    if order:
        db.delete(order)
        db.commit()
    request.session["flash"] = f"Order #{order_id} deleted."
    return RedirectResponse(url="/admin/dashboard", status_code=303)

@property
def line_total_fmt(self):
    from .utils import money_fmt
    return money_fmt(self.product.currency if self.product else "EGP", self.line_total_minor)