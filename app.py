import os
import re
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from functools import wraps
from pathlib import Path

import click
from flask import (
    Flask,
    flash,
    jsonify,
    redirect,
    render_template,
    request,
    session,
    url_for,
)
from flask_sqlalchemy import SQLAlchemy
from sqlalchemy import inspect, text
from werkzeug.security import check_password_hash, generate_password_hash

from product_barcode_scanner import (
    RETAIL_BARCODE_LENGTHS,
    decode_frame,
    lookup_products,
    require_scanner_libraries,
)


BASE_DIR = Path(__file__).resolve().parent
INSTANCE_DIR = BASE_DIR / "instance"
INSTANCE_DIR.mkdir(exist_ok=True)

app = Flask(
    __name__,
    template_folder="retail_templates",
    static_folder="retail_static",
)
app.secret_key = os.environ.get("STORE_SECRET_KEY") or os.urandom(32)
app.config["SQLALCHEMY_DATABASE_URI"] = (
    os.environ.get("STORE_DATABASE_URL")
    or f"sqlite:///{(INSTANCE_DIR / 'njr_store.db').as_posix()}"
)
app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False
app.config["MAX_CONTENT_LENGTH"] = 2 * 1024 * 1024
db = SQLAlchemy(app)


def utc_now():
    return datetime.now(timezone.utc).replace(tzinfo=None)


class User(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(80), unique=True, nullable=False)
    password_hash = db.Column(db.String(255), nullable=False)


class Supplier(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(160), nullable=False)
    phone = db.Column(db.String(40))
    email = db.Column(db.String(160))
    address = db.Column(db.Text)
    gstin = db.Column(db.String(20))
    is_archived = db.Column(db.Boolean, nullable=False, default=False)
    created_at = db.Column(db.DateTime, nullable=False, default=utc_now)
    product_links = db.relationship(
        "SupplierProduct",
        back_populates="supplier",
        cascade="all, delete-orphan",
        order_by="SupplierProduct.product_id",
    )


class Product(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    barcode = db.Column(db.String(32), unique=True)
    barcode_format = db.Column(db.String(20))
    name = db.Column(db.String(200), nullable=False)
    brand = db.Column(db.String(120))
    category = db.Column(db.String(160))
    pack_size = db.Column(db.String(80))
    description = db.Column(db.Text)
    image_url = db.Column(db.Text)
    lookup_source = db.Column(db.String(80))
    current_cost_price = db.Column(db.Numeric(12, 2), nullable=False, default=0)
    current_transport = db.Column(db.Numeric(12, 2), nullable=False, default=0)
    current_overhead = db.Column(db.Numeric(12, 2), nullable=False, default=0)
    selling_price = db.Column(db.Numeric(12, 2), nullable=False, default=0)
    stock_quantity = db.Column(db.Integer, nullable=False, default=0)
    reorder_level = db.Column(db.Integer, nullable=False, default=0)
    is_archived = db.Column(db.Boolean, nullable=False, default=False)
    created_at = db.Column(db.DateTime, nullable=False, default=utc_now)
    updated_at = db.Column(
        db.DateTime,
        nullable=False,
        default=utc_now,
        onupdate=utc_now,
    )
    supplier_links = db.relationship(
        "SupplierProduct",
        back_populates="product",
        cascade="all, delete-orphan",
        order_by="SupplierProduct.supplier_id",
    )

    @property
    def landed_cost(self):
        return (
            Decimal(self.current_cost_price or 0)
            + Decimal(self.current_transport or 0)
            + Decimal(self.current_overhead or 0)
        )

    @property
    def unit_profit(self):
        price = Decimal(self.selling_price or 0)
        return price - self.landed_cost if price else Decimal(0)

    @property
    def margin_percent(self):
        price = Decimal(self.selling_price or 0)
        return self.unit_profit * 100 / price if price else Decimal(0)


class SupplierProduct(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    supplier_id = db.Column(db.Integer, db.ForeignKey("supplier.id"), nullable=False)
    product_id = db.Column(db.Integer, db.ForeignKey("product.id"), nullable=False)
    created_at = db.Column(db.DateTime, nullable=False, default=utc_now)
    supplier = db.relationship("Supplier", back_populates="product_links")
    product = db.relationship("Product", back_populates="supplier_links")

    __table_args__ = (
        db.UniqueConstraint(
            "supplier_id",
            "product_id",
            name="uq_supplier_product_pair",
        ),
    )


class Purchase(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    supplier_id = db.Column(db.Integer, db.ForeignKey("supplier.id"), nullable=False)
    invoice_number = db.Column(db.String(80), nullable=False)
    purchase_date = db.Column(db.Date, nullable=False, default=date.today)
    notes = db.Column(db.Text)
    is_archived = db.Column(db.Boolean, nullable=False, default=False)
    created_at = db.Column(db.DateTime, nullable=False, default=utc_now)
    supplier = db.relationship("Supplier", backref="purchases")
    items = db.relationship(
        "PurchaseItem",
        back_populates="purchase",
        cascade="all, delete-orphan",
    )

    __table_args__ = (
        db.UniqueConstraint(
            "supplier_id",
            "invoice_number",
            name="uq_purchase_supplier_invoice",
        ),
    )

    @property
    def total_cost(self):
        return sum(
            (item.unit_landed_cost * item.quantity for item in self.items),
            Decimal(0),
        )


class PurchaseItem(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    purchase_id = db.Column(db.Integer, db.ForeignKey("purchase.id"), nullable=False)
    product_id = db.Column(db.Integer, db.ForeignKey("product.id"), nullable=False)
    quantity = db.Column(db.Integer, nullable=False)
    cost_price = db.Column(db.Numeric(12, 2), nullable=False)
    transport_per_unit = db.Column(db.Numeric(12, 2), nullable=False, default=0)
    overhead_per_unit = db.Column(db.Numeric(12, 2), nullable=False, default=0)
    selling_price = db.Column(db.Numeric(12, 2), nullable=False)
    purchase = db.relationship("Purchase", back_populates="items")
    product = db.relationship("Product", backref="purchase_items")

    @property
    def unit_landed_cost(self):
        return (
            Decimal(self.cost_price or 0)
            + Decimal(self.transport_per_unit or 0)
            + Decimal(self.overhead_per_unit or 0)
        )

    @property
    def expected_profit(self):
        return (Decimal(self.selling_price or 0) - self.unit_landed_cost) * self.quantity

    @property
    def margin_percent(self):
        price = Decimal(self.selling_price or 0)
        profit = price - self.unit_landed_cost
        return profit * 100 / price if price else Decimal(0)


class Customer(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(160), nullable=False)
    phone = db.Column(db.String(40))
    email = db.Column(db.String(160))
    address = db.Column(db.Text)
    notes = db.Column(db.Text)
    is_archived = db.Column(db.Boolean, nullable=False, default=False)
    created_at = db.Column(db.DateTime, nullable=False, default=utc_now)
    sales = db.relationship(
        "Sale",
        back_populates="customer",
        order_by="Sale.sale_date.desc(), Sale.id.desc()",
    )


class Sale(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    customer_id = db.Column(db.Integer, db.ForeignKey("customer.id"))
    customer_name = db.Column(db.String(160))
    payment_type = db.Column(db.String(10), nullable=False)
    sale_date = db.Column(db.Date, nullable=False, default=date.today)
    created_at = db.Column(db.DateTime, nullable=False, default=utc_now)
    customer = db.relationship("Customer", back_populates="sales")
    items = db.relationship(
        "SaleItem",
        back_populates="sale",
        cascade="all, delete-orphan",
        order_by="SaleItem.id",
    )
    payments = db.relationship(
        "CreditPayment",
        back_populates="sale",
        order_by="CreditPayment.paid_at, CreditPayment.id",
    )

    @property
    def bill_number(self):
        return f"NJR-{self.id:06d}"

    @property
    def total(self):
        return sum((item.line_total for item in self.items), Decimal(0))

    @property
    def paid_amount(self):
        if self.payment_type == "cash":
            return self.total
        return sum((payment.amount for payment in self.payments), Decimal(0))

    @property
    def balance_due(self):
        return max(Decimal(0), self.total - self.paid_amount)

    @property
    def payment_status(self):
        if self.payment_type == "cash" or self.balance_due == 0:
            return "Paid"
        if self.paid_amount:
            return "Part-paid"
        return "Due"


class SaleItem(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    sale_id = db.Column(db.Integer, db.ForeignKey("sale.id"), nullable=False)
    product_id = db.Column(db.Integer, db.ForeignKey("product.id"), nullable=False)
    product_name = db.Column(db.String(200), nullable=False)
    quantity = db.Column(db.Integer, nullable=False)
    unit_price = db.Column(db.Numeric(12, 2), nullable=False)
    unit_cost = db.Column(db.Numeric(12, 2), nullable=False)
    sale = db.relationship("Sale", back_populates="items")
    product = db.relationship("Product", backref="sale_items")

    @property
    def line_total(self):
        return Decimal(self.unit_price or 0) * self.quantity

    @property
    def line_profit(self):
        return (Decimal(self.unit_price or 0) - Decimal(self.unit_cost or 0)) * self.quantity


class CreditPayment(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    sale_id = db.Column(db.Integer, db.ForeignKey("sale.id"), nullable=False)
    amount = db.Column(db.Numeric(12, 2), nullable=False)
    note = db.Column(db.String(240))
    paid_at = db.Column(db.DateTime, nullable=False, default=utc_now)
    sale = db.relationship("Sale", back_populates="payments")

    @property
    def receipt_number(self):
        return f"RCPT-{self.id:06d}"


class StockMovement(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    product_id = db.Column(db.Integer, db.ForeignKey("product.id"), nullable=False)
    quantity_change = db.Column(db.Integer, nullable=False)
    movement_type = db.Column(db.String(30), nullable=False)
    reference = db.Column(db.String(100))
    note = db.Column(db.String(240))
    reversal_of_id = db.Column(
        db.Integer,
        db.ForeignKey("stock_movement.id"),
        nullable=True,
    )
    created_at = db.Column(db.DateTime, nullable=False, default=utc_now)
    product = db.relationship("Product", backref="stock_movements")
    reversal_of = db.relationship(
        "StockMovement",
        remote_side=[id],
        foreign_keys=[reversal_of_id],
        backref=db.backref("reversed_by", uselist=False),
    )

    __table_args__ = (
        db.Index(
            "uq_stock_movement_reversal_of_id",
            "reversal_of_id",
            unique=True,
        ),
    )


def initialize_database():
    db.create_all()
    if db.engine.dialect.name != "sqlite":
        raise RuntimeError("The retail schema migration currently supports SQLite only.")

    migrations = {
        "supplier": {"is_archived": "BOOLEAN NOT NULL DEFAULT 0"},
        "product": {"is_archived": "BOOLEAN NOT NULL DEFAULT 0"},
        "purchase": {"is_archived": "BOOLEAN NOT NULL DEFAULT 0"},
        "stock_movement": {"reversal_of_id": "INTEGER"},
    }
    for table_name, columns_to_add in migrations.items():
        existing_columns = {
            column["name"] for column in inspect(db.engine).get_columns(table_name)
        }
        for column_name, column_definition in columns_to_add.items():
            if column_name not in existing_columns:
                db.session.execute(
                    text(
                        f"ALTER TABLE {table_name} "
                        f"ADD COLUMN {column_name} {column_definition}"
                    )
                )
    db.session.execute(
        text(
            "CREATE UNIQUE INDEX IF NOT EXISTS "
            "uq_stock_movement_reversal_of_id "
            "ON stock_movement (reversal_of_id)"
        )
    )
    db.session.commit()
    historical_pairs = (
        db.session.query(Purchase.supplier_id, PurchaseItem.product_id)
        .join(PurchaseItem, PurchaseItem.purchase_id == Purchase.id)
        .distinct()
        .all()
    )
    for supplier_id, product_id in historical_pairs:
        if not SupplierProduct.query.filter_by(
            supplier_id=supplier_id,
            product_id=product_id,
        ).first():
            db.session.add(
                SupplierProduct(
                    supplier_id=supplier_id,
                    product_id=product_id,
                )
            )
    db.session.commit()


def login_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if not session.get("store_user_id"):
            return redirect(url_for("login", next=request.full_path))
        return view(*args, **kwargs)

    return wrapped


def parse_money(value, field_name, default=None):
    text = (value or "").strip()
    if not text and default is not None:
        return Decimal(default)
    try:
        amount = Decimal(text)
    except (InvalidOperation, TypeError):
        raise ValueError(f"{field_name} must be a valid amount.")
    if not amount.is_finite() or amount < 0:
        raise ValueError(f"{field_name} cannot be negative.")
    return amount.quantize(Decimal("0.01"))


def parse_non_negative_int(value, field_name, default=0):
    text = (value or "").strip()
    if not text:
        return default
    try:
        number = int(text)
    except ValueError:
        raise ValueError(f"{field_name} must be a whole number.")
    if number < 0:
        raise ValueError(f"{field_name} cannot be negative.")
    return number


def normalize_barcode(value):
    barcode = re.sub(r"\s+", "", (value or ""))
    if not barcode:
        return None, None
    if not barcode.isdigit():
        raise ValueError("Barcode must contain digits only.")
    for barcode_format, expected_length in RETAIL_BARCODE_LENGTHS.items():
        if len(barcode) == expected_length:
            return barcode, barcode_format
    raise ValueError("Use an EAN/UPC barcode with 8, 12, 13, or 14 digits.")


def populate_product(product, form):
    name = (form.get("name") or "").strip()
    if not name:
        raise ValueError("Product name is required.")
    product.name = name[:200]
    product.brand = (form.get("brand") or "").strip() or None
    product.category = (form.get("category") or "").strip() or None
    product.pack_size = (form.get("pack_size") or "").strip() or None
    product.description = (form.get("description") or "").strip() or None
    image_url = (form.get("image_url") or "").strip()
    if image_url and not image_url.lower().startswith(("https://", "http://")):
        raise ValueError("Product image must use an http or https URL.")
    product.image_url = image_url or None
    product.current_cost_price = parse_money(
        form.get("cost_price"),
        "Cost price",
        default=product.current_cost_price or 0,
    )
    product.current_transport = parse_money(
        form.get("transport_per_unit"),
        "Transport per unit",
        default=product.current_transport or 0,
    )
    product.current_overhead = parse_money(
        form.get("overhead_per_unit"),
        "Overhead per unit",
        default=product.current_overhead or 0,
    )
    product.selling_price = parse_money(
        form.get("selling_price"), "Selling price", default=0
    )
    product.reorder_level = parse_non_negative_int(
        form.get("reorder_level"), "Reorder level"
    )


def import_scanned_products():
    path = BASE_DIR / "products.json"
    if not path.exists():
        return 0
    try:
        import json

        with path.open("r", encoding="utf-8") as file:
            scanned = json.load(file)
    except (OSError, ValueError) as error:
        raise ValueError(f"Could not read products.json: {error}") from error
    if not isinstance(scanned, list):
        raise ValueError("Could not import products.json: its root must be a list.")

    imported = 0
    for entry in scanned:
        if not isinstance(entry, dict):
            continue
        barcode = entry.get("barcode")
        barcode_format = entry.get("format")
        if (
            not isinstance(barcode, str)
            or not barcode.isdigit()
            or RETAIL_BARCODE_LENGTHS.get(barcode_format) != len(barcode)
            or Product.query.filter_by(barcode=barcode).first()
        ):
            continue
        details = entry.get("details")
        if not isinstance(details, dict):
            details = {}
        product = Product(
            barcode=barcode,
            barcode_format=barcode_format,
            name=(details.get("product_name") or f"Unconfirmed product {barcode}")[:200],
            brand=details.get("brands"),
            category=details.get("categories"),
            pack_size=details.get("quantity"),
            description=details.get("description"),
            image_url=details.get("image_url"),
            lookup_source=entry.get("lookup_source"),
        )
        db.session.add(product)
        db.session.flush()
        db.session.add(
            StockMovement(
                product_id=product.id,
                quantity_change=0,
                movement_type="import",
                reference="products.json",
                note="Imported scan; confirm product details and opening stock.",
            )
        )
        imported += 1
    if imported:
        db.session.commit()
    return imported


@app.template_filter("money")
def money(value):
    return "₹{:,.2f}".format(float(value or 0))


@app.cli.command("create-admin")
@click.option("--username", prompt=True)
@click.password_option("--password", confirmation_prompt=True)
def create_admin(username, password):
    """Create the initial store login or update an existing login."""
    initialize_database()
    user = User.query.filter_by(username=username.strip()).first()
    if user is None:
        user = User(username=username.strip(), password_hash="")
        db.session.add(user)
    user.password_hash = generate_password_hash(password)
    db.session.commit()
    click.echo(f"Store login ready for {user.username}.")


@app.route("/")
def index():
    if session.get("store_user_id"):
        return redirect(url_for("dashboard"))
    return redirect(url_for("login"))


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        username = (request.form.get("username") or "").strip()
        password = request.form.get("password") or ""
        user = User.query.filter_by(username=username).first()
        if user and check_password_hash(user.password_hash, password):
            session.clear()
            session["store_user_id"] = user.id
            target = request.args.get("next", "")
            if target.startswith("/") and not target.startswith("//"):
                return redirect(target)
            return redirect(url_for("dashboard"))
        flash("Username or password is incorrect.", "error")
    return render_template("login.html")


@app.route("/logout", methods=["POST"])
@login_required
def logout():
    session.clear()
    return redirect(url_for("login"))


@app.route("/dashboard")
@login_required
def dashboard():
    products = Product.query.filter_by(is_archived=False).all()
    low_stock = [
        product
        for product in products
        if product.stock_quantity <= product.reorder_level
    ]
    recent_purchases = Purchase.query.order_by(
        Purchase.purchase_date.desc(), Purchase.id.desc()
    ).filter_by(is_archived=False).limit(5).all()
    recent_sales = Sale.query.order_by(
        Sale.sale_date.desc(), Sale.id.desc()
    ).limit(5).all()
    today_sales = Sale.query.filter_by(sale_date=date.today()).all()
    credit_sales = Sale.query.filter_by(payment_type="credit").all()
    return render_template(
        "dashboard.html",
        product_count=len(products),
        supplier_count=Supplier.query.filter_by(is_archived=False).count(),
        low_stock=low_stock,
        recent_purchases=recent_purchases,
        recent_sales=recent_sales,
        today_sales_total=sum(
            (sale.total for sale in today_sales),
            Decimal(0),
        ),
        outstanding_credit=sum(
            (sale.balance_due for sale in credit_sales),
            Decimal(0),
        ),
    )


@app.route("/products")
@login_required
def products():
    query = (request.args.get("q") or "").strip()
    status = request.args.get("status", "active")
    if status not in ("active", "archived"):
        status = "active"
    statement = Product.query.filter_by(is_archived=status == "archived")
    if query:
        pattern = f"%{query}%"
        statement = statement.filter(
            db.or_(
                Product.name.ilike(pattern),
                Product.barcode.ilike(pattern),
                Product.brand.ilike(pattern),
                Product.category.ilike(pattern),
            )
        )
    rows = statement.order_by(Product.name.asc()).all()
    return render_template(
        "products.html",
        products=rows,
        query=query,
        status=status,
    )


@app.route("/products/new", methods=["GET", "POST"])
@login_required
def product_new():
    product = Product()
    if request.method == "POST":
        try:
            product.barcode, product.barcode_format = normalize_barcode(
                request.form.get("barcode")
            )
            populate_product(product, request.form)
            if product.barcode and Product.query.filter_by(barcode=product.barcode).first():
                raise ValueError("That barcode is already in the catalog.")
            db.session.add(product)
            db.session.flush()
            db.session.add(
                StockMovement(
                    product_id=product.id,
                    quantity_change=0,
                    movement_type="created",
                    note="Product created; opening stock is zero.",
                )
            )
            db.session.commit()
            flash("Product saved to the catalog.", "success")
            return redirect(url_for("products"))
        except ValueError as error:
            db.session.rollback()
            flash(str(error), "error")
    return render_template("product_form.html", product=product, title="Add product")


@app.route("/products/<int:product_id>/edit", methods=["GET", "POST"])
@login_required
def product_edit(product_id):
    product = db.get_or_404(Product, product_id)
    linked_supplier_ids = {link.supplier_id for link in product.supplier_links}
    suppliers_list = [
        supplier
        for supplier in Supplier.query.filter_by(is_archived=False)
        .order_by(Supplier.name.asc())
        .all()
        if supplier.id not in linked_supplier_ids
    ]
    if request.method == "POST":
        try:
            barcode, barcode_format = normalize_barcode(request.form.get("barcode"))
            duplicate = Product.query.filter(
                Product.barcode == barcode,
                Product.id != product.id,
            ).first() if barcode else None
            if duplicate:
                raise ValueError("That barcode is already assigned to another product.")
            populate_product(product, request.form)
            product.barcode = barcode
            product.barcode_format = barcode_format
            db.session.commit()
            flash("Product details updated.", "success")
            return redirect(url_for("products"))
        except ValueError as error:
            db.session.rollback()
            flash(str(error), "error")
    return render_template(
        "product_form.html",
        product=product,
        title="Edit product",
        available_suppliers=suppliers_list,
    )


@app.route("/products/<int:product_id>/archive", methods=["POST"])
@login_required
def product_archive(product_id):
    product = db.get_or_404(Product, product_id)
    has_purchase_history = PurchaseItem.query.filter_by(
        product_id=product.id
    ).first() is not None
    has_sales_history = SaleItem.query.filter_by(product_id=product.id).first() is not None
    has_stock_history = StockMovement.query.filter(
        StockMovement.product_id == product.id,
        StockMovement.quantity_change != 0,
    ).first() is not None
    if (
        has_purchase_history
        or has_sales_history
        or has_stock_history
        or product.stock_quantity
    ):
        product.is_archived = True
        db.session.commit()
        flash("Product archived. Its stock and history have been preserved.", "success")
    else:
        StockMovement.query.filter_by(product_id=product.id).delete(
            synchronize_session=False
        )
        db.session.delete(product)
        db.session.commit()
        flash("Unused product removed from the catalog.", "success")
    return redirect(url_for("products"))


@app.route("/products/<int:product_id>/restore", methods=["POST"])
@login_required
def product_restore(product_id):
    product = db.get_or_404(Product, product_id)
    product.is_archived = False
    db.session.commit()
    flash("Product restored to the active catalog.", "success")
    return redirect(url_for("products"))


@app.route("/products/lookup", methods=["GET", "POST"])
@login_required
def product_lookup():
    barcode = ""
    details = {}
    source = None
    status = None
    lookup_error = None
    existing = None
    if request.method == "POST":
        try:
            barcode, barcode_format = normalize_barcode(request.form.get("barcode"))
            if not barcode:
                raise ValueError("Enter a product barcode to look it up.")
            existing = Product.query.filter_by(barcode=barcode).first()
            result = {
                "barcode": barcode,
                "format": barcode_format,
            }
            lookup_errors = lookup_products([result])
            status = result.get("lookup_status")
            source = result.get("lookup_source")
            details = result.get("details", {})
            lookup_error = result.get("lookup_error")
            if lookup_errors and not lookup_error:
                lookup_error = "; ".join(lookup_errors)
            if existing:
                local_details = {
                    "product_name": existing.name,
                    "brands": existing.brand,
                    "categories": existing.category,
                    "quantity": existing.pack_size,
                    "description": existing.description,
                    "image_url": existing.image_url,
                }
                for key, value in local_details.items():
                    if value:
                        details.setdefault(key, value)
                if status in ("not_found", "error"):
                    status = "existing"
                    source = existing.lookup_source or "Local catalog"
        except ValueError as error:
            flash(str(error), "error")
    return render_template(
        "product_confirm.html",
        barcode=barcode,
        details=details,
        source=source,
        status=status,
        lookup_error=lookup_error,
        existing=existing,
    )


@app.route("/products/confirm", methods=["POST"])
@login_required
def product_confirm():
    try:
        barcode, barcode_format = normalize_barcode(request.form.get("barcode"))
        product = Product.query.filter_by(barcode=barcode).first() if barcode else None
        if product is None:
            product = Product(barcode=barcode, barcode_format=barcode_format)
            db.session.add(product)
        populate_product(product, request.form)
        product.barcode = barcode
        product.barcode_format = barcode_format
        product.lookup_source = (request.form.get("lookup_source") or "").strip() or None
        db.session.flush()
        if not product.id:
            raise ValueError("The product could not be saved.")
        if not product.stock_movements:
            db.session.add(
                StockMovement(
                    product_id=product.id,
                    quantity_change=0,
                    movement_type="created",
                    note="Product confirmed; opening stock is zero.",
                )
            )
        db.session.commit()
        flash("Product confirmed and saved in the local catalog.", "success")
        return redirect(url_for("products"))
    except ValueError as error:
        db.session.rollback()
        flash(str(error), "error")
        return redirect(url_for("product_lookup"))


@app.route("/products/scan")
@login_required
def product_scan():
    return_to = "sale_new" if request.args.get("return_to") == "sale_new" else None
    return render_template("scan_product.html", return_to=return_to)


@app.route("/api/barcode-decode", methods=["POST"])
@login_required
def barcode_decode():
    if request.mimetype not in ("image/jpeg", "image/png"):
        return jsonify(error="Send a JPEG or PNG camera frame."), 415
    image_bytes = request.get_data(cache=False)
    if not image_bytes:
        return jsonify(error="The camera frame is empty."), 400
    try:
        import cv2
        import numpy as np
    except ImportError:
        return jsonify(
            error="Local camera decoding is unavailable on this installation. "
            "Use the browser's native scanner or enter the barcode manually."
        ), 503
    try:
        require_scanner_libraries()
    except RuntimeError as error:
        return jsonify(error=str(error)), 503
    frame = cv2.imdecode(
        np.frombuffer(image_bytes, dtype=np.uint8),
        cv2.IMREAD_COLOR,
    )
    if frame is None:
        return jsonify(error="The camera frame could not be decoded."), 400
    return jsonify(barcodes=decode_frame(frame))


@app.route("/products/import-scans", methods=["POST"])
@login_required
def products_import_scans():
    try:
        imported = import_scanned_products()
    except ValueError as error:
        flash(str(error), "error")
    else:
        flash(
            f"Imported {imported} new barcode record(s) from products.json.",
            "success",
        )
    return redirect(url_for("products"))


@app.route("/suppliers")
@login_required
def suppliers():
    status = request.args.get("status", "active")
    if status not in ("active", "archived"):
        status = "active"
    rows = Supplier.query.filter_by(
        is_archived=status == "archived"
    ).order_by(Supplier.name.asc()).all()
    return render_template("suppliers.html", suppliers=rows, status=status)


@app.route("/suppliers/new", methods=["GET", "POST"])
@login_required
def supplier_new():
    supplier = Supplier()
    if request.method == "POST":
        supplier.name = (request.form.get("name") or "").strip()
        if not supplier.name:
            flash("Supplier name is required.", "error")
        else:
            supplier.phone = (request.form.get("phone") or "").strip() or None
            supplier.email = (request.form.get("email") or "").strip() or None
            supplier.address = (request.form.get("address") or "").strip() or None
            supplier.gstin = (request.form.get("gstin") or "").strip() or None
            db.session.add(supplier)
            db.session.commit()
            flash("Supplier saved.", "success")
            return redirect(url_for("suppliers"))
    return render_template(
        "supplier_form.html",
        supplier=supplier,
        active_products=Product.query.filter_by(is_archived=False).order_by(
            Product.name.asc()
        ).all(),
    )


@app.route("/suppliers/<int:supplier_id>/edit", methods=["GET", "POST"])
@login_required
def supplier_edit(supplier_id):
    supplier = db.get_or_404(Supplier, supplier_id)
    linked_product_ids = {link.product_id for link in supplier.product_links}
    if request.method == "POST":
        name = (request.form.get("name") or "").strip()
        if not name:
            flash("Supplier name is required.", "error")
        else:
            supplier.name = name
            supplier.phone = (request.form.get("phone") or "").strip() or None
            supplier.email = (request.form.get("email") or "").strip() or None
            supplier.address = (request.form.get("address") or "").strip() or None
            supplier.gstin = (request.form.get("gstin") or "").strip() or None
            db.session.commit()
            flash("Supplier details updated.", "success")
            return redirect(url_for("suppliers"))
    return render_template(
        "supplier_form.html",
        supplier=supplier,
        available_products=[
            product
            for product in Product.query.filter_by(is_archived=False)
            .order_by(Product.name.asc())
            .all()
            if product.id not in linked_product_ids
        ],
    )


@app.route("/supplier-products", methods=["POST"])
@login_required
def supplier_product_add():
    return_to = request.form.get("return_to")
    supplier_id = None
    product_id = None
    try:
        supplier_id = int(request.form.get("supplier_id", ""))
        product_id = int(request.form.get("product_id", ""))
        supplier = db.session.get(Supplier, supplier_id)
        product = db.session.get(Product, product_id)
        if supplier is None or supplier.is_archived:
            raise ValueError("Choose an active supplier.")
        if product is None or product.is_archived:
            raise ValueError("Choose an active product.")
        link = SupplierProduct.query.filter_by(
            supplier_id=supplier.id,
            product_id=product.id,
        ).first()
        if link:
            flash("That supplier is already linked to this product.", "error")
        else:
            db.session.add(
                SupplierProduct(supplier=supplier, product=product)
            )
            db.session.commit()
            flash(f"{supplier.name} linked to {product.name}.", "success")
    except ValueError as error:
        flash(str(error), "error")

    if return_to == "product" and product_id:
        return redirect(url_for("product_edit", product_id=product_id))
    if supplier_id:
        return redirect(url_for("supplier_edit", supplier_id=supplier_id))
    return redirect(url_for("suppliers"))


@app.route("/supplier-products/<int:link_id>/remove", methods=["POST"])
@login_required
def supplier_product_remove(link_id):
    link = db.get_or_404(SupplierProduct, link_id)
    product_id = link.product_id
    supplier_id = link.supplier_id
    return_to = request.form.get("return_to")
    db.session.delete(link)
    db.session.commit()
    flash(
        "Supplier-product link removed. Purchase history remains unchanged.",
        "success",
    )
    if return_to == "product":
        return redirect(url_for("product_edit", product_id=product_id))
    return redirect(url_for("supplier_edit", supplier_id=supplier_id))


@app.route("/suppliers/<int:supplier_id>/archive", methods=["POST"])
@login_required
def supplier_archive(supplier_id):
    supplier = db.get_or_404(Supplier, supplier_id)
    if Purchase.query.filter_by(supplier_id=supplier.id).first():
        supplier.is_archived = True
        db.session.commit()
        flash("Supplier archived. Its purchase history has been preserved.", "success")
    else:
        db.session.delete(supplier)
        db.session.commit()
        flash("Unused supplier removed.", "success")
    return redirect(url_for("suppliers"))


@app.route("/suppliers/<int:supplier_id>/restore", methods=["POST"])
@login_required
def supplier_restore(supplier_id):
    supplier = db.get_or_404(Supplier, supplier_id)
    supplier.is_archived = False
    db.session.commit()
    flash("Supplier restored to the active list.", "success")
    return redirect(url_for("suppliers"))


@app.route("/customers")
@login_required
def customers():
    status = request.args.get("status", "active")
    if status not in ("active", "archived"):
        status = "active"
    rows = Customer.query.filter_by(
        is_archived=status == "archived"
    ).order_by(Customer.name.asc()).all()
    customer_balances = {
        customer.id: sum(
            (
                sale.balance_due
                for sale in customer.sales
                if sale.payment_type == "credit"
            ),
            Decimal(0),
        )
        for customer in rows
    }
    return render_template(
        "customers.html",
        customers=rows,
        customer_balances=customer_balances,
        status=status,
    )


@app.route("/customers/new", methods=["GET", "POST"])
@login_required
def customer_new():
    customer = Customer()
    if request.method == "POST":
        name = (request.form.get("name") or "").strip()
        customer.name = name[:160]
        customer.phone = (request.form.get("phone") or "").strip() or None
        customer.email = (request.form.get("email") or "").strip() or None
        customer.address = (request.form.get("address") or "").strip() or None
        customer.notes = (request.form.get("notes") or "").strip() or None
        if not name:
            flash("Customer name is required.", "error")
        else:
            db.session.add(customer)
            db.session.commit()
            flash("Customer saved.", "success")
            return redirect(url_for("customers"))
    return render_template("customer_form.html", customer=customer)


@app.route("/customers/<int:customer_id>")
@login_required
def customer_detail(customer_id):
    customer = db.get_or_404(Customer, customer_id)
    credit_sales = Sale.query.filter_by(
        customer_id=customer.id,
        payment_type="credit",
    ).order_by(Sale.sale_date.desc(), Sale.id.desc()).all()
    statement = []
    for sale in credit_sales:
        statement.append(
            {
                "timestamp": sale.created_at,
                "entry_order": 0,
                "entry_id": sale.id,
                "sale_id": sale.id,
                "reference": sale.bill_number,
                "description": "Credit bill",
                "note": None,
                "debit": sale.total,
                "credit": Decimal(0),
            }
        )
    payments = CreditPayment.query.join(Sale).filter(
        Sale.customer_id == customer.id,
        Sale.payment_type == "credit",
    ).all()
    for payment in payments:
        statement.append(
            {
                "timestamp": payment.paid_at,
                "entry_order": 1,
                "entry_id": payment.id,
                "sale_id": payment.sale_id,
                "reference": payment.receipt_number,
                "sale_reference": payment.sale.bill_number,
                "description": "Payment received",
                "note": payment.note,
                "debit": Decimal(0),
                "credit": payment.amount,
            }
        )
    statement.sort(
        key=lambda entry: (
            entry["timestamp"],
            entry["entry_order"],
            entry["entry_id"],
        )
    )
    balance = Decimal(0)
    for entry in statement:
        balance += entry["debit"] - entry["credit"]
        entry["balance"] = balance
    total_debit = sum((entry["debit"] for entry in statement), Decimal(0))
    total_credit = sum((entry["credit"] for entry in statement), Decimal(0))
    return render_template(
        "customer_detail.html",
        customer=customer,
        credit_sales=credit_sales,
        statement=statement,
        total_debit=total_debit,
        total_credit=total_credit,
        balance_due=balance,
    )


@app.route("/customers/<int:customer_id>/edit", methods=["GET", "POST"])
@login_required
def customer_edit(customer_id):
    customer = db.get_or_404(Customer, customer_id)
    if request.method == "POST":
        name = (request.form.get("name") or "").strip()
        if not name:
            flash("Customer name is required.", "error")
        else:
            customer.name = name[:160]
            customer.phone = (request.form.get("phone") or "").strip() or None
            customer.email = (request.form.get("email") or "").strip() or None
            customer.address = (request.form.get("address") or "").strip() or None
            customer.notes = (request.form.get("notes") or "").strip() or None
            db.session.commit()
            flash("Customer details updated.", "success")
            return redirect(url_for("customer_detail", customer_id=customer.id))
    return render_template("customer_form.html", customer=customer)


@app.route("/customers/<int:customer_id>/archive", methods=["POST"])
@login_required
def customer_archive(customer_id):
    customer = db.get_or_404(Customer, customer_id)
    if Sale.query.filter_by(customer_id=customer.id).first():
        customer.is_archived = True
        db.session.commit()
        flash("Customer archived. Their bill and credit history remains available.", "success")
    else:
        db.session.delete(customer)
        db.session.commit()
        flash("Unused customer removed.", "success")
    return redirect(url_for("customers"))


@app.route("/customers/<int:customer_id>/restore", methods=["POST"])
@login_required
def customer_restore(customer_id):
    customer = db.get_or_404(Customer, customer_id)
    customer.is_archived = False
    db.session.commit()
    flash("Customer restored to the active list.", "success")
    return redirect(url_for("customers"))


@app.route("/purchases")
@login_required
def purchases():
    status = request.args.get("status", "active")
    if status not in ("active", "archived"):
        status = "active"
    rows = Purchase.query.order_by(
        Purchase.purchase_date.desc(), Purchase.id.desc()
    ).filter_by(is_archived=status == "archived").all()
    return render_template("purchases.html", purchases=rows, status=status)


@app.route("/purchases/<int:purchase_id>")
@login_required
def purchase_detail(purchase_id):
    purchase = db.get_or_404(Purchase, purchase_id)
    return render_template("purchase_detail.html", purchase=purchase)


@app.route("/purchases/<int:purchase_id>/archive", methods=["POST"])
@login_required
def purchase_archive(purchase_id):
    purchase = db.get_or_404(Purchase, purchase_id)
    purchase.is_archived = True
    db.session.commit()
    flash(
        "Invoice archived from the active list. Its purchase and stock history remain unchanged.",
        "success",
    )
    return redirect(url_for("purchases"))


@app.route("/purchases/<int:purchase_id>/restore", methods=["POST"])
@login_required
def purchase_restore(purchase_id):
    purchase = db.get_or_404(Purchase, purchase_id)
    purchase.is_archived = False
    db.session.commit()
    flash("Invoice restored to the active purchase list.", "success")
    return redirect(url_for("purchases"))


@app.route("/purchases/new", methods=["GET", "POST"])
@login_required
def purchase_new():
    suppliers_list = Supplier.query.filter_by(is_archived=False).order_by(
        Supplier.name.asc()
    ).all()
    products_list = Product.query.filter_by(is_archived=False).order_by(
        Product.name.asc()
    ).all()
    if request.method == "POST":
        try:
            supplier_id = int(request.form.get("supplier_id", ""))
            supplier = db.session.get(Supplier, supplier_id)
            if supplier is None or supplier.is_archived:
                raise ValueError("Choose a valid supplier.")
            invoice_number = (request.form.get("invoice_number") or "").strip()
            if not invoice_number:
                raise ValueError("Supplier invoice number is required.")
            purchase_date = date.fromisoformat(request.form.get("purchase_date") or "")
            if Purchase.query.filter_by(
                supplier_id=supplier_id,
                invoice_number=invoice_number,
            ).first():
                raise ValueError("This invoice number is already recorded for that supplier.")

            product_ids = request.form.getlist("product_id")
            quantities = request.form.getlist("quantity")
            costs = request.form.getlist("cost_price")
            transports = request.form.getlist("transport_per_unit")
            overheads = request.form.getlist("overhead_per_unit")
            selling_prices = request.form.getlist("selling_price")
            row_lengths = {
                len(product_ids),
                len(quantities),
                len(costs),
                len(transports),
                len(overheads),
                len(selling_prices),
            }
            if len(row_lengths) != 1:
                raise ValueError("Purchase rows are incomplete. Review each invoice item.")
            row_count = len(product_ids)
            rows = []
            for index in range(row_count):
                if not product_ids[index].strip():
                    continue
                product_id = int(product_ids[index])
                product = db.session.get(Product, product_id)
                if product is None or product.is_archived:
                    raise ValueError("A purchase row has an unknown product.")
                quantity = parse_non_negative_int(quantities[index], "Quantity")
                if quantity < 1:
                    raise ValueError("Purchase quantities must be at least one.")
                cost = parse_money(costs[index], "Cost price")
                transport = parse_money(transports[index], "Transport per unit", 0)
                overhead = parse_money(overheads[index], "Overhead per unit", 0)
                selling = parse_money(selling_prices[index], "Selling price")
                rows.append((product, quantity, cost, transport, overhead, selling))
            if not rows:
                raise ValueError("Add at least one product to the purchase.")

            purchase = Purchase(
                supplier=supplier,
                invoice_number=invoice_number,
                purchase_date=purchase_date,
                notes=(request.form.get("notes") or "").strip() or None,
            )
            db.session.add(purchase)
            db.session.flush()
            for product, quantity, cost, transport, overhead, selling in rows:
                supplier_product = SupplierProduct.query.filter_by(
                    supplier_id=supplier.id,
                    product_id=product.id,
                ).first()
                if supplier_product is None:
                    db.session.add(
                        SupplierProduct(supplier=supplier, product=product)
                    )
                item = PurchaseItem(
                    purchase=purchase,
                    product=product,
                    quantity=quantity,
                    cost_price=cost,
                    transport_per_unit=transport,
                    overhead_per_unit=overhead,
                    selling_price=selling,
                )
                db.session.add(item)
                product.stock_quantity += quantity
                product.current_cost_price = cost
                product.current_transport = transport
                product.current_overhead = overhead
                product.selling_price = selling
                db.session.add(
                    StockMovement(
                        product=product,
                        quantity_change=quantity,
                        movement_type="purchase",
                        reference=invoice_number,
                        note=f"Received from {supplier.name}",
                    )
                )
            db.session.commit()
            flash("Purchase saved and stock updated.", "success")
            return redirect(url_for("purchases"))
        except (ValueError, InvalidOperation) as error:
            db.session.rollback()
            flash(str(error) or "Check purchase details and try again.", "error")
    return render_template(
        "purchase_form.html",
        suppliers=suppliers_list,
        products=products_list,
        today=date.today().isoformat(),
    )


@app.route("/sales")
@login_required
def sales():
    rows = Sale.query.order_by(Sale.sale_date.desc(), Sale.id.desc()).all()
    return render_template("sales.html", sales=rows)


@app.route("/sales/new", methods=["GET", "POST"])
@login_required
def sale_new():
    products_list = Product.query.filter_by(is_archived=False).order_by(
        Product.name.asc()
    ).all()
    customers_list = Customer.query.filter_by(is_archived=False).order_by(
        Customer.name.asc()
    ).all()
    product_search_data = [
        {
            "id": product.id,
            "name": product.name,
            "brand": product.brand or "",
            "barcode": product.barcode or "",
            "price": str(product.selling_price or 0),
            "stock": product.stock_quantity,
        }
        for product in products_list
    ]
    selected_customer_id = request.args.get("customer_id", type=int)
    initial_barcode = (request.args.get("barcode") or "").strip()[:32]
    if not any(customer.id == selected_customer_id for customer in customers_list):
        selected_customer_id = None
    if request.method == "POST":
        try:
            payment_type = request.form.get("payment_type", "")
            if payment_type not in ("cash", "credit"):
                raise ValueError("Choose cash or customer credit as the payment type.")

            customer_id_text = (request.form.get("customer_id") or "").strip()
            customer = None
            if customer_id_text:
                customer = db.session.get(Customer, int(customer_id_text))
                if customer is None or customer.is_archived:
                    raise ValueError("Choose an active customer.")
            if payment_type == "credit" and customer is None:
                raise ValueError("Choose a customer for a credit bill.")

            product_ids = request.form.getlist("product_id")
            quantities = request.form.getlist("quantity")
            if len(product_ids) != len(quantities):
                raise ValueError("Bill rows are incomplete. Review each item.")

            rows = []
            total_quantities = {}
            for product_id_text, quantity_text in zip(product_ids, quantities):
                if not product_id_text.strip():
                    continue
                product = db.session.get(Product, int(product_id_text))
                if product is None or product.is_archived:
                    raise ValueError("A bill row has an unknown or archived product.")
                quantity = parse_non_negative_int(quantity_text, "Quantity")
                if quantity < 1:
                    raise ValueError("Bill quantities must be at least one.")
                rows.append((product, quantity))
                total_quantities[product.id] = (
                    total_quantities.get(product.id, 0) + quantity
                )
            if not rows:
                raise ValueError("Add at least one product to the bill.")
            for product_id, quantity in total_quantities.items():
                product = db.session.get(Product, product_id)
                if product.stock_quantity < quantity:
                    raise ValueError(
                        f"Only {product.stock_quantity} unit(s) of {product.name} are in stock."
                    )

            sale = Sale(
                customer=customer,
                customer_name=customer.name if customer else None,
                payment_type=payment_type,
            )
            db.session.add(sale)
            db.session.flush()
            for product, quantity in rows:
                unit_price = Decimal(product.selling_price or 0)
                if unit_price <= 0:
                    raise ValueError(
                        f"Set a selling price above zero for {product.name} before billing."
                    )
                db.session.add(
                    SaleItem(
                        sale=sale,
                        product=product,
                        product_name=product.name,
                        quantity=quantity,
                        unit_price=unit_price,
                        unit_cost=product.landed_cost,
                    )
                )
                product.stock_quantity -= quantity
                db.session.add(
                    StockMovement(
                        product=product,
                        quantity_change=-quantity,
                        movement_type="sale",
                        reference=sale.bill_number,
                        note=f"Sold on bill {sale.bill_number}",
                    )
                )
            db.session.commit()
            flash(f"Bill {sale.bill_number} saved and stock updated.", "success")
            return redirect(url_for("sale_detail", sale_id=sale.id))
        except (ValueError, InvalidOperation) as error:
            db.session.rollback()
            flash(str(error) or "Check the bill details and try again.", "error")
    return render_template(
        "sale_form.html",
        products=products_list,
        product_search_data=product_search_data,
        has_stock=any(product.stock_quantity > 0 for product in products_list),
        customers=customers_list,
        selected_customer_id=selected_customer_id,
        initial_barcode=initial_barcode,
        today=date.today().isoformat(),
    )


@app.route("/sales/<int:sale_id>")
@login_required
def sale_detail(sale_id):
    sale = db.get_or_404(Sale, sale_id)
    return render_template("sale_detail.html", sale=sale)


@app.route("/sales/<int:sale_id>/payments", methods=["POST"])
@login_required
def sale_payment_add(sale_id):
    sale = db.get_or_404(Sale, sale_id)
    try:
        if sale.payment_type != "credit":
            raise ValueError("Only credit bills can have later repayments.")
        amount = parse_money(request.form.get("amount"), "Amount received")
        if amount <= 0:
            raise ValueError("Amount received must be greater than zero.")
        if amount > sale.balance_due:
            raise ValueError(
                f"Amount received cannot exceed the remaining balance of {money(sale.balance_due)}."
            )
        db.session.add(
            CreditPayment(
                sale=sale,
                amount=amount,
                note=(request.form.get("note") or "").strip() or None,
            )
        )
        db.session.commit()
        flash("Credit repayment recorded.", "success")
    except (ValueError, InvalidOperation) as error:
        db.session.rollback()
        flash(str(error) or "Check the repayment amount and try again.", "error")
    return redirect(url_for("sale_detail", sale_id=sale.id))


@app.route("/stock", methods=["GET", "POST"])
@login_required
def stock():
    if request.method == "POST":
        try:
            product_id = int(request.form.get("product_id", ""))
            product = db.session.get(Product, product_id)
            if product is None or product.is_archived:
                raise ValueError("Choose an active product.")
            quantity_change = int(request.form.get("quantity_change", ""))
            if quantity_change == 0:
                raise ValueError("Stock adjustment cannot be zero.")
            if product.stock_quantity + quantity_change < 0:
                raise ValueError("Stock cannot be adjusted below zero.")
            note = (request.form.get("note") or "").strip() or "Manual stock adjustment"
            product.stock_quantity += quantity_change
            db.session.add(
                StockMovement(
                    product=product,
                    quantity_change=quantity_change,
                    movement_type="adjustment",
                    note=note,
                )
            )
            db.session.commit()
            flash("Stock adjustment recorded.", "success")
            return redirect(url_for("stock"))
        except ValueError as error:
            db.session.rollback()
            flash(str(error), "error")
    products_list = Product.query.order_by(Product.name.asc()).all()
    active_products = [product for product in products_list if not product.is_archived]
    movements = StockMovement.query.order_by(
        StockMovement.created_at.desc()
    ).limit(50).all()
    return render_template(
        "stock.html",
        products=products_list,
        active_products=active_products,
        movements=movements,
    )


@app.route("/stock/movements/<int:movement_id>/reverse", methods=["POST"])
@login_required
def stock_movement_reverse(movement_id):
    movement = db.get_or_404(StockMovement, movement_id)
    if movement.movement_type == "sale":
        flash(
            "A sale movement is tied to a bill and cannot be reversed here. Use a stock adjustment to correct inventory.",
            "error",
        )
        return redirect(url_for("stock"))
    if movement.quantity_change == 0:
        flash("This movement has no quantity change to reverse.", "error")
        return redirect(url_for("stock"))
    if movement.reversed_by:
        flash("This stock movement has already been reversed.", "error")
        return redirect(url_for("stock"))

    product = movement.product
    reverse_quantity = -movement.quantity_change
    if product.stock_quantity + reverse_quantity < 0:
        flash(
            "This movement cannot be reversed because the product no longer has enough stock. Record a stock adjustment instead.",
            "error",
        )
        return redirect(url_for("stock"))

    product.stock_quantity += reverse_quantity
    db.session.add(
        StockMovement(
            product=product,
            quantity_change=reverse_quantity,
            movement_type="reversal",
            reference=f"Movement #{movement.id}",
            note=f"Reversal of movement #{movement.id}",
            reversal_of=movement,
        )
    )
    db.session.commit()
    flash(
        f"Stock movement #{movement.id} reversed. The original audit record remains.",
        "success",
    )
    return redirect(url_for("stock"))


@app.route("/reports")
@login_required
def reports():
    today = date.today()
    period_start = today - timedelta(days=6)
    products_list = Product.query.order_by(Product.name.asc()).all()
    costed_products = [
        product
        for product in products_list
        if product.landed_cost > 0 and Decimal(product.selling_price or 0) > 0
    ]
    most_profitable = sorted(
        costed_products,
        key=lambda product: (product.unit_profit, product.margin_percent),
        reverse=True,
    )[:10]
    highest_margin = sorted(
        costed_products,
        key=lambda product: (product.margin_percent, product.unit_profit),
        reverse=True,
    )[:10]
    inventory_value = sum(
        (product.landed_cost * product.stock_quantity for product in products_list),
        Decimal(0),
    )
    expected_profit = sum(
        (product.unit_profit * product.stock_quantity for product in products_list),
        Decimal(0),
    )
    supplier_totals = []
    suppliers_list = Supplier.query.order_by(Supplier.name.asc()).all()
    for supplier in suppliers_list:
        supplier_purchases = list(supplier.purchases)
        total_landed_cost = sum(
            (purchase.total_cost for purchase in supplier_purchases),
            Decimal(0),
        )
        supplier_totals.append(
            (supplier, len(supplier_purchases), total_landed_cost)
        )
    period_sales = Sale.query.filter(
        Sale.sale_date >= period_start,
        Sale.sale_date <= today,
    ).order_by(Sale.sale_date.asc(), Sale.id.asc()).all()
    daily_totals = {period_start + timedelta(days=offset): Decimal(0) for offset in range(7)}
    for sale in period_sales:
        daily_totals[sale.sale_date] += sale.total
    largest_day = max(daily_totals.values(), default=Decimal(0))
    daily_sales_chart = [
        {
            "label": day.strftime("%a %d"),
            "amount": amount,
            "width": float(amount * 100 / largest_day) if largest_day else 0,
        }
        for day, amount in daily_totals.items()
    ]
    cash_sales = [sale for sale in period_sales if sale.payment_type == "cash"]
    credit_sales = [sale for sale in period_sales if sale.payment_type == "credit"]
    cash_total = sum((sale.total for sale in cash_sales), Decimal(0))
    credit_total = sum((sale.total for sale in credit_sales), Decimal(0))
    sales_total = cash_total + credit_total
    payment_mix = [
        {
            "label": "Cash",
            "amount": cash_total,
            "count": len(cash_sales),
            "width": float(cash_total * 100 / sales_total) if sales_total else 0,
        },
        {
            "label": "Customer credit",
            "amount": credit_total,
            "count": len(credit_sales),
            "width": float(credit_total * 100 / sales_total) if sales_total else 0,
        },
    ]
    product_sales = {}
    period_sales_profit = Decimal(0)
    for sale in period_sales:
        for item in sale.items:
            data = product_sales.setdefault(
                item.product_id,
                {
                    "product": item.product,
                    "quantity": 0,
                    "amount": Decimal(0),
                    "profit": Decimal(0),
                },
            )
            data["quantity"] += item.quantity
            data["amount"] += item.line_total
            data["profit"] += item.line_profit
            period_sales_profit += item.line_profit
    best_selling = sorted(
        product_sales.values(),
        key=lambda item: (item["quantity"], item["amount"]),
        reverse=True,
    )[:5]
    largest_quantity = max(
        (item["quantity"] for item in best_selling),
        default=0,
    )
    for item in best_selling:
        item["width"] = (
            item["quantity"] * 100 / largest_quantity if largest_quantity else 0
        )
    open_credit_sales = Sale.query.filter_by(payment_type="credit").all()
    outstanding_credit = sum(
        (sale.balance_due for sale in open_credit_sales),
        Decimal(0),
    )
    supplier_product_map = [
        (supplier, supplier.product_links)
        for supplier in suppliers_list
    ]
    return render_template(
        "reports.html",
        products=products_list,
        most_profitable=most_profitable,
        highest_margin=highest_margin,
        inventory_value=inventory_value,
        expected_profit=expected_profit,
        supplier_totals=supplier_totals,
        daily_sales_chart=daily_sales_chart,
        period_start=period_start,
        period_end=today,
        period_sale_count=len(period_sales),
        sales_total=sales_total,
        period_sales_profit=period_sales_profit,
        cash_total=cash_total,
        credit_total=credit_total,
        payment_mix=payment_mix,
        best_selling=best_selling,
        outstanding_credit=outstanding_credit,
        supplier_product_map=supplier_product_map,
    )


@app.cli.command("init-db")
def init_db():
    """Create or safely update the retail database and import scanned barcodes."""
    initialize_database()
    imported = import_scanned_products()
    click.echo(f"Retail database ready. Imported {imported} barcode record(s).")


if __name__ == "__main__":
    with app.app_context():
        initialize_database()
        imported_count = import_scanned_products()
        if imported_count:
            print(f"Imported {imported_count} barcode record(s) from products.json.")
    app.run(host="127.0.0.1", port=5000, debug=False)
