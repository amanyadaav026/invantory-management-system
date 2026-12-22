from flask import Flask, render_template, request, redirect, url_for, flash, Response, g, jsonify, session, send_file
from flask_wtf.csrf import CSRFProtect
from dotenv import load_dotenv
from werkzeug.security import generate_password_hash, check_password_hash
from functools import wraps
from datetime import datetime, timedelta
import sqlite3
import csv
import io
import os
import logging
from logging.handlers import RotatingFileHandler
import math
import time
import tempfile
import re
import barcode
from barcode.writer import ImageWriter
import qrcode

load_dotenv()

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
LOG_FILE = os.path.join(BASE_DIR, "stocktrack.log")

file_handler = RotatingFileHandler(
    LOG_FILE,
    maxBytes=5 * 1024 * 1024,
    backupCount=5
)

file_handler.setFormatter(
    logging.Formatter(
        "%(asctime)s - %(levelname)s - %(message)s"
    )
)

logging.basicConfig(
    level=logging.ERROR,
    handlers=[file_handler]
)

app = Flask(__name__)

# Database and backup locations
DATABASE_PATH = os.getenv(
    "DATABASE_PATH",
    os.path.join(BASE_DIR, "inventory.db")
)
BACKUP_DIR = os.getenv(
    "BACKUP_DIR",
    os.path.join(BASE_DIR, "backups")
)

# Login brute-force protection settings
MAX_LOGIN_ATTEMPTS = 5
LOGIN_LOCKOUT_SECONDS = 15 * 60

# Maximum number of CSV data rows allowed
MAX_CSV_ROWS = 1000

# Database backup retention settings
MAX_BACKUPS = 10
BACKUP_FILENAME_PATTERN = re.compile(
    r"^stocktrack_\d{8}_\d{6}_\d{6}\.db$"
)

app.secret_key = os.getenv("SECRET_KEY")

csrf = CSRFProtect(app)

if not app.secret_key:
    raise RuntimeError("SECRET_KEY is missing. Please configure it in the .env file.")

app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"

# Enable secure session cookies in production (HTTPS only)
app.config["SESSION_COOKIE_SECURE"] = (
    os.getenv("APP_ENV", "development").lower() == "production"
)

# Maximum request upload size: 5 MB
app.config["MAX_CONTENT_LENGTH"] = 5 * 1024 * 1024

@app.after_request
def add_security_headers(response):
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; "
        "script-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net; "
        "style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data:; "
        "font-src 'self'; "
        "object-src 'none'; "
        "base-uri 'self'; "
        "frame-ancestors 'none'; "
        "form-action 'self'"
    )

    return response

def get_db():
    if "db" not in g:
        try:
            os.makedirs(
                os.path.dirname(os.path.abspath(DATABASE_PATH)),
                exist_ok=True
            )

            db = sqlite3.connect(
                DATABASE_PATH,
                timeout=10
            )
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys = ON")
            db.execute("PRAGMA busy_timeout = 10000")
            g.db = db

        except sqlite3.Error:
            logging.exception("Database connection failed.")
            raise

    return g.db

@app.teardown_appcontext
def close_db(error=None):
    db = g.pop("db", None)

    if db is not None:
        db.close()

def init_db():
    try:
        conn = get_db()

        conn.execute("""
            CREATE TABLE IF NOT EXISTS products (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                category TEXT NOT NULL,
                quantity INTEGER NOT NULL,
                price REAL NOT NULL
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT NOT NULL UNIQUE,
                password_hash TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """)
        # Add role column to existing users table
        user_columns = {
            row["name"]
            for row in conn.execute(
                "PRAGMA table_info(users)"
            ).fetchall()
        }

        if "role" not in user_columns:
            conn.execute("""
                ALTER TABLE users
                ADD COLUMN role TEXT NOT NULL DEFAULT 'staff'
                CHECK (role IN ('admin', 'staff'))
            """)
            conn.execute(
                "UPDATE users SET role = 'admin' WHERE username = ?",
                ("admin",)
            )
        # Add active status column to existing users table
        user_columns = {
            row["name"]
            for row in conn.execute(
                "PRAGMA table_info(users)"
            ).fetchall()
        }

        if "is_active" not in user_columns:
            conn.execute("""
                ALTER TABLE users
                ADD COLUMN is_active INTEGER NOT NULL DEFAULT 1
                CHECK (is_active IN (0, 1))
            """)

        # Add session version column to invalidate old sessions
        user_columns = {
            row["name"]
            for row in conn.execute(
                "PRAGMA table_info(users)"
            ).fetchall()
        }

        if "session_version" not in user_columns:
            conn.execute("""
                ALTER TABLE users
                ADD COLUMN session_version INTEGER NOT NULL DEFAULT 0
            """)

        # Add SKU column if it does not exist
        product_columns = {
            row["name"]
            for row in conn.execute(
                "PRAGMA table_info(products)"
            ).fetchall()
        }

        if "sku" not in product_columns:
            conn.execute(
                "ALTER TABLE products ADD COLUMN sku TEXT"
            )

        # Add reorder level column if it does not exist
        if "reorder_level" not in product_columns:
            conn.execute("""
                ALTER TABLE products
                ADD COLUMN reorder_level INTEGER NOT NULL DEFAULT 5
                CHECK (reorder_level >= 0)
            """)

        # Generate SKU for existing products
        conn.execute("""
            UPDATE products
            SET sku = 'ST-' || printf('%04d', id)
            WHERE sku IS NULL OR sku = ''
        """)

        # Prevent duplicate SKUs
        conn.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS idx_products_sku
            ON products(sku)
        """)

        conn.execute("""
            CREATE TABLE IF NOT EXISTS stock_movements (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                product_id INTEGER,
                original_product_id INTEGER NOT NULL,
                product_name TEXT NOT NULL,
                action TEXT NOT NULL,
                quantity_change INTEGER NOT NULL,
                previous_quantity INTEGER NOT NULL,
                new_quantity INTEGER NOT NULL,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (product_id) REFERENCES products(id)
                ON DELETE SET NULL
            )
        """)

        columns = {
            row["name"]
            for row in conn.execute(
                "PRAGMA table_info(stock_movements)"
            ).fetchall()
        }

        if "original_product_id" not in columns:
            conn.execute("BEGIN IMMEDIATE")

            conn.execute("""
                CREATE TABLE stock_movements_new (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    product_id INTEGER,
                    original_product_id INTEGER NOT NULL,
                    product_name TEXT NOT NULL,
                    action TEXT NOT NULL,
                    quantity_change INTEGER NOT NULL,
                    previous_quantity INTEGER NOT NULL,
                    new_quantity INTEGER NOT NULL,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    FOREIGN KEY (product_id) REFERENCES products(id)
                    ON DELETE SET NULL
                )
            """)

            conn.execute("""
                INSERT INTO stock_movements_new (
                    id, product_id, original_product_id, product_name,
                    action, quantity_change, previous_quantity,
                    new_quantity, created_at
                )
                SELECT
                    sm.id,
                    CASE WHEN p.id IS NOT NULL THEN sm.product_id ELSE NULL END,
                    sm.product_id,
                    sm.product_name,
                    sm.action,
                    sm.quantity_change,
                    sm.previous_quantity,
                    sm.new_quantity,
                    sm.created_at
                FROM stock_movements sm
                LEFT JOIN products p ON p.id = sm.product_id
            """)

            conn.execute("DROP TABLE stock_movements")

            conn.execute("""
                ALTER TABLE stock_movements_new
                RENAME TO stock_movements
            """)

        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_products_name_category
            ON products(LOWER(name), LOWER(category))
        """)

        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_stock_movements_product_id
            ON stock_movements(product_id, id DESC)
        """)

        # Create login attempts table
        conn.execute("""
            CREATE TABLE IF NOT EXISTS login_attempts (
                username TEXT NOT NULL,
                ip_address TEXT NOT NULL,
                failed_attempts INTEGER NOT NULL DEFAULT 0,
                locked_until INTEGER,
                PRIMARY KEY (username, ip_address)
            )
        """)

        # Create activity logs table
        conn.execute("""
            CREATE TABLE IF NOT EXISTS activity_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER,
                username TEXT NOT NULL,
                action TEXT NOT NULL,
                details TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (user_id) REFERENCES users(id)
                ON DELETE SET NULL
            )
        """)

        # Optimize activity log queries
        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_activity_logs_created_at
            ON activity_logs(created_at DESC, id DESC)
        """)

        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_activity_logs_user_id
            ON activity_logs(user_id)
        """)

        # Create suppliers table
        conn.execute("""
            CREATE TABLE IF NOT EXISTS suppliers (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                contact_person TEXT,
                phone TEXT,
                email TEXT,
                address TEXT,
                gst_number TEXT,
                notes TEXT,
                is_active INTEGER NOT NULL DEFAULT 1
                    CHECK (is_active IN (0, 1)),
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """)

        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_suppliers_name
            ON suppliers(name)
        """)

        # Create customers table
        conn.execute("""
            CREATE TABLE IF NOT EXISTS customers (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                contact_person TEXT,
                phone TEXT,
                email TEXT,
                address TEXT,
                gst_number TEXT,
                notes TEXT,
                is_active INTEGER NOT NULL DEFAULT 1
                    CHECK (is_active IN (0, 1)),
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """)

        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_customers_name
            ON customers(name)
        """)

        # Create purchase orders table
        conn.execute("""
            CREATE TABLE IF NOT EXISTS purchase_orders (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                po_number TEXT UNIQUE,
                supplier_id INTEGER NOT NULL,
                status TEXT NOT NULL DEFAULT 'Draft'
                    CHECK (
                        status IN (
                            'Draft',
                            'Ordered',
                            'Partially Received',
                            'Received',
                            'Cancelled'
                        )
                    ),
                order_date TEXT NOT NULL DEFAULT CURRENT_DATE,
                expected_date TEXT,
                notes TEXT,
                subtotal REAL NOT NULL DEFAULT 0
                    CHECK (subtotal >= 0),
                total REAL NOT NULL DEFAULT 0
                    CHECK (total >= 0),
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (supplier_id)
                    REFERENCES suppliers(id) ON DELETE RESTRICT
            )
        """)

        # Create purchase order items table
        conn.execute("""
            CREATE TABLE IF NOT EXISTS purchase_order_items (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                purchase_order_id INTEGER NOT NULL,
                product_id INTEGER,
                product_name TEXT NOT NULL,
                quantity INTEGER NOT NULL
                    CHECK (quantity > 0),
                received_quantity INTEGER NOT NULL DEFAULT 0
                    CHECK (
                        received_quantity >= 0
                        AND received_quantity <= quantity
                    ),
                unit_price REAL NOT NULL
                    CHECK (unit_price >= 0),
                line_total REAL NOT NULL
                    CHECK (line_total >= 0),
                FOREIGN KEY (purchase_order_id)
                    REFERENCES purchase_orders(id) ON DELETE CASCADE,
                FOREIGN KEY (product_id)
                    REFERENCES products(id) ON DELETE SET NULL
            )
        """)

        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_purchase_orders_supplier
            ON purchase_orders(supplier_id)
        """)

        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_purchase_orders_status
            ON purchase_orders(status)
        """)

        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_purchase_order_items_order
            ON purchase_order_items(purchase_order_id)
        """)

                # Create sales invoices table
        conn.execute("""
            CREATE TABLE IF NOT EXISTS sales_invoices (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                invoice_number TEXT UNIQUE,
                customer_id INTEGER NOT NULL,
                status TEXT NOT NULL DEFAULT 'Completed'
                    CHECK (
                        status IN ('Completed', 'Cancelled')
                    ),
                invoice_date TEXT NOT NULL DEFAULT CURRENT_DATE,
                notes TEXT,
                subtotal REAL NOT NULL DEFAULT 0
                    CHECK (subtotal >= 0),
                total REAL NOT NULL DEFAULT 0
                    CHECK (total >= 0),
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (customer_id)
                    REFERENCES customers(id) ON DELETE RESTRICT
            )
        """)

        # Create sales invoice items table
        conn.execute("""
            CREATE TABLE IF NOT EXISTS sales_invoice_items (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                invoice_id INTEGER NOT NULL,
                product_id INTEGER,
                product_name TEXT NOT NULL,
                quantity INTEGER NOT NULL
                    CHECK (quantity > 0),
                unit_price REAL NOT NULL
                    CHECK (unit_price >= 0),
                line_total REAL NOT NULL
                    CHECK (line_total >= 0),
                FOREIGN KEY (invoice_id)
                    REFERENCES sales_invoices(id) ON DELETE CASCADE,
                FOREIGN KEY (product_id)
                    REFERENCES products(id) ON DELETE SET NULL
            )
        """)

        # Create sales returns table
        conn.execute("""
            CREATE TABLE IF NOT EXISTS sales_returns (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                return_number TEXT UNIQUE NOT NULL,
                invoice_id INTEGER NOT NULL,
                reason TEXT NOT NULL,
                return_date TEXT NOT NULL,
                total_refund REAL NOT NULL DEFAULT 0,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (invoice_id)
                    REFERENCES sales_invoices(id)
            )
        """)

        # Create sales return items table
        conn.execute("""
            CREATE TABLE IF NOT EXISTS sales_return_items (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                return_id INTEGER NOT NULL,
                invoice_item_id INTEGER NOT NULL,
                product_id INTEGER,
                product_name TEXT NOT NULL,
                quantity INTEGER NOT NULL CHECK (quantity > 0),
                unit_price REAL NOT NULL CHECK (unit_price >= 0),
                refund_amount REAL NOT NULL CHECK (refund_amount >= 0),
                FOREIGN KEY (return_id)
                    REFERENCES sales_returns(id) ON DELETE CASCADE,
                FOREIGN KEY (invoice_item_id)
                    REFERENCES sales_invoice_items(id),
                FOREIGN KEY (product_id)
                    REFERENCES products(id) ON DELETE SET NULL
            )
        """)

        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_sales_invoices_customer
            ON sales_invoices(customer_id)
        """)

        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_sales_invoices_date
            ON sales_invoices(invoice_date DESC)
        """)

        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_sales_invoice_items_invoice
            ON sales_invoice_items(invoice_id)
        """)

        # Create product batches table
        conn.execute("""
            CREATE TABLE IF NOT EXISTS product_batches (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                product_id INTEGER NOT NULL,
                batch_number TEXT NOT NULL,
                manufacturing_date TEXT,
                expiry_date TEXT NOT NULL,
                quantity INTEGER NOT NULL DEFAULT 0
                    CHECK (quantity >= 0),
                received_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (product_id)
                    REFERENCES products(id) ON DELETE RESTRICT,
                UNIQUE (product_id, batch_number)
            )
        """)

        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_product_batches_product
            ON product_batches(product_id)
        """)

        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_product_batches_expiry
            ON product_batches(expiry_date)
        """)

        # Track batches allocated to sales invoice items
        conn.execute("""
            CREATE TABLE IF NOT EXISTS sales_invoice_batch_items (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                invoice_item_id INTEGER NOT NULL,
                batch_id INTEGER NOT NULL,
                quantity INTEGER NOT NULL
                    CHECK (quantity > 0),
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (invoice_item_id)
                    REFERENCES sales_invoice_items(id) ON DELETE CASCADE,
                FOREIGN KEY (batch_id)
                    REFERENCES product_batches(id) ON DELETE RESTRICT,
                UNIQUE (invoice_item_id, batch_id)
            )
        """)

        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_invoice_batch_invoice_item
            ON sales_invoice_batch_items(invoice_item_id)
        """)

        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_invoice_batch_batch
            ON sales_invoice_batch_items(batch_id)
        """)

        # Track batches restored through sales returns
        conn.execute("""
            CREATE TABLE IF NOT EXISTS sales_return_batch_items (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                return_item_id INTEGER NOT NULL,
                batch_id INTEGER NOT NULL,
                quantity INTEGER NOT NULL
                    CHECK (quantity > 0),
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (return_item_id)
                    REFERENCES sales_return_items(id) ON DELETE CASCADE,
                FOREIGN KEY (batch_id)
                    REFERENCES product_batches(id) ON DELETE RESTRICT,
                UNIQUE (return_item_id, batch_id)
            )
        """)

        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_return_batch_return_item
            ON sales_return_batch_items(return_item_id)
        """)

        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_return_batch_batch
            ON sales_return_batch_items(batch_id)
        """)

        conn.commit()

    except sqlite3.Error:
        if "conn" in locals():
            conn.rollback()

        logging.exception("Database initialization failed.")
        raise

with app.app_context():
    init_db()

def create_user(username, password):
    conn = get_db()

    password_hash = generate_password_hash(
        password,
        method="pbkdf2:sha256"
    )

    try:
        conn.execute(
            """
            INSERT INTO users (username, password_hash)
            VALUES (?, ?)
            """,
            (username, password_hash)
        )

        conn.commit()
        return True

    except sqlite3.IntegrityError:
        conn.rollback()
        return False

def bootstrap_admin():
    username = os.getenv("STOCKTRACK_ADMIN_USERNAME")
    password = os.getenv("STOCKTRACK_ADMIN_PASSWORD")

    if not username and not password:
        return

    if not username or not password:
        raise RuntimeError(
            "Both STOCKTRACK_ADMIN_USERNAME and "
            "STOCKTRACK_ADMIN_PASSWORD must be configured."
        )

    conn = get_db()

    existing = conn.execute(
        "SELECT role, is_active FROM users WHERE username = ?",
        (username,)
    ).fetchone()

    if existing:
        if existing["role"] != "admin" or not existing["is_active"]:
            raise RuntimeError(
                "Bootstrap username already exists but is not "
                "an active admin. Choose another username."
            )
        return

    password_hash = generate_password_hash(
        password,
        method="pbkdf2:sha256"
    )

    try:
        conn.execute(
            """
            INSERT INTO users
                (username, password_hash, role, is_active)
            VALUES (?, ?, 'admin', 1)
            """,
            (username, password_hash)
        )
        conn.commit()

        logging.info("Initial admin account created successfully.")

    except sqlite3.Error:
        conn.rollback()
        raise

with app.app_context():
    bootstrap_admin()

def get_client_ip():
    return request.remote_addr or "unknown"

def is_login_locked(conn, username, ip_address):
    attempt = conn.execute(
        """
        SELECT locked_until
        FROM login_attempts
        WHERE username = ? AND ip_address = ?
        """,
        (username, ip_address)
    ).fetchone()

    if not attempt or not attempt["locked_until"]:
        return False

    if int(time.time()) >= attempt["locked_until"]:
        conn.execute(
            """
            DELETE FROM login_attempts
            WHERE username = ? AND ip_address = ?
            """,
            (username, ip_address)
        )
        conn.commit()
        return False

    return True


def record_failed_login(conn, username, ip_address):
    now = int(time.time())

    conn.execute(
        """
        INSERT INTO login_attempts (
            username, ip_address, failed_attempts, locked_until
        )
        VALUES (?, ?, 1, NULL)
        ON CONFLICT(username, ip_address)
        DO UPDATE SET
            failed_attempts = failed_attempts + 1,
            locked_until = CASE
                WHEN failed_attempts + 1 >= ?
                THEN ?
                ELSE NULL
            END
        """,
        (
            username,
            ip_address,
            MAX_LOGIN_ATTEMPTS,
            now + LOGIN_LOCKOUT_SECONDS
        )
    )
    conn.commit()

def login_required(view):
    @wraps(view)
    def wrapped_view(*args, **kwargs):
        if "user_id" not in session:
            flash("Please login to access this page.", "error")
            return redirect(url_for("login"))

        conn = get_db()

        user = conn.execute(
            "SELECT is_active, session_version FROM users WHERE id = ?",
            (session["user_id"],)
        ).fetchone()

        # Invalidate sessions created before a password change
        if (
            not user
            or session.get("session_version") != user["session_version"]
        ):
            session.clear()
            flash("Your session has expired. Please login again.", "error")
            return redirect(url_for("login"))

        if not user or not user["is_active"]:
            session.clear()
            flash(
                "Your account is inactive. Please contact an administrator.",
                "error"
            )
            return redirect(url_for("login"))

        return view(*args, **kwargs)

    return wrapped_view

def admin_required(view):
    @wraps(view)
    @login_required
    def wrapped_view(*args, **kwargs):
        conn = get_db()

        user = conn.execute(
            "SELECT role FROM users WHERE id = ?",
            (session["user_id"],)
        ).fetchone()

        if not user or user["role"] != "admin":
            flash("You do not have permission to access this page.", "error")
            return redirect(url_for("home"))

        return view(*args, **kwargs)

    return wrapped_view

@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        ip_address = get_client_ip()

        conn = get_db()

        # Check whether this username and IP are locked
        if is_login_locked(conn, username, ip_address):
            flash("Invalid username or password.", "error")
            return render_template("login.html")

        user = conn.execute(
            "SELECT * FROM users WHERE username = ?",
            (username,)
        ).fetchone()

        # Validate credentials
        if user and check_password_hash(user["password_hash"], password):

            # Reject inactive accounts
            if not user["is_active"]:
                flash(
                    "Your account is inactive. Please contact an administrator.",
                    "error"
                )
                return render_template("login.html")

            # Reset failed attempts after successful login
            conn.execute(
                """
                DELETE FROM login_attempts
                WHERE username = ? AND ip_address = ?
                """,
                (username, ip_address)
            )
            conn.commit()

            session.clear()
            session["user_id"] = user["id"]
            session["username"] = user["username"]
            session["role"] = user["role"]
            session["session_version"] = user["session_version"]

            flash("Login successful!", "success")
            return redirect(url_for("home"))

        # Record failed login attempt
        record_failed_login(conn, username, ip_address)

        flash("Invalid username or password.", "error")

    return render_template("login.html")

@app.route("/logout", methods=["POST"])
@login_required
def logout():
    session.clear()
    flash("You have been logged out.", "success")
    return redirect(url_for("login"))

@app.route("/account-settings", methods=["GET", "POST"])
@login_required
def account_settings():
    if request.method == "POST":
        action = request.form.get("action")

        conn = get_db()

        # Update Username
        if action == "update_username":
            new_username = request.form.get("username", "").strip()

            if not new_username:
                flash("Username cannot be empty.", "error")

            elif len(new_username) < 3 or len(new_username) > 30:
                flash("Username must be between 3 and 30 characters.", "error")

            else:
                existing_user = conn.execute(
                    "SELECT id FROM users WHERE username = ? AND id != ?",
                    (new_username, session["user_id"])
                ).fetchone()

                if existing_user:
                    flash("This username is already taken.", "error")

                else:
                    try:
                        conn.execute(
                            "UPDATE users SET username = ? WHERE id = ?",
                            (new_username, session["user_id"])
                        )
                        conn.commit()

                        session["username"] = new_username

                        flash("Username updated successfully!", "success")

                    except sqlite3.IntegrityError:
                        conn.rollback()
                        flash("This username is already taken.", "error")

            return redirect(url_for("account_settings"))

        # Change Password
        elif action == "change_password":
            current_password = request.form.get("current_password", "")
            new_password = request.form.get("new_password", "")
            confirm_password = request.form.get("confirm_password", "")

            user = conn.execute(
                "SELECT * FROM users WHERE id = ?",
                (session["user_id"],)
            ).fetchone()

            if not user or not check_password_hash(
                user["password_hash"], current_password
            ):
                flash("Current password is incorrect.", "error")

            elif len(new_password) < 8:
                flash("New password must be at least 8 characters long.", "error")

            elif new_password != confirm_password:
                flash("New passwords do not match.", "error")

            elif current_password == new_password:
                flash("New password must be different from current password.", "error")

            else:
                password_hash = generate_password_hash(
                    new_password,
                    method="pbkdf2:sha256"
                )

                conn.execute(
                    """
                    UPDATE users
                    SET password_hash = ?,
                        session_version = session_version + 1
                    WHERE id = ?
                    """,
                    (password_hash, session["user_id"])
                )
                conn.commit()

                session.clear()

                flash(
                    "Password changed successfully. Please login again.",
                    "success"
                )
                return redirect(url_for("login"))

    return render_template("account_settings.html")

@app.route("/user-management", methods=["GET", "POST"])
@admin_required
def user_management():
    conn = get_db()

    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")

        if not username:
            flash("Username cannot be empty.", "error")

        elif len(username) < 3 or len(username) > 30:
            flash("Username must be between 3 and 30 characters.", "error")

        elif len(password) < 8:
            flash("Password must be at least 8 characters long.", "error")

        else:
            if create_user(username, password):
                flash("Staff account created successfully!", "success")
            else:
                flash("This username is already taken.", "error")

        return redirect(url_for("user_management"))

    users = conn.execute("""
        SELECT id, username, role, is_active, created_at
        FROM users
        ORDER BY
            CASE role WHEN 'admin' THEN 0 ELSE 1 END,
            username COLLATE NOCASE
    """).fetchall()

    return render_template(
        "user_management.html",
        users=users
    )

@app.route("/suppliers", methods=["GET", "POST"])
@admin_required
def supplier_management():
    conn = get_db()

    if request.method == "POST":
        name = request.form.get("name", "").strip()
        contact_person = request.form.get("contact_person", "").strip()
        phone = request.form.get("phone", "").strip()
        email = request.form.get("email", "").strip()
        address = request.form.get("address", "").strip()
        gst_number = request.form.get("gst_number", "").strip().upper()
        notes = request.form.get("notes", "").strip()

        if not name or len(name) > 100:
            flash("Supplier name is required and must not exceed 100 characters.", "error")

        elif len(contact_person) > 100:
            flash("Contact person name is too long.", "error")

        elif len(phone) > 20:
            flash("Phone number must not exceed 20 characters.", "error")

        elif len(email) > 120:
            flash("Email must not exceed 120 characters.", "error")

        elif len(address) > 500:
            flash("Address must not exceed 500 characters.", "error")

        elif len(gst_number) > 20:
            flash("GST number must not exceed 20 characters.", "error")

        elif len(notes) > 1000:
            flash("Notes must not exceed 1000 characters.", "error")

        else:
            try:
                conn.execute(
                    """
                    INSERT INTO suppliers (
                        name, contact_person, phone, email,
                        address, gst_number, notes
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        name, contact_person, phone, email,
                        address, gst_number, notes
                    )
                )

                log_activity(
                    conn,
                    "Supplier Created",
                    f"Created supplier: {name}"
                )
                conn.commit()
                flash("Supplier created successfully.", "success")

            except sqlite3.Error:
                conn.rollback()
                app.logger.exception("Supplier creation failed.")
                flash("Unable to create supplier. Please try again.", "error")

        return redirect(url_for("supplier_management"))

    search = request.args.get("search", "").strip()[:100]

    suppliers = conn.execute(
        """
        SELECT *
        FROM suppliers
        WHERE name LIKE ?
           OR contact_person LIKE ?
           OR phone LIKE ?
           OR gst_number LIKE ?
        ORDER BY is_active DESC, name COLLATE NOCASE
        """,
        tuple([f"%{search}%"] * 4)
    ).fetchall()

    return render_template(
        "suppliers.html",
        suppliers=suppliers,
        search=search
    )

@app.route("/suppliers/edit/<int:supplier_id>", methods=["POST"])
@admin_required
def edit_supplier(supplier_id):
    conn = get_db()

    name = request.form.get("name", "").strip()
    contact_person = request.form.get("contact_person", "").strip()
    phone = request.form.get("phone", "").strip()
    email = request.form.get("email", "").strip()
    address = request.form.get("address", "").strip()
    gst_number = request.form.get("gst_number", "").strip().upper()
    notes = request.form.get("notes", "").strip()

    if (
        not name
        or len(name) > 100
        or len(contact_person) > 100
        or len(phone) > 20
        or len(email) > 120
        or len(address) > 500
        or len(gst_number) > 20
        or len(notes) > 1000
    ):
        flash("Invalid supplier details. Please check the fields.", "error")
        return redirect(url_for("supplier_management"))

    try:
        supplier = conn.execute(
            "SELECT id FROM suppliers WHERE id = ?",
            (supplier_id,)
        ).fetchone()

        if supplier is None:
            flash("Supplier not found.", "error")
            return redirect(url_for("supplier_management"))

        conn.execute(
            """
            UPDATE suppliers
            SET name = ?,
                contact_person = ?,
                phone = ?,
                email = ?,
                address = ?,
                gst_number = ?,
                notes = ?,
                updated_at = CURRENT_TIMESTAMP
            WHERE id = ?
            """,
            (
                name, contact_person, phone, email,
                address, gst_number, notes, supplier_id
            )
        )

        log_activity(
            conn,
            "Supplier Updated",
            f"Updated supplier: {name}"
        )
        conn.commit()
        flash("Supplier updated successfully.", "success")

    except sqlite3.Error:
        conn.rollback()
        app.logger.exception("Supplier update failed.")
        flash("Unable to update supplier.", "error")

    return redirect(url_for("supplier_management"))

@app.route("/suppliers/toggle/<int:supplier_id>", methods=["POST"])
@admin_required
def toggle_supplier_status(supplier_id):
    conn = get_db()

    try:
        supplier = conn.execute(
            "SELECT name, is_active FROM suppliers WHERE id = ?",
            (supplier_id,)
        ).fetchone()

        if supplier is None:
            flash("Supplier not found.", "error")
            return redirect(url_for("supplier_management"))

        new_status = 0 if supplier["is_active"] else 1

        conn.execute(
            """
            UPDATE suppliers
            SET is_active = ?,
                updated_at = CURRENT_TIMESTAMP
            WHERE id = ?
            """,
            (new_status, supplier_id)
        )

        action = "Supplier Activated" if new_status else "Supplier Deactivated"

        log_activity(
            conn,
            action,
            f"{action}: {supplier['name']}"
        )

        conn.commit()
        flash(
            "Supplier activated successfully."
            if new_status
            else "Supplier deactivated successfully.",
            "success"
        )

    except sqlite3.Error:
        conn.rollback()
        app.logger.exception("Supplier status update failed.")
        flash("Unable to update supplier status.", "error")

    return redirect(url_for("supplier_management"))

@app.route("/customers", methods=["GET", "POST"])
@admin_required
def customer_management():
    conn = get_db()

    if request.method == "POST":
        name = request.form.get("name", "").strip()
        contact_person = request.form.get("contact_person", "").strip()
        phone = request.form.get("phone", "").strip()
        email = request.form.get("email", "").strip()
        address = request.form.get("address", "").strip()
        gst_number = request.form.get("gst_number", "").strip().upper()
        notes = request.form.get("notes", "").strip()

        if not name or len(name) > 100:
            flash(
                "Customer name is required and must not exceed 100 characters.",
                "error"
            )

        elif len(contact_person) > 100:
            flash("Contact person name is too long.", "error")

        elif len(phone) > 20:
            flash("Phone number must not exceed 20 characters.", "error")

        elif len(email) > 120:
            flash("Email must not exceed 120 characters.", "error")

        elif len(address) > 500:
            flash("Address must not exceed 500 characters.", "error")

        elif len(gst_number) > 20:
            flash("GST number must not exceed 20 characters.", "error")

        elif len(notes) > 1000:
            flash("Notes must not exceed 1000 characters.", "error")

        else:
            try:
                conn.execute(
                    """
                    INSERT INTO customers (
                        name, contact_person, phone, email,
                        address, gst_number, notes
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        name, contact_person, phone, email,
                        address, gst_number, notes
                    )
                )

                log_activity(
                    conn,
                    "Customer Created",
                    f"Created customer: {name}"
                )

                conn.commit()
                flash("Customer created successfully.", "success")

            except sqlite3.Error:
                conn.rollback()
                app.logger.exception("Customer creation failed.")
                flash("Unable to create customer. Please try again.", "error")

        return redirect(url_for("customer_management"))

    search = request.args.get("search", "").strip()[:100]

    customers = conn.execute(
        """
        SELECT *
        FROM customers
        WHERE name LIKE ?
           OR contact_person LIKE ?
           OR phone LIKE ?
           OR gst_number LIKE ?
        ORDER BY is_active DESC, name COLLATE NOCASE
        """,
        tuple([f"%{search}%"] * 4)
    ).fetchall()

    return render_template(
        "customers.html",
        customers=customers,
        search=search
    )

@app.route("/customers/edit/<int:customer_id>", methods=["POST"])
@admin_required
def edit_customer(customer_id):
    conn = get_db()

    name = request.form.get("name", "").strip()
    contact_person = request.form.get("contact_person", "").strip()
    phone = request.form.get("phone", "").strip()
    email = request.form.get("email", "").strip()
    address = request.form.get("address", "").strip()
    gst_number = request.form.get("gst_number", "").strip().upper()
    notes = request.form.get("notes", "").strip()

    if (
        not name
        or len(name) > 100
        or len(contact_person) > 100
        or len(phone) > 20
        or len(email) > 120
        or len(address) > 500
        or len(gst_number) > 20
        or len(notes) > 1000
    ):
        flash("Invalid customer details. Please check the fields.", "error")
        return redirect(url_for("customer_management"))

    try:
        customer = conn.execute(
            "SELECT id FROM customers WHERE id = ?",
            (customer_id,)
        ).fetchone()

        if customer is None:
            flash("Customer not found.", "error")
            return redirect(url_for("customer_management"))

        conn.execute(
            """
            UPDATE customers
            SET name = ?,
                contact_person = ?,
                phone = ?,
                email = ?,
                address = ?,
                gst_number = ?,
                notes = ?,
                updated_at = CURRENT_TIMESTAMP
            WHERE id = ?
            """,
            (
                name, contact_person, phone, email,
                address, gst_number, notes, customer_id
            )
        )

        log_activity(
            conn,
            "Customer Updated",
            f"Updated customer: {name}"
        )

        conn.commit()
        flash("Customer updated successfully.", "success")

    except sqlite3.Error:
        conn.rollback()
        app.logger.exception("Customer update failed.")
        flash("Unable to update customer.", "error")

    return redirect(url_for("customer_management"))

@app.route("/customers/toggle/<int:customer_id>", methods=["POST"])
@admin_required
def toggle_customer_status(customer_id):
    conn = get_db()

    try:
        customer = conn.execute(
            "SELECT name, is_active FROM customers WHERE id = ?",
            (customer_id,)
        ).fetchone()

        if customer is None:
            flash("Customer not found.", "error")
            return redirect(url_for("customer_management"))

        new_status = 0 if customer["is_active"] else 1

        conn.execute(
            """
            UPDATE customers
            SET is_active = ?,
                updated_at = CURRENT_TIMESTAMP
            WHERE id = ?
            """,
            (new_status, customer_id)
        )

        action = (
            "Customer Activated"
            if new_status
            else "Customer Deactivated"
        )

        log_activity(
            conn,
            action,
            f"{action}: {customer['name']}"
        )

        conn.commit()

        flash(
            "Customer activated successfully."
            if new_status
            else "Customer deactivated successfully.",
            "success"
        )

    except sqlite3.Error:
        conn.rollback()
        app.logger.exception("Customer status update failed.")
        flash("Unable to update customer status.", "error")

    return redirect(url_for("customer_management"))

@app.route("/sales", methods=["GET", "POST"])
@admin_required
def sales_management():
    conn = get_db()

    if request.method == "POST":
        customer_id = request.form.get("customer_id", "").strip()
        product_ids = request.form.getlist("product_id")
        quantities = request.form.getlist("quantity")
        invoice_date = request.form.get("invoice_date", "").strip()
        notes = request.form.get("notes", "").strip()

        try:
            customer_id = int(customer_id)

            if (
                not product_ids
                or len(product_ids) != len(quantities)
                or len(product_ids) > 100
                or len(notes) > 1000
            ):
                raise ValueError

            customer = conn.execute(
                """
                SELECT id, name
                FROM customers
                WHERE id = ? AND is_active = 1
                """,
                (customer_id,)
            ).fetchone()

            if customer is None:
                raise ValueError

            parsed_date = datetime.strptime(
                invoice_date, "%Y-%m-%d"
            ).date()

            if parsed_date.isoformat() != invoice_date:
                raise ValueError

            items = []
            seen_product_ids = set()

            conn.execute("BEGIN IMMEDIATE")

            for product_id, quantity in zip(
                product_ids, quantities
            ):
                product_id = int(product_id)
                quantity = int(quantity)

                if (
                    product_id <= 0
                    or quantity <= 0
                    or product_id in seen_product_ids
                ):
                    raise ValueError

                seen_product_ids.add(product_id)

                product = conn.execute(
                    """
                    SELECT id, name, price, quantity
                    FROM products
                    WHERE id = ?
                    """,
                    (product_id,)
                ).fetchone()

                if product is None:
                    raise ValueError

                if (
                    not math.isfinite(product["price"])
                    or product["price"] < 0
                ):
                    raise ValueError

                # Calculate legacy (unbatched) stock.
                batch_total = conn.execute(
                    """
                    SELECT COALESCE(SUM(quantity), 0)
                    FROM product_batches
                    WHERE product_id = ?
                    """,
                    (product_id,)
                ).fetchone()[0]

                legacy_quantity = product["quantity"] - batch_total

                if legacy_quantity < 0:
                    raise ValueError

                # Fetch non-expired batches in FEFO order.
                today = datetime.now().date().isoformat()

                valid_batches = conn.execute(
                    """
                    SELECT id, quantity
                    FROM product_batches
                    WHERE product_id = ?
                      AND quantity > 0
                      AND expiry_date >= ?
                    ORDER BY expiry_date ASC, id ASC
                    """,
                    (product_id, today)
                ).fetchall()

                available_batch_quantity = sum(
                    batch["quantity"] for batch in valid_batches
                )

                available_quantity = (
                    legacy_quantity + available_batch_quantity
                )

                if quantity > available_quantity:
                    raise ValueError

                # Prepare FEFO batch allocation.
                remaining_quantity = quantity
                batch_allocations = []

                for batch in valid_batches:
                    if remaining_quantity <= 0:
                        break

                    allocated_quantity = min(
                        remaining_quantity,
                        batch["quantity"]
                    )

                    batch_allocations.append({
                        "batch_id": batch["id"],
                        "quantity": allocated_quantity
                    })

                    remaining_quantity -= allocated_quantity

                unit_price = round(product["price"], 2)
                line_total = round(quantity * unit_price, 2)

                items.append({
                    "id": product["id"],
                    "name": product["name"],
                    "quantity": quantity,
                    "unit_price": unit_price,
                    "line_total": line_total,
                    "batch_allocations": batch_allocations
                })

            subtotal = round(
                sum(item["line_total"] for item in items),
                2
            )

            cursor = conn.execute(
                """
                INSERT INTO sales_invoices (
                    customer_id, status, invoice_date,
                    notes, subtotal, total
                )
                VALUES (?, 'Completed', ?, ?, ?, ?)
                """,
                (
                    customer_id,
                    invoice_date,
                    notes,
                    subtotal,
                    subtotal
                )
            )

            invoice_id = cursor.lastrowid
            invoice_number = f"INV-{invoice_id:06d}"

            conn.execute(
                """
                UPDATE sales_invoices
                SET invoice_number = ?
                WHERE id = ?
                """,
                (invoice_number, invoice_id)
            )

            for item in items:
                previous_quantity = conn.execute(
                    """
                    SELECT quantity
                    FROM products
                    WHERE id = ?
                    """,
                    (item["id"],)
                ).fetchone()["quantity"]

                new_quantity = (
                    previous_quantity - item["quantity"]
                )

                if new_quantity < 0:
                    raise ValueError

                conn.execute(
                    """
                    UPDATE products
                    SET quantity = ?
                    WHERE id = ?
                    """,
                    (new_quantity, item["id"])
                )

                conn.execute(
                    """
                    INSERT INTO sales_invoice_items (
                        invoice_id, product_id, product_name,
                        quantity, unit_price, line_total
                    )
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        invoice_id,
                        item["id"],
                        item["name"],
                        item["quantity"],
                        item["unit_price"],
                        item["line_total"]
                    )
                )

                invoice_item_id = conn.execute(
                    """
                    SELECT last_insert_rowid()
                    """
                ).fetchone()[0]

                for allocation in item["batch_allocations"]:
                    conn.execute(
                        """
                        UPDATE product_batches
                        SET quantity = quantity - ?
                        WHERE id = ? AND quantity >= ?
                        """,
                        (
                            allocation["quantity"],
                            allocation["batch_id"],
                            allocation["quantity"]
                        )
                    )

                    conn.execute(
                        """
                        INSERT INTO sales_invoice_batch_items (
                            invoice_item_id, batch_id, quantity
                        )
                        VALUES (?, ?, ?)
                        """,
                        (
                            invoice_item_id,
                            allocation["batch_id"],
                            allocation["quantity"]
                        )
                    )

                conn.execute(
                    """
                    INSERT INTO stock_movements (
                        product_id, original_product_id,
                        product_name, action, quantity_change,
                        previous_quantity, new_quantity
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        item["id"],
                        item["id"],
                        item["name"],
                        "Sale",
                        -item["quantity"],
                        previous_quantity,
                        new_quantity
                    )
                )

            log_activity(
                conn,
                "Sales Invoice Created",
                (
                    f"Created {invoice_number} for "
                    f"{customer['name']}. Total: {subtotal:.2f}."
                )
            )

            conn.commit()

            flash(
                f"Invoice {invoice_number} created successfully.",
                "success"
            )

        except (ValueError, TypeError, OverflowError):
            conn.rollback()
            flash(
                "Invalid invoice details or insufficient stock.",
                "error"
            )

        except sqlite3.Error:
            conn.rollback()
            app.logger.exception("Sales invoice creation failed.")
            flash("Unable to create sales invoice.", "error")

        return redirect(url_for("sales_management"))

    customers = conn.execute(
        """
        SELECT id, name
        FROM customers
        WHERE is_active = 1
        ORDER BY name COLLATE NOCASE
        """
    ).fetchall()

    products = conn.execute(
        """
        SELECT id, name, sku, price, quantity
        FROM products
        WHERE quantity > 0
        ORDER BY name COLLATE NOCASE
        """
    ).fetchall()

    invoices = conn.execute(
        """
        SELECT
            si.*,
            c.name AS customer_name
        FROM sales_invoices si
        JOIN customers c ON c.id = si.customer_id
        ORDER BY si.id DESC
        LIMIT 100
        """
    ).fetchall()

    return render_template(
        "sales.html",
        customers=customers,
        products=products,
        invoices=invoices,
        today=datetime.now().date().isoformat()
    )

@app.route("/sales/<int:invoice_id>")
@admin_required
def view_sales_invoice(invoice_id):
    conn = get_db()

    invoice = conn.execute(
        """
        SELECT
            si.*,
            c.name AS customer_name,
            c.contact_person,
            c.phone,
            c.email,
            c.address,
            c.gst_number
        FROM sales_invoices si
        JOIN customers c ON c.id = si.customer_id
        WHERE si.id = ?
        """,
        (invoice_id,)
    ).fetchone()

    if invoice is None:
        flash("Invoice not found.", "error")
        return redirect(url_for("sales_management"))

    items = conn.execute(
        """
        SELECT
            product_name,
            quantity,
            unit_price,
            line_total
        FROM sales_invoice_items
        WHERE invoice_id = ?
        ORDER BY id
        """,
        (invoice_id,)
    ).fetchall()

    return render_template(
        "sales_invoice_detail.html",
        invoice=invoice,
        items=items
    )

@app.route("/sales-returns/invoice/<int:invoice_id>/items")
@admin_required
def get_sales_return_invoice_items(invoice_id):
    conn = get_db()

    invoice = conn.execute(
        """
        SELECT id
        FROM sales_invoices
        WHERE id = ? AND status = 'Completed'
        """,
        (invoice_id,)
    ).fetchone()

    if invoice is None:
        return jsonify({"error": "Invoice not found."}), 404

    items = conn.execute(
        """
        SELECT
            sii.id,
            sii.product_id,
            sii.product_name,
            sii.quantity,
            sii.unit_price,
            COALESCE(
                (
                    SELECT SUM(sri.quantity)
                    FROM sales_return_items sri
                    WHERE sri.invoice_item_id = sii.id
                ),
                0
            ) AS returned_quantity
        FROM sales_invoice_items sii
        WHERE sii.invoice_id = ?
        ORDER BY sii.id
        """,
        (invoice_id,)
    ).fetchall()

    return jsonify([
        {
            "id": item["id"],
            "product_id": item["product_id"],
            "product_name": item["product_name"],
            "sold_quantity": item["quantity"],
            "returned_quantity": item["returned_quantity"],
            "remaining_quantity": (
                item["quantity"] - item["returned_quantity"]
            ),
            "unit_price": item["unit_price"]
        }
        for item in items
    ])

@app.route("/sales-returns", methods=["GET", "POST"])
@admin_required
def sales_returns():
    conn = get_db()

    if request.method == "POST":
        invoice_id = request.form.get("invoice_id", "").strip()
        invoice_item_ids = request.form.getlist("invoice_item_id")
        quantities = request.form.getlist("quantity")
        reason = request.form.get("reason", "").strip()
        return_date = request.form.get("return_date", "").strip()

        try:
            invoice_id = int(invoice_id)

            if (
                invoice_id <= 0
                or not reason
                or len(reason) > 500
                or not invoice_item_ids
                or len(invoice_item_ids) != len(quantities)
                or len(invoice_item_ids) > 100
            ):
                raise ValueError

            parsed_date = datetime.strptime(
                return_date, "%Y-%m-%d"
            ).date()

            if parsed_date.isoformat() != return_date:
                raise ValueError

            items = []
            seen_item_ids = set()
            total_refund = 0

            conn.execute("BEGIN IMMEDIATE")

            invoice = conn.execute(
                """
                SELECT id, invoice_number, status
                FROM sales_invoices
                WHERE id = ?
                """,
                (invoice_id,)
            ).fetchone()

            if invoice is None or invoice["status"] != "Completed":
                raise ValueError

            for item_id, quantity in zip(
                invoice_item_ids, quantities
            ):
                item_id = int(item_id)
                quantity = int(quantity)

                if (
                    item_id <= 0
                    or quantity <= 0
                    or item_id in seen_item_ids
                ):
                    raise ValueError

                seen_item_ids.add(item_id)

                invoice_item = conn.execute(
                    """
                    SELECT id, product_id, product_name,
                           quantity, unit_price
                    FROM sales_invoice_items
                    WHERE id = ? AND invoice_id = ?
                    """,
                    (item_id, invoice_id)
                ).fetchone()

                if invoice_item is None:
                    raise ValueError

                already_returned = conn.execute(
                    """
                    SELECT COALESCE(SUM(quantity), 0)
                    FROM sales_return_items
                    WHERE invoice_item_id = ?
                    """,
                    (item_id,)
                ).fetchone()[0]

                remaining_quantity = (
                    invoice_item["quantity"] - already_returned
                )

                if (
                    quantity > remaining_quantity
                    or invoice_item["product_id"] is None
                ):
                    raise ValueError

                # Find original batch allocations and previous returns.
                original_batches = conn.execute(
                    """
                    SELECT
                        sib.batch_id,
                        sib.quantity AS sold_quantity,
                        COALESCE(
                            (
                                SELECT SUM(srb.quantity)
                                FROM sales_return_batch_items srb
                                JOIN sales_return_items sri
                                    ON sri.id = srb.return_item_id
                                WHERE sri.invoice_item_id = ?
                                  AND srb.batch_id = sib.batch_id
                            ),
                            0
                        ) AS returned_quantity
                    FROM sales_invoice_batch_items sib
                    WHERE sib.invoice_item_id = ?
                    ORDER BY sib.id ASC
                    """,
                    (item_id, item_id)
                ).fetchall()

                batch_allocations = []
                remaining_batch_return = quantity

                for original_batch in original_batches:
                    batch_remaining = (
                        original_batch["sold_quantity"]
                        - original_batch["returned_quantity"]
                    )

                    if batch_remaining <= 0:
                        continue

                    restore_quantity = min(
                        remaining_batch_return,
                        batch_remaining
                    )

                    if restore_quantity > 0:
                        batch_allocations.append({
                            "batch_id": original_batch["batch_id"],
                            "quantity": restore_quantity
                        })

                        remaining_batch_return -= restore_quantity

                    if remaining_batch_return <= 0:
                        break

                product = conn.execute(
                    """
                    SELECT id, name, quantity
                    FROM products
                    WHERE id = ?
                    """,
                    (invoice_item["product_id"],)
                ).fetchone()

                if product is None:
                    raise ValueError

                unit_price = round(
                    invoice_item["unit_price"], 2
                )
                refund_amount = round(
                    quantity * unit_price, 2
                )

                total_refund += refund_amount

                items.append({
                    "invoice_item_id": item_id,
                    "product_id": product["id"],
                    "product_name": invoice_item["product_name"],
                    "quantity": quantity,
                    "unit_price": unit_price,
                    "refund_amount": refund_amount,
                    "batch_allocations": batch_allocations
                })

            total_refund = round(total_refund, 2)

            return_number = (
                "RET-" + datetime.now().strftime("%Y%m%d%H%M%S%f")
            )

            cursor = conn.execute(
                """
                INSERT INTO sales_returns (
                    return_number, invoice_id, reason,
                    return_date, total_refund
                )
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    return_number,
                    invoice_id,
                    reason,
                    return_date,
                    total_refund
                )
            )

            return_id = cursor.lastrowid
            return_number = f"RET-{return_id:06d}"

            conn.execute(
                """
                UPDATE sales_returns
                SET return_number = ?
                WHERE id = ?
                """,
                (return_number, return_id)
            )

            for item in items:
                product = conn.execute(
                    """
                    SELECT quantity
                    FROM products
                    WHERE id = ?
                    """,
                    (item["product_id"],)
                ).fetchone()

                previous_quantity = product["quantity"]
                new_quantity = (
                    previous_quantity + item["quantity"]
                )

                conn.execute(
                    """
                    UPDATE products
                    SET quantity = ?
                    WHERE id = ?
                    """,
                    (new_quantity, item["product_id"])
                )

                conn.execute(
                    """
                    INSERT INTO sales_return_items (
                        return_id, invoice_item_id, product_id,
                        product_name, quantity, unit_price,
                        refund_amount
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        return_id,
                        item["invoice_item_id"],
                        item["product_id"],
                        item["product_name"],
                        item["quantity"],
                        item["unit_price"],
                        item["refund_amount"]
                    )
                )

                return_item_id = conn.execute(
                    "SELECT last_insert_rowid()"
                ).fetchone()[0]

                for allocation in item["batch_allocations"]:
                    conn.execute(
                        """
                        UPDATE product_batches
                        SET quantity = quantity + ?
                        WHERE id = ?
                        """,
                        (
                            allocation["quantity"],
                            allocation["batch_id"]
                        )
                    )

                    conn.execute(
                        """
                        INSERT INTO sales_return_batch_items (
                            return_item_id, batch_id, quantity
                        )
                        VALUES (?, ?, ?)
                        """,
                        (
                            return_item_id,
                            allocation["batch_id"],
                            allocation["quantity"]
                        )
                    )

                conn.execute(
                    """
                    INSERT INTO stock_movements (
                        product_id, original_product_id,
                        product_name, action, quantity_change,
                        previous_quantity, new_quantity
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        item["product_id"],
                        item["product_id"],
                        item["product_name"],
                        "Sales Return",
                        item["quantity"],
                        previous_quantity,
                        new_quantity
                    )
                )

            log_activity(
                conn,
                "Sales Return Created",
                (
                    f"{return_number} against "
                    f"{invoice['invoice_number']}. "
                    f"Refund: {total_refund:.2f}."
                )
            )

            conn.commit()

            flash(
                f"Sales return {return_number} created successfully. "
                f"Refund: {total_refund:.2f}",
                "success"
            )

        except (ValueError, TypeError, OverflowError):
            conn.rollback()
            flash(
                "Invalid return details or returned quantity exceeds "
                "the remaining invoice quantity.",
                "error"
            )

        except sqlite3.Error:
            conn.rollback()
            app.logger.exception("Sales return creation failed.")
            flash("Unable to process sales return.", "error")

        return redirect(url_for("sales_returns"))

    invoices = conn.execute(
        """
        SELECT si.id, si.invoice_number, si.invoice_date,
               c.name AS customer_name
        FROM sales_invoices si
        JOIN customers c ON c.id = si.customer_id
        WHERE si.status = 'Completed'
        ORDER BY si.id DESC
        """
    ).fetchall()

    returns = conn.execute(
        """
        SELECT sr.*, si.invoice_number,
               c.name AS customer_name
        FROM sales_returns sr
        JOIN sales_invoices si ON si.id = sr.invoice_id
        JOIN customers c ON c.id = si.customer_id
        ORDER BY sr.id DESC
        LIMIT 100
        """
    ).fetchall()

    return render_template(
        "sales_returns.html",
        invoices=invoices,
        returns=returns,
        today=datetime.now().date().isoformat()
    )

@app.route("/sales-reports")
@admin_required
def sales_reports():
    conn = get_db()

    start_date = request.args.get("start_date", "").strip()
    end_date = request.args.get("end_date", "").strip()

    # Validate dates.
    try:
        if start_date:
            datetime.strptime(start_date, "%Y-%m-%d")
    except ValueError:
        start_date = ""

    try:
        if end_date:
            datetime.strptime(end_date, "%Y-%m-%d")
    except ValueError:
        end_date = ""

    if start_date and end_date and start_date > end_date:
        start_date = ""
        end_date = ""

    invoice_filter = ""
    invoice_params = []

    if start_date:
        invoice_filter += " AND DATE(invoice_date) >= DATE(?)"
        invoice_params.append(start_date)

    if end_date:
        invoice_filter += " AND DATE(invoice_date) <= DATE(?)"
        invoice_params.append(end_date)

    summary = conn.execute(
        """
        SELECT
            COUNT(*) AS total_invoices,
            COALESCE(SUM(total), 0) AS gross_sales,
            COALESCE(AVG(total), 0) AS average_invoice
        FROM sales_invoices
        WHERE status = 'Completed'
        """ + invoice_filter,
        invoice_params
    ).fetchone()

    refund_filter = ""
    refund_params = []

    if start_date:
        refund_filter += " AND DATE(return_date) >= DATE(?)"
        refund_params.append(start_date)

    if end_date:
        refund_filter += " AND DATE(return_date) <= DATE(?)"
        refund_params.append(end_date)

    total_refunds = conn.execute(
        """
        SELECT COALESCE(SUM(total_refund), 0)
        FROM sales_returns
        WHERE 1 = 1
        """ + refund_filter,
        refund_params
    ).fetchone()[0]

    gross_sales = summary["gross_sales"] or 0
    net_sales = gross_sales - total_refunds

    top_products = conn.execute(
        """
        SELECT
            sii.product_name,
            SUM(sii.quantity) AS total_quantity,
            SUM(sii.line_total) AS total_revenue
        FROM sales_invoice_items sii
        JOIN sales_invoices si ON si.id = sii.invoice_id
        WHERE si.status = 'Completed'
        """ + invoice_filter + """
        GROUP BY sii.product_name
        ORDER BY total_quantity DESC, total_revenue DESC
        LIMIT 10
        """,
        invoice_params
    ).fetchall()

    daily_sales = conn.execute(
        """
        SELECT
            DATE(invoice_date) AS sales_day,
            COUNT(*) AS invoice_count,
            COALESCE(SUM(total), 0) AS revenue
        FROM sales_invoices
        WHERE status = 'Completed'
        """ + invoice_filter + """
        GROUP BY DATE(invoice_date)
        ORDER BY sales_day DESC
        LIMIT 30
        """,
        invoice_params
    ).fetchall()

    return render_template(
        "sales_reports.html",
        total_invoices=summary["total_invoices"] or 0,
        gross_sales=gross_sales,
        total_refunds=total_refunds,
        net_sales=net_sales,
        average_invoice=summary["average_invoice"] or 0,
        top_products=top_products,
        daily_sales=daily_sales,
        start_date=start_date,
        end_date=end_date
    )


@app.route("/sales-reports/export")
@admin_required
def export_sales_reports():
    conn = get_db()

    start_date = request.args.get("start_date", "").strip()
    end_date = request.args.get("end_date", "").strip()

    try:
        if start_date:
            datetime.strptime(start_date, "%Y-%m-%d")
    except ValueError:
        start_date = ""

    try:
        if end_date:
            datetime.strptime(end_date, "%Y-%m-%d")
    except ValueError:
        end_date = ""

    if start_date and end_date and start_date > end_date:
        start_date = ""
        end_date = ""

    query = """
        SELECT
            si.invoice_number,
            si.invoice_date,
            c.name AS customer_name,
            si.total
        FROM sales_invoices si
        JOIN customers c ON c.id = si.customer_id
        WHERE si.status = 'Completed'
    """

    params = []

    if start_date:
        query += " AND DATE(si.invoice_date) >= DATE(?)"
        params.append(start_date)

    if end_date:
        query += " AND DATE(si.invoice_date) <= DATE(?)"
        params.append(end_date)

    query += " ORDER BY si.invoice_date DESC, si.id DESC"

    invoices = conn.execute(query, params).fetchall()

    output = io.StringIO()
    writer = csv.writer(output)

    writer.writerow([
        "Invoice Number",
        "Invoice Date",
        "Customer",
        "Gross Sales"
    ])

    for invoice in invoices:
        writer.writerow([
            safe_csv_cell(invoice["invoice_number"]),
            safe_csv_cell(invoice["invoice_date"]),
            safe_csv_cell(invoice["customer_name"]),
            invoice["total"]
        ])

    return Response(
        output.getvalue(),
        mimetype="text/csv",
        headers={
            "Content-Disposition":
            "attachment; filename=stocktrack_sales_report.csv"
        }
    )

@app.route("/inventory-forecast")
@admin_required
def inventory_forecast():
    conn = get_db()

    today = datetime.utcnow().date()
    start_30 = (today - timedelta(days=29)).isoformat()
    start_90 = (today - timedelta(days=89)).isoformat()
    today_str = today.isoformat()

    forecast_rows = conn.execute("""
        WITH sales AS (
            SELECT
                sii.product_id,
                SUM(
                    CASE
                        WHEN DATE(si.invoice_date) >= DATE(?)
                        THEN sii.quantity
                        ELSE 0
                    END
                ) AS sold_30,
                SUM(sii.quantity) AS sold_90
            FROM sales_invoice_items sii
            JOIN sales_invoices si
                ON si.id = sii.invoice_id
            WHERE si.status = 'Completed'
                AND sii.product_id IS NOT NULL
                AND DATE(si.invoice_date) >= DATE(?)
                AND DATE(si.invoice_date) <= DATE(?)
            GROUP BY sii.product_id
        ),
        returned AS (
            SELECT
                COALESCE(sri.product_id, sii.product_id) AS product_id,
                SUM(
                    CASE
                        WHEN DATE(si.invoice_date) >= DATE(?)
                        THEN sri.quantity
                        ELSE 0
                    END
                ) AS returned_30,
                SUM(sri.quantity) AS returned_90
            FROM sales_return_items sri
            JOIN sales_returns sr
                ON sr.id = sri.return_id
            JOIN sales_invoice_items sii
                ON sii.id = sri.invoice_item_id
            JOIN sales_invoices si
                ON si.id = sii.invoice_id
            WHERE si.status = 'Completed'
                AND DATE(si.invoice_date) >= DATE(?)
                AND DATE(si.invoice_date) <= DATE(?)
            GROUP BY COALESCE(sri.product_id, sii.product_id)
        )
        SELECT
            p.id,
            p.name,
            p.sku,
            p.category,
            p.quantity,
            p.reorder_level,
            COALESCE(s.sold_30, 0) AS sold_30,
            COALESCE(s.sold_90, 0) AS sold_90,
            COALESCE(r.returned_30, 0) AS returned_30,
            COALESCE(r.returned_90, 0) AS returned_90
        FROM products p
        LEFT JOIN sales s
            ON s.product_id = p.id
        LEFT JOIN returned r
            ON r.product_id = p.id
        ORDER BY p.name COLLATE NOCASE
    """, (
        start_30, start_90, today_str,
        start_30, start_90, today_str
    )).fetchall()

    products = []

    for row in forecast_rows:
        product = dict(row)

        net_sold_30 = max(
            0, product["sold_30"] - product["returned_30"]
        )
        net_sold_90 = max(
            0, product["sold_90"] - product["returned_90"]
        )

        daily_demand_30 = net_sold_30 / 30
        daily_demand_90 = net_sold_90 / 90

        # Use recent demand when available; otherwise use 90-day history.
        if net_sold_30 > 0:
            daily_demand = daily_demand_30
        elif net_sold_90 > 0:
            daily_demand = daily_demand_90
        else:
            daily_demand = 0

        if daily_demand > 0:
            stock_coverage = round(
                product["quantity"] / daily_demand, 1
            )
            forecast_30 = math.ceil(daily_demand * 30)
        else:
            stock_coverage = None
            forecast_30 = 0

        suggested_reorder = max(
            0,
            forecast_30 + product["reorder_level"] - product["quantity"]
        )

        if product["quantity"] <= product["reorder_level"]:
            status = "Reorder Now"
        elif daily_demand == 0:
            status = "Insufficient Data"
        elif stock_coverage <= 7:
            status = "Low Coverage"
        else:
            status = "Healthy"

        product.update({
            "net_sold_30": net_sold_30,
            "net_sold_90": net_sold_90,
            "daily_demand": round(daily_demand, 2),
            "stock_coverage": stock_coverage,
            "forecast_30": forecast_30,
            "suggested_reorder": suggested_reorder,
            "status": status
        })

        products.append(product)

    products.sort(
        key=lambda p: (
            0 if p["status"] == "Reorder Now"
            else 1 if p["status"] == "Low Coverage"
            else 2 if p["status"] == "Insufficient Data"
            else 3,
            p["name"].lower()
        )
    )

    summary = {
        "total_products": len(products),
        "reorder_now": sum(
            1 for p in products if p["status"] == "Reorder Now"
        ),
        "low_coverage": sum(
            1 for p in products if p["status"] == "Low Coverage"
        ),
        "insufficient_data": sum(
            1 for p in products
            if p["status"] == "Insufficient Data"
        )
    }

    return render_template(
        "inventory_forecast.html",
        products=products,
        summary=summary,
        start_30=start_30,
        start_90=start_90,
        today=today_str
    )

def get_inventory_valuation_data():
    conn = get_db()

    products = conn.execute("""
        SELECT
            id,
            sku,
            name,
            category,
            quantity,
            price,
            ROUND(quantity * price, 2) AS stock_value
        FROM products
        ORDER BY stock_value DESC, name COLLATE NOCASE
    """).fetchall()

    categories = conn.execute("""
        SELECT
            category,
            COUNT(*) AS product_count,
            SUM(quantity) AS total_quantity,
            ROUND(SUM(quantity * price), 2) AS stock_value
        FROM products
        GROUP BY category
        ORDER BY stock_value DESC, category COLLATE NOCASE
    """).fetchall()

    summary = conn.execute("""
        SELECT
            COUNT(*) AS total_products,
            COALESCE(SUM(quantity), 0) AS total_quantity,
            ROUND(COALESCE(SUM(quantity * price), 0), 2)
                AS total_value,
            ROUND(COALESCE(AVG(price), 0), 2) AS average_price
        FROM products
    """).fetchone()

    return products, categories, summary


@app.route("/inventory-valuation")
@admin_required
def inventory_valuation():
    products, categories, summary = get_inventory_valuation_data()

    products = [dict(product) for product in products]
    categories = [dict(category) for category in categories]

    highest_value_products = products[:5]

    lowest_value_products = sorted(
        products,
        key=lambda product: (
            product["stock_value"],
            product["name"].lower()
        )
    )[:5]

    return render_template(
        "inventory_valuation.html",
        products=products,
        categories=categories,
        summary=dict(summary),
        highest_value_products=highest_value_products,
        lowest_value_products=lowest_value_products
    )

@app.route("/batches")
@admin_required
def batch_management():
    conn = get_db()

    today = datetime.utcnow().date()
    today_string = today.isoformat()
    expiry_limit = (today + timedelta(days=30)).isoformat()

    search = request.args.get("search", "").strip()
    status_filter = request.args.get("status", "all").strip().lower()

    allowed_statuses = {
        "all", "active", "expiring", "expired", "depleted"
    }

    if status_filter not in allowed_statuses:
        status_filter = "all"

    query = """
        SELECT
            b.id,
            b.product_id,
            b.batch_number,
            b.manufacturing_date,
            b.expiry_date,
            b.quantity,
            b.received_at,
            p.name AS product_name,
            p.sku
        FROM product_batches b
        JOIN products p ON p.id = b.product_id
        WHERE 1 = 1
    """

    params = []

    if search:
        query += """
            AND (
                p.name LIKE ?
                OR p.sku LIKE ?
                OR b.batch_number LIKE ?
            )
        """
        search_value = f"%{search}%"
        params.extend([
            search_value,
            search_value,
            search_value
        ])

    if status_filter == "depleted":
        query += " AND b.quantity = 0"
    elif status_filter == "expired":
        query += """
            AND b.quantity > 0
            AND b.expiry_date < ?
        """
        params.append(today_string)
    elif status_filter == "expiring":
        query += """
            AND b.quantity > 0
            AND b.expiry_date >= ?
            AND b.expiry_date <= ?
        """
        params.extend([today_string, expiry_limit])
    elif status_filter == "active":
        query += """
            AND b.quantity > 0
            AND b.expiry_date > ?
        """
        params.append(expiry_limit)

    query += """
        ORDER BY
            CASE
                WHEN b.quantity = 0 THEN 3
                WHEN b.expiry_date < ? THEN 0
                ELSE 1
            END,
            b.expiry_date ASC,
            p.name COLLATE NOCASE
    """
    params.append(today_string)

    batches = conn.execute(query, params).fetchall()

    summary = conn.execute(
        """
        SELECT
            COUNT(*) AS total_batches,
            SUM(CASE WHEN quantity > 0 THEN 1 ELSE 0 END)
                AS stocked_batches,
            SUM(
                CASE
                    WHEN quantity > 0 AND expiry_date < ?
                    THEN 1 ELSE 0
                END
            ) AS expired_batches,
            SUM(
                CASE
                    WHEN quantity > 0
                    AND expiry_date >= ?
                    AND expiry_date <= ?
                    THEN 1 ELSE 0
                END
            ) AS expiring_batches,
            SUM(
                CASE WHEN quantity = 0 THEN 1 ELSE 0 END
            ) AS depleted_batches,
            SUM(
                CASE
                    WHEN quantity > 0 AND expiry_date < ?
                    THEN quantity ELSE 0
                END
            ) AS expired_units
        FROM product_batches
        """,
        (
            today_string,
            today_string,
            expiry_limit,
            today_string
        )
    ).fetchone()

    return render_template(
        "batches.html",
        batches=batches,
        summary=summary,
        search=search,
        status_filter=status_filter,
        today=today_string,
        expiry_limit=expiry_limit
    )

@app.route("/inventory-valuation/export")
@admin_required
def export_inventory_valuation():
    products, categories, summary = get_inventory_valuation_data()

    output = io.StringIO()
    writer = csv.writer(output)

    writer.writerow([
        "SKU",
        "Product Name",
        "Category",
        "Current Quantity",
        "Selling Price",
        "Stock Value"
    ])

    for product in products:
        writer.writerow([
            safe_csv_cell(product["sku"]),
            safe_csv_cell(product["name"]),
            safe_csv_cell(product["category"]),
            product["quantity"],
            product["price"],
            product["stock_value"]
        ])

    return Response(
        output.getvalue(),
        mimetype="text/csv",
        headers={
            "Content-Disposition":
            "attachment; filename=stocktrack_inventory_valuation.csv"
        }
    )

@app.route("/barcodes")
@admin_required
def barcode_management():
    conn = get_db()

    products = conn.execute("""
        SELECT id, sku, name, category, quantity
        FROM products
        ORDER BY name COLLATE NOCASE
    """).fetchall()

    return render_template(
        "barcodes.html",
        products=products
    )


@app.route("/barcodes/<int:product_id>/barcode.png")
@admin_required
def generate_product_barcode(product_id):
    conn = get_db()

    product = conn.execute("""
        SELECT id, sku, name
        FROM products
        WHERE id = ?
    """, (product_id,)).fetchone()

    if product is None:
        return "Product not found", 404

    if not product["sku"]:
        return "Product SKU not available", 400

    barcode_class = barcode.get(
        "code128",
        product["sku"],
        writer=ImageWriter()
    )

    output = io.BytesIO()

    barcode_class.write(
        output,
        options={
            "module_width": 0.3,
            "module_height": 15,
            "quiet_zone": 2
        }
    )

    output.seek(0)

    return send_file(
        output,
        mimetype="image/png",
        download_name=f"{product['sku']}_barcode.png"
    )


@app.route("/barcodes/<int:product_id>/qr.png")
@admin_required
def generate_product_qr(product_id):
    conn = get_db()

    product = conn.execute("""
        SELECT id, sku, name
        FROM products
        WHERE id = ?
    """, (product_id,)).fetchone()

    if product is None:
        return "Product not found", 404

    if not product["sku"]:
        return "Product SKU not available", 400

    qr = qrcode.QRCode(
        version=1,
        box_size=10,
        border=4
    )

    qr.add_data(
        f"StockTrack|SKU:{product['sku']}|Product ID:{product['id']}"
    )

    qr.make(fit=True)

    image = qr.make_image(
        fill_color="black",
        back_color="white"
    )

    output = io.BytesIO()
    image.save(output, format="PNG")
    output.seek(0)

    return send_file(
        output,
        mimetype="image/png",
        download_name=f"{product['sku']}_qr.png"
    )

@app.route("/purchase-orders", methods=["GET", "POST"])
@admin_required
def purchase_orders():
    conn = get_db()

    if request.method == "POST":
        supplier_id = request.form.get("supplier_id", "").strip()
        product_ids = request.form.getlist("product_id")
        quantities = request.form.getlist("quantity")
        unit_prices = request.form.getlist("unit_price")
        order_date = request.form.get("order_date", "").strip()
        expected_date = request.form.get("expected_date", "").strip()
        notes = request.form.get("notes", "").strip()

        try:
            supplier_id = int(supplier_id)

            if len(product_ids) == 0 or not (
                len(product_ids) == len(quantities) == len(unit_prices)
            ):
                raise ValueError

            if len(product_ids) > 100 or len(notes) > 1000:
                raise ValueError

            supplier = conn.execute(
                """
                SELECT id FROM suppliers
                WHERE id = ? AND is_active = 1
                """,
                (supplier_id,)
            ).fetchone()

            if supplier is None:
                flash("Please select a valid active supplier.", "error")
                return redirect(url_for("purchase_orders"))

            items = []
            subtotal = 0
            seen_product_ids = set()

            for product_id, quantity, unit_price in zip(
                product_ids, quantities, unit_prices
            ):
                product_id = int(product_id)
                quantity = int(quantity)
                unit_price = float(unit_price)

                if product_id in seen_product_ids:
                    raise ValueError

                seen_product_ids.add(product_id)

                if (
                    quantity <= 0
                    or not math.isfinite(unit_price)
                    or unit_price < 0
                ):
                    raise ValueError

                product = conn.execute(
                    "SELECT id, name FROM products WHERE id = ?",
                    (product_id,)
                ).fetchone()

                if product is None:
                    raise ValueError

                line_total = round(quantity * unit_price, 2)
                subtotal = round(subtotal + line_total, 2)

                items.append((
                    product_id,
                    product["name"],
                    quantity,
                    unit_price,
                    line_total
                ))

            try:
                parsed_order_date = datetime.strptime(
                    order_date, "%Y-%m-%d"
                ).date()

                if parsed_order_date.isoformat() != order_date:
                    raise ValueError

                if expected_date:
                    parsed_expected_date = datetime.strptime(
                        expected_date, "%Y-%m-%d"
                    ).date()

                    if parsed_expected_date.isoformat() != expected_date:
                        raise ValueError

                    if parsed_expected_date < parsed_order_date:
                        raise ValueError

            except ValueError:
                raise ValueError

            cursor = conn.execute(
                """
                INSERT INTO purchase_orders (
                    supplier_id, status, order_date,
                    expected_date, notes, subtotal, total
                )
                VALUES (?, 'Draft', ?, ?, ?, ?, ?)
                """,
                (
                    supplier_id,
                    order_date,
                    expected_date or None,
                    notes,
                    subtotal,
                    subtotal
                )
            )

            purchase_order_id = cursor.lastrowid
            po_number = f"PO-{purchase_order_id:06d}"

            conn.execute(
                """
                UPDATE purchase_orders
                SET po_number = ?
                WHERE id = ?
                """,
                (po_number, purchase_order_id)
            )

            for item in items:
                conn.execute(
                    """
                    INSERT INTO purchase_order_items (
                        purchase_order_id, product_id,
                        product_name, quantity, unit_price,
                        line_total
                    )
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        purchase_order_id,
                        item[0],
                        item[1],
                        item[2],
                        item[3],
                        item[4]
                    )
                )

            log_activity(
                conn,
                "Purchase Order Created",
                f"Created {po_number} with {len(items)} item(s)."
            )

            conn.commit()
            flash(
                f"Purchase Order {po_number} created successfully.",
                "success"
            )

        except (ValueError, TypeError, OverflowError):
            conn.rollback()
            flash("Invalid purchase order details. Please check all fields.", "error")

        except sqlite3.Error:
            conn.rollback()
            app.logger.exception("Purchase order creation failed.")
            flash("Unable to create purchase order.", "error")

        return redirect(url_for("purchase_orders"))

    orders = conn.execute(
        """
        SELECT
            po.*,
            suppliers.name AS supplier_name,
            COUNT(poi.id) AS item_count
        FROM purchase_orders po
        JOIN suppliers ON suppliers.id = po.supplier_id
        LEFT JOIN purchase_order_items poi
            ON poi.purchase_order_id = po.id
        GROUP BY po.id
        ORDER BY po.id DESC
        """
    ).fetchall()

    suppliers = conn.execute(
        """
        SELECT id, name
        FROM suppliers
        WHERE is_active = 1
        ORDER BY name COLLATE NOCASE
        """
    ).fetchall()

    products = conn.execute(
        """
        SELECT id, name, category, price
        FROM products
        ORDER BY name COLLATE NOCASE
        """
    ).fetchall()

    return render_template(
        "purchase_orders.html",
        orders=orders,
        suppliers=suppliers,
        products=products,
        today=datetime.now().date().isoformat()
    )

@app.route(
    "/purchase-orders/<int:order_id>/status",
    methods=["POST"]
)
@admin_required
def update_purchase_order_status(order_id):
    conn = get_db()

    new_status = request.form.get("status", "").strip()

    allowed_transitions = {
        "Draft": {"Ordered", "Cancelled"},
        "Ordered": {"Cancelled"},
        "Partially Received": set(),
        "Received": set(),
        "Cancelled": set()
    }

    try:
        order = conn.execute(
            """
            SELECT id, po_number, status
            FROM purchase_orders
            WHERE id = ?
            """,
            (order_id,)
        ).fetchone()

        if order is None:
            flash("Purchase order not found.", "error")
            return redirect(url_for("purchase_orders"))

        current_status = order["status"]

        if new_status not in allowed_transitions.get(
            current_status, set()
        ):
            flash("Invalid purchase order status transition.", "error")
            return redirect(url_for("purchase_orders"))

        conn.execute(
            """
            UPDATE purchase_orders
            SET status = ?,
                updated_at = CURRENT_TIMESTAMP
            WHERE id = ?
            """,
            (new_status, order_id)
        )

        log_activity(
            conn,
            "Purchase Order Status Updated",
            f"{order['po_number']}: {current_status} → {new_status}"
        )

        conn.commit()

        flash(
            f"Purchase order {order['po_number']} updated to {new_status}.",
            "success"
        )

    except sqlite3.Error:
        conn.rollback()
        app.logger.exception("Purchase order status update failed.")
        flash("Unable to update purchase order status.", "error")

    return redirect(url_for("purchase_orders"))

@app.route(
    "/purchase-orders/<int:order_id>/receive",
    methods=["GET", "POST"]
)
@admin_required
def receive_purchase_order(order_id):
    conn = get_db()

    if request.method == "POST":
        item_ids = request.form.getlist("item_id")
        received_quantities = request.form.getlist(
            "received_quantity"
        )

        batch_details = {}

        for item_id in item_ids:
            batch_details[item_id] = {
                "batch_number": request.form.get(
                    f"batch_number_{item_id}", ""
                ).strip(),
                "manufacturing_date": request.form.get(
                    f"manufacturing_date_{item_id}", ""
                ).strip(),
                "expiry_date": request.form.get(
                    f"expiry_date_{item_id}", ""
                ).strip()
            }

        try:
            if (
                not item_ids
                or len(item_ids) != len(received_quantities)
                or len(item_ids) > 100
                or len(set(item_ids)) != len(item_ids)
            ):
                raise ValueError

            conn.execute("BEGIN IMMEDIATE")

            order = conn.execute(
                """
                SELECT id, po_number, status
                FROM purchase_orders
                WHERE id = ?
                """,
                (order_id,)
            ).fetchone()

            if order is None:
                raise ValueError

            if order["status"] not in (
                "Ordered",
                "Partially Received"
            ):
                raise ValueError

            items = conn.execute(
                """
                SELECT id, product_id, product_name,
                       quantity, received_quantity
                FROM purchase_order_items
                WHERE purchase_order_id = ?
                """,
                (order_id,)
            ).fetchall()

            item_lookup = {
                str(item["id"]): item for item in items
            }

            total_received_now = 0

            for item_id, received_value in zip(
                item_ids, received_quantities
            ):
                if item_id not in item_lookup:
                    raise ValueError

                received_now = int(received_value)

                if received_now < 0:
                    raise ValueError

                if received_now == 0:
                    continue

                item = item_lookup[item_id]

                remaining = (
                    item["quantity"] - item["received_quantity"]
                )

                if received_now > remaining:
                    raise ValueError

                if item["product_id"] is None:
                    raise ValueError

                product = conn.execute(
                    """
                    SELECT id, name, quantity
                    FROM products
                    WHERE id = ?
                    """,
                    (item["product_id"],)
                ).fetchone()

                if product is None:
                    raise ValueError

                batch = batch_details[item_id]

                batch_number = batch["batch_number"]
                manufacturing_date = batch["manufacturing_date"]
                expiry_date = batch["expiry_date"]

                if (
                    not batch_number
                    or len(batch_number) > 50
                    or not expiry_date
                ):
                    raise ValueError

                try:
                    parsed_expiry = datetime.strptime(
                        expiry_date, "%Y-%m-%d"
                    )

                    if parsed_expiry.strftime("%Y-%m-%d") != expiry_date:
                        raise ValueError

                    parsed_manufacturing = None

                    if manufacturing_date:
                        parsed_manufacturing = datetime.strptime(
                            manufacturing_date, "%Y-%m-%d"
                        )

                        if (
                            parsed_manufacturing.strftime("%Y-%m-%d")
                            != manufacturing_date
                        ):
                            raise ValueError

                except ValueError:
                    raise ValueError

                if (
                    parsed_manufacturing is not None
                    and parsed_manufacturing > parsed_expiry
                ):
                    raise ValueError

                manufacturing_date_value = (
                    manufacturing_date or None
                )

                existing_batch = conn.execute(
                    """
                    SELECT id, manufacturing_date, expiry_date
                    FROM product_batches
                    WHERE product_id = ?
                      AND batch_number = ?
                    """,
                    (product["id"], batch_number)
                ).fetchone()

                if existing_batch:
                    if (
                        existing_batch["manufacturing_date"]
                        != manufacturing_date_value
                        or existing_batch["expiry_date"] != expiry_date
                    ):
                        raise ValueError

                    conn.execute(
                        """
                        UPDATE product_batches
                        SET quantity = quantity + ?
                        WHERE id = ?
                        """,
                        (received_now, existing_batch["id"])
                    )

                else:
                    conn.execute(
                        """
                        INSERT INTO product_batches (
                            product_id,
                            batch_number,
                            manufacturing_date,
                            expiry_date,
                            quantity
                        )
                        VALUES (?, ?, ?, ?, ?)
                        """,
                        (
                            product["id"],
                            batch_number,
                            manufacturing_date_value,
                            expiry_date,
                            received_now
                        )
                    )

                previous_quantity = product["quantity"]
                new_quantity = previous_quantity + received_now

                conn.execute(
                    """
                    UPDATE products
                    SET quantity = ?
                    WHERE id = ?
                    """,
                    (new_quantity, product["id"])
                )

                conn.execute(
                    """
                    INSERT INTO stock_movements (
                        product_id,
                        original_product_id,
                        product_name,
                        action,
                        quantity_change,
                        previous_quantity,
                        new_quantity
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        product["id"],
                        product["id"],
                        product["name"],
                        "Purchase Received",
                        received_now,
                        previous_quantity,
                        new_quantity
                    )
                )

                conn.execute(
                    """
                    UPDATE purchase_order_items
                    SET received_quantity = received_quantity + ?
                    WHERE id = ?
                    """,
                    (received_now, item["id"])
                )

                total_received_now += received_now

            if total_received_now == 0:
                raise ValueError

            remaining_items = conn.execute(
                """
                SELECT COUNT(*)
                FROM purchase_order_items
                WHERE purchase_order_id = ?
                  AND received_quantity < quantity
                """,
                (order_id,)
            ).fetchone()[0]

            new_status = (
                "Partially Received"
                if remaining_items > 0
                else "Received"
            )

            conn.execute(
                """
                UPDATE purchase_orders
                SET status = ?,
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = ?
                """,
                (new_status, order_id)
            )

            log_activity(
                conn,
                "Purchase Order Received",
                (
                    f"{order['po_number']}: received "
                    f"{total_received_now} unit(s). "
                    f"Status: {new_status}."
                )
            )

            conn.commit()

            flash(
                f"{order['po_number']} received successfully. "
                f"Status: {new_status}.",
                "success"
            )

        except (ValueError, TypeError, OverflowError):
            conn.rollback()
            flash(
                "Invalid receiving quantities. Please check the items.",
                "error"
            )

        except sqlite3.Error:
            conn.rollback()
            app.logger.exception("Purchase receiving failed.")
            flash(
                "Unable to receive purchase order.",
                "error"
            )

        return redirect(url_for("purchase_orders"))

    order = conn.execute(
        """
        SELECT po.*, suppliers.name AS supplier_name
        FROM purchase_orders po
        JOIN suppliers ON suppliers.id = po.supplier_id
        WHERE po.id = ?
        """,
        (order_id,)
    ).fetchone()

    if order is None:
        flash("Purchase order not found.", "error")
        return redirect(url_for("purchase_orders"))

    if order["status"] not in ("Ordered", "Partially Received"):
        flash("This purchase order cannot be received.", "error")
        return redirect(url_for("purchase_orders"))

    items = conn.execute(
        """
        SELECT *
        FROM purchase_order_items
        WHERE purchase_order_id = ?
        ORDER BY id
        """,
        (order_id,)
    ).fetchall()

    return render_template(
        "receive_purchase_order.html",
        order=order,
        items=items
    )

@app.route("/activity-log")
@admin_required
def activity_log():
    conn = get_db()

    search = request.args.get("search", "").strip()
    action = request.args.get("action", "").strip()

    start_date = request.args.get("start_date", "").strip()
    end_date = request.args.get("end_date", "").strip()

    allowed_actions = (
        "Product Created",
        "Product Updated",
        "Product Deleted",
        "Stock Updated"
    )

    if action not in allowed_actions:
        action = ""

    for date_value in (start_date, end_date):
        if date_value:
            try:
                datetime.strptime(date_value, "%Y-%m-%d")
            except ValueError:
                start_date = ""
                end_date = ""
                break

    if start_date and end_date and start_date > end_date:
        start_date = ""
        end_date = ""

    conditions = []
    params = []

    if search:
        conditions.append("username LIKE ?")
        params.append(f"%{search}%")

    if action:
        conditions.append("action = ?")
        params.append(action)

    if start_date:
        conditions.append("created_at >= ?")
        params.append(f"{start_date} 00:00:00")

    if end_date:
        conditions.append("created_at <= ?")
        params.append(f"{end_date} 23:59:59")

    # Count matching records
    count_query = "SELECT COUNT(*) FROM activity_logs"

    if conditions:
        count_query += " WHERE " + " AND ".join(conditions)

    total_records = conn.execute(
        count_query, params
    ).fetchone()[0]

    # Pagination settings
    per_page = 10
    total_pages = max(1, (total_records + per_page - 1) // per_page)

    try:
        page = int(request.args.get("page", 1))
    except ValueError:
        page = 1

    page = max(1, min(page, total_pages))
    offset = (page - 1) * per_page

    # Fetch current page records
    query = """
        SELECT username, action, details, created_at
        FROM activity_logs
    """

    if conditions:
        query += " WHERE " + " AND ".join(conditions)

    query += " ORDER BY id DESC LIMIT ? OFFSET ?"

    logs = conn.execute(
        query, params + [per_page, offset]
    ).fetchall()

    return render_template(
        "activity_log.html",
        logs=logs,
        search=search,
        action=action,
        start_date=start_date,
        end_date=end_date,
        page=page,
        total_pages=total_pages,
        total_records=total_records
    )

@app.route(
    "/user-management/<int:user_id>/toggle-status",
    methods=["POST"]
)
@admin_required
def toggle_user_status(user_id):
    conn = get_db()

    if user_id == session["user_id"]:
        flash("You cannot deactivate your own account.", "error")
        return redirect(url_for("user_management"))

    user = conn.execute(
        "SELECT id, username, role, is_active FROM users WHERE id = ?",
        (user_id,)
    ).fetchone()

    if not user:
        flash("User not found.", "error")

    elif user["role"] != "staff":
        flash("Admin accounts cannot be deactivated here.", "error")

    else:
        new_status = 0 if user["is_active"] else 1

        conn.execute(
            "UPDATE users SET is_active = ? WHERE id = ?",
            (new_status, user_id)
        )
        conn.commit()

        if new_status:
            flash(
                f"Account '{user['username']}' activated successfully!",
                "success"
            )
        else:
            flash(
                f"Account '{user['username']}' deactivated successfully!",
                "success"
            )

    return redirect(url_for("user_management"))

@app.route("/")
@login_required
def home():
    conn = get_db()
    is_ajax = request.headers.get("X-Requested-With") == "XMLHttpRequest"

    page = request.args.get("page", 1, type=int)
    per_page = 10
    search = request.args.get("search", "").strip()
    category = request.args.get("category", "all")
    sort = request.args.get("sort", "default")

    if page < 1:
        page = 1

    # Build search and category filters
    filters = []
    filter_params = []

    if search:
        filters.append(
            """
            (
                LOWER(name) LIKE ?
                OR LOWER(category) LIKE ?
                OR LOWER(sku) LIKE ?
            )
            """
        )

        search_value = f"%{search.lower()}%"
        filter_params.extend([
            search_value,
            search_value,
            search_value
        ])

    if category != "all":
        filters.append("LOWER(category) = LOWER(?)")
        filter_params.append(category)

    where_clause = ""
    if filters:
        where_clause = "WHERE " + " AND ".join(filters)

    # Count filtered products
    filtered_products_count = conn.execute(
        f"SELECT COUNT(*) FROM products {where_clause}",
        filter_params
    ).fetchone()[0]

    # Global product count
    total_products = conn.execute(
        "SELECT COUNT(*) FROM products"
    ).fetchone()[0]

    # Calculate pagination
    total_pages = (filtered_products_count + per_page - 1) // per_page

    if total_pages > 0 and page > total_pages:
        page = total_pages

    if total_pages == 0:
        page = 1

    offset = (page - 1) * per_page

    # Sorting options
    sort_options = {
        "default": "id DESC",
        "name-asc": "name COLLATE NOCASE ASC",
        "quantity-asc": "quantity ASC",
        "price-asc": "price ASC",
        "price-desc": "price DESC"
    }

    if sort not in sort_options:
        sort = "default"

    order_by = sort_options[sort]

    # Fetch all available categories
    categories = conn.execute("""
        SELECT DISTINCT category
        FROM products
        ORDER BY category COLLATE NOCASE
    """).fetchall()

    # Fetch products for current page
    products = conn.execute(
        f"""
        SELECT * FROM products
        {where_clause}
        ORDER BY {order_by}
        LIMIT ? OFFSET ?
        """,
        (*filter_params, per_page, offset)
    ).fetchall()

    # Return only product rows and pagination for AJAX requests
    if is_ajax:
        rows_html = render_template(
            "_product_rows.html",
            products=products
        )

        pagination_html = render_template(
            "_pagination.html",
            page=page,
            total_pages=total_pages,
            search=search,
            category=category,
            sort=sort
        )

        return jsonify({
            "rows_html": rows_html,
            "pagination_html": pagination_html,
            "result_count": filtered_products_count,
            "page": page,
            "total_pages": total_pages
        })

    # Global low-stock products
    low_stock_products = conn.execute("""
        SELECT * FROM products
        WHERE quantity > 0
        AND quantity <= reorder_level
        ORDER BY id DESC
    """).fetchall()

    # Batch expiry alerts (Admin only)
    expiry_alerts = {
        "expired_batches": 0,
        "expired_units": 0,
        "expiring_batches": 0,
        "expiring_units": 0,
        "expired_products": [],
        "expiring_products": []
    }

    if session.get("role") == "admin":
        today = datetime.utcnow().date().isoformat()
        expiry_limit = (
            datetime.utcnow().date() + timedelta(days=30)
        ).isoformat()

        expiry_summary = conn.execute(
            """
            SELECT
                SUM(
                    CASE
                        WHEN quantity > 0 AND expiry_date < ?
                        THEN 1 ELSE 0
                    END
                ) AS expired_batches,
                SUM(
                    CASE
                        WHEN quantity > 0 AND expiry_date < ?
                        THEN quantity ELSE 0
                    END
                ) AS expired_units,
                SUM(
                    CASE
                        WHEN quantity > 0
                        AND expiry_date >= ?
                        AND expiry_date <= ?
                        THEN 1 ELSE 0
                    END
                ) AS expiring_batches,
                SUM(
                    CASE
                        WHEN quantity > 0
                        AND expiry_date >= ?
                        AND expiry_date <= ?
                        THEN quantity ELSE 0
                    END
                ) AS expiring_units
            FROM product_batches
            """,
            (
                today, today,
                today, expiry_limit,
                today, expiry_limit
            )
        ).fetchone()

        expiry_alerts.update({
            "expired_batches": expiry_summary["expired_batches"] or 0,
            "expired_units": expiry_summary["expired_units"] or 0,
            "expiring_batches": expiry_summary["expiring_batches"] or 0,
            "expiring_units": expiry_summary["expiring_units"] or 0
        })

        expiry_alerts["expired_products"] = conn.execute(
            """
            SELECT
                p.name AS product_name,
                p.sku,
                b.batch_number,
                b.expiry_date,
                b.quantity
            FROM product_batches b
            JOIN products p ON p.id = b.product_id
            WHERE b.quantity > 0 AND b.expiry_date < ?
            ORDER BY b.expiry_date ASC
            LIMIT 5
            """,
            (today,)
        ).fetchall()

        expiry_alerts["expiring_products"] = conn.execute(
            """
            SELECT
                p.name AS product_name,
                p.sku,
                b.batch_number,
                b.expiry_date,
                b.quantity
            FROM product_batches b
            JOIN products p ON p.id = b.product_id
            WHERE b.quantity > 0
              AND b.expiry_date >= ?
              AND b.expiry_date <= ?
            ORDER BY b.expiry_date ASC
            LIMIT 5
            """,
            (today, expiry_limit)
        ).fetchall()

    # Global out-of-stock products
    out_of_stock_products = conn.execute("""
        SELECT * FROM products
        WHERE quantity = 0
        ORDER BY id DESC
    """).fetchall()

    low_stock = conn.execute("""
        SELECT COUNT(*) FROM products
        WHERE quantity > 0
        AND quantity <= reorder_level
    """).fetchone()[0]

    out_of_stock = conn.execute("""
        SELECT COUNT(*) FROM products
        WHERE quantity = 0
    """).fetchone()[0]

    total_inventory_value = conn.execute("""
        SELECT COALESCE(SUM(quantity * price), 0)
        FROM products
    """).fetchone()[0]

    # Category-wise inventory analytics
    category_analytics = conn.execute("""
        SELECT
            category,
            COUNT(*) AS product_count,
            SUM(quantity) AS total_quantity,
            SUM(quantity * price) AS inventory_value
        FROM products
        GROUP BY category
        ORDER BY inventory_value DESC
    """).fetchall()

    # Stock movement analytics (Admin only, last 7 days)
    stock_movement_analytics = []

    if session.get("role") == "admin":
        movement_rows = conn.execute("""
            SELECT
                DATE(created_at) AS movement_date,
                SUM(
                    CASE WHEN action = 'Stock In'
                    THEN quantity_change ELSE 0 END
                ) AS stock_in,
                SUM(
                    CASE WHEN action = 'Stock Out'
                    THEN quantity_change ELSE 0 END
                ) AS stock_out
            FROM stock_movements
            WHERE action IN ('Stock In', 'Stock Out')
              AND DATE(created_at) >= DATE('now', '-6 days')
              AND DATE(created_at) <= DATE('now')
            GROUP BY DATE(created_at)
        """).fetchall()

        movement_by_date = {
            row["movement_date"]: row
            for row in movement_rows
        }

        for days_ago in range(6, -1, -1):
            movement_date = datetime.utcnow().date() - timedelta(days=days_ago)
            date_key = movement_date.isoformat()
            movement = movement_by_date.get(date_key)

            stock_movement_analytics.append({
                "date": date_key,
                "label": movement_date.strftime("%d %b"),
                "stock_in": movement["stock_in"] if movement else 0,
                "stock_out": movement["stock_out"] if movement else 0
            })

    # Business Intelligence Dashboard (Admin only)
    business_intelligence = {}

    if session.get("role") == "admin":
        # Prepare last 6 months
        current_date = datetime.utcnow().date()
        month_keys = []

        for months_ago in range(5, -1, -1):
            year = current_date.year
            month = current_date.month - months_ago

            while month <= 0:
                month += 12
                year -= 1

            month_keys.append(f"{year:04d}-{month:02d}")

        start_date = month_keys[0] + "-01"

        # Monthly completed sales revenue
        sales_rows = conn.execute("""
            SELECT
                SUBSTR(invoice_date, 1, 7) AS month,
                COALESCE(SUM(total), 0) AS revenue
            FROM sales_invoices
            WHERE status = 'Completed'
              AND invoice_date >= ?
            GROUP BY SUBSTR(invoice_date, 1, 7)
        """, (start_date,)).fetchall()

        sales_by_month = {
            row["month"]: row["revenue"]
            for row in sales_rows
        }

        # Monthly received purchase value (grouped by PO date)
        purchase_rows = conn.execute("""
            SELECT
                SUBSTR(po.order_date, 1, 7) AS month,
                COALESCE(
                    SUM(items.received_quantity * items.unit_price),
                    0
                ) AS purchase_value
            FROM purchase_orders po
            JOIN purchase_order_items items
                ON items.purchase_order_id = po.id
            WHERE po.status IN ('Partially Received', 'Received')
              AND po.order_date >= ?
            GROUP BY SUBSTR(po.order_date, 1, 7)
        """, (start_date,)).fetchall()

        purchases_by_month = {
            row["month"]: row["purchase_value"]
            for row in purchase_rows
        }

        monthly_business_data = []

        for month_key in month_keys:
            monthly_business_data.append({
                "month": month_key,
                "sales": sales_by_month.get(month_key, 0),
                "purchases": purchases_by_month.get(month_key, 0)
            })

        # Top 5 selling products (gross units sold)
        top_selling_products = conn.execute("""
            SELECT
                items.product_name,
                SUM(items.quantity) AS total_sold,
                SUM(items.line_total) AS total_revenue
            FROM sales_invoice_items items
            JOIN sales_invoices invoices
                ON invoices.id = items.invoice_id
            WHERE invoices.status = 'Completed'
            GROUP BY items.product_name
            ORDER BY total_sold DESC, total_revenue DESC
            LIMIT 5
        """).fetchall()

        business_intelligence = {
            "monthly_data": monthly_business_data,
            "top_selling_products": top_selling_products
        }

    return render_template(
        "index.html",
        products=products,
        categories=categories,
        page=page,
        total_pages=total_pages,
        search=search,
        category=category,
        sort=sort,
        total_products=total_products,
        filtered_products_count=filtered_products_count,
        low_stock=low_stock,
        out_of_stock=out_of_stock,
        total_inventory_value=total_inventory_value,
        low_stock_products=low_stock_products,
        out_of_stock_products=out_of_stock_products,
        category_analytics=category_analytics,
        stock_movement_analytics=stock_movement_analytics,
        business_intelligence=business_intelligence,
        expiry_alerts=expiry_alerts
    )

def safe_csv_cell(value):
    value = str(value) if value is not None else ""

    # Prevent spreadsheet formula injection
    check_value = value.lstrip()

    if check_value.startswith(("=", "+", "-", "@", "\t", "\r", "\n")):
        return "'" + value

    return value

@app.route("/export-inventory")
@admin_required
def export_inventory():
    conn = get_db()

    products = conn.execute(
        """
        SELECT id, sku, name, category, quantity, price, reorder_level
        FROM products
        ORDER BY id ASC
        """
    ).fetchall()

    output = io.StringIO()
    writer = csv.writer(output)

    writer.writerow([
        "Product ID",
        "SKU",
        "Product Name",
        "Category",
        "Quantity",
        "Unit Price (INR)",
        "Reorder Level",
        "Inventory Value (INR)"
    ])

    for product in products:
        writer.writerow([
            product["id"],
            safe_csv_cell(product["sku"]),
            safe_csv_cell(product["name"]),
            safe_csv_cell(product["category"]),
            product["quantity"],
            f'{product["price"]:.2f}',
            product["reorder_level"],
            f'{product["quantity"] * product["price"]:.2f}'
        ])

    csv_data = "\ufeff" + output.getvalue()
    output.close()

    return Response(
        csv_data,
        mimetype="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": "attachment; filename=stocktrack_inventory.csv"
        }
    )

@app.route("/import-inventory", methods=["POST"])
@admin_required
def import_inventory():
    if "file" not in request.files:
        flash("Please select a CSV file.")
        return redirect(url_for("home"))

    file = request.files["file"]

    if file.filename == "":
        flash("No file selected.")
        return redirect(url_for("home"))

    if not file.filename.lower().endswith(".csv"):
        flash("Please upload a valid CSV file.")
        return redirect(url_for("home"))

    try:
        csv_content = file.read().decode("utf-8-sig")

        if not csv_content.strip():
            flash("The CSV file is empty.")
            return redirect(url_for("home"))

        reader = csv.DictReader(io.StringIO(csv_content))

        required_columns = {
            "Product Name",
            "Category",
            "Quantity",
            "Unit Price (INR)"
        }

        if not reader.fieldnames:
            flash("Invalid CSV file: headers are missing.")
            return redirect(url_for("home"))

        reader.fieldnames = [header.strip() for header in reader.fieldnames]

        if not required_columns.issubset(set(reader.fieldnames)):
            flash("Invalid CSV format. Please use a StockTrack inventory CSV.")
            return redirect(url_for("home"))

        # Reject CSV files containing more than 1,000 data rows
        csv_rows = list(reader)

        if len(csv_rows) > MAX_CSV_ROWS:
            flash("CSV file exceeds the maximum limit of 1,000 data rows.")
            return redirect(url_for("home"))

        conn = get_db()

        imported = 0
        duplicates = 0
        invalid = 0

        for row in csv_rows:
            name = (row.get("Product Name") or "").strip()
            category = (row.get("Category") or "").strip()

            try:
                quantity = int(row.get("Quantity", ""))
                price = float(row.get("Unit Price (INR)", ""))
                reorder_level = int(
                    row.get("Reorder Level") or 5
                )

                if (
                    not name
                    or not category
                    or quantity < 0
                    or reorder_level < 0
                    or not math.isfinite(price)
                    or price < 0
                ):
                    invalid += 1
                    continue

            except (ValueError, TypeError):
                invalid += 1
                continue

            existing_product = conn.execute(
                """
                SELECT id FROM products
                WHERE LOWER(name) = LOWER(?)
                AND LOWER(category) = LOWER(?)
                """,
                (name, category)
            ).fetchone()

            if existing_product:
                duplicates += 1
                continue

            cursor = conn.execute(
                """
                INSERT INTO products (
                    name, category, quantity, price, reorder_level
                )
                VALUES (?, ?, ?, ?, ?)
                """,
                (name, category, quantity, price, reorder_level)
            )

            product_id = cursor.lastrowid
            sku = f"ST-{product_id:04d}"

            conn.execute(
                "UPDATE products SET sku = ? WHERE id = ?",
                (sku, product_id)
            )

            imported += 1

        conn.commit()
        flash(
            f"CSV import complete! Imported: {imported}, "
            f"Duplicates skipped: {duplicates}, Invalid rows skipped: {invalid}."
        )

    except UnicodeDecodeError:
        flash("Unable to read this file. Please upload a UTF-8 CSV file.")

    except csv.Error:
        flash("There was an error reading the CSV file.")

    return redirect(url_for("home"))

def log_activity(conn, action, details):
    conn.execute(
        """
        INSERT INTO activity_logs (user_id, username, action, details)
        VALUES (?, ?, ?, ?)
        """,
        (
            session.get("user_id"),
            session.get("username", "Unknown"),
            action,
            details
        )
    )

def create_database_backup():
    os.makedirs(BACKUP_DIR, exist_ok=True)

    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    backup_filename = f"stocktrack_{timestamp}.db"
    backup_path = os.path.join(BACKUP_DIR, backup_filename)

    source_conn = sqlite3.connect(DATABASE_PATH)
    backup_conn = sqlite3.connect(backup_path)

    try:
        source_conn.backup(backup_conn)

    except sqlite3.Error:
        if os.path.exists(backup_path):
            os.remove(backup_path)
        raise

    finally:
        backup_conn.close()
        source_conn.close()

    return backup_path

def get_database_backups():
    os.makedirs(BACKUP_DIR, exist_ok=True)

    backups = []

    for filename in os.listdir(BACKUP_DIR):
        if not BACKUP_FILENAME_PATTERN.fullmatch(filename):
            continue

        backup_path = os.path.join(BACKUP_DIR, filename)

        if os.path.islink(backup_path) or not os.path.isfile(backup_path):
            continue

        try:
            file_stat = os.stat(backup_path)

            backups.append({
                "filename": filename,
                "size": file_stat.st_size,
                "created_at": datetime.fromtimestamp(
                    file_stat.st_mtime
                ).strftime("%d %b %Y, %I:%M %p")
            })

        except OSError:
            app.logger.exception(
                "Unable to read backup file: %s", filename
            )

    backups.sort(
        key=lambda backup: backup["filename"],
        reverse=True
    )

    return backups


def cleanup_old_database_backups():
    backups = get_database_backups()

    for backup in backups[MAX_BACKUPS:]:
        backup_path = os.path.join(
            BACKUP_DIR,
            backup["filename"]
        )

        try:
            os.remove(backup_path)

        except OSError:
            app.logger.exception(
                "Unable to delete old backup: %s",
                backup["filename"]
            )

REQUIRED_BACKUP_TABLES = {
    "products": {
        "id", "name", "category", "quantity", "price", "sku",
        "reorder_level"
    },
    "users": {
        "id", "username", "password_hash", "created_at",
        "role", "is_active", "session_version"
    },
    "stock_movements": {
        "id", "product_id", "original_product_id",
        "product_name", "action", "quantity_change",
        "previous_quantity", "new_quantity", "created_at"
    },
    "activity_logs": {
        "id", "user_id", "username", "action",
        "details", "created_at"
    },
    "login_attempts": {
        "username", "ip_address", "failed_attempts",
        "locked_until"
    },
    "suppliers": {
        "id", "name", "contact_person", "phone",
        "email", "address", "gst_number", "notes",
        "is_active", "created_at", "updated_at"
    },
    "customers": {
        "id", "name", "contact_person", "phone",
        "email", "address", "gst_number", "notes",
        "is_active", "created_at", "updated_at"
    },
    "sales_invoices": {
        "id", "invoice_number", "customer_id", "status",
        "invoice_date", "notes", "subtotal", "total",
        "created_at", "updated_at"
    },
    "sales_invoice_items": {
        "id", "invoice_id", "product_id", "product_name",
        "quantity", "unit_price", "line_total"
    },
    "sales_returns": {
        "id", "return_number", "invoice_id", "reason",
        "return_date", "total_refund", "created_at"
    },
    "sales_return_items": {
        "id", "return_id", "invoice_item_id", "product_id",
        "product_name", "quantity", "unit_price",
        "refund_amount"
    },
    "purchase_orders": {
        "id", "po_number", "supplier_id", "status",
        "order_date", "expected_date", "notes",
        "subtotal", "total", "created_at", "updated_at"
    },
    "purchase_order_items": {
        "id", "purchase_order_id", "product_id",
        "product_name", "quantity", "received_quantity",
        "unit_price", "line_total"
    },
    "product_batches": {
        "id", "product_id", "batch_number",
        "manufacturing_date", "expiry_date",
        "quantity", "received_at", "created_at"
    },
    "sales_invoice_batch_items": {
        "id", "invoice_item_id", "batch_id",
        "quantity", "created_at"
    },
    "sales_return_batch_items": {
        "id", "return_item_id", "batch_id",
        "quantity", "created_at"
    },
}

def validate_backup_database(database_path):
    conn = sqlite3.connect(database_path)

    try:
        integrity = conn.execute(
            "PRAGMA integrity_check"
        ).fetchone()

        if not integrity or integrity[0] != "ok":
            return False

        tables = {
            row[0]
            for row in conn.execute(
                """
                SELECT name
                FROM sqlite_master
                WHERE type = 'table'
                AND name NOT LIKE 'sqlite_%'
                """
            ).fetchall()
        }

        if tables != set(REQUIRED_BACKUP_TABLES.keys()):
            return False

        for table_name, required_columns in REQUIRED_BACKUP_TABLES.items():
            columns = {
                row[1]
                for row in conn.execute(
                    f'PRAGMA table_info("{table_name}")'
                ).fetchall()
            }

            if not required_columns.issubset(columns):
                return False

        invalid_objects = conn.execute(
            """
            SELECT name
            FROM sqlite_master
            WHERE type IN ('trigger', 'view')
            """
        ).fetchall()

        if invalid_objects:
            return False

        foreign_key_errors = conn.execute(
            "PRAGMA foreign_key_check"
        ).fetchall()

        if foreign_key_errors:
            return False

        return True

    except sqlite3.Error:
        return False

    finally:
        conn.close()

@app.route("/database-backup", methods=["GET", "POST"])
@admin_required
def database_backup():
    if request.method == "POST":
        try:
            backup_path = create_database_backup()
            cleanup_old_database_backups()

            conn = get_db()
            log_activity(
                conn,
                "Database Backup Created",
                os.path.basename(backup_path)
            )
            conn.commit()

            return send_file(
                backup_path,
                mimetype="application/x-sqlite3",
                as_attachment=True,
                download_name=os.path.basename(backup_path)
            )

        except (sqlite3.Error, OSError):
            app.logger.exception("Database backup failed.")
            flash("Database backup failed. Please try again.", "error")
            return redirect(url_for("database_backup"))

    backups = get_database_backups()

    return render_template(
        "database_backup.html",
        backups=backups
    )

@app.route("/database-backup/download/<filename>")
@admin_required
def download_database_backup(filename):
    if not BACKUP_FILENAME_PATTERN.fullmatch(filename):
        flash("Invalid backup filename.", "error")
        return redirect(url_for("database_backup"))

    backup_path = os.path.join(BACKUP_DIR, filename)

    if (
        os.path.islink(backup_path)
        or not os.path.isfile(backup_path)
    ):
        flash("Backup file not found.", "error")
        return redirect(url_for("database_backup"))

    return send_file(
        backup_path,
        mimetype="application/x-sqlite3",
        as_attachment=True,
        download_name=filename
    )

@app.route("/database-backup/delete/<filename>", methods=["POST"])
@admin_required
def delete_database_backup(filename):
    if not BACKUP_FILENAME_PATTERN.fullmatch(filename):
        flash("Invalid backup filename.", "error")
        return redirect(url_for("database_backup"))

    backup_path = os.path.join(BACKUP_DIR, filename)

    if (
        os.path.islink(backup_path)
        or not os.path.isfile(backup_path)
    ):
        flash("Backup file not found.", "error")
        return redirect(url_for("database_backup"))

    try:
        os.remove(backup_path)

        conn = get_db()
        log_activity(
            conn,
            "Database Backup Deleted",
            filename
        )
        conn.commit()

        flash("Backup deleted successfully.", "success")

    except (OSError, sqlite3.Error):
        app.logger.exception("Database backup deletion failed.")
        flash("Unable to delete backup.", "error")

    return redirect(url_for("database_backup"))

@app.route("/database-restore", methods=["GET", "POST"])
@admin_required
def database_restore():
    if request.method == "POST":
        uploaded_file = request.files.get("backup_file")

        if not uploaded_file or not uploaded_file.filename:
            flash("Please select a backup file.", "error")
            return redirect(url_for("database_restore"))

        if not uploaded_file.filename.lower().endswith(".db"):
            flash("Only SQLite .db backup files are allowed.", "error")
            return redirect(url_for("database_restore"))

        os.makedirs(BACKUP_DIR, exist_ok=True)

        temp_file = tempfile.NamedTemporaryFile(
            suffix=".db",
            dir=BACKUP_DIR,
            delete=False
        )
        temp_path = temp_file.name
        temp_file.close()

        safety_backup_path = None
        restore_completed = False

        try:
            uploaded_file.save(temp_path)

            if not validate_backup_database(temp_path):
                flash("Invalid or incompatible backup file.", "error")
                return redirect(url_for("database_restore"))

            safety_backup_path = create_database_backup()

            conn = get_db()
            conn.commit()

            source_conn = sqlite3.connect(temp_path)

            try:
                source_conn.backup(conn)
                conn.commit()
                restore_completed = True

            except Exception:
                conn.rollback()
                app.logger.exception("Database restore operation failed.")

                recovery_conn = sqlite3.connect(safety_backup_path)

                try:
                    recovery_conn.backup(conn)
                    conn.commit()
                except Exception:
                    conn.rollback()
                    app.logger.exception(
                        "CRITICAL: Automatic database recovery failed."
                    )
                    raise
                finally:
                    recovery_conn.close()

                raise

            finally:
                source_conn.close()

            # Log separately so logging failure cannot misreport restoration.
            try:
                conn.execute(
                    """
                    INSERT INTO activity_logs
                    (user_id, username, action, details)
                    VALUES (NULL, ?, ?, ?)
                    """,
                    (
                        session.get("username", "Unknown"),
                        "Database Restored",
                        "Database restored from uploaded backup."
                    )
                )
                conn.commit()

            except sqlite3.Error:
                conn.rollback()
                app.logger.exception(
                    "Database restored, but activity logging failed."
                )

            session.clear()

            try:
                cleanup_old_database_backups()
            except Exception:
                app.logger.exception(
                    "Backup retention cleanup failed after database restore."
                )

            flash(
                "Database restored successfully. Please log in again.",
                "success"
            )

            return redirect(url_for("login"))

        except Exception:
            app.logger.exception("Database restore failed.")
            flash(
                "Database restore failed. Check the backup and server logs.",
                "error"
            )
            return redirect(url_for("database_restore"))

        finally:
            if os.path.exists(temp_path):
                os.remove(temp_path)

    return render_template("database_restore.html")

@app.route("/add-product", methods=["POST"])
@admin_required
def add_product():
    name = request.form["name"].strip()
    category = request.form["category"].strip()
    if not name or not category:
        flash("Product name and category cannot be empty.", "error")
        return redirect(url_for("home"))

    try:
        quantity = int(request.form["quantity"])
        price = float(request.form["price"])
        reorder_level = int(
            request.form.get("reorder_level", "5")
        )
    except (ValueError, TypeError):
        flash(
            "Quantity and reorder level must be whole numbers, "
            "and price must be valid.",
            "error"
        )
        return redirect(url_for("home"))

    if (
        quantity < 0
        or reorder_level < 0
        or not math.isfinite(price)
        or price < 0
    ):
        flash("Quantity must be non-negative and price must be a valid non-negative number.", "error")
        return redirect(url_for("home"))

    conn = get_db()

    existing_product = conn.execute(
        """SELECT id FROM products
           WHERE LOWER(name) = LOWER(?)
           AND LOWER(category) = LOWER(?)""",
        (name, category)
    ).fetchone()

    if existing_product:
        flash("Duplicate product! This product already exists in this category.", "error")
        return redirect(url_for("home"))

    cursor = conn.execute(
        """
        INSERT INTO products (
            name, category, quantity, price, reorder_level
        )
        VALUES (?, ?, ?, ?, ?)
        """,
        (name, category, quantity, price, reorder_level)
    )

    product_id = cursor.lastrowid
    sku = f"ST-{product_id:04d}"

    conn.execute(
        "UPDATE products SET sku = ? WHERE id = ?",
        (sku, product_id)
    )

    log_activity(
        conn,
        "Product Created",
        f"Created product '{name}' (SKU: {sku}, ID: {product_id})"
    )
    conn.commit()
    flash("Product added successfully!", "success")
    return redirect(url_for("home"))

@app.route("/delete-product/<int:product_id>", methods=["POST"])
@admin_required
def delete_product(product_id):
    conn = get_db()

    product = conn.execute(
        """
        SELECT name, category, quantity, price, sku
        FROM products
        WHERE id = ?
        """,
        (product_id,)
    ).fetchone()

    if product is None:
        flash("Product not found.", "error")
        return redirect(url_for("home"))

    name, category, quantity, price, sku = product

    batch_count = conn.execute(
        """
        SELECT COUNT(*)
        FROM product_batches
        WHERE product_id = ?
        """,
        (product_id,)
    ).fetchone()[0]

    if batch_count > 0:
        flash(
            "Product cannot be deleted because batch records exist. "
            "Preserve batch history for inventory tracking.",
            "error"
        )
        return redirect(url_for("home"))

    log_activity(
        conn,
        "Product Deleted",
        (
            f"Deleted product ID {product_id} (SKU: {sku}). "
            f"Name='{name}', Category='{category}', "
            f"Quantity={quantity}, Price={price}."
        )
    )

    conn.execute(
        "DELETE FROM products WHERE id = ?",
        (product_id,)
    )

    conn.commit()
    flash("Product deleted successfully!", "success")
    return redirect(url_for("home"))


@app.route("/edit-product/<int:product_id>", methods=["POST"])
@admin_required
def edit_product(product_id):
    name = request.form["name"].strip()
    category = request.form["category"].strip()

    if not name or not category:
        flash("Product name and category cannot be empty.", "error")
        return redirect(url_for("home"))

    try:
        quantity = int(request.form["quantity"])
        price = float(request.form["price"])
        reorder_level = int(
            request.form.get("reorder_level", "5")
        )
    except (ValueError, TypeError):
        flash(
            "Quantity and reorder level must be whole numbers, "
            "and price must be valid.",
            "error"
        )
        return redirect(url_for("home"))

    if (
        quantity < 0
        or reorder_level < 0
        or not math.isfinite(price)
        or price < 0
    ):
        flash(
            "Quantity, price and reorder level must be non-negative.",
            "error"
        )
        return redirect(url_for("home"))

    conn = get_db()

    existing_product = conn.execute("""
        SELECT id FROM products
        WHERE LOWER(name) = LOWER(?)
        AND LOWER(category) = LOWER(?)
        AND id != ?
    """, (name, category, product_id)).fetchone()

    if existing_product:
        flash("Duplicate product! This product already exists in this category.", "error")
        return redirect(url_for("home"))

    old_product = conn.execute(
        """
        SELECT name, category, quantity, price, sku
        FROM products
        WHERE id = ?
        """,
        (product_id,)
    ).fetchone()

    if old_product is None:
        flash("Product not found.", "error")
        return redirect(url_for("home"))

    old_name, old_category, previous_quantity, old_price, old_sku = old_product

    batch_total = conn.execute(
        """
        SELECT COALESCE(SUM(quantity), 0)
        FROM product_batches
        WHERE product_id = ?
        """,
        (product_id,)
    ).fetchone()[0]

    if quantity < batch_total:
        flash(
            f"Product quantity cannot be less than its batch stock "
            f"({batch_total}).",
            "error"
        )
        return redirect(url_for("home"))
    conn.execute("""
        UPDATE products
        SET name = ?,
            category = ?,
            quantity = ?,
            price = ?,
            reorder_level = ?
        WHERE id = ?
    """, (
        name,
        category,
        quantity,
        price,
        reorder_level,
        product_id
    ))

    if quantity != previous_quantity:
        conn.execute("""
            INSERT INTO stock_movements
            (product_id, original_product_id, product_name, action,
             quantity_change, previous_quantity, new_quantity)
            VALUES (?, ?, ?, ?, ?, ?, ?)
        """, (
            product_id,
            product_id,
            name,
            "Edit",
            abs(quantity - previous_quantity),
            previous_quantity,
            quantity
        ))

    log_activity(
        conn,
        "Product Updated",
        (
            f"Updated product ID {product_id} (SKU: {old_sku}). "
            f"Old: Name='{old_name}', Category='{old_category}', "
            f"Quantity={previous_quantity}, Price={old_price}. "
            f"New: Name='{name}', Category='{category}', "
            f"Quantity={quantity}, Price={price}."
        )
    )

    conn.commit()

    flash("Product updated successfully!", "success")
    return redirect(url_for("home"))

@app.route("/update-stock/<int:product_id>", methods=["POST"])
@login_required
def update_stock(product_id):
    try:
        quantity_change = int(request.form["quantity_change"])
    except (ValueError, KeyError):
        flash("Please enter a valid whole number.", "error")
        return redirect(url_for("home"))

    if quantity_change <= 0:
        flash("Quantity must be greater than zero.", "error")
        return redirect(url_for("home"))

    action = request.form.get("action")
    if action not in ("in", "out"):
        flash("Invalid stock action.", "error")
        return redirect(url_for("home"))

    conn = get_db()

    try:
        conn.execute("BEGIN IMMEDIATE")

        product = conn.execute(
            "SELECT name, quantity, sku FROM products WHERE id = ?",
            (product_id,)
        ).fetchone()

        if product is None:
            conn.rollback()
            flash("Product not found.", "error")
            return redirect(url_for("home"))

        product_name, current_quantity, product_sku = product

        # Fetch existing batch stock in FEFO order.
        batches = conn.execute(
            """
            SELECT id, quantity
            FROM product_batches
            WHERE product_id = ?
              AND quantity > 0
            ORDER BY expiry_date ASC, id ASC
            """,
            (product_id,)
        ).fetchall()

        batch_total = sum(
            batch["quantity"] for batch in batches
        )

        # Stock not assigned to any batch is legacy stock.
        legacy_quantity = current_quantity - batch_total

        if legacy_quantity < 0:
            conn.rollback()
            flash(
                "Batch stock exceeds total product stock. "
                "Please review inventory.",
                "error"
            )
            return redirect(url_for("home"))

        if action == "out":
            if quantity_change > current_quantity:
                conn.rollback()
                flash(
                    "Stock out quantity cannot exceed available stock.",
                    "error"
                )
                return redirect(url_for("home"))

            remaining_to_deduct = quantity_change

            # Deduct batch stock using FEFO.
            for batch in batches:
                if remaining_to_deduct <= 0:
                    break

                deduct_quantity = min(
                    remaining_to_deduct,
                    batch["quantity"]
                )

                conn.execute(
                    """
                    UPDATE product_batches
                    SET quantity = quantity - ?
                    WHERE id = ?
                      AND quantity >= ?
                    """,
                    (
                        deduct_quantity,
                        batch["id"],
                        deduct_quantity
                    )
                )

                remaining_to_deduct -= deduct_quantity

            new_quantity = current_quantity - quantity_change
            movement_action = "Stock Out"

        else:
            # Stock In is added to legacy unbatched stock.
            new_quantity = current_quantity + quantity_change
            movement_action = "Stock In"

        conn.execute(
            "UPDATE products SET quantity = ? WHERE id = ?",
            (new_quantity, product_id)
        )

        conn.execute("""
            INSERT INTO stock_movements
            (product_id, original_product_id, product_name, action,
             quantity_change, previous_quantity, new_quantity)
            VALUES (?, ?, ?, ?, ?, ?, ?)
        """, (
            product_id,
            product_id,
            product_name,
            movement_action,
            quantity_change,
            current_quantity,
            new_quantity
        ))

        log_activity(
            conn,
            "Stock Updated",
            (
                f"{movement_action} for product '{product_name}' "
                f"(SKU: {product_sku}, ID: {product_id}). "
                f"Quantity changed by {quantity_change}. "
                f"Previous stock: {current_quantity}, "
                f"New stock: {new_quantity}."
            )
        )

        conn.commit()

    except sqlite3.Error:
        conn.rollback()
        logging.exception("Stock update failed.")
        flash("Unable to update stock. Please try again.", "error")
        return redirect(url_for("home"))

    flash("Stock updated successfully!", "success")
    return redirect(url_for("home"))

@app.route("/stock-history")
@login_required
def stock_history():
    conn = get_db()

    search = request.args.get("search", "").strip()
    action = request.args.get("action", "").strip()

    start_date = request.args.get("start_date", "").strip()
    end_date = request.args.get("end_date", "").strip()

    # Validate date inputs.
    try:
        if start_date:
            datetime.strptime(start_date, "%Y-%m-%d")
    except ValueError:
        start_date = ""

    try:
        if end_date:
            datetime.strptime(end_date, "%Y-%m-%d")
    except ValueError:
        end_date = ""

    # Ignore invalid date ranges.
    if start_date and end_date and start_date > end_date:
        start_date = ""
        end_date = ""

    page = request.args.get("page", 1, type=int)
    page = max(page, 1)

    per_page = 10

    query = """
        FROM stock_movements
        WHERE 1 = 1
    """

    params = []

    if search:
        query += " AND product_name LIKE ?"
        params.append(f"%{search}%")

    if action in ("Stock In", "Stock Out", "Edit"):
        query += " AND action = ?"
        params.append(action)

    if start_date:
        query += " AND DATE(created_at) >= DATE(?)"
        params.append(start_date)

    if end_date:
        query += " AND DATE(created_at) <= DATE(?)"
        params.append(end_date)

    total_movements = conn.execute(
        "SELECT COUNT(*) " + query,
        params
    ).fetchone()[0]

    movement_summary = conn.execute(
        """
        SELECT
            SUM(CASE WHEN action = 'Stock In' THEN 1 ELSE 0 END) AS stock_in,
            SUM(CASE WHEN action = 'Stock Out' THEN 1 ELSE 0 END) AS stock_out
        """ + query,
        params
    ).fetchone()

    total_pages = max(
        1,
        (total_movements + per_page - 1) // per_page
    )

    page = min(page, total_pages)

    offset = (page - 1) * per_page

    movements = conn.execute(
        """
        SELECT original_product_id, product_name, action,
               quantity_change, previous_quantity,
               new_quantity, created_at
        """ + query + """
        ORDER BY id DESC
        LIMIT ? OFFSET ?
        """,
        params + [per_page, offset]
    ).fetchall()

    return render_template(
        "stock_history.html",
        movements=movements,
        search=search,
        selected_action=action,
        start_date=start_date,
        end_date=end_date,
        page=page,
        total_pages=total_pages,
        total_movements=total_movements,
        stock_in_count=movement_summary["stock_in"] or 0,
        stock_out_count=movement_summary["stock_out"] or 0
    )

@app.route("/stock-history/export")
@login_required
def export_stock_history():
    conn = get_db()

    search = request.args.get("search", "").strip()
    action = request.args.get("action", "").strip()
    start_date = request.args.get("start_date", "").strip()
    end_date = request.args.get("end_date", "").strip()

    # Validate date inputs.
    try:
        if start_date:
            datetime.strptime(start_date, "%Y-%m-%d")
    except ValueError:
        start_date = ""

    try:
        if end_date:
            datetime.strptime(end_date, "%Y-%m-%d")
    except ValueError:
        end_date = ""

    if start_date and end_date and start_date > end_date:
        start_date = ""
        end_date = ""

    query = """
        SELECT original_product_id, product_name, action,
               quantity_change, previous_quantity,
               new_quantity, created_at
        FROM stock_movements
        WHERE 1 = 1
    """

    params = []

    if search:
        query += " AND product_name LIKE ?"
        params.append(f"%{search}%")

    if action in ("Stock In", "Stock Out", "Edit"):
        query += " AND action = ?"
        params.append(action)

    if start_date:
        query += " AND DATE(created_at) >= DATE(?)"
        params.append(start_date)

    if end_date:
        query += " AND DATE(created_at) <= DATE(?)"
        params.append(end_date)

    movements = conn.execute(
        query + " ORDER BY id DESC",
        params
    ).fetchall()

    output = io.StringIO()
    writer = csv.writer(output)

    writer.writerow([
        "Product ID",
        "Product Name",
        "Action",
        "Quantity Change",
        "Previous Quantity",
        "New Quantity",
        "Date"
    ])

    for movement in movements:
        writer.writerow([
            movement["original_product_id"],
            safe_csv_cell(movement["product_name"]),
            safe_csv_cell(movement["action"]),
            movement["quantity_change"],
            movement["previous_quantity"],
            movement["new_quantity"],
            movement["created_at"]
        ])

    csv_data = "\ufeff" + output.getvalue()
    output.close()

    return Response(
        csv_data,
        mimetype="text/csv; charset=utf-8",
        headers={
            "Content-Disposition":
                "attachment; filename=stocktrack_stock_history.csv"
        }
    )

@app.route("/product/<int:product_id>")
@login_required
def product_details(product_id):
    conn = get_db()

    product = conn.execute(
        "SELECT * FROM products WHERE id = ?",
        (product_id,)
    ).fetchone()

    if product is None:
        flash("Product not found.", "error")
        return redirect(url_for("home"))

    movements = conn.execute("""
        SELECT action, quantity_change, previous_quantity,
               new_quantity, created_at
        FROM stock_movements
        WHERE product_id = ?
        ORDER BY id DESC
    """, (product_id,)).fetchall()

    inventory_value = product["quantity"] * product["price"]

    return render_template(
        "product_details.html",
        product=product,
        movements=movements,
        inventory_value=inventory_value
    )

@app.errorhandler(404)
def page_not_found(error):
    return render_template("404.html"), 404

@app.errorhandler(413)
def request_too_large(error):
    return (
        "Upload rejected. Maximum allowed request size is 5 MB.",
        413
    )

@app.errorhandler(500)
def internal_server_error(error):
    return render_template("500.html"), 500

if __name__ == "__main__":
    is_development = os.getenv("APP_ENV", "development").lower() == "development"
    app.run(debug=is_development)