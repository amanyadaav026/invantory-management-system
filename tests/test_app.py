
def test_get_db_creates_missing_database_directory(app, monkeypatch, tmp_path):
    import app as stocktrack_app

    database_path = tmp_path / "nested" / "data" / "inventory.db"

    monkeypatch.setattr(
        stocktrack_app,
        "DATABASE_PATH",
        str(database_path)
    )

    with app.app_context():
        conn = stocktrack_app.get_db()

        assert database_path.parent.is_dir()
        assert database_path.is_file()

def test_login_page_loads(client):
    response = client.get("/login")

    assert response.status_code == 200
    assert b"Login" in response.data

def test_invalid_login_rejected(client):
    response = client.post(
        "/login",
        data={
            "username": "wrong_user",
            "password": "wrong_password"
        },
        follow_redirects=True
    )

    assert response.status_code == 200
    assert b"Invalid username or password" in response.data


def test_dashboard_requires_login(client):
    response = client.get("/")

    assert response.status_code == 302
    assert "/login" in response.location

def test_successful_login(client):
    from app import create_user

    with client.application.app_context():
        assert create_user("test_admin", "TestPassword123!")

    response = client.post(
        "/login",
        data={
            "username": "test_admin",
            "password": "TestPassword123!"
        },
        follow_redirects=True
    )

    assert response.status_code == 200

    with client.session_transaction() as session:
        assert "user_id" in session
        assert session["username"] == "test_admin"

def test_inactive_user_cannot_login(client):
    from app import create_user, get_db

    with client.application.app_context():
        assert create_user("inactive_user", "TestPassword123!")

        conn = get_db()
        conn.execute(
            "UPDATE users SET is_active = 0 WHERE username = ?",
            ("inactive_user",)
        )
        conn.commit()

    response = client.post(
        "/login",
        data={
            "username": "inactive_user",
            "password": "TestPassword123!"
        },
        follow_redirects=True
    )

    assert response.status_code == 200
    assert b"Your account is inactive" in response.data

    with client.session_transaction() as session:
        assert "user_id" not in session

def test_logout_clears_session(client):
    from app import create_user

    with client.application.app_context():
        assert create_user("logout_user", "TestPassword123!")

    # Login first
    client.post(
        "/login",
        data={
            "username": "logout_user",
            "password": "TestPassword123!"
        }
    )

    # Verify user is logged in
    with client.session_transaction() as session:
        assert "user_id" in session

    # Logout
    response = client.post("/logout")

    assert response.status_code == 302
    assert "/login" in response.location

    # Verify session is cleared
    with client.session_transaction() as session:
        assert "user_id" not in session
        assert "username" not in session
        assert "role" not in session

    # Verify dashboard requires login again
    response = client.get("/")

    assert response.status_code == 302
    assert "/login" in response.location

def test_password_change_invalidates_session(client):
    from app import create_user

    with client.application.app_context():
        assert create_user("password_user", "OldPassword123!")

    # Login with old password
    client.post(
        "/login",
        data={
            "username": "password_user",
            "password": "OldPassword123!"
        }
    )

    with client.session_transaction() as session:
        assert "user_id" in session

    # Change password
    response = client.post(
        "/account-settings",
        data={
            "action": "change_password",
            "current_password": "OldPassword123!",
            "new_password": "NewPassword123!",
            "confirm_password": "NewPassword123!"
        }
    )

    assert response.status_code == 302
    assert "/login" in response.location

    # Session must be cleared
    with client.session_transaction() as session:
        assert "user_id" not in session

    # Old password must fail
    response = client.post(
        "/login",
        data={
            "username": "password_user",
            "password": "OldPassword123!"
        },
        follow_redirects=True
    )

    assert b"Invalid username or password" in response.data

    # New password must work
    response = client.post(
        "/login",
        data={
            "username": "password_user",
            "password": "NewPassword123!"
        },
        follow_redirects=True
    )

    assert response.status_code == 200

    with client.session_transaction() as session:
        assert session["username"] == "password_user"
        assert "user_id" in session

def test_staff_cannot_access_admin_pages(client):
    from app import create_user, get_db

    with client.application.app_context():
        assert create_user("staff_user", "StaffPassword123!")

        conn = get_db()
        conn.execute(
            "UPDATE users SET role = 'staff' WHERE username = ?",
            ("staff_user",)
        )
        conn.commit()

    # Login as staff
    client.post(
        "/login",
        data={
            "username": "staff_user",
            "password": "StaffPassword123!"
        }
    )

    # Staff must not access User Management
    response = client.get("/user-management")

    assert response.status_code == 302
    assert "/" in response.location

    # Staff must not access Activity Log
    response = client.get("/activity-log")

    assert response.status_code == 302
    assert "/" in response.location

def test_admin_can_create_database_backup(client):
    import os
    import sqlite3

    from app import create_user, BACKUP_DIR, get_db

    with client.application.app_context():
        assert create_user("backup_admin", "BackupPassword123!")

        conn = get_db()
        conn.execute(
            "UPDATE users SET role = 'admin' WHERE username = ?",
            ("backup_admin",)
        )
        conn.commit()

    # Login as admin
    client.post(
        "/login",
        data={
            "username": "backup_admin",
            "password": "BackupPassword123!"
        }
    )

    # Create database backup
    response = client.post("/database-backup")

    assert response.status_code == 200
    assert response.mimetype == "application/x-sqlite3"
    assert response.headers.get("Content-Disposition", "").startswith(
        "attachment;"
    )

    # Verify backup file exists
    backup_files = os.listdir(BACKUP_DIR)

    assert len(backup_files) == 1

    backup_path = os.path.join(BACKUP_DIR, backup_files[0])

    assert os.path.isfile(backup_path)

    # Verify backup is a valid SQLite database
    backup_conn = sqlite3.connect(backup_path)

    try:
        result = backup_conn.execute(
            "PRAGMA integrity_check"
        ).fetchone()[0]

        assert result == "ok"

        tables = backup_conn.execute(
            """
            SELECT name FROM sqlite_master
            WHERE type = 'table'
            """
        ).fetchall()

        assert len(tables) > 0

    finally:
        backup_conn.close()

    # Verify activity log entry
    with client.application.app_context():
        conn = get_db()

        log = conn.execute(
            """
            SELECT action FROM activity_logs
            WHERE username = ?
            AND action = 'Database Backup Created'
            """,
            ("backup_admin",)
        ).fetchone()

        assert log is not None

def test_staff_cannot_access_database_backup(client):
    from app import create_user

    with client.application.app_context():
        assert create_user("backup_staff", "StaffPassword123!")

    # Login as staff
    client.post(
        "/login",
        data={
            "username": "backup_staff",
            "password": "StaffPassword123!"
        }
    )

    # Staff cannot view backup page
    response = client.get("/database-backup")

    assert response.status_code == 302
    assert "/" in response.location

    # Staff cannot create backup
    response = client.post("/database-backup")

    assert response.status_code == 302
    assert "/" in response.location

def test_invalid_database_backup_rejected(client):
    from app import create_user, get_db

    with client.application.app_context():
        assert create_user("restore_admin", "RestorePassword123!")

        conn = get_db()
        conn.execute(
            "UPDATE users SET role = 'admin' WHERE username = ?",
            ("restore_admin",)
        )
        conn.commit()

    # Login as admin
    client.post(
        "/login",
        data={
            "username": "restore_admin",
            "password": "RestorePassword123!"
        }
    )

    # Upload an invalid SQLite backup
    response = client.post(
        "/database-restore",
        data={
            "backup_file": (
                __import__("io").BytesIO(b"This is not a valid database"),
                "invalid_backup.db"
            )
        },
        content_type="multipart/form-data"
    )

    assert response.status_code == 302
    assert "/database-restore" in response.location

    # Verify database is still accessible
    with client.application.app_context():
        conn = get_db()

        user = conn.execute(
            "SELECT username FROM users WHERE username = ?",
            ("restore_admin",)
        ).fetchone()

        assert user is not None

def test_successful_database_restore(client):
    import io

    from app import create_user, create_database_backup, get_db

    with client.application.app_context():
        assert create_user("restore_admin", "RestorePassword123!")

        conn = get_db()
        conn.execute(
            "UPDATE users SET role = 'admin' WHERE username = ?",
            ("restore_admin",)
        )
        conn.commit()

        # Create backup before adding temporary data
        backup_path = create_database_backup()

        # Add temporary data that should disappear after restore
        assert create_user("temporary_user", "TemporaryPassword123!")

    # Login as admin
    client.post(
        "/login",
        data={
            "username": "restore_admin",
            "password": "RestorePassword123!"
        }
    )

    with open(backup_path, "rb") as backup_file:
        response = client.post(
            "/database-restore",
            data={
                "backup_file": (
                    io.BytesIO(backup_file.read()),
                    "valid_backup.db"
                )
            },
            content_type="multipart/form-data"
        )

    # Restore should redirect to login
    assert response.status_code == 302
    assert "/login" in response.location

    # Verify session was cleared
    with client.session_transaction() as session:
        assert "user_id" not in session

    # Verify temporary user was removed
    with client.application.app_context():
        conn = get_db()

        temporary_user = conn.execute(
            "SELECT id FROM users WHERE username = ?",
            ("temporary_user",)
        ).fetchone()

        assert temporary_user is None

        # Verify original admin account was restored
        admin = conn.execute(
            "SELECT username, role FROM users WHERE username = ?",
            ("restore_admin",)
        ).fetchone()

        assert admin is not None
        assert admin["role"] == "admin"

        # Verify restoration activity was recorded
        log = conn.execute(
            """
            SELECT action FROM activity_logs
            WHERE action = 'Database Restored'
            """
        ).fetchone()

        assert log is not None

def test_admin_can_create_product(client):
    from app import create_user, get_db

    with client.application.app_context():
        assert create_user("product_admin", "ProductPassword123!")

        conn = get_db()
        conn.execute(
            "UPDATE users SET role = 'admin' WHERE username = ?",
            ("product_admin",)
        )
        conn.commit()

    client.post(
        "/login",
        data={
            "username": "product_admin",
            "password": "ProductPassword123!"
        }
    )

    response = client.post(
        "/add-product",
        data={
            "name": "Test Laptop",
            "category": "Electronics",
            "quantity": "10",
            "price": "50000",
            "reorder_level": "12"
        }
    )

    assert response.status_code == 302

    with client.application.app_context():
        conn = get_db()

        product = conn.execute(
            """
            SELECT name, category, quantity, price, sku, reorder_level
            FROM products
            WHERE name = ?
            """,
            ("Test Laptop",)
        ).fetchone()

        assert product is not None
        assert product["category"] == "Electronics"
        assert product["quantity"] == 10
        assert product["reorder_level"] == 12
        assert product["price"] == 50000
        assert product["sku"].startswith("ST-")

        log = conn.execute(
            """
            SELECT action FROM activity_logs
            WHERE action = 'Product Created'
            """
        ).fetchone()

        assert log is not None

def test_duplicate_product_rejected(client):
    from app import create_user, get_db

    with client.application.app_context():
        assert create_user("duplicate_admin", "DuplicatePassword123!")

        conn = get_db()
        conn.execute(
            "UPDATE users SET role = 'admin' WHERE username = ?",
            ("duplicate_admin",)
        )
        conn.commit()

    client.post(
        "/login",
        data={
            "username": "duplicate_admin",
            "password": "DuplicatePassword123!"
        }
    )

    product_data = {
        "name": "Wireless Mouse",
        "category": "Electronics",
        "quantity": "5",
        "price": "799"
    }

    first_response = client.post(
        "/add-product",
        data=product_data
    )

    second_response = client.post(
        "/add-product",
        data=product_data
    )

    assert first_response.status_code == 302
    assert second_response.status_code == 302

    with client.application.app_context():
        conn = get_db()

        products = conn.execute(
            """
            SELECT COUNT(*) AS total
            FROM products
            WHERE LOWER(name) = LOWER(?)
            AND LOWER(category) = LOWER(?)
            """,
            ("Wireless Mouse", "Electronics")
        ).fetchone()

        assert products["total"] == 1

def test_invalid_product_input_rejected(client):
    from app import create_user, get_db

    with client.application.app_context():
        assert create_user("validation_admin", "ValidationPassword123!")

        conn = get_db()
        conn.execute(
            "UPDATE users SET role = 'admin' WHERE username = ?",
            ("validation_admin",)
        )
        conn.commit()

    client.post(
        "/login",
        data={
            "username": "validation_admin",
            "password": "ValidationPassword123!"
        }
    )

    invalid_products = [
        {
            "name": "Negative Quantity",
            "category": "Testing",
            "quantity": "-5",
            "price": "100"
        },
        {
            "name": "Negative Price",
            "category": "Testing",
            "quantity": "5",
            "price": "-100"
        },
        {
            "name": "Invalid Quantity",
            "category": "Testing",
            "quantity": "abc",
            "price": "100"
        },
        {
            "name": "Invalid Price",
            "category": "Testing",
            "quantity": "5",
            "price": "abc"
        }
    ]

    for product_data in invalid_products:
        response = client.post(
            "/add-product",
            data=product_data
        )
        assert response.status_code == 302

    with client.application.app_context():
        conn = get_db()

        count = conn.execute(
            "SELECT COUNT(*) FROM products WHERE category = 'Testing'"
        ).fetchone()[0]

        assert count == 0

def test_staff_cannot_create_product(client):
    from app import create_user, get_db

    with client.application.app_context():
        assert create_user("product_staff", "StaffPassword123!")

    client.post(
        "/login",
        data={
            "username": "product_staff",
            "password": "StaffPassword123!"
        }
    )

    response = client.post(
        "/add-product",
        data={
            "name": "Unauthorized Product",
            "category": "Testing",
            "quantity": "10",
            "price": "500"
        }
    )

    assert response.status_code == 302

    with client.application.app_context():
        conn = get_db()

        product = conn.execute(
            "SELECT id FROM products WHERE name = ?",
            ("Unauthorized Product",)
        ).fetchone()

        assert product is None

def test_admin_can_delete_product(client):
    from app import create_user, get_db

    with client.application.app_context():
        assert create_user("delete_admin", "DeletePassword123!")

        conn = get_db()
        conn.execute(
            "UPDATE users SET role = 'admin' WHERE username = ?",
            ("delete_admin",)
        )

        cursor = conn.execute(
            """
            INSERT INTO products (name, category, quantity, price, sku)
            VALUES (?, ?, ?, ?, ?)
            """,
            ("Delete Test Product", "Testing", 5, 250, "ST-9999")
        )
        product_id = cursor.lastrowid
        conn.commit()

    client.post(
        "/login",
        data={
            "username": "delete_admin",
            "password": "DeletePassword123!"
        }
    )

    response = client.post(
        f"/delete-product/{product_id}"
    )

    assert response.status_code == 302

    with client.application.app_context():
        conn = get_db()

        product = conn.execute(
            "SELECT id FROM products WHERE id = ?",
            (product_id,)
        ).fetchone()

        assert product is None

        log = conn.execute(
            """
            SELECT details FROM activity_logs
            WHERE action = 'Product Deleted'
            """
        ).fetchone()

        assert log is not None
        assert "Delete Test Product" in log["details"]
        assert "ST-9999" in log["details"]

def test_product_with_batches_cannot_be_deleted(client):
    from app import create_user, get_db

    with client.application.app_context():
        assert create_user("batch_delete_admin", "BatchDelete123!")

        conn = get_db()
        conn.execute(
            "UPDATE users SET role = 'admin' WHERE username = ?",
            ("batch_delete_admin",)
        )

        cursor = conn.execute(
            """
            INSERT INTO products (name, category, quantity, price, sku)
            VALUES (?, ?, ?, ?, ?)
            """,
            ("Protected Batch Product", "Testing", 10, 100, "ST-9994")
        )
        product_id = cursor.lastrowid

        conn.execute(
            """
            INSERT INTO product_batches
            (product_id, batch_number, expiry_date, quantity)
            VALUES (?, ?, ?, ?)
            """,
            (product_id, "DELETE-TEST-01", "2027-12-31", 10)
        )
        conn.commit()

    client.post(
        "/login",
        data={
            "username": "batch_delete_admin",
            "password": "BatchDelete123!"
        }
    )

    response = client.post(f"/delete-product/{product_id}")

    assert response.status_code == 302

    with client.application.app_context():
        conn = get_db()

        product = conn.execute(
            "SELECT id FROM products WHERE id = ?",
            (product_id,)
        ).fetchone()

        assert product is not None

def test_admin_can_edit_product(client):
    from app import create_user, get_db

    with client.application.app_context():
        assert create_user("edit_admin", "EditPassword123!")

        conn = get_db()
        conn.execute(
            "UPDATE users SET role = 'admin' WHERE username = ?",
            ("edit_admin",)
        )

        cursor = conn.execute(
            """
            INSERT INTO products (name, category, quantity, price, sku)
            VALUES (?, ?, ?, ?, ?)
            """,
            ("Old Product", "Testing", 5, 100, "ST-9998")
        )
        product_id = cursor.lastrowid
        conn.commit()

    client.post(
        "/login",
        data={
            "username": "edit_admin",
            "password": "EditPassword123!"
        }
    )

    response = client.post(
        f"/edit-product/{product_id}",
        data={
            "name": "Updated Product",
            "category": "Electronics",
            "quantity": "12",
            "price": "250",
            "reorder_level": "15"
        }
    )

    assert response.status_code == 302

    with client.application.app_context():
        conn = get_db()

        product = conn.execute(
            "SELECT * FROM products WHERE id = ?",
            (product_id,)
        ).fetchone()

        assert product["name"] == "Updated Product"
        assert product["category"] == "Electronics"
        assert product["quantity"] == 12
        assert product["reorder_level"] == 15
        assert product["price"] == 250

        movement = conn.execute(
            """
            SELECT * FROM stock_movements
            WHERE product_id = ? AND action = 'Edit'
            """,
            (product_id,)
        ).fetchone()

        assert movement is not None
        assert movement["previous_quantity"] == 5
        assert movement["new_quantity"] == 12

        log = conn.execute(
            """
            SELECT details FROM activity_logs
            WHERE action = 'Product Updated'
            """
        ).fetchone()

        assert log is not None
        assert "Old Product" in log["details"]
        assert "Updated Product" in log["details"]

def test_product_edit_rejects_quantity_below_batch_stock(client):
    from app import create_user, get_db

    with client.application.app_context():
        assert create_user("batch_edit_admin", "BatchEdit123!")

        conn = get_db()
        conn.execute(
            "UPDATE users SET role = 'admin' WHERE username = ?",
            ("batch_edit_admin",)
        )

        cursor = conn.execute(
            """
            INSERT INTO products (name, category, quantity, price, sku)
            VALUES (?, ?, ?, ?, ?)
            """,
            ("Batch Edit Product", "Testing", 20, 100, "ST-9995")
        )
        product_id = cursor.lastrowid

        conn.execute(
            """
            INSERT INTO product_batches
            (product_id, batch_number, expiry_date, quantity)
            VALUES (?, ?, ?, ?)
            """,
            (product_id, "BATCH-EDIT-01", "2027-12-31", 10)
        )
        conn.commit()

    client.post(
        "/login",
        data={
            "username": "batch_edit_admin",
            "password": "BatchEdit123!"
        }
    )

    response = client.post(
        f"/edit-product/{product_id}",
        data={
            "name": "Batch Edit Product",
            "category": "Testing",
            "quantity": "5",
            "price": "100",
            "reorder_level": "5"
        }
    )

    assert response.status_code == 302

    with client.application.app_context():
        conn = get_db()
        product = conn.execute(
            "SELECT quantity FROM products WHERE id = ?",
            (product_id,)
        ).fetchone()

        assert product["quantity"] == 20

def test_duplicate_product_rejected_during_edit(client):
    from app import create_user, get_db

    with client.application.app_context():
        assert create_user("edit_duplicate_admin", "EditDuplicate123!")

        conn = get_db()
        conn.execute(
            "UPDATE users SET role = 'admin' WHERE username = ?",
            ("edit_duplicate_admin",)
        )

        conn.execute(
            """
            INSERT INTO products (name, category, quantity, price, sku)
            VALUES
            ('Product One', 'Electronics', 5, 100, 'ST-9996'),
            ('Product Two', 'Electronics', 10, 200, 'ST-9997')
            """
        )
        conn.commit()

        product = conn.execute(
            "SELECT id FROM products WHERE name = 'Product Two'"
        ).fetchone()

        product_id = product["id"]

    client.post(
        "/login",
        data={
            "username": "edit_duplicate_admin",
            "password": "EditDuplicate123!"
        }
    )

    response = client.post(
        f"/edit-product/{product_id}",
        data={
            "name": "Product One",
            "category": "Electronics",
            "quantity": "15",
            "price": "300"
        }
    )

    assert response.status_code == 302

    with client.application.app_context():
        conn = get_db()

        product = conn.execute(
            "SELECT name, quantity, price FROM products WHERE id = ?",
            (product_id,)
        ).fetchone()

        assert product["name"] == "Product Two"
        assert product["quantity"] == 10
        assert product["price"] == 200

def test_stock_in_updates_quantity_and_history(client):
    from app import create_user, get_db

    with client.application.app_context():
        assert create_user("stock_in_user", "StockInPassword123!")

        conn = get_db()

        cursor = conn.execute(
            """
            INSERT INTO products (name, category, quantity, price, sku)
            VALUES (?, ?, ?, ?, ?)
            """,
            ("Stock In Product", "Testing", 10, 100, "ST-9995")
        )
        product_id = cursor.lastrowid
        conn.commit()

    client.post(
        "/login",
        data={
            "username": "stock_in_user",
            "password": "StockInPassword123!"
        }
    )

    response = client.post(
        f"/update-stock/{product_id}",
        data={
            "quantity_change": "5",
            "action": "in"
        }
    )

    assert response.status_code == 302

    with client.application.app_context():
        conn = get_db()

        product = conn.execute(
            "SELECT quantity FROM products WHERE id = ?",
            (product_id,)
        ).fetchone()

        assert product["quantity"] == 15

        movement = conn.execute(
            """
            SELECT * FROM stock_movements
            WHERE product_id = ? AND action = 'Stock In'
            """,
            (product_id,)
        ).fetchone()

        assert movement is not None
        assert movement["quantity_change"] == 5
        assert movement["previous_quantity"] == 10
        assert movement["new_quantity"] == 15

        log = conn.execute(
            """
            SELECT details FROM activity_logs
            WHERE action = 'Stock Updated'
            """
        ).fetchone()

        assert log is not None
        assert "Stock In" in log["details"]

def test_stock_out_updates_quantity_and_history(client):
    from app import create_user, get_db

    with client.application.app_context():
        assert create_user("stock_out_user", "StockOutPassword123!")

        conn = get_db()

        cursor = conn.execute(
            """
            INSERT INTO products (name, category, quantity, price, sku)
            VALUES (?, ?, ?, ?, ?)
            """,
            ("Stock Out Product", "Testing", 20, 150, "ST-9994")
        )
        product_id = cursor.lastrowid
        conn.commit()

    client.post(
        "/login",
        data={
            "username": "stock_out_user",
            "password": "StockOutPassword123!"
        }
    )

    response = client.post(
        f"/update-stock/{product_id}",
        data={
            "quantity_change": "7",
            "action": "out"
        }
    )

    assert response.status_code == 302

    with client.application.app_context():
        conn = get_db()

        product = conn.execute(
            "SELECT quantity FROM products WHERE id = ?",
            (product_id,)
        ).fetchone()

        assert product["quantity"] == 13

        movement = conn.execute(
            """
            SELECT * FROM stock_movements
            WHERE product_id = ? AND action = 'Stock Out'
            """,
            (product_id,)
        ).fetchone()

        assert movement is not None
        assert movement["quantity_change"] == 7
        assert movement["previous_quantity"] == 20
        assert movement["new_quantity"] == 13

def test_manual_stock_out_deducts_batches_using_fefo(client):
    from app import create_user, get_db

    with client.application.app_context():
        assert create_user("batch_stock_user", "BatchStockPassword123!")

        conn = get_db()

        cursor = conn.execute(
            """
            INSERT INTO products (name, category, quantity, price, sku)
            VALUES (?, ?, ?, ?, ?)
            """,
            ("Batch Stock Product", "Testing", 30, 150, "ST-9992")
        )
        product_id = cursor.lastrowid

        # Later expiry batch
        conn.execute(
            """
            INSERT INTO product_batches (
                product_id, batch_number, expiry_date, quantity
            )
            VALUES (?, ?, ?, ?)
            """,
            (product_id, "MANUAL-LATER", "2027-03-15", 10)
        )

        # Earlier expiry batch
        conn.execute(
            """
            INSERT INTO product_batches (
                product_id, batch_number, expiry_date, quantity
            )
            VALUES (?, ?, ?, ?)
            """,
            (product_id, "MANUAL-EARLIER", "2027-01-15", 10)
        )

        conn.commit()

    client.post(
        "/login",
        data={
            "username": "batch_stock_user",
            "password": "BatchStockPassword123!"
        }
    )

    response = client.post(
        f"/update-stock/{product_id}",
        data={
            "quantity_change": "15",
            "action": "out"
        }
    )

    assert response.status_code == 302

    with client.application.app_context():
        conn = get_db()

        product = conn.execute(
            "SELECT quantity FROM products WHERE id = ?",
            (product_id,)
        ).fetchone()

        batches = conn.execute(
            """
            SELECT batch_number, quantity
            FROM product_batches
            WHERE product_id = ?
            ORDER BY expiry_date ASC
            """,
            (product_id,)
        ).fetchall()

        assert product["quantity"] == 15

        # Earlier batch completely consumed.
        assert batches[0]["batch_number"] == "MANUAL-EARLIER"
        assert batches[0]["quantity"] == 0

        # 5 units deducted from later batch.
        assert batches[1]["batch_number"] == "MANUAL-LATER"
        assert batches[1]["quantity"] == 5

def test_manual_stock_out_uses_legacy_stock_after_batches(client):
    from app import create_user, get_db

    with client.application.app_context():
        assert create_user("legacy_stock_user", "LegacyStockPassword123!")

        conn = get_db()

        cursor = conn.execute(
            """
            INSERT INTO products (name, category, quantity, price, sku)
            VALUES (?, ?, ?, ?, ?)
            """,
            ("Legacy Stock Product", "Testing", 30, 100, "ST-9991")
        )
        product_id = cursor.lastrowid

        conn.execute(
            """
            INSERT INTO product_batches (
                product_id, batch_number, expiry_date, quantity
            )
            VALUES (?, ?, ?, ?)
            """,
            (product_id, "LEGACY-BATCH", "2027-02-15", 10)
        )
        conn.commit()

    client.post(
        "/login",
        data={
            "username": "legacy_stock_user",
            "password": "LegacyStockPassword123!"
        }
    )

    response = client.post(
        f"/update-stock/{product_id}",
        data={"quantity_change": "15", "action": "out"}
    )

    assert response.status_code == 302

    with client.application.app_context():
        conn = get_db()

        product = conn.execute(
            "SELECT quantity FROM products WHERE id = ?",
            (product_id,)
        ).fetchone()

        batch = conn.execute(
            "SELECT quantity FROM product_batches WHERE product_id = ?",
            (product_id,)
        ).fetchone()

        assert product["quantity"] == 15
        assert batch["quantity"] == 0

def test_manual_stock_in_adds_to_legacy_stock_only(client):
    from app import create_user, get_db

    with client.application.app_context():
        assert create_user("batch_stock_in_user", "BatchStockIn123!")

        conn = get_db()

        cursor = conn.execute(
            """
            INSERT INTO products (name, category, quantity, price, sku)
            VALUES (?, ?, ?, ?, ?)
            """,
            ("Stock In Batch Product", "Testing", 20, 100, "ST-9990")
        )
        product_id = cursor.lastrowid

        conn.execute(
            """
            INSERT INTO product_batches (
                product_id, batch_number, expiry_date, quantity
            )
            VALUES (?, ?, ?, ?)
            """,
            (product_id, "STOCK-IN-BATCH", "2027-03-15", 10)
        )
        conn.commit()

    client.post(
        "/login",
        data={
            "username": "batch_stock_in_user",
            "password": "BatchStockIn123!"
        }
    )

    response = client.post(
        f"/update-stock/{product_id}",
        data={"quantity_change": "5", "action": "in"}
    )

    assert response.status_code == 302

    with client.application.app_context():
        conn = get_db()

        product = conn.execute(
            "SELECT quantity FROM products WHERE id = ?",
            (product_id,)
        ).fetchone()

        batch = conn.execute(
            "SELECT quantity FROM product_batches WHERE product_id = ?",
            (product_id,)
        ).fetchone()

        assert product["quantity"] == 25
        assert batch["quantity"] == 10

def test_stock_out_cannot_exceed_available_quantity(client):
    from app import create_user, get_db

    with client.application.app_context():
        assert create_user("stock_limit_user", "StockLimitPassword123!")

        conn = get_db()

        cursor = conn.execute(
            """
            INSERT INTO products (name, category, quantity, price, sku)
            VALUES (?, ?, ?, ?, ?)
            """,
            ("Limited Stock Product", "Testing", 5, 100, "ST-9993")
        )
        product_id = cursor.lastrowid
        conn.commit()

    client.post(
        "/login",
        data={
            "username": "stock_limit_user",
            "password": "StockLimitPassword123!"
        }
    )

    response = client.post(
        f"/update-stock/{product_id}",
        data={
            "quantity_change": "10",
            "action": "out"
        }
    )

    assert response.status_code == 302

    with client.application.app_context():
        conn = get_db()

        product = conn.execute(
            "SELECT quantity FROM products WHERE id = ?",
            (product_id,)
        ).fetchone()

        assert product["quantity"] == 5

        movement = conn.execute(
            """
            SELECT id FROM stock_movements
            WHERE product_id = ?
            """,
            (product_id,)
        ).fetchone()

        assert movement is None

def test_invalid_stock_quantity_rejected(client):
    from app import create_user, get_db

    with client.application.app_context():
        assert create_user("invalid_stock_user", "InvalidStockPassword123!")

        conn = get_db()

        cursor = conn.execute(
            """
            INSERT INTO products (name, category, quantity, price, sku)
            VALUES (?, ?, ?, ?, ?)
            """,
            ("Invalid Stock Product", "Testing", 10, 100, "ST-9994")
        )
        product_id = cursor.lastrowid
        conn.commit()

    client.post(
        "/login",
        data={
            "username": "invalid_stock_user",
            "password": "InvalidStockPassword123!"
        }
    )

    for invalid_quantity in ("0", "-5"):
        response = client.post(
            f"/update-stock/{product_id}",
            data={
                "quantity_change": invalid_quantity,
                "action": "out"
            }
        )

        assert response.status_code == 302

    with client.application.app_context():
        conn = get_db()

        product = conn.execute(
            "SELECT quantity FROM products WHERE id = ?",
            (product_id,)
        ).fetchone()

        assert product["quantity"] == 10

        movement = conn.execute(
            """
            SELECT id FROM stock_movements
            WHERE product_id = ?
            """,
            (product_id,)
        ).fetchone()

        assert movement is None

def test_invalid_stock_action_rejected(client):
    from app import create_user, get_db

    with client.application.app_context():
        assert create_user("invalid_action_user", "InvalidActionPassword123!")

        conn = get_db()

        cursor = conn.execute(
            """
            INSERT INTO products (name, category, quantity, price, sku)
            VALUES (?, ?, ?, ?, ?)
            """,
            ("Invalid Action Product", "Testing", 10, 100, "ST-9995")
        )
        product_id = cursor.lastrowid
        conn.commit()

    client.post(
        "/login",
        data={
            "username": "invalid_action_user",
            "password": "InvalidActionPassword123!"
        }
    )

    response = client.post(
        f"/update-stock/{product_id}",
        data={
            "quantity_change": "5",
            "action": "invalid"
        }
    )

    assert response.status_code == 302

    with client.application.app_context():
        conn = get_db()

        product = conn.execute(
            "SELECT quantity FROM products WHERE id = ?",
            (product_id,)
        ).fetchone()

        assert product["quantity"] == 10

        movement = conn.execute(
            """
            SELECT id FROM stock_movements
            WHERE product_id = ?
            """,
            (product_id,)
        ).fetchone()

        assert movement is None

def test_non_numeric_stock_quantity_rejected(client):
    from app import create_user, get_db

    with client.application.app_context():
        assert create_user("numeric_stock_user", "NumericStockPassword123!")

        conn = get_db()

        cursor = conn.execute(
            """
            INSERT INTO products (name, category, quantity, price, sku)
            VALUES (?, ?, ?, ?, ?)
            """,
            ("Numeric Stock Product", "Testing", 10, 100, "ST-9996")
        )
        product_id = cursor.lastrowid
        conn.commit()

    client.post(
        "/login",
        data={
            "username": "numeric_stock_user",
            "password": "NumericStockPassword123!"
        }
    )

    for invalid_quantity in ("abc", "5.5"):
        response = client.post(
            f"/update-stock/{product_id}",
            data={
                "quantity_change": invalid_quantity,
                "action": "in"
            }
        )

        assert response.status_code == 302

    with client.application.app_context():
        conn = get_db()

        product = conn.execute(
            "SELECT quantity FROM products WHERE id = ?",
            (product_id,)
        ).fetchone()

        assert product["quantity"] == 10

        movement = conn.execute(
            """
            SELECT id FROM stock_movements
            WHERE product_id = ?
            """,
            (product_id,)
        ).fetchone()

        assert movement is None

def test_anonymous_user_cannot_update_stock(client):
    from app import get_db

    with client.application.app_context():
        conn = get_db()

        cursor = conn.execute(
            """
            INSERT INTO products (name, category, quantity, price, sku)
            VALUES (?, ?, ?, ?, ?)
            """,
            ("Protected Stock Product", "Testing", 10, 100, "ST-9997")
        )
        product_id = cursor.lastrowid
        conn.commit()

    response = client.post(
        f"/update-stock/{product_id}",
        data={
            "quantity_change": "5",
            "action": "in"
        }
    )

    assert response.status_code == 302
    assert "/login" in response.location

    with client.application.app_context():
        conn = get_db()

        product = conn.execute(
            "SELECT quantity FROM products WHERE id = ?",
            (product_id,)
        ).fetchone()

        assert product["quantity"] == 10

def test_admin_can_import_valid_csv(client):
    import io
    from app import create_user, get_db

    with client.application.app_context():
        assert create_user("csv_admin", "CsvAdminPassword123!")

        conn = get_db()
        conn.execute(
            "UPDATE users SET role = 'admin' WHERE username = ?",
            ("csv_admin",)
        )
        conn.commit()

    client.post(
        "/login",
        data={
            "username": "csv_admin",
            "password": "CsvAdminPassword123!"
        }
    )

    csv_data = (
        "Product Name,Category,Quantity,Unit Price (INR)\n"
        "CSV Test Product,Testing,15,250.50\n"
    )

    response = client.post(
        "/import-inventory",
        data={
            "file": (
                io.BytesIO(csv_data.encode("utf-8")),
                "products.csv"
            )
        },
        content_type="multipart/form-data"
    )

    assert response.status_code == 302

    with client.application.app_context():
        conn = get_db()

        product = conn.execute(
            """
            SELECT name, category, quantity, price, sku
            FROM products
            WHERE name = ?
            """,
            ("CSV Test Product",)
        ).fetchone()

        assert product is not None
        assert product["category"] == "Testing"
        assert product["quantity"] == 15
        assert product["price"] == 250.50
        assert product["sku"].startswith("ST-")

def test_staff_cannot_import_csv(client):
    import io
    from app import create_user, get_db

    with client.application.app_context():
        assert create_user("csv_staff", "CsvStaffPassword123!")

    client.post(
        "/login",
        data={
            "username": "csv_staff",
            "password": "CsvStaffPassword123!"
        }
    )

    csv_data = (
        "Product Name,Category,Quantity,Unit Price (INR)\n"
        "Unauthorized CSV Product,Testing,10,100\n"
    )

    response = client.post(
        "/import-inventory",
        data={
            "file": (
                io.BytesIO(csv_data.encode("utf-8")),
                "products.csv"
            )
        },
        content_type="multipart/form-data"
    )

    assert response.status_code == 302

    with client.application.app_context():
        conn = get_db()

        product = conn.execute(
            "SELECT id FROM products WHERE name = ?",
            ("Unauthorized CSV Product",)
        ).fetchone()

        assert product is None

def test_invalid_csv_format_rejected(client):
    import io
    from app import create_user, get_db

    with client.application.app_context():
        assert create_user("csv_format_admin", "CsvFormatPassword123!")

        conn = get_db()
        conn.execute(
            "UPDATE users SET role = 'admin' WHERE username = ?",
            ("csv_format_admin",)
        )
        conn.commit()

    client.post(
        "/login",
        data={
            "username": "csv_format_admin",
            "password": "CsvFormatPassword123!"
        }
    )

    csv_data = (
        "Name,Type,Amount\n"
        "Invalid Product,Testing,100\n"
    )

    response = client.post(
        "/import-inventory",
        data={
            "file": (
                io.BytesIO(csv_data.encode("utf-8")),
                "invalid.csv"
            )
        },
        content_type="multipart/form-data"
    )

    assert response.status_code == 302

    with client.application.app_context():
        conn = get_db()

        product = conn.execute(
            "SELECT id FROM products WHERE name = ?",
            ("Invalid Product",)
        ).fetchone()

        assert product is None

def test_csv_export_prevents_formula_injection(client):
    from app import create_user, get_db

    with client.application.app_context():
        assert create_user("csv_export_admin", "CsvExportPassword123!")

        conn = get_db()

        conn.execute(
            "UPDATE users SET role = 'admin' WHERE username = ?",
            ("csv_export_admin",)
        )

        conn.execute(
            """
            INSERT INTO products (name, category, quantity, price, sku)
            VALUES (?, ?, ?, ?, ?)
            """,
            ("=1+1", "Testing", 5, 100, "ST-9998")
        )
        conn.commit()

    client.post(
        "/login",
        data={
            "username": "csv_export_admin",
            "password": "CsvExportPassword123!"
        }
    )

    response = client.get("/export-inventory")

    assert response.status_code == 200
    assert response.mimetype == "text/csv"

    csv_content = response.data.decode("utf-8-sig")

    assert "'=1+1" in csv_content
    assert "stocktrack_inventory.csv" in response.headers["Content-Disposition"]

def test_staff_cannot_export_inventory(client):
    from app import create_user

    with client.application.app_context():
        assert create_user("export_staff", "ExportStaffPassword123!")

    client.post(
        "/login",
        data={
            "username": "export_staff",
            "password": "ExportStaffPassword123!"
        }
    )

    response = client.get("/export-inventory")

    assert response.status_code == 302
    assert response.mimetype != "text/csv"

def test_admin_can_access_activity_log(client):
    from app import create_user, get_db

    with client.application.app_context():
        assert create_user(
            "activity_admin",
            "ActivityAdminPassword123!"
        )

        conn = get_db()
        conn.execute(
            "UPDATE users SET role = 'admin' WHERE username = ?",
            ("activity_admin",)
        )
        conn.commit()

    response = client.post(
        "/login",
        data={
            "username": "activity_admin",
            "password": "ActivityAdminPassword123!"
        }
    )

    assert response.status_code == 302

    response = client.get("/activity-log")

    assert response.status_code == 200
    assert b"Activity" in response.data

def test_activity_log_search_by_username(client):
    from app import create_user, get_db

    with client.application.app_context():
        assert create_user(
            "search_admin",
            "SearchAdminPassword123!"
        )

        conn = get_db()

        conn.execute(
            "UPDATE users SET role = 'admin' WHERE username = ?",
            ("search_admin",)
        )

        admin_id = conn.execute(
            "SELECT id FROM users WHERE username = ?",
            ("search_admin",)
        ).fetchone()["id"]

        conn.execute(
            """
            INSERT INTO activity_logs (
                user_id, username, action, details, created_at
            )
            VALUES (?, ?, ?, ?, ?)
            """,
            (
                admin_id,
                "alice_staff",
                "Product Created",
                "Alice created a product",
                "2026-12-15 08:00:00"
            )
        )

        conn.execute(
            """
            INSERT INTO activity_logs (
                user_id, username, action, details, created_at
            )
            VALUES (?, ?, ?, ?, ?)
            """,
            (
                admin_id,
                "bob_staff",
                "Product Created",
                "Bob created a product",
                "2026-12-15 08:01:00"
            )
        )

        conn.commit()

    client.post(
        "/login",
        data={
            "username": "search_admin",
            "password": "SearchAdminPassword123!"
        }
    )

    response = client.get("/activity-log?search=alice_staff")

    assert response.status_code == 200
    assert b"alice_staff" in response.data
    assert b"bob_staff" not in response.data

def test_activity_log_filters_by_action(client):
    from app import create_user, get_db

    with client.application.app_context():
        assert create_user(
            "action_admin",
            "ActionAdminPassword123!"
        )

        conn = get_db()
        conn.execute(
            "UPDATE users SET role = 'admin' WHERE username = ?",
            ("action_admin",)
        )

        conn.execute(
            """
            INSERT INTO activity_logs (
                username, action, details, created_at
            )
            VALUES (?, ?, ?, ?)
            """,
            (
                "aman_user",
                "Product Created",
                "Product was created",
                "2026-12-15 10:00:00"
            )
        )

        conn.execute(
            """
            INSERT INTO activity_logs (
                username, action, details, created_at
            )
            VALUES (?, ?, ?, ?)
            """,
            (
                "aman_user",
                "Product Deleted",
                "Product was deleted",
                "2026-12-15 10:01:00"
            )
        )

        conn.commit()

    client.post(
        "/login",
        data={
            "username": "action_admin",
            "password": "ActionAdminPassword123!"
        }
    )

    response = client.get(
        "/activity-log?action=Product%20Created"
    )

    assert response.status_code == 200
    assert b"Product was created" in response.data
    assert b"Product was deleted" not in response.data

def test_activity_log_filters_by_date_range(client):
    from app import create_user, get_db

    with client.application.app_context():
        assert create_user(
            "date_admin",
            "DateAdminPassword123!"
        )

        conn = get_db()
        conn.execute(
            "UPDATE users SET role = 'admin' WHERE username = ?",
            ("date_admin",)
        )

        conn.execute(
            """
            INSERT INTO activity_logs (
                username, action, details, created_at
            )
            VALUES (?, ?, ?, ?)
            """,
            (
                "aman_user",
                "Product Created",
                "Product created on December 14",
                "2026-12-14 10:00:00"
            )
        )

        conn.execute(
            """
            INSERT INTO activity_logs (
                username, action, details, created_at
            )
            VALUES (?, ?, ?, ?)
            """,
            (
                "aman_user",
                "Product Created",
                "Product created on December 15",
                "2026-12-15 10:00:00"
            )
        )

        conn.commit()

    client.post(
        "/login",
        data={
            "username": "date_admin",
            "password": "DateAdminPassword123!"
        }
    )

    response = client.get(
        "/activity-log?start_date=2026-12-15&end_date=2026-12-15"
    )

    assert response.status_code == 200
    assert b"Product created on December 15" in response.data
    assert b"Product created on December 14" not in response.data

def test_activity_log_ignores_invalid_date(client):
    from app import create_user, get_db

    with client.application.app_context():
        assert create_user(
            "invalid_date_admin",
            "InvalidDatePassword123!"
        )

        conn = get_db()
        conn.execute(
            "UPDATE users SET role = 'admin' WHERE username = ?",
            ("invalid_date_admin",)
        )

        conn.execute(
            """
            INSERT INTO activity_logs (
                username, action, details, created_at
            )
            VALUES (?, ?, ?, ?)
            """,
            (
                "aman_user",
                "Product Created",
                "Valid activity entry",
                "2026-12-15 10:00:00"
            )
        )

        conn.commit()

    client.post(
        "/login",
        data={
            "username": "invalid_date_admin",
            "password": "InvalidDatePassword123!"
        }
    )

    response = client.get(
        "/activity-log?start_date=invalid-date"
    )

    assert response.status_code == 200
    assert b"Valid activity entry" in response.data

def test_activity_log_ignores_reversed_date_range(client):
    from app import create_user, get_db

    with client.application.app_context():
        assert create_user(
            "range_admin",
            "RangeAdminPassword123!"
        )

        conn = get_db()
        conn.execute(
            "UPDATE users SET role = 'admin' WHERE username = ?",
            ("range_admin",)
        )

        for details, date in [
            ("Earlier activity", "2026-12-14 10:00:00"),
            ("Later activity", "2026-12-15 10:00:00")
        ]:
            conn.execute(
                """
                INSERT INTO activity_logs (
                    username, action, details, created_at
                )
                VALUES (?, ?, ?, ?)
                """,
                ("aman_user", "Product Created", details, date)
            )

        conn.commit()

    client.post(
        "/login",
        data={
            "username": "range_admin",
            "password": "RangeAdminPassword123!"
        }
    )

    response = client.get(
        "/activity-log?start_date=2026-12-15&end_date=2026-12-14"
    )

    assert response.status_code == 200
    assert b"Earlier activity" in response.data
    assert b"Later activity" in response.data

def test_activity_log_pagination(client):
    from app import create_user, get_db

    with client.application.app_context():
        assert create_user(
            "pagination_admin",
            "PaginationAdminPassword123!"
        )

        conn = get_db()
        conn.execute(
            "UPDATE users SET role = 'admin' WHERE username = ?",
            ("pagination_admin",)
        )

        for i in range(12):
            conn.execute(
                """
                INSERT INTO activity_logs (
                    username, action, details, created_at
                )
                VALUES (?, ?, ?, ?)
                """,
                (
                    "aman_user",
                    "Product Created",
                    f"Pagination record {i + 1}",
                    f"2026-12-15 10:{i:02d}:00"
                )
            )

        conn.commit()

    client.post(
        "/login",
        data={
            "username": "pagination_admin",
            "password": "PaginationAdminPassword123!"
        }
    )

    response = client.get("/activity-log")

    assert response.status_code == 200
    assert b"Pagination record 12" in response.data
    assert b"Pagination record 3" in response.data
    assert b"Pagination record 2" not in response.data
    assert b"Pagination record 1</" not in response.data

def test_activity_log_second_page(client):
    from app import create_user, get_db

    with client.application.app_context():
        assert create_user(
            "second_page_admin",
            "SecondPageAdminPassword123!"
        )

        conn = get_db()
        conn.execute(
            "UPDATE users SET role = 'admin' WHERE username = ?",
            ("second_page_admin",)
        )

        for i in range(12):
            conn.execute(
                """
                INSERT INTO activity_logs (
                    username, action, details, created_at
                )
                VALUES (?, ?, ?, ?)
                """,
                (
                    "aman_user",
                    "Product Created",
                    f"Second page record {i + 1}",
                    f"2026-12-15 10:{i:02d}:00"
                )
            )

        conn.commit()

    client.post(
        "/login",
        data={
            "username": "second_page_admin",
            "password": "SecondPageAdminPassword123!"
        }
    )

    response = client.get("/activity-log?page=2")

    assert response.status_code == 200
    assert b"Second page record 2" in response.data
    assert b"Second page record 1" in response.data
    assert b"Second page record 3" not in response.data

def test_activity_log_handles_invalid_page_number(client):
    from app import create_user, get_db

    with client.application.app_context():
        assert create_user(
            "invalid_page_admin",
            "InvalidPageAdminPassword123!"
        )

        conn = get_db()
        conn.execute(
            "UPDATE users SET role = 'admin' WHERE username = ?",
            ("invalid_page_admin",)
        )

        conn.execute(
            """
            INSERT INTO activity_logs (
                username, action, details, created_at
            )
            VALUES (?, ?, ?, ?)
            """,
            (
                "aman_user",
                "Product Created",
                "First page activity",
                "2026-12-15 10:00:00"
            )
        )

        conn.commit()

    client.post(
        "/login",
        data={
            "username": "invalid_page_admin",
            "password": "InvalidPageAdminPassword123!"
        }
    )

    response = client.get("/activity-log?page=abc")

    assert response.status_code == 200
    assert b"First page activity" in response.data

def test_activity_log_clamps_page_to_last_page(client):
    from app import create_user, get_db

    with client.application.app_context():
        assert create_user(
            "last_page_admin",
            "LastPageAdminPassword123!"
        )

        conn = get_db()
        conn.execute(
            "UPDATE users SET role = 'admin' WHERE username = ?",
            ("last_page_admin",)
        )

        for i in range(12):
            conn.execute(
                """
                INSERT INTO activity_logs (
                    username, action, details, created_at
                )
                VALUES (?, ?, ?, ?)
                """,
                (
                    "aman_user",
                    "Product Created",
                    f"Last page record {i + 1}",
                    f"2026-12-15 10:{i:02d}:00"
                )
            )

        conn.commit()

    client.post(
        "/login",
        data={
            "username": "last_page_admin",
            "password": "LastPageAdminPassword123!"
        }
    )

    response = client.get("/activity-log?page=999")

    assert response.status_code == 200
    assert b"Last page record 2" in response.data
    assert b"Last page record 1" in response.data
    assert b"Last page record 3" not in response.data

def test_failed_login_attempts_are_recorded(client):
    from app import get_db

    for _ in range(3):
        response = client.post(
            "/login",
            data={
                "username": "unknown_user",
                "password": "WrongPassword123!"
            }
        )
        assert response.status_code == 200

    with client.application.app_context():
        conn = get_db()
        attempt = conn.execute(
            """
            SELECT failed_attempts
            FROM login_attempts
            WHERE username = ?
            """,
            ("unknown_user",)
        ).fetchone()

        assert attempt["failed_attempts"] == 3

def test_login_locks_after_maximum_failed_attempts(client):
    from app import get_db, MAX_LOGIN_ATTEMPTS

    for _ in range(MAX_LOGIN_ATTEMPTS):
        client.post(
            "/login",
            data={
                "username": "locked_user",
                "password": "WrongPassword123!"
            }
        )

    with client.application.app_context():
        conn = get_db()
        attempt = conn.execute(
            """
            SELECT failed_attempts, locked_until
            FROM login_attempts
            WHERE username = ?
            """,
            ("locked_user",)
        ).fetchone()

        assert attempt["failed_attempts"] == MAX_LOGIN_ATTEMPTS
        assert attempt["locked_until"] is not None

    response = client.post(
        "/login",
        data={
            "username": "locked_user",
            "password": "WrongPassword123!"
        }
    )

    assert response.status_code == 200

def test_successful_login_resets_failed_attempts(client):
    from app import create_user, get_db

    with client.application.app_context():
        assert create_user(
            "reset_user",
            "ResetUserPassword123!"
        )

        conn = get_db()
        conn.execute(
            """
            INSERT INTO login_attempts (
                username, ip_address, failed_attempts, locked_until
            )
            VALUES (?, ?, ?, NULL)
            """,
            ("reset_user", "127.0.0.1", 3)
        )
        conn.commit()

    response = client.post(
        "/login",
        data={
            "username": "reset_user",
            "password": "ResetUserPassword123!"
        }
    )

    assert response.status_code == 302

    with client.application.app_context():
        conn = get_db()
        attempt = conn.execute(
            """
            SELECT * FROM login_attempts
            WHERE username = ?
            """,
            ("reset_user",)
        ).fetchone()

        assert attempt is None

def test_expired_login_lock_is_cleared(client):
    from app import get_db, is_login_locked

    with client.application.app_context():
        conn = get_db()

        conn.execute(
            """
            INSERT INTO login_attempts (
                username, ip_address, failed_attempts, locked_until
            )
            VALUES (?, ?, ?, ?)
            """,
            ("expired_user", "127.0.0.1", 5, 1)
        )
        conn.commit()

        is_locked = is_login_locked(
            conn,
            "expired_user",
            "127.0.0.1"
        )

        assert is_locked is False

        attempt = conn.execute(
            """
            SELECT * FROM login_attempts
            WHERE username = ?
            """,
            ("expired_user",)
        ).fetchone()

        assert attempt is None

def test_expired_login_lock_is_cleared(client):
    from app import get_db, is_login_locked

    with client.application.app_context():
        conn = get_db()

        conn.execute(
            """
            INSERT INTO login_attempts (
                username, ip_address, failed_attempts, locked_until
            )
            VALUES (?, ?, ?, ?)
            """,
            ("expired_user", "127.0.0.1", 5, 1)
        )
        conn.commit()

        is_locked = is_login_locked(
            conn,
            "expired_user",
            "127.0.0.1"
        )

        assert is_locked is False

        attempt = conn.execute(
            """
            SELECT * FROM login_attempts
            WHERE username = ?
            """,
            ("expired_user",)
        ).fetchone()

        assert attempt is None

def test_account_settings_rejects_invalid_usernames(client):
    from app import create_user

    with client.application.app_context():
        assert create_user("settings_user", "SettingsPassword123!")

    client.post(
        "/login",
        data={
            "username": "settings_user",
            "password": "SettingsPassword123!"
        }
    )

    invalid_usernames = ["", "ab", "a" * 31]

    for username in invalid_usernames:
        response = client.post(
            "/account-settings",
            data={
                "action": "update_username",
                "username": username
            }
        )
        assert response.status_code == 302

    with client.session_transaction() as session:
        assert session["username"] == "settings_user"


def test_account_settings_rejects_duplicate_username(client):
    from app import create_user

    with client.application.app_context():
        assert create_user("first_user", "FirstPassword123!")
        assert create_user("second_user", "SecondPassword123!")

    client.post(
        "/login",
        data={
            "username": "second_user",
            "password": "SecondPassword123!"
        }
    )

    response = client.post(
        "/account-settings",
        data={
            "action": "update_username",
            "username": "first_user"
        }
    )

    assert response.status_code == 302

    with client.session_transaction() as session:
        assert session["username"] == "second_user"


def test_account_settings_rejects_invalid_password_changes(client):
    from app import create_user

    with client.application.app_context():
        assert create_user("password_test_user", "CurrentPassword123!")

    client.post(
        "/login",
        data={
            "username": "password_test_user",
            "password": "CurrentPassword123!"
        }
    )

    invalid_password_cases = [
        ("WrongPassword123!", "NewPassword123!", "NewPassword123!"),
        ("CurrentPassword123!", "short", "short"),
        ("CurrentPassword123!", "NewPassword123!", "DifferentPassword123!"),
        ("CurrentPassword123!", "CurrentPassword123!", "CurrentPassword123!")
    ]

    for current, new, confirm in invalid_password_cases:
        response = client.post(
            "/account-settings",
            data={
                "action": "change_password",
                "current_password": current,
                "new_password": new,
                "confirm_password": confirm
            }
        )
        assert response.status_code == 200


def test_account_settings_requires_login(client):
    response = client.get("/account-settings")

    assert response.status_code == 302
    assert "/login" in response.location

def test_admin_can_create_staff_account(client):
    from app import create_user, get_db

    with client.application.app_context():
        assert create_user("staff_test_admin", "AdminPassword123!")

        conn = get_db()
        conn.execute(
            "UPDATE users SET role = 'admin' WHERE username = ?",
            ("staff_test_admin",)
        )
        conn.commit()

    client.post(
        "/login",
        data={
            "username": "staff_test_admin",
            "password": "AdminPassword123!"
        }
    )

    response = client.post(
        "/user-management",
        data={
            "username": "new_staff",
            "password": "StaffPassword123!"
        }
    )

    assert response.status_code == 302

    with client.application.app_context():
        conn = get_db()
        user = conn.execute(
            "SELECT username, role, is_active FROM users WHERE username = ?",
            ("new_staff",)
        ).fetchone()

        assert user is not None
        assert user["role"] == "staff"
        assert user["is_active"] == 1

def test_user_management_rejects_invalid_account_details(client):
    from app import create_user, get_db

    with client.application.app_context():
        assert create_user("validation_admin", "AdminPassword123!")

        conn = get_db()
        conn.execute(
            "UPDATE users SET role = 'admin' WHERE username = ?",
            ("validation_admin",)
        )
        conn.commit()

    client.post(
        "/login",
        data={
            "username": "validation_admin",
            "password": "AdminPassword123!"
        }
    )

    invalid_cases = [
        ("", "ValidPassword123!"),
        ("ab", "ValidPassword123!"),
        ("a" * 31, "ValidPassword123!"),
        ("valid_user", "short")
    ]

    for username, password in invalid_cases:
        response = client.post(
            "/user-management",
            data={
                "username": username,
                "password": password
            }
        )
        assert response.status_code == 302

    with client.application.app_context():
        conn = get_db()
        user = conn.execute(
            "SELECT id FROM users WHERE username = ?",
            ("valid_user",)
        ).fetchone()

        assert user is None

def test_admin_can_deactivate_and_reactivate_staff(client):
    from app import create_user, get_db

    with client.application.app_context():
        assert create_user("status_admin", "AdminPassword123!")
        assert create_user("status_staff", "StaffPassword123!")

        conn = get_db()
        conn.execute(
            "UPDATE users SET role = 'admin' WHERE username = ?",
            ("status_admin",)
        )
        conn.commit()

        staff = conn.execute(
            "SELECT id FROM users WHERE username = ?",
            ("status_staff",)
        ).fetchone()

        staff_id = staff["id"]

    client.post(
        "/login",
        data={
            "username": "status_admin",
            "password": "AdminPassword123!"
        }
    )

    # Deactivate staff account
    response = client.post(
        f"/user-management/{staff_id}/toggle-status"
    )
    assert response.status_code == 302

    with client.application.app_context():
        conn = get_db()
        user = conn.execute(
            "SELECT is_active FROM users WHERE id = ?",
            (staff_id,)
        ).fetchone()

        assert user["is_active"] == 0

    # Reactivate staff account
    response = client.post(
        f"/user-management/{staff_id}/toggle-status"
    )
    assert response.status_code == 302

    with client.application.app_context():
        conn = get_db()
        user = conn.execute(
            "SELECT is_active FROM users WHERE id = ?",
            (staff_id,)
        ).fetchone()

        assert user["is_active"] == 1

def test_admin_cannot_deactivate_own_account(client):
    from app import create_user, get_db

    with client.application.app_context():
        assert create_user("self_admin", "AdminPassword123!")

        conn = get_db()
        conn.execute(
            "UPDATE users SET role = 'admin' WHERE username = ?",
            ("self_admin",)
        )
        conn.commit()

        admin = conn.execute(
            "SELECT id FROM users WHERE username = ?",
            ("self_admin",)
        ).fetchone()

        admin_id = admin["id"]

    client.post(
        "/login",
        data={
            "username": "self_admin",
            "password": "AdminPassword123!"
        }
    )

    response = client.post(
        f"/user-management/{admin_id}/toggle-status"
    )

    assert response.status_code == 302

    with client.application.app_context():
        conn = get_db()
        user = conn.execute(
            "SELECT is_active FROM users WHERE id = ?",
            (admin_id,)
        ).fetchone()

        assert user["is_active"] == 1

def test_admin_cannot_deactivate_another_admin(client):
    from app import create_user, get_db

    with client.application.app_context():
        assert create_user("main_admin", "MainPassword123!")
        assert create_user("second_admin", "SecondPassword123!")

        conn = get_db()
        conn.execute(
            "UPDATE users SET role = 'admin' WHERE username IN (?, ?)",
            ("main_admin", "second_admin")
        )
        conn.commit()

        second_admin = conn.execute(
            "SELECT id FROM users WHERE username = ?",
            ("second_admin",)
        ).fetchone()

        second_admin_id = second_admin["id"]

    client.post(
        "/login",
        data={
            "username": "main_admin",
            "password": "MainPassword123!"
        }
    )

    response = client.post(
        f"/user-management/{second_admin_id}/toggle-status"
    )

    assert response.status_code == 302

    with client.application.app_context():
        conn = get_db()
        user = conn.execute(
            "SELECT is_active FROM users WHERE id = ?",
            (second_admin_id,)
        ).fetchone()

        assert user["is_active"] == 1

def test_admin_cannot_toggle_nonexistent_user(client):
    from app import create_user, get_db

    with client.application.app_context():
        assert create_user("missing_user_admin", "AdminPassword123!")

        conn = get_db()
        conn.execute(
            "UPDATE users SET role = 'admin' WHERE username = ?",
            ("missing_user_admin",)
        )
        conn.commit()

    client.post(
        "/login",
        data={
            "username": "missing_user_admin",
            "password": "AdminPassword123!"
        }
    )

    response = client.post(
        "/user-management/999999/toggle-status"
    )

    assert response.status_code == 302
    assert response.location.endswith("/user-management")

def test_dashboard_search_filters_products(client):
    from app import create_user, get_db

    with client.application.app_context():
        assert create_user("search_admin", "SearchPassword123!")

        conn = get_db()
        conn.execute(
            "UPDATE users SET role = 'admin' WHERE username = ?",
            ("search_admin",)
        )

        conn.execute(
            """
            INSERT INTO products (name, category, quantity, price, sku)
            VALUES (?, ?, ?, ?, ?)
            """,
            ("Gaming Laptop", "Electronics", 5, 75000, "ST-SEARCH-01")
        )

        conn.execute(
            """
            INSERT INTO products (name, category, quantity, price, sku)
            VALUES (?, ?, ?, ?, ?)
            """,
            ("Office Chair", "Furniture", 10, 5000, "ST-SEARCH-02")
        )
        conn.commit()

    client.post(
        "/login",
        data={
            "username": "search_admin",
            "password": "SearchPassword123!"
        }
    )

    # Search by product name
    response = client.get(
        "/?search=Gaming",
        headers={"X-Requested-With": "XMLHttpRequest"}
    )

    assert response.status_code == 200
    data = response.get_json()
    assert "Gaming Laptop" in data["rows_html"]
    assert "Office Chair" not in data["rows_html"]

    # Search by SKU
    response = client.get(
        "/?search=ST-SEARCH-02",
        headers={"X-Requested-With": "XMLHttpRequest"}
    )

    assert response.status_code == 200
    data = response.get_json()
    assert "Office Chair" in data["rows_html"]
    assert "Gaming Laptop" not in data["rows_html"]

    # Filter by category
    response = client.get(
        "/?category=Electronics",
        headers={"X-Requested-With": "XMLHttpRequest"}
    )

    assert response.status_code == 200
    data = response.get_json()
    assert "Gaming Laptop" in data["rows_html"]
    assert "Office Chair" not in data["rows_html"]

    # Sort products by name (ascending)
    response = client.get(
        "/?sort=name-asc",
        headers={"X-Requested-With": "XMLHttpRequest"}
    )

    assert response.status_code == 200
    data = response.get_json()
    rows = data["rows_html"]
    assert rows.index("Gaming Laptop") < rows.index("Office Chair")

    # Sort products by price (ascending)
    response = client.get(
        "/?sort=price-asc",
        headers={"X-Requested-With": "XMLHttpRequest"}
    )

    assert response.status_code == 200
    data = response.get_json()
    rows = data["rows_html"]
    assert rows.index("Office Chair") < rows.index("Gaming Laptop")

    # Invalid sort option should fall back to default
    response = client.get(
        "/?sort=invalid",
        headers={"X-Requested-With": "XMLHttpRequest"}
    )

    assert response.status_code == 200
    data = response.get_json()
    assert data["rows_html"].index("Office Chair") < data["rows_html"].index("Gaming Laptop")

    # Page below 1 should reset to page 1
    response = client.get(
        "/?page=0",
        headers={"X-Requested-With": "XMLHttpRequest"}
    )

    assert response.status_code == 200
    data = response.get_json()
    assert data["page"] == 1

    # Page beyond available pages should clamp to last page
    response = client.get(
        "/?page=999",
        headers={"X-Requested-With": "XMLHttpRequest"}
    )

    assert response.status_code == 200
    data = response.get_json()
    assert data["page"] == 1
    assert data["total_pages"] == 1

    # Search with no matching products
    response = client.get(
        "/?search=NonExistentProduct",
        headers={"X-Requested-With": "XMLHttpRequest"}
    )

    assert response.status_code == 200
    data = response.get_json()
    assert data["page"] == 1
    assert data["total_pages"] == 0
    assert data["result_count"] == 0

def test_dashboard_uses_custom_reorder_levels(client):
    from app import create_user, get_db

    with client.application.app_context():
        assert create_user("reorder_admin", "ReorderPassword123!")

        conn = get_db()
        conn.execute(
            "UPDATE users SET role = 'admin' WHERE username = ?",
            ("reorder_admin",)
        )

        products = [
            ("Low Threshold Product", "Testing", 4, 100, 5, "ST-REORDER-01"),
            ("Healthy Stock Product", "Testing", 4, 100, 3, "ST-REORDER-02"),
            ("Out Of Stock Product", "Testing", 0, 100, 5, "ST-REORDER-03")
        ]

        for name, category, quantity, price, reorder_level, sku in products:
            conn.execute(
                """
                INSERT INTO products (
                    name, category, quantity, price,
                    reorder_level, sku
                )
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (name, category, quantity, price, reorder_level, sku)
            )

        conn.commit()

    client.post(
        "/login",
        data={
            "username": "reorder_admin",
            "password": "ReorderPassword123!"
        }
    )

    response = client.get("/")

    assert response.status_code == 200

    html = response.get_data(as_text=True)

    alerts_section = html.split(
        '<section class="stock-alerts-section" id="stock-alerts">',
        1
    )[1].split("</section>", 1)[0]

    assert "Low Threshold Product" in alerts_section
    assert "Out Of Stock Product" in alerts_section
    assert "Healthy Stock Product" not in alerts_section

def test_dashboard_pagination(client):
    from app import create_user, get_db

    with client.application.app_context():
        assert create_user("pagination_admin", "PaginationPassword123!")

        conn = get_db()
        conn.execute(
            "UPDATE users SET role = 'admin' WHERE username = ?",
            ("pagination_admin",)
        )

        for i in range(11):
            conn.execute(
                """
                INSERT INTO products (name, category, quantity, price, sku)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    f"Pagination Product {i + 1}",
                    "Testing",
                    10,
                    100,
                    f"ST-PAGE-{i + 1:02d}"
                )
            )

        conn.commit()

    client.post(
        "/login",
        data={
            "username": "pagination_admin",
            "password": "PaginationPassword123!"
        }
    )

    # First page should contain 10 products
    response = client.get(
        "/",
        headers={"X-Requested-With": "XMLHttpRequest"}
    )

    assert response.status_code == 200
    data = response.get_json()
    assert data["page"] == 1
    assert data["total_pages"] == 2
    assert data["result_count"] == 11

    # Second page should contain the remaining product
    response = client.get(
        "/?page=2",
        headers={"X-Requested-With": "XMLHttpRequest"}
    )

    assert response.status_code == 200
    data = response.get_json()
    assert data["page"] == 2
    assert data["total_pages"] == 2
    assert "Pagination Product 1" in data["rows_html"]
    assert "Pagination Product 2" not in data["rows_html"]


def test_admin_dashboard_stock_movement_analytics(client):
    import json
    import re
    from app import create_user, get_db

    with client.application.app_context():
        assert create_user("movement_admin", "MovementPassword123!")

        conn = get_db()
        conn.execute(
            "UPDATE users SET role = 'admin' WHERE username = ?",
            ("movement_admin",)
        )

        conn.execute("""
            INSERT INTO stock_movements
            (product_id, original_product_id, product_name, action,
             quantity_change, previous_quantity, new_quantity, created_at)
            VALUES (NULL, 999, 'Test Product', 'Stock In', 15, 10, 25, DATE('now') || ' 10:00:00')
        """)

        conn.execute("""
            INSERT INTO stock_movements
            (product_id, original_product_id, product_name, action,
             quantity_change, previous_quantity, new_quantity, created_at)
            VALUES (NULL, 999, 'Test Product', 'Stock Out', 4, 25, 21, DATE('now') || ' 11:00:00')
        """)

        conn.execute("""
            INSERT INTO stock_movements
            (product_id, original_product_id, product_name, action,
             quantity_change, previous_quantity, new_quantity, created_at)
            VALUES (NULL, 999, 'Test Product', 'Edit', 100, 21, 121, DATE('now') || ' 12:00:00')
        """)

        conn.commit()

    client.post(
        "/login",
        data={
            "username": "movement_admin",
            "password": "MovementPassword123!"
        }
    )

    response = client.get("/")
    assert response.status_code == 200

    html = response.get_data(as_text=True)
    match = re.search(
        r'<script type="application/json" id="stock-movement-chart-data">\s*(.*?)\s*</script>',
        html,
        re.DOTALL
    )

    assert match is not None

    movement_data = json.loads(match.group(1))
    today_data = next(
        item for item in movement_data
        if item["date"] == __import__("datetime").datetime.utcnow().date().isoformat()
    )

    assert len(movement_data) == 7
    assert today_data["stock_in"] == 15
    assert today_data["stock_out"] == 4


def test_staff_dashboard_does_not_receive_stock_movement_analytics(client):
    from app import create_user

    with client.application.app_context():
        assert create_user("movement_staff", "MovementPassword123!")

    client.post(
        "/login",
        data={
            "username": "movement_staff",
            "password": "MovementPassword123!"
        }
    )

    response = client.get("/")
    assert response.status_code == 200
    assert b"stock-movement-chart-data" not in response.data
    assert b"Stock Movement (Last 7 Days)" not in response.data

def test_staff_dashboard_does_not_receive_business_intelligence(client):
    from app import create_user

    with client.application.app_context():
        assert create_user("bi_staff", "BusinessPassword123!")

    client.post(
        "/login",
        data={
            "username": "bi_staff",
            "password": "BusinessPassword123!"
        }
    )

    response = client.get("/")
    assert response.status_code == 200
    assert b"Business Intelligence" not in response.data
    assert b"Best-Selling Products" not in response.data

def test_admin_dashboard_displays_business_intelligence(client):
    from app import create_user

    with client.application.app_context():
        assert create_user("bi_admin", "BusinessPassword123!")

        from app import get_db
        conn = get_db()
        conn.execute(
            "UPDATE users SET role = 'admin' WHERE username = ?",
            ("bi_admin",)
        )
        conn.commit()

    client.post(
        "/login",
        data={
            "username": "bi_admin",
            "password": "BusinessPassword123!"
        }
    )

    response = client.get("/")
    assert response.status_code == 200
    assert b"Business Intelligence" in response.data
    assert b"Monthly sales, purchases and top-performing products." in response.data
    assert b"Best-Selling Products" in response.data

def test_admin_dashboard_displays_batch_expiry_alerts(client):
    from app import get_db
    from datetime import datetime, timedelta

    setup_sales_data(client)

    today = datetime.utcnow().date()
    expired_date = (today - timedelta(days=5)).isoformat()
    expiring_date = (today + timedelta(days=5)).isoformat()

    with client.application.app_context():
        conn = get_db()

        product_id = conn.execute(
            "SELECT id FROM products WHERE name = ?",
            ("Sales Test Product",)
        ).fetchone()["id"]

        conn.executemany(
            """
            INSERT INTO product_batches (
                product_id, batch_number, expiry_date, quantity
            )
            VALUES (?, ?, ?, ?)
            """,
            [
                (product_id, "DASH-EXPIRED-001", expired_date, 8),
                (product_id, "DASH-EXPIRING-001", expiring_date, 12),
            ]
        )
        conn.commit()

    response = client.get("/")

    assert response.status_code == 200
    assert b"Batch Expiry Alerts" in response.data
    assert b"Expired Stock Detected" in response.data
    assert b"Stock Expiring Soon" in response.data
    assert b"DASH-EXPIRED-001" in response.data
    assert b"DASH-EXPIRING-001" in response.data
    assert b"8" in response.data
    assert b"12" in response.data

def test_staff_dashboard_does_not_display_batch_expiry_alerts(client):
    from app import create_user

    with client.application.app_context():
        assert create_user(
            "expiry_staff",
            "ExpiryPassword123!"
        )

    client.post(
        "/login",
        data={
            "username": "expiry_staff",
            "password": "ExpiryPassword123!"
        }
    )

    response = client.get("/")

    assert response.status_code == 200
    assert b"Batch Expiry Alerts" not in response.data
    assert b"Expired Stock Detected" not in response.data

def test_stock_history_displays_movement_details(client):
    from app import create_user, get_db

    with client.application.app_context():
        assert create_user("history_admin", "HistoryPassword123!")

        conn = get_db()
        conn.execute(
            "UPDATE users SET role = 'admin' WHERE username = ?",
            ("history_admin",)
        )

        conn.execute("""
            INSERT INTO stock_movements
            (product_id, original_product_id, product_name, action,
             quantity_change, previous_quantity, new_quantity)
            VALUES (NULL, 999, 'History Test Product', 'Stock In', 10, 20, 30)
        """)

        conn.commit()

    client.post(
        "/login",
        data={
            "username": "history_admin",
            "password": "HistoryPassword123!"
        }
    )

    response = client.get("/stock-history")

    assert response.status_code == 200

    html = response.get_data(as_text=True)

    assert "History Test Product" in html
    assert "Stock In" in html
    assert "20" in html
    assert "30" in html
    assert "Product ID: 999" in html


def test_stock_history_filters_movements(client):
    from app import create_user, get_db

    with client.application.app_context():
        assert create_user("filter_admin", "FilterPassword123!")

        conn = get_db()
        conn.execute(
            "UPDATE users SET role = 'admin' WHERE username = ?",
            ("filter_admin",)
        )

        # Create products first to satisfy foreign key constraints.
        products = []

        for name in ("Laptop", "Mouse", "Keyboard"):
            cursor = conn.execute(
                """
                INSERT INTO products (name, quantity, price, category)
                VALUES (?, ?, ?, ?)
                """,
                (name, 10, 100, "Electronics")
            )
            products.append(cursor.lastrowid)

        movements = [
            (products[0], "Laptop", "Stock In", 10, 20, 30),
            (products[1], "Mouse", "Stock Out", 5, 15, 10),
            (products[2], "Keyboard", "Edit", 2, 8, 10),
        ]

        for product_id, name, action, change, previous, new in movements:
            conn.execute("""
                INSERT INTO stock_movements
                (product_id, original_product_id, product_name, action,
                 quantity_change, previous_quantity, new_quantity)
                VALUES (?, ?, ?, ?, ?, ?, ?)
            """, (
                product_id, product_id, name, action,
                change, previous, new
            ))

        conn.commit()

    client.post("/login", data={
        "username": "filter_admin",
        "password": "FilterPassword123!"
    })

    # Search by product name
    response = client.get("/stock-history?search=Laptop")
    html = response.get_data(as_text=True)

    assert response.status_code == 200
    assert "Laptop" in html
    assert "Mouse" not in html
    assert "Keyboard" not in html

    # Filter by movement type
    response = client.get("/stock-history?action=Stock Out")
    html = response.get_data(as_text=True)

    assert response.status_code == 200
    assert "Mouse" in html
    assert "Laptop" not in html
    assert "Keyboard" not in html

    # Combine search and movement type
    response = client.get(
        "/stock-history?search=Keyboard&action=Edit"
    )
    html = response.get_data(as_text=True)

    assert response.status_code == 200
    assert "Keyboard" in html
    assert "Laptop" not in html
    assert "Mouse" not in html

def test_stock_history_filters_by_date_range(client):
    from app import create_user, get_db

    with client.application.app_context():
        assert create_user("date_admin", "DatePassword123!")

        conn = get_db()
        conn.execute(
            "UPDATE users SET role = 'admin' WHERE username = ?",
            ("date_admin",)
        )

        products = {}

        for name in ("Old Product", "Start Product", "End Product", "Future Product"):
            cursor = conn.execute(
                """
                INSERT INTO products (name, quantity, price, category)
                VALUES (?, ?, ?, ?)
                """,
                (name, 10, 100, "Electronics")
            )
            products[name] = cursor.lastrowid

        movements = [
            ("Old Product", "Stock In", "2026-12-01 10:00:00"),
            ("Start Product", "Stock In", "2026-12-10 09:00:00"),
            ("End Product", "Stock Out", "2026-12-20 18:00:00"),
            ("Future Product", "Stock In", "2026-12-25 12:00:00"),
        ]

        for name, action, created_at in movements:
            product_id = products[name]

            conn.execute(
                """
                INSERT INTO stock_movements
                (product_id, original_product_id, product_name, action,
                 quantity_change, previous_quantity, new_quantity, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    product_id, product_id, name, action,
                    5, 10, 15, created_at
                )
            )

        conn.commit()

    client.post("/login", data={
        "username": "date_admin",
        "password": "DatePassword123!"
    })

    # Inclusive date range
    response = client.get(
        "/stock-history?start_date=2026-12-10&end_date=2026-12-20"
    )
    html = response.get_data(as_text=True)

    assert response.status_code == 200
    assert "Start Product" in html
    assert "End Product" in html
    assert "Old Product" not in html
    assert "Future Product" not in html

    # Combine date range, search, and movement type
    response = client.get(
        "/stock-history?search=End&action=Stock Out"
        "&start_date=2026-12-10&end_date=2026-12-20"
    )
    html = response.get_data(as_text=True)

    assert response.status_code == 200
    assert "End Product" in html
    assert "Start Product" not in html
    assert "Old Product" not in html
    assert "Future Product" not in html

def test_stock_history_pagination(client):
    from app import create_user, get_db

    with client.application.app_context():
        assert create_user("pagination_admin", "PaginationPassword123!")

        conn = get_db()
        conn.execute(
            "UPDATE users SET role = 'admin' WHERE username = ?",
            ("pagination_admin",)
        )

        cursor = conn.execute(
            """
            INSERT INTO products (name, quantity, price, category)
            VALUES (?, ?, ?, ?)
            """,
            ("Pagination Product", 100, 500, "Electronics")
        )
        product_id = cursor.lastrowid

        for i in range(25):
            conn.execute(
                """
                INSERT INTO stock_movements
                (product_id, original_product_id, product_name, action,
                 quantity_change, previous_quantity, new_quantity)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    product_id,
                    product_id,
                    f"Pagination Product {i + 1}",
                    "Stock In",
                    5,
                    10,
                    15
                )
            )

        conn.commit()

    client.post("/login", data={
        "username": "pagination_admin",
        "password": "PaginationPassword123!"
    })

    # First page
    response = client.get("/stock-history")
    html = response.get_data(as_text=True)

    assert response.status_code == 200
    assert "Page 1 of 3" in html
    assert "Pagination Product 25" in html
    assert "Pagination Product 16" in html
    assert "Pagination Product 15" not in html

    # Second page
    response = client.get("/stock-history?page=2")
    html = response.get_data(as_text=True)

    assert response.status_code == 200
    assert "Page 2 of 3" in html
    assert "Pagination Product 15" in html
    assert "Pagination Product 6" in html
    assert "Pagination Product 5" not in html

    # Third page
    response = client.get("/stock-history?page=3")
    html = response.get_data(as_text=True)

    assert response.status_code == 200
    assert "Page 3 of 3" in html
    assert "Pagination Product 5" in html
    assert "Pagination Product 1" in html

    # Invalid page should be safely handled
    response = client.get("/stock-history?page=999")
    html = response.get_data(as_text=True)

    assert response.status_code == 200
    assert "Page 3 of 3" in html


    # Date filters should be preserved in pagination links
    response = client.get(
        "/stock-history?start_date=2026-12-01&end_date=2026-12-31"
    )
    html = response.get_data(as_text=True)

    assert response.status_code == 200
    assert "Page 1 of 3" in html
    assert "start_date=2026-12-01" in html
    assert "end_date=2026-12-31" in html


def test_stock_history_csv_export(client):
    import csv
    import io
    from app import create_user, get_db

    with client.application.app_context():
        assert create_user("export_admin", "ExportPassword123!")

        conn = get_db()
        conn.execute(
            "UPDATE users SET role = 'admin' WHERE username = ?",
            ("export_admin",)
        )

        # Create 12 matching movements to verify export ignores pagination.
        for i in range(12):
            name = "Export =1+1" if i == 0 else f"Export Product {i + 1}"

            conn.execute("""
                INSERT INTO stock_movements
                (product_id, original_product_id, product_name, action,
                 quantity_change, previous_quantity, new_quantity, created_at)
                VALUES (NULL, 999, ?, 'Stock In', 5, 10, 15, ?)
            """, (name, "2026-12-15 10:00:00"))

        # Add a movement that should be excluded by filters.
        conn.execute("""
            INSERT INTO stock_movements
            (product_id, original_product_id, product_name, action,
             quantity_change, previous_quantity, new_quantity, created_at)
            VALUES (NULL, 1000, 'Other Product', 'Stock Out', 3, 10, 7, ?)
        """, ("2026-12-15 11:00:00",))

        conn.commit()

    client.post("/login", data={
        "username": "export_admin",
        "password": "ExportPassword123!"
    })

    response = client.get(
        "/stock-history/export?search=Export&action=Stock In"
        "&start_date=2026-12-15&end_date=2026-12-15"
    )

    assert response.status_code == 200
    assert response.mimetype == "text/csv"
    assert "stocktrack_stock_history.csv" in response.headers["Content-Disposition"]

    csv_data = response.get_data(as_text=True)
    rows = list(csv.reader(io.StringIO(csv_data.lstrip("\ufeff"))))

    # Header + all 12 matching records, not just the first 10.
    assert len(rows) == 13

    assert rows[0] == [
        "Product ID",
        "Product Name",
        "Action",
        "Quantity Change",
        "Previous Quantity",
        "New Quantity",
        "Date"
    ]

    product_names = [row[1] for row in rows[1:]]

    assert "Export =1+1" in product_names
    assert all(name.startswith("Export") for name in product_names)
    assert "Other Product" not in product_names

def test_safe_csv_cell_prevents_formula_injection():
    from app import safe_csv_cell

    assert safe_csv_cell("=1+1") == "'=1+1"
    assert safe_csv_cell("+SUM(A1:A2)") == "'+SUM(A1:A2)"
    assert safe_csv_cell("-1+2") == "'-1+2"
    assert safe_csv_cell("@SUM(A1)") == "'@SUM(A1)"
    assert safe_csv_cell("Normal Product") == "Normal Product"

def test_stock_history_csv_export_requires_login(client):
    response = client.get("/stock-history/export")

    assert response.status_code == 302
    assert "/login" in response.headers["Location"]

def login_as_supplier_admin(client):
    from app import create_user, get_db

    with client.application.app_context():
        assert create_user("supplier_admin", "AdminPassword123!")

        conn = get_db()
        conn.execute(
            "UPDATE users SET role = 'admin' WHERE username = ?",
            ("supplier_admin",)
        )
        conn.commit()

    response = client.post(
        "/login",
        data={
            "username": "supplier_admin",
            "password": "AdminPassword123!"
        }
    )

    assert response.status_code == 302

def test_admin_can_open_supplier_management(client):
    login_as_supplier_admin(client)

    response = client.get("/suppliers")

    assert response.status_code == 200
    assert b"Supplier Management" in response.data


def test_admin_can_create_supplier(client):
    login_as_supplier_admin(client)

    from app import get_db

    response = client.post(
        "/suppliers",
        data={
            "name": "ABC Traders",
            "contact_person": "Rahul",
            "phone": "9876543210",
            "email": "abc@example.com",
            "gst_number": "GST12345",
            "address": "Moradabad",
            "notes": "Regular supplier"
        }
    )

    assert response.status_code == 302
    assert "/suppliers" in response.location

    with client.application.app_context():
        conn = get_db()
        supplier = conn.execute(
            "SELECT * FROM suppliers WHERE name = ?",
            ("ABC Traders",)
        ).fetchone()

        assert supplier is not None
        assert supplier["contact_person"] == "Rahul"
        assert supplier["is_active"] == 1


def test_supplier_name_is_required(client):
    login_as_supplier_admin(client)

    from app import get_db

    response = client.post(
        "/suppliers",
        data={"name": ""}
    )

    assert response.status_code == 302

    with client.application.app_context():
        conn = get_db()
        count = conn.execute(
            "SELECT COUNT(*) FROM suppliers"
        ).fetchone()[0]

        assert count == 0


def test_admin_can_search_suppliers(client):
    login_as_supplier_admin(client)

    from app import get_db

    client.post(
        "/suppliers",
        data={
            "name": "SearchTest Traders",
            "phone": "9876543210"
        }
    )

    response = client.get("/suppliers?search=SearchTest")

    assert response.status_code == 200
    assert b"SearchTest Traders" in response.data


def test_admin_can_edit_supplier(client):
    login_as_supplier_admin(client)

    from app import get_db

    with client.application.app_context():
        conn = get_db()
        cursor = conn.execute(
            "INSERT INTO suppliers (name) VALUES (?)",
            ("Old Supplier",)
        )
        supplier_id = cursor.lastrowid
        conn.commit()

    response = client.post(
        f"/suppliers/edit/{supplier_id}",
        data={
            "name": "Updated Supplier",
            "contact_person": "Amit",
            "phone": "9999999999",
            "email": "updated@example.com",
            "gst_number": "GST999",
            "address": "Delhi",
            "notes": "Updated details"
        }
    )

    assert response.status_code == 302

    with client.application.app_context():
        conn = get_db()
        supplier = conn.execute(
            "SELECT * FROM suppliers WHERE id = ?",
            (supplier_id,)
        ).fetchone()

        assert supplier["name"] == "Updated Supplier"
        assert supplier["phone"] == "9999999999"


def test_admin_can_toggle_supplier_status(client):
    login_as_supplier_admin(client)

    from app import get_db

    with client.application.app_context():
        conn = get_db()
        cursor = conn.execute(
            "INSERT INTO suppliers (name) VALUES (?)",
            ("Status Supplier",)
        )
        supplier_id = cursor.lastrowid
        conn.commit()

    response = client.post(
        f"/suppliers/toggle/{supplier_id}"
    )

    assert response.status_code == 302

    with client.application.app_context():
        conn = get_db()
        supplier = conn.execute(
            "SELECT is_active FROM suppliers WHERE id = ?",
            (supplier_id,)
        ).fetchone()

        assert supplier["is_active"] == 0


def test_staff_cannot_access_supplier_management(client):
    from app import create_user

    with client.application.app_context():
        assert create_user("supplier_staff", "StaffPassword123!")

        from app import get_db
        conn = get_db()
        conn.execute(
            "UPDATE users SET role = 'staff' WHERE username = ?",
            ("supplier_staff",)
        )
        conn.commit()

    client.post(
        "/login",
        data={
            "username": "supplier_staff",
            "password": "StaffPassword123!"
        }
    )

    response = client.get("/suppliers")

    assert response.status_code == 302
    assert "/" in response.location

# ==========================================
# Purchase Order Management Tests
# ==========================================

def setup_purchase_order_data(client):
    from app import get_db

    login_as_supplier_admin(client)

    with client.application.app_context():
        conn = get_db()

        supplier_cursor = conn.execute(
            "INSERT INTO suppliers (name) VALUES (?)",
            ("PO Test Supplier",)
        )
        supplier_id = supplier_cursor.lastrowid

        product_cursor = conn.execute(
            """
            INSERT INTO products (name, category, quantity, price)
            VALUES (?, ?, ?, ?)
            """,
            ("PO Test Product", "Electronics", 50, 100)
        )
        product_id = product_cursor.lastrowid

        conn.commit()

    return supplier_id, product_id

def test_admin_can_open_purchase_orders(client):
    login_as_supplier_admin(client)

    response = client.get("/purchase-orders")

    assert response.status_code == 200
    assert b"Purchase Orders" in response.data

def test_admin_can_create_purchase_order(client):
    supplier_id, product_id = setup_purchase_order_data(client)

    response = client.post(
        "/purchase-orders",
        data={
            "supplier_id": str(supplier_id),
            "product_id": [str(product_id)],
            "quantity": ["5"],
            "unit_price": ["20.50"],
            "order_date": "2026-12-19",
            "expected_date": "2026-12-25",
            "notes": "Test purchase order"
        }
    )

    assert response.status_code == 302

    from app import get_db

    with client.application.app_context():
        conn = get_db()

        order = conn.execute(
            "SELECT * FROM purchase_orders"
        ).fetchone()

        item = conn.execute(
            "SELECT * FROM purchase_order_items"
        ).fetchone()

        product = conn.execute(
            "SELECT quantity FROM products WHERE id = ?",
            (product_id,)
        ).fetchone()

        assert order is not None
        assert order["po_number"] == "PO-000001"
        assert order["status"] == "Draft"
        assert order["subtotal"] == 102.5
        assert item["quantity"] == 5
        assert item["received_quantity"] == 0

        # Creating a PO must not increase stock.
        assert product["quantity"] == 50

def test_purchase_order_rejects_invalid_supplier(client):
    login_as_supplier_admin(client)

    response = client.post(
        "/purchase-orders",
        data={
            "supplier_id": "999",
            "product_id": ["1"],
            "quantity": ["5"],
            "unit_price": ["20"],
            "order_date": "2026-12-19"
        }
    )

    assert response.status_code == 302

    from app import get_db

    with client.application.app_context():
        conn = get_db()

        count = conn.execute(
            "SELECT COUNT(*) FROM purchase_orders"
        ).fetchone()[0]

        assert count == 0

def test_purchase_order_rejects_invalid_product(client):
    supplier_id, product_id = setup_purchase_order_data(client)

    response = client.post(
        "/purchase-orders",
        data={
            "supplier_id": str(supplier_id),
            "product_id": ["999"],
            "quantity": ["5"],
            "unit_price": ["20"],
            "order_date": "2026-12-19"
        }
    )

    assert response.status_code == 302

    from app import get_db

    with client.application.app_context():
        conn = get_db()

        count = conn.execute(
            "SELECT COUNT(*) FROM purchase_orders"
        ).fetchone()[0]

        assert count == 0

def test_purchase_order_rejects_invalid_quantity(client):
    supplier_id, product_id = setup_purchase_order_data(client)

    response = client.post(
        "/purchase-orders",
        data={
            "supplier_id": str(supplier_id),
            "product_id": [str(product_id)],
            "quantity": ["-5"],
            "unit_price": ["20"],
            "order_date": "2026-12-19"
        }
    )

    assert response.status_code == 302

    from app import get_db

    with client.application.app_context():
        conn = get_db()

        count = conn.execute(
            "SELECT COUNT(*) FROM purchase_orders"
        ).fetchone()[0]

        assert count == 0

def test_purchase_order_rejects_invalid_dates(client):
    supplier_id, product_id = setup_purchase_order_data(client)

    response = client.post(
        "/purchase-orders",
        data={
            "supplier_id": str(supplier_id),
            "product_id": [str(product_id)],
            "quantity": ["5"],
            "unit_price": ["20"],
            "order_date": "2026-02-30"
        }
    )

    assert response.status_code == 302

    from app import get_db

    with client.application.app_context():
        conn = get_db()

        count = conn.execute(
            "SELECT COUNT(*) FROM purchase_orders"
        ).fetchone()[0]

        assert count == 0


def test_purchase_order_rejects_expected_date_before_order_date(client):
    supplier_id, product_id = setup_purchase_order_data(client)

    response = client.post(
        "/purchase-orders",
        data={
            "supplier_id": str(supplier_id),
            "product_id": [str(product_id)],
            "quantity": ["5"],
            "unit_price": ["20"],
            "order_date": "2026-12-20",
            "expected_date": "2026-12-19"
        }
    )

    assert response.status_code == 302

    from app import get_db

    with client.application.app_context():
        conn = get_db()

        count = conn.execute(
            "SELECT COUNT(*) FROM purchase_orders"
        ).fetchone()[0]

        assert count == 0


def test_admin_can_update_purchase_order_status(client):
    supplier_id, product_id = setup_purchase_order_data(client)

    client.post(
        "/purchase-orders",
        data={
            "supplier_id": str(supplier_id),
            "product_id": [str(product_id)],
            "quantity": ["5"],
            "unit_price": ["20"],
            "order_date": "2026-12-19"
        }
    )

    response = client.post(
        "/purchase-orders/1/status",
        data={"status": "Ordered"}
    )

    assert response.status_code == 302

    from app import get_db

    with client.application.app_context():
        conn = get_db()

        order = conn.execute(
            "SELECT status FROM purchase_orders WHERE id = 1"
        ).fetchone()

        assert order["status"] == "Ordered"


def test_purchase_order_rejects_invalid_status_transition(client):
    supplier_id, product_id = setup_purchase_order_data(client)

    client.post(
        "/purchase-orders",
        data={
            "supplier_id": str(supplier_id),
            "product_id": [str(product_id)],
            "quantity": ["5"],
            "unit_price": ["20"],
            "order_date": "2026-12-19"
        }
    )

    response = client.post(
        "/purchase-orders/1/status",
        data={"status": "Received"}
    )

    assert response.status_code == 302

    from app import get_db

    with client.application.app_context():
        conn = get_db()

        order = conn.execute(
            "SELECT status FROM purchase_orders WHERE id = 1"
        ).fetchone()

        assert order["status"] == "Draft"


def test_staff_cannot_access_purchase_orders(client):
    from app import create_user, get_db

    with client.application.app_context():
        assert create_user("po_staff", "StaffPassword123!")

        conn = get_db()
        conn.execute(
            "UPDATE users SET role = 'staff' WHERE username = ?",
            ("po_staff",)
        )
        conn.commit()

    client.post(
        "/login",
        data={
            "username": "po_staff",
            "password": "StaffPassword123!"
        }
    )

    response = client.get("/purchase-orders")

    assert response.status_code == 302
    assert "/" in response.location

# ==========================================
# Purchase Receiving Tests
# ==========================================

def create_ordered_purchase_order(client, quantity="5"):
    from app import get_db

    supplier_id, product_id = setup_purchase_order_data(client)

    client.post(
        "/purchase-orders",
        data={
            "supplier_id": str(supplier_id),
            "product_id": [str(product_id)],
            "quantity": [quantity],
            "unit_price": ["20.00"],
            "order_date": "2026-12-19",
            "expected_date": "2026-12-25",
            "notes": "Receiving test"
        }
    )

    client.post(
        "/purchase-orders/1/status",
        data={"status": "Ordered"}
    )

    with client.application.app_context():
        conn = get_db()

        item = conn.execute(
            """
            SELECT id
            FROM purchase_order_items
            WHERE purchase_order_id = 1
            """
        ).fetchone()

        item_id = item["id"]

    return product_id, item_id


def test_admin_can_open_purchase_receiving_page(client):
    create_ordered_purchase_order(client)

    response = client.get("/purchase-orders/1/receive")

    assert response.status_code == 200
    assert b"Receive Purchase Order" in response.data
    assert b"PO-000001" in response.data


def test_purchase_receiving_updates_stock_and_movement(client):
    product_id, item_id = create_ordered_purchase_order(client)

    response = client.post(
        "/purchase-orders/1/receive",
        data={
            "item_id": [str(item_id)],
            "received_quantity": ["3"],
            f"batch_number_{item_id}": "BATCH-001",
            f"manufacturing_date_{item_id}": "2026-01-01",
            f"expiry_date_{item_id}": "2028-01-01"
        }
    )

    assert response.status_code == 302

    from app import get_db

    with client.application.app_context():
        conn = get_db()

        product = conn.execute(
            "SELECT quantity FROM products WHERE id = ?",
            (product_id,)
        ).fetchone()

        item = conn.execute(
            "SELECT received_quantity FROM purchase_order_items WHERE id = ?",
            (item_id,)
        ).fetchone()

        order = conn.execute(
            "SELECT status FROM purchase_orders WHERE id = 1"
        ).fetchone()

        movement = conn.execute(
            """
            SELECT *
            FROM stock_movements
            WHERE action = 'Purchase Received'
            """
        ).fetchone()

        assert product["quantity"] == 53
        assert item["received_quantity"] == 3
        assert order["status"] == "Partially Received"

        assert movement is not None
        assert movement["quantity_change"] == 3
        assert movement["previous_quantity"] == 50
        assert movement["new_quantity"] == 53


def test_purchase_receiving_completes_order(client):
    product_id, item_id = create_ordered_purchase_order(client)

    client.post(
        "/purchase-orders/1/receive",
        data={
            "item_id": [str(item_id)],
            "received_quantity": ["5"],
            f"batch_number_{item_id}": "BATCH-002",
            f"manufacturing_date_{item_id}": "2026-01-01",
            f"expiry_date_{item_id}": "2028-01-01"
        }
    )

    from app import get_db

    with client.application.app_context():
        conn = get_db()

        product = conn.execute(
            "SELECT quantity FROM products WHERE id = ?",
            (product_id,)
        ).fetchone()

        order = conn.execute(
            "SELECT status FROM purchase_orders WHERE id = 1"
        ).fetchone()

        assert product["quantity"] == 55
        assert order["status"] == "Received"

def test_purchase_receiving_creates_product_batch(client):
    product_id, item_id = create_ordered_purchase_order(client)

    response = client.post(
        "/purchase-orders/1/receive",
        data={
            "item_id": [str(item_id)],
            "received_quantity": ["3"],
            f"batch_number_{item_id}": "BATCH-TEST-001",
            f"manufacturing_date_{item_id}": "2026-01-01",
            f"expiry_date_{item_id}": "2028-01-01"
        }
    )

    assert response.status_code == 302

    from app import get_db

    with client.application.app_context():
        conn = get_db()

        batch = conn.execute(
            """
            SELECT *
            FROM product_batches
            WHERE product_id = ?
              AND batch_number = ?
            """,
            (product_id, "BATCH-TEST-001")
        ).fetchone()

        assert batch is not None
        assert batch["quantity"] == 3
        assert batch["manufacturing_date"] == "2026-01-01"
        assert batch["expiry_date"] == "2028-01-01"

def test_purchase_receiving_updates_existing_batch_quantity(client):
    product_id, item_id = create_ordered_purchase_order(client)

    batch_data = {
        "item_id": [str(item_id)],
        "received_quantity": ["2"],
        f"batch_number_{item_id}": "BATCH-DUP-001",
        f"manufacturing_date_{item_id}": "2026-01-01",
        f"expiry_date_{item_id}": "2028-01-01"
    }

    client.post("/purchase-orders/1/receive", data=batch_data)

    # Create another purchase order for the same product.
    from app import get_db

    with client.application.app_context():
        conn = get_db()

        supplier_id = conn.execute(
            "SELECT id FROM suppliers LIMIT 1"
        ).fetchone()["id"]

        cursor = conn.execute(
            """
            INSERT INTO purchase_orders (
                supplier_id, po_number, order_date, status
            )
            VALUES (?, ?, ?, ?)
            """,
            (supplier_id, "PO-TEST-002", "2026-12-22", "Ordered")
        )

        second_order_id = cursor.lastrowid

        cursor = conn.execute(
            """
            INSERT INTO purchase_order_items (
                purchase_order_id, product_id, product_name,
                quantity, unit_price, line_total
            )
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (second_order_id, product_id, "Test Product", 3, 20, 60)
        )

        second_item_id = cursor.lastrowid
        conn.commit()

    client.post(
        f"/purchase-orders/{second_order_id}/receive",
        data={
            "item_id": [str(second_item_id)],
            "received_quantity": ["3"],
            f"batch_number_{second_item_id}": "BATCH-DUP-001",
            f"manufacturing_date_{second_item_id}": "2026-01-01",
            f"expiry_date_{second_item_id}": "2028-01-01"
        }
    )

    with client.application.app_context():
        conn = get_db()

        batches = conn.execute(
            """
            SELECT quantity
            FROM product_batches
            WHERE product_id = ?
              AND batch_number = ?
            """,
            (product_id, "BATCH-DUP-001")
        ).fetchall()

        assert len(batches) == 1
        assert batches[0]["quantity"] == 5

def test_purchase_receiving_rejects_same_batch_with_different_dates(client):
    product_id, item_id = create_ordered_purchase_order(client)

    first_response = client.post(
        "/purchase-orders/1/receive",
        data={
            "item_id": [str(item_id)],
            "received_quantity": ["2"],
            f"batch_number_{item_id}": "BATCH-DATE-001",
            f"manufacturing_date_{item_id}": "2026-01-01",
            f"expiry_date_{item_id}": "2028-01-01"
        }
    )

    assert first_response.status_code == 302

    from app import get_db

    with client.application.app_context():
        conn = get_db()

        supplier_id = conn.execute(
            "SELECT id FROM suppliers LIMIT 1"
        ).fetchone()["id"]

        cursor = conn.execute(
            """
            INSERT INTO purchase_orders (
                supplier_id, po_number, order_date, status
            )
            VALUES (?, ?, ?, ?)
            """,
            (supplier_id, "PO-DATE-002", "2026-12-22", "Ordered")
        )

        second_order_id = cursor.lastrowid

        cursor = conn.execute(
            """
            INSERT INTO purchase_order_items (
                purchase_order_id, product_id, product_name,
                quantity, unit_price, line_total
            )
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (second_order_id, product_id, "Test Product", 3, 20, 60)
        )

        second_item_id = cursor.lastrowid
        conn.commit()

    second_response = client.post(
        f"/purchase-orders/{second_order_id}/receive",
        data={
            "item_id": [str(second_item_id)],
            "received_quantity": ["3"],
            f"batch_number_{second_item_id}": "BATCH-DATE-001",
            f"manufacturing_date_{second_item_id}": "2026-01-01",
            f"expiry_date_{second_item_id}": "2029-01-01"
        }
    )

    assert second_response.status_code == 302

    with client.application.app_context():
        conn = get_db()

        batch = conn.execute(
            """
            SELECT quantity, expiry_date
            FROM product_batches
            WHERE product_id = ?
              AND batch_number = ?
            """,
            (product_id, "BATCH-DATE-001")
        ).fetchone()

        product = conn.execute(
            "SELECT quantity FROM products WHERE id = ?",
            (product_id,)
        ).fetchone()

        assert batch["quantity"] == 2
        assert batch["expiry_date"] == "2028-01-01"
        assert product["quantity"] == 52

def test_purchase_receiving_rejects_missing_batch_number(client):
    product_id, item_id = create_ordered_purchase_order(client)

    response = client.post(
        "/purchase-orders/1/receive",
        data={
            "item_id": [str(item_id)],
            "received_quantity": ["3"],
            f"expiry_date_{item_id}": "2028-01-01"
        }
    )

    assert response.status_code == 302

    from app import get_db

    with client.application.app_context():
        conn = get_db()

        product = conn.execute(
            "SELECT quantity FROM products WHERE id = ?",
            (product_id,)
        ).fetchone()

        assert product["quantity"] == 50

def test_purchase_receiving_rejects_missing_expiry_date(client):
    product_id, item_id = create_ordered_purchase_order(client)

    response = client.post(
        "/purchase-orders/1/receive",
        data={
            "item_id": [str(item_id)],
            "received_quantity": ["3"],
            f"batch_number_{item_id}": "BATCH-NO-EXPIRY"
        }
    )

    assert response.status_code == 302

    from app import get_db

    with client.application.app_context():
        conn = get_db()

        product = conn.execute(
            "SELECT quantity FROM products WHERE id = ?",
            (product_id,)
        ).fetchone()

        assert product["quantity"] == 50

def test_purchase_receiving_rejects_invalid_expiry_date(client):
    product_id, item_id = create_ordered_purchase_order(client)

    response = client.post(
        "/purchase-orders/1/receive",
        data={
            "item_id": [str(item_id)],
            "received_quantity": ["3"],
            f"batch_number_{item_id}": "BATCH-INVALID-DATE",
            f"expiry_date_{item_id}": "invalid-date"
        }
    )

    assert response.status_code == 302

    from app import get_db

    with client.application.app_context():
        conn = get_db()

        product = conn.execute(
            "SELECT quantity FROM products WHERE id = ?",
            (product_id,)
        ).fetchone()

        assert product["quantity"] == 50

def test_purchase_receiving_rejects_manufacturing_date_after_expiry(client):
    product_id, item_id = create_ordered_purchase_order(client)

    response = client.post(
        "/purchase-orders/1/receive",
        data={
            "item_id": [str(item_id)],
            "received_quantity": ["3"],
            f"batch_number_{item_id}": "BATCH-INVALID-MFG",
            f"manufacturing_date_{item_id}": "2029-01-01",
            f"expiry_date_{item_id}": "2028-01-01"
        }
    )

    assert response.status_code == 302

    from app import get_db

    with client.application.app_context():
        conn = get_db()

        product = conn.execute(
            "SELECT quantity FROM products WHERE id = ?",
            (product_id,)
        ).fetchone()

        assert product["quantity"] == 50

def test_purchase_receiving_rejects_over_receiving(client):
    product_id, item_id = create_ordered_purchase_order(client)

    client.post(
        "/purchase-orders/1/receive",
        data={
            "item_id": [str(item_id)],
            "received_quantity": ["6"]
        }
    )

    from app import get_db

    with client.application.app_context():
        conn = get_db()

        product = conn.execute(
            "SELECT quantity FROM products WHERE id = ?",
            (product_id,)
        ).fetchone()

        item = conn.execute(
            "SELECT received_quantity FROM purchase_order_items WHERE id = ?",
            (item_id,)
        ).fetchone()

        order = conn.execute(
            "SELECT status FROM purchase_orders WHERE id = 1"
        ).fetchone()

        movements = conn.execute(
            """
            SELECT COUNT(*)
            FROM stock_movements
            WHERE action = 'Purchase Received'
            """
        ).fetchone()[0]

        assert product["quantity"] == 50
        assert item["received_quantity"] == 0
        assert order["status"] == "Ordered"
        assert movements == 0


def test_purchase_receiving_rejects_draft_order(client):
    supplier_id, product_id = setup_purchase_order_data(client)

    client.post(
        "/purchase-orders",
        data={
            "supplier_id": str(supplier_id),
            "product_id": [str(product_id)],
            "quantity": ["5"],
            "unit_price": ["20.00"],
            "order_date": "2026-12-19",
            "expected_date": "",
            "notes": ""
        }
    )

    response = client.get("/purchase-orders/1/receive")

    assert response.status_code == 302
    assert "/purchase-orders" in response.headers["Location"]

    response = client.post(
        "/purchase-orders/1/receive",
        data={
            "item_id": ["1"],
            "received_quantity": ["5"]
        }
    )

    assert response.status_code == 302

    from app import get_db

    with client.application.app_context():
        conn = get_db()

        product = conn.execute(
            "SELECT quantity FROM products WHERE id = ?",
            (product_id,)
        ).fetchone()

        assert product["quantity"] == 50

def test_purchase_order_rejects_duplicate_products(client):
    supplier_id, product_id = setup_purchase_order_data(client)

    response = client.post(
        "/purchase-orders",
        data={
            "supplier_id": str(supplier_id),
            "product_id": [str(product_id), str(product_id)],
            "quantity": ["5", "3"],
            "unit_price": ["20.00", "18.00"],
            "order_date": "2026-12-19",
            "expected_date": "2026-12-25",
            "notes": "Duplicate product test"
        }
    )

    assert response.status_code == 302

    from app import get_db

    with client.application.app_context():
        conn = get_db()

        orders = conn.execute(
            "SELECT COUNT(*) FROM purchase_orders"
        ).fetchone()[0]

        items = conn.execute(
            "SELECT COUNT(*) FROM purchase_order_items"
        ).fetchone()[0]

        assert orders == 0
        assert items == 0

# ==========================================
# Customer Management Tests
# ==========================================

def test_admin_can_open_customer_management(client):
    login_as_supplier_admin(client)

    response = client.get("/customers")

    assert response.status_code == 200
    assert b"Customer Management" in response.data


def test_admin_can_create_customer(client):
    login_as_supplier_admin(client)

    from app import get_db

    response = client.post(
        "/customers",
        data={
            "name": "ABC Customer",
            "contact_person": "Rahul",
            "phone": "9876543210",
            "email": "abc@example.com",
            "gst_number": "GST12345",
            "address": "Moradabad",
            "notes": "Regular customer"
        }
    )

    assert response.status_code == 302

    with client.application.app_context():
        conn = get_db()
        customer = conn.execute(
            "SELECT * FROM customers WHERE name = ?",
            ("ABC Customer",)
        ).fetchone()

        assert customer is not None
        assert customer["contact_person"] == "Rahul"
        assert customer["is_active"] == 1


def test_customer_name_is_required(client):
    login_as_supplier_admin(client)

    from app import get_db

    response = client.post(
        "/customers",
        data={"name": ""}
    )

    assert response.status_code == 302

    with client.application.app_context():
        conn = get_db()
        count = conn.execute(
            "SELECT COUNT(*) FROM customers"
        ).fetchone()[0]

        assert count == 0


def test_admin_can_search_customers(client):
    login_as_supplier_admin(client)

    client.post(
        "/customers",
        data={
            "name": "SearchTest Customer",
            "phone": "9876543210"
        }
    )

    response = client.get("/customers?search=SearchTest")

    assert response.status_code == 200
    assert b"SearchTest Customer" in response.data


def test_admin_can_edit_customer(client):
    login_as_supplier_admin(client)

    from app import get_db

    with client.application.app_context():
        conn = get_db()
        cursor = conn.execute(
            "INSERT INTO customers (name) VALUES (?)",
            ("Old Customer",)
        )
        customer_id = cursor.lastrowid
        conn.commit()

    response = client.post(
        f"/customers/edit/{customer_id}",
        data={
            "name": "Updated Customer",
            "contact_person": "Amit",
            "phone": "9999999999",
            "email": "updated@example.com",
            "gst_number": "GST999",
            "address": "Delhi",
            "notes": "Updated details"
        }
    )

    assert response.status_code == 302

    with client.application.app_context():
        conn = get_db()
        customer = conn.execute(
            "SELECT * FROM customers WHERE id = ?",
            (customer_id,)
        ).fetchone()

        assert customer["name"] == "Updated Customer"
        assert customer["phone"] == "9999999999"


def test_admin_can_toggle_customer_status(client):
    login_as_supplier_admin(client)

    from app import get_db

    with client.application.app_context():
        conn = get_db()
        cursor = conn.execute(
            "INSERT INTO customers (name) VALUES (?)",
            ("Status Customer",)
        )
        customer_id = cursor.lastrowid
        conn.commit()

    response = client.post(
        f"/customers/toggle/{customer_id}"
    )

    assert response.status_code == 302

    with client.application.app_context():
        conn = get_db()
        customer = conn.execute(
            "SELECT is_active FROM customers WHERE id = ?",
            (customer_id,)
        ).fetchone()

        assert customer["is_active"] == 0


def test_staff_cannot_access_customer_management(client):
    from app import create_user, get_db

    with client.application.app_context():
        assert create_user("customer_staff", "StaffPassword123!")

        conn = get_db()
        conn.execute(
            "UPDATE users SET role = 'staff' WHERE username = ?",
            ("customer_staff",)
        )
        conn.commit()

    client.post(
        "/login",
        data={
            "username": "customer_staff",
            "password": "StaffPassword123!"
        }
    )

    response = client.get("/customers")

    assert response.status_code == 302
    assert "/" in response.location

def setup_sales_data(client):
    login_as_supplier_admin(client)

    from app import get_db

    with client.application.app_context():
        conn = get_db()

        customer_cursor = conn.execute(
            """
            INSERT INTO customers (name)
            VALUES (?)
            """,
            ("Sales Test Customer",)
        )
        customer_id = customer_cursor.lastrowid

        product_cursor = conn.execute(
            """
            INSERT INTO products (name, category, quantity, price)
            VALUES (?, ?, ?, ?)
            """,
            ("Sales Test Product", "Electronics", 50, 100)
        )
        product_id = product_cursor.lastrowid

        sku = f"ST-{product_id:04d}"

        conn.execute(
            "UPDATE products SET sku = ? WHERE id = ?",
            (sku, product_id)
        )

        conn.commit()

    return customer_id, product_id

def test_admin_can_open_sales_management(client):
    setup_sales_data(client)

    response = client.get("/sales")

    assert response.status_code == 200
    assert b"Sales" in response.data
    assert b"Sales Test Customer" in response.data

def test_admin_can_create_sales_invoice(client):
    customer_id, product_id = setup_sales_data(client)

    response = client.post(
        "/sales",
        data={
            "customer_id": str(customer_id),
            "invoice_date": "2026-12-20",
            "notes": "Test invoice",
            "product_id": [str(product_id)],
            "quantity": ["5"]
        }
    )

    assert response.status_code == 302

    from app import get_db

    with client.application.app_context():
        conn = get_db()

        product = conn.execute(
            "SELECT quantity FROM products WHERE id = ?",
            (product_id,)
        ).fetchone()

        invoice = conn.execute(
            "SELECT * FROM sales_invoices WHERE customer_id = ?",
            (customer_id,)
        ).fetchone()

        item = conn.execute(
            "SELECT * FROM sales_invoice_items WHERE invoice_id = ?",
            (invoice["id"],)
        ).fetchone()

        assert product["quantity"] == 45
        assert invoice["invoice_number"] == "INV-000001"
        assert invoice["total"] == 500
        assert item["quantity"] == 5
        assert item["unit_price"] == 100

def test_sales_invoice_uses_fefo_batch_allocation(client):
    customer_id, product_id = setup_sales_data(client)

    from app import get_db

    with client.application.app_context():
        conn = get_db()

        # Create two batches with different expiry dates.
        conn.execute(
            """
            INSERT INTO product_batches (
                product_id, batch_number, expiry_date, quantity
            )
            VALUES (?, ?, ?, ?)
            """,
            (product_id, "BATCH-LATER", "2027-02-15", 8)
        )

        conn.execute(
            """
            INSERT INTO product_batches (
                product_id, batch_number, expiry_date, quantity
            )
            VALUES (?, ?, ?, ?)
            """,
            (product_id, "BATCH-EARLIER", "2027-01-15", 5)
        )

        conn.commit()

        batches = conn.execute(
            """
            SELECT id, batch_number
            FROM product_batches
            WHERE product_id = ?
            """,
            (product_id,)
        ).fetchall()

        batch_ids = {
            batch["batch_number"]: batch["id"]
            for batch in batches
        }

    response = client.post(
        "/sales",
        data={
            "customer_id": str(customer_id),
            "invoice_date": "2026-12-22",
            "notes": "",
            "product_id": [str(product_id)],
            "quantity": ["6"]
        }
    )

    assert response.status_code == 302

    with client.application.app_context():
        conn = get_db()

        allocations = conn.execute(
            """
            SELECT batch_id, quantity
            FROM sales_invoice_batch_items
            ORDER BY id ASC
            """
        ).fetchall()

        earlier_batch = conn.execute(
            """
            SELECT quantity FROM product_batches
            WHERE id = ?
            """,
            (batch_ids["BATCH-EARLIER"],)
        ).fetchone()

        later_batch = conn.execute(
            """
            SELECT quantity FROM product_batches
            WHERE id = ?
            """,
            (batch_ids["BATCH-LATER"],)
        ).fetchone()

        assert len(allocations) == 2
        assert allocations[0]["batch_id"] == batch_ids["BATCH-EARLIER"]
        assert allocations[0]["quantity"] == 5
        assert allocations[1]["batch_id"] == batch_ids["BATCH-LATER"]
        assert allocations[1]["quantity"] == 1

        assert earlier_batch["quantity"] == 0
        assert later_batch["quantity"] == 7

def test_sales_invoice_does_not_allocate_expired_batch(client):
    customer_id, product_id = setup_sales_data(client)

    from app import get_db

    with client.application.app_context():
        conn = get_db()

        conn.execute(
            """
            INSERT INTO product_batches (
                product_id, batch_number, expiry_date, quantity
            )
            VALUES (?, ?, ?, ?)
            """,
            (product_id, "EXPIRED-001", "2026-12-21", 10)
        )

        conn.execute(
            """
            INSERT INTO product_batches (
                product_id, batch_number, expiry_date, quantity
            )
            VALUES (?, ?, ?, ?)
            """,
            (product_id, "VALID-001", "2027-06-15", 5)
        )

        conn.commit()

    response = client.post(
        "/sales",
        data={
            "customer_id": str(customer_id),
            "invoice_date": "2026-12-22",
            "notes": "",
            "product_id": [str(product_id)],
            "quantity": ["5"]
        }
    )

    assert response.status_code == 302

    with client.application.app_context():
        conn = get_db()

        allocations = conn.execute(
            """
            SELECT b.batch_number, s.quantity
            FROM sales_invoice_batch_items s
            JOIN product_batches b ON b.id = s.batch_id
            """
        ).fetchall()

        assert len(allocations) == 1
        assert allocations[0]["batch_number"] == "VALID-001"
        assert allocations[0]["quantity"] == 5

        expired_batch = conn.execute(
            """
            SELECT quantity FROM product_batches
            WHERE batch_number = 'EXPIRED-001'
            """
        ).fetchone()

        assert expired_batch["quantity"] == 10

def test_sales_invoice_uses_legacy_stock_after_batches(client):
    customer_id, product_id = setup_sales_data(client)

    from app import get_db

    with client.application.app_context():
        conn = get_db()

        # Total stock = 50, batch stock = 20, legacy stock = 30.
        conn.execute(
            """
            INSERT INTO product_batches (
                product_id, batch_number, expiry_date, quantity
            )
            VALUES (?, ?, ?, ?)
            """,
            (product_id, "BATCH-LEGACY-TEST", "2027-06-15", 20)
        )
        conn.commit()

    response = client.post(
        "/sales",
        data={
            "customer_id": str(customer_id),
            "invoice_date": "2026-12-22",
            "notes": "",
            "product_id": [str(product_id)],
            "quantity": ["25"]
        }
    )

    assert response.status_code == 302

    with client.application.app_context():
        conn = get_db()

        batch = conn.execute(
            """
            SELECT quantity FROM product_batches
            WHERE product_id = ?
            """,
            (product_id,)
        ).fetchone()

        product = conn.execute(
            """
            SELECT quantity FROM products
            WHERE id = ?
            """,
            (product_id,)
        ).fetchone()

        allocation = conn.execute(
            """
            SELECT quantity FROM sales_invoice_batch_items
            """
        ).fetchone()

        assert batch["quantity"] == 0
        assert product["quantity"] == 25
        assert allocation["quantity"] == 20

def test_sales_rejects_quantity_exceeding_non_expired_stock(client):
    customer_id, product_id = setup_sales_data(client)

    from app import get_db

    with client.application.app_context():
        conn = get_db()

        conn.execute(
            """
            INSERT INTO product_batches (
                product_id, batch_number, expiry_date, quantity
            )
            VALUES (?, ?, ?, ?)
            """,
            (product_id, "EXPIRED-TEST", "2026-12-21", 40)
        )

        conn.execute(
            """
            INSERT INTO product_batches (
                product_id, batch_number, expiry_date, quantity
            )
            VALUES (?, ?, ?, ?)
            """,
            (product_id, "VALID-TEST", "2027-06-15", 5)
        )

        conn.commit()

    response = client.post(
        "/sales",
        data={
            "customer_id": str(customer_id),
            "invoice_date": "2026-12-22",
            "notes": "",
            "product_id": [str(product_id)],
            "quantity": ["11"]
        }
    )

    assert response.status_code == 302

    with client.application.app_context():
        conn = get_db()

        product = conn.execute(
            "SELECT quantity FROM products WHERE id = ?",
            (product_id,)
        ).fetchone()

        invoice = conn.execute(
            "SELECT COUNT(*) FROM sales_invoices"
        ).fetchone()[0]

        assert product["quantity"] == 50
        assert invoice == 0

def test_sales_invoice_records_stock_movement(client):
    customer_id, product_id = setup_sales_data(client)

    client.post(
        "/sales",
        data={
            "customer_id": str(customer_id),
            "invoice_date": "2026-12-20",
            "notes": "",
            "product_id": [str(product_id)],
            "quantity": ["3"]
        }
    )

    from app import get_db

    with client.application.app_context():
        conn = get_db()

        movement = conn.execute(
            """
            SELECT *
            FROM stock_movements
            WHERE product_id = ? AND action = 'Sale'
            """,
            (product_id,)
        ).fetchone()

        assert movement is not None
        assert movement["quantity_change"] == -3
        assert movement["previous_quantity"] == 50
        assert movement["new_quantity"] == 47

def test_sales_invoice_rejects_insufficient_stock(client):
    customer_id, product_id = setup_sales_data(client)

    response = client.post(
        "/sales",
        data={
            "customer_id": str(customer_id),
            "invoice_date": "2026-12-20",
            "notes": "",
            "product_id": [str(product_id)],
            "quantity": ["60"]
        }
    )

    assert response.status_code == 302

    from app import get_db

    with client.application.app_context():
        conn = get_db()

        product = conn.execute(
            "SELECT quantity FROM products WHERE id = ?",
            (product_id,)
        ).fetchone()

        invoice_count = conn.execute(
            "SELECT COUNT(*) FROM sales_invoices"
        ).fetchone()[0]

        assert product["quantity"] == 50
        assert invoice_count == 0

def test_sales_invoice_rejects_duplicate_products(client):
    customer_id, product_id = setup_sales_data(client)

    response = client.post(
        "/sales",
        data={
            "customer_id": str(customer_id),
            "invoice_date": "2026-12-20",
            "notes": "",
            "product_id": [
                str(product_id),
                str(product_id)
            ],
            "quantity": ["2", "3"]
        }
    )

    assert response.status_code == 302

    from app import get_db

    with client.application.app_context():
        conn = get_db()

        invoice_count = conn.execute(
            "SELECT COUNT(*) FROM sales_invoices"
        ).fetchone()[0]

        product = conn.execute(
            "SELECT quantity FROM products WHERE id = ?",
            (product_id,)
        ).fetchone()

        assert invoice_count == 0
        assert product["quantity"] == 50

def test_sales_invoice_rejects_inactive_customer(client):
    customer_id, product_id = setup_sales_data(client)

    from app import get_db

    with client.application.app_context():
        conn = get_db()
        conn.execute(
            "UPDATE customers SET is_active = 0 WHERE id = ?",
            (customer_id,)
        )
        conn.commit()

    response = client.post(
        "/sales",
        data={
            "customer_id": str(customer_id),
            "invoice_date": "2026-12-20",
            "notes": "",
            "product_id": [str(product_id)],
            "quantity": ["2"]
        }
    )

    assert response.status_code == 302

    with client.application.app_context():
        conn = get_db()
        invoice_count = conn.execute(
            "SELECT COUNT(*) FROM sales_invoices"
        ).fetchone()[0]

        assert invoice_count == 0

def test_staff_cannot_access_sales_management(client):
    from app import create_user, get_db

    with client.application.app_context():
        assert create_user(
            "sales_staff",
            "StaffPassword123!"
        )

        conn = get_db()
        conn.execute(
            "UPDATE users SET role = 'staff' WHERE username = ?",
            ("sales_staff",)
        )
        conn.commit()

    client.post(
        "/login",
        data={
            "username": "sales_staff",
            "password": "StaffPassword123!"
        }
    )

    response = client.get("/sales")

    assert response.status_code == 302
    assert "/" in response.location

def test_admin_can_view_sales_invoice(client):
    customer_id, product_id = setup_sales_data(client)

    client.post(
        "/sales",
        data={
            "customer_id": str(customer_id),
            "invoice_date": "2026-12-20",
            "notes": "Invoice detail test",
            "product_id": [str(product_id)],
            "quantity": ["5"]
        }
    )

    from app import get_db

    with client.application.app_context():
        conn = get_db()

        invoice = conn.execute(
            "SELECT id FROM sales_invoices WHERE customer_id = ?",
            (customer_id,)
        ).fetchone()

        invoice_id = invoice["id"]

    response = client.get(f"/sales/{invoice_id}")

    assert response.status_code == 200
    assert b"INV-000001" in response.data
    assert b"Sales Test Customer" in response.data
    assert b"Sales Test Product" in response.data
    assert b"Invoice detail test" in response.data


def test_sales_invoice_detail_rejects_nonexistent_invoice(client):
    setup_sales_data(client)

    response = client.get("/sales/99999")

    assert response.status_code == 302
    assert "/sales" in response.location


def test_staff_cannot_view_sales_invoice(client):
    customer_id, product_id = setup_sales_data(client)

    client.post(
        "/sales",
        data={
            "customer_id": str(customer_id),
            "invoice_date": "2026-12-20",
            "notes": "",
            "product_id": [str(product_id)],
            "quantity": ["2"]
        }
    )

    from app import get_db, create_user

    with client.application.app_context():
        conn = get_db()

        invoice = conn.execute(
            "SELECT id FROM sales_invoices"
        ).fetchone()

        invoice_id = invoice["id"]

        assert create_user(
            "invoice_staff",
            "StaffPassword123!"
        )

        conn.execute(
            "UPDATE users SET role = 'staff' WHERE username = ?",
            ("invoice_staff",)
        )
        conn.commit()

    client.post(
        "/login",
        data={
            "username": "invoice_staff",
            "password": "StaffPassword123!"
        }
    )

    response = client.get(f"/sales/{invoice_id}")

    assert response.status_code == 302
    assert "/" in response.location

def setup_sales_return_data(client):
    customer_id, product_id = setup_sales_data(client)

    client.post(
        "/sales",
        data={
            "customer_id": str(customer_id),
            "invoice_date": "2026-12-20",
            "notes": "Sales return test invoice",
            "product_id": [str(product_id)],
            "quantity": ["10"]
        }
    )

    from app import get_db

    with client.application.app_context():
        conn = get_db()

        invoice = conn.execute(
            """
            SELECT id
            FROM sales_invoices
            WHERE customer_id = ?
            """,
            (customer_id,)
        ).fetchone()

        invoice_item = conn.execute(
            """
            SELECT id
            FROM sales_invoice_items
            WHERE invoice_id = ?
            """,
            (invoice["id"],)
        ).fetchone()

    return customer_id, product_id, invoice["id"], invoice_item["id"]

def test_sales_return_restores_original_batches(client):
    customer_id, product_id = setup_sales_data(client)

    from app import get_db

    with client.application.app_context():
        conn = get_db()

        conn.execute(
            """
            INSERT INTO product_batches (
                product_id, batch_number, expiry_date, quantity
            )
            VALUES (?, ?, ?, ?)
            """,
            (product_id, "RETURN-LATER", "2027-02-15", 8)
        )

        conn.execute(
            """
            INSERT INTO product_batches (
                product_id, batch_number, expiry_date, quantity
            )
            VALUES (?, ?, ?, ?)
            """,
            (product_id, "RETURN-EARLIER", "2027-01-15", 5)
        )

        conn.commit()

    # Sell 6 units: 5 from earlier batch, 1 from later batch.
    client.post(
        "/sales",
        data={
            "customer_id": str(customer_id),
            "invoice_date": "2026-12-22",
            "notes": "",
            "product_id": [str(product_id)],
            "quantity": ["6"]
        }
    )

    with client.application.app_context():
        conn = get_db()

        invoice = conn.execute(
            """
            SELECT id FROM sales_invoices
            WHERE customer_id = ?
            ORDER BY id DESC LIMIT 1
            """,
            (customer_id,)
        ).fetchone()

        invoice_item = conn.execute(
            """
            SELECT id FROM sales_invoice_items
            WHERE invoice_id = ?
            """,
            (invoice["id"],)
        ).fetchone()

    # First partial return: 4 units.
    response = client.post(
        "/sales-returns",
        data={
            "invoice_id": str(invoice["id"]),
            "invoice_item_id": [str(invoice_item["id"])],
            "quantity": ["4"],
            "reason": "Partial return",
            "return_date": "2026-12-22"
        }
    )

    assert response.status_code == 302

    # Second partial return: remaining 2 units.
    response = client.post(
        "/sales-returns",
        data={
            "invoice_id": str(invoice["id"]),
            "invoice_item_id": [str(invoice_item["id"])],
            "quantity": ["2"],
            "reason": "Remaining return",
            "return_date": "2026-12-22"
        }
    )

    assert response.status_code == 302

    with client.application.app_context():
        conn = get_db()

        batches = conn.execute(
            """
            SELECT batch_number, quantity
            FROM product_batches
            WHERE product_id = ?
            ORDER BY expiry_date ASC
            """,
            (product_id,)
        ).fetchall()

        restored = conn.execute(
            """
            SELECT SUM(quantity)
            FROM sales_return_batch_items
            """
        ).fetchone()[0]

        assert batches[0]["batch_number"] == "RETURN-EARLIER"
        assert batches[0]["quantity"] == 5

        assert batches[1]["batch_number"] == "RETURN-LATER"
        assert batches[1]["quantity"] == 8

        assert restored == 6

def test_sales_return_keeps_legacy_stock_unbatched(client):
    customer_id, product_id, invoice_id, invoice_item_id = (
        setup_sales_return_data(client)
    )

    response = client.post(
        "/sales-returns",
        data={
            "invoice_id": str(invoice_id),
            "invoice_item_id": [str(invoice_item_id)],
            "quantity": ["3"],
            "reason": "Legacy stock return",
            "return_date": "2026-12-22"
        }
    )

    assert response.status_code == 302

    from app import get_db

    with client.application.app_context():
        conn = get_db()

        product = conn.execute(
            "SELECT quantity FROM products WHERE id = ?",
            (product_id,)
        ).fetchone()

        batch_count = conn.execute(
            """
            SELECT COUNT(*)
            FROM product_batches
            WHERE product_id = ?
            """,
            (product_id,)
        ).fetchone()[0]

        batch_return_count = conn.execute(
            "SELECT COUNT(*) FROM sales_return_batch_items"
        ).fetchone()[0]

        assert product["quantity"] == 43
        assert batch_count == 0
        assert batch_return_count == 0

def test_admin_can_open_sales_returns(client):
    setup_sales_return_data(client)

    response = client.get("/sales-returns")

    assert response.status_code == 200
    assert b"Sales Returns" in response.data
    assert b"Sales Return History" in response.data
    assert b"Sales Test Customer" in response.data


def test_sales_return_updates_stock_and_records_movement(client):
    customer_id, product_id, invoice_id, invoice_item_id = (
        setup_sales_return_data(client)
    )

    response = client.post(
        "/sales-returns",
        data={
            "invoice_id": str(invoice_id),
            "invoice_item_id": [str(invoice_item_id)],
            "quantity": ["3"],
            "reason": "Damaged product",
            "return_date": "2026-12-20"
        }
    )

    assert response.status_code == 302

    from app import get_db

    with client.application.app_context():
        conn = get_db()

        product = conn.execute(
            "SELECT quantity FROM products WHERE id = ?",
            (product_id,)
        ).fetchone()

        sales_return = conn.execute(
            """
            SELECT *
            FROM sales_returns
            WHERE invoice_id = ?
            """,
            (invoice_id,)
        ).fetchone()

        return_item = conn.execute(
            """
            SELECT *
            FROM sales_return_items
            WHERE return_id = ?
            """,
            (sales_return["id"],)
        ).fetchone()

        movement = conn.execute(
            """
            SELECT *
            FROM stock_movements
            WHERE product_id = ?
              AND action = 'Sales Return'
            """,
            (product_id,)
        ).fetchone()

        assert product["quantity"] == 43
        assert sales_return["return_number"] == "RET-000001"
        assert sales_return["total_refund"] == 300
        assert return_item["quantity"] == 3
        assert return_item["refund_amount"] == 300

        assert movement is not None
        assert movement["quantity_change"] == 3
        assert movement["previous_quantity"] == 40
        assert movement["new_quantity"] == 43


def test_sales_return_rejects_quantity_exceeding_remaining(client):
    customer_id, product_id, invoice_id, invoice_item_id = (
        setup_sales_return_data(client)
    )

    # First return: 6 units
    client.post(
        "/sales-returns",
        data={
            "invoice_id": str(invoice_id),
            "invoice_item_id": [str(invoice_item_id)],
            "quantity": ["6"],
            "reason": "Partial return",
            "return_date": "2026-12-20"
        }
    )

    # Second return attempts to return 5 more (only 4 remain)
    response = client.post(
        "/sales-returns",
        data={
            "invoice_id": str(invoice_id),
            "invoice_item_id": [str(invoice_item_id)],
            "quantity": ["5"],
            "reason": "Excess return",
            "return_date": "2026-12-20"
        }
    )

    assert response.status_code == 302

    from app import get_db

    with client.application.app_context():
        conn = get_db()

        product = conn.execute(
            "SELECT quantity FROM products WHERE id = ?",
            (product_id,)
        ).fetchone()

        returned_quantity = conn.execute(
            """
            SELECT COALESCE(SUM(quantity), 0)
            FROM sales_return_items
            WHERE invoice_item_id = ?
            """,
            (invoice_item_id,)
        ).fetchone()[0]

        assert product["quantity"] == 46
        assert returned_quantity == 6


def test_sales_return_invoice_items_api(client):
    customer_id, product_id, invoice_id, invoice_item_id = (
        setup_sales_return_data(client)
    )

    response = client.get(
        f"/sales-returns/invoice/{invoice_id}/items"
    )

    assert response.status_code == 200

    items = response.get_json()

    assert len(items) == 1
    assert items[0]["id"] == invoice_item_id
    assert items[0]["product_name"] == "Sales Test Product"
    assert items[0]["sold_quantity"] == 10
    assert items[0]["returned_quantity"] == 0
    assert items[0]["remaining_quantity"] == 10
    assert items[0]["unit_price"] == 100


def test_sales_return_invoice_items_api(client):
    customer_id, product_id, invoice_id, invoice_item_id = (
        setup_sales_return_data(client)
    )

    response = client.get(
        f"/sales-returns/invoice/{invoice_id}/items"
    )

    assert response.status_code == 200

    items = response.get_json()

    assert len(items) == 1
    assert items[0]["id"] == invoice_item_id
    assert items[0]["product_name"] == "Sales Test Product"
    assert items[0]["sold_quantity"] == 10
    assert items[0]["returned_quantity"] == 0
    assert items[0]["remaining_quantity"] == 10
    assert items[0]["unit_price"] == 100

def test_staff_cannot_access_sales_returns(client):
    from app import create_user, get_db

    with client.application.app_context():
        assert create_user(
            "returns_staff",
            "StaffPassword123!"
        )

        conn = get_db()

        conn.execute(
            "UPDATE users SET role = 'staff' WHERE username = ?",
            ("returns_staff",)
        )
        conn.commit()

    client.post(
        "/login",
        data={
            "username": "returns_staff",
            "password": "StaffPassword123!"
        }
    )

    response = client.get("/sales-returns")

    assert response.status_code == 302
    assert "/" in response.location

    api_response = client.get("/sales-returns/invoice/1/items")

    assert api_response.status_code == 302
    assert "/" in api_response.location

def test_sales_return_allows_multiple_partial_returns(client):
    customer_id, product_id, invoice_id, invoice_item_id = (
        setup_sales_return_data(client)
    )

    # First return: 4 units
    client.post(
        "/sales-returns",
        data={
            "invoice_id": str(invoice_id),
            "invoice_item_id": [str(invoice_item_id)],
            "quantity": ["4"],
            "reason": "First partial return",
            "return_date": "2026-12-20"
        }
    )

    # Second return: remaining 6 units
    client.post(
        "/sales-returns",
        data={
            "invoice_id": str(invoice_id),
            "invoice_item_id": [str(invoice_item_id)],
            "quantity": ["6"],
            "reason": "Second partial return",
            "return_date": "2026-12-20"
        }
    )

    from app import get_db

    with client.application.app_context():
        conn = get_db()

        product = conn.execute(
            "SELECT quantity FROM products WHERE id = ?",
            (product_id,)
        ).fetchone()

        return_count = conn.execute(
            """
            SELECT COUNT(*)
            FROM sales_returns
            WHERE invoice_id = ?
            """,
            (invoice_id,)
        ).fetchone()[0]

        returned_quantity = conn.execute(
            """
            SELECT SUM(quantity)
            FROM sales_return_items
            WHERE invoice_item_id = ?
            """,
            (invoice_item_id,)
        ).fetchone()[0]

        assert product["quantity"] == 50
        assert return_count == 2
        assert returned_quantity == 10

def test_sales_return_rejects_zero_quantity(client):
    customer_id, product_id, invoice_id, invoice_item_id = (
        setup_sales_return_data(client)
    )

    response = client.post(
        "/sales-returns",
        data={
            "invoice_id": str(invoice_id),
            "invoice_item_id": [str(invoice_item_id)],
            "quantity": ["0"],
            "reason": "Invalid return",
            "return_date": "2026-12-20"
        }
    )

    assert response.status_code == 302

    from app import get_db

    with client.application.app_context():
        conn = get_db()

        return_count = conn.execute(
            "SELECT COUNT(*) FROM sales_returns"
        ).fetchone()[0]

        product = conn.execute(
            "SELECT quantity FROM products WHERE id = ?",
            (product_id,)
        ).fetchone()

        assert return_count == 0
        assert product["quantity"] == 40

def test_admin_can_open_sales_reports(client):
    setup_sales_data(client)

    response = client.get("/sales-reports")

    assert response.status_code == 200
    assert b"Sales Reports" in response.data
    assert b"Gross Sales" in response.data
    assert b"Total Refunds" in response.data
    assert b"Net Sales" in response.data
    assert b"Total Invoices" in response.data
    assert b"Average Invoice Value" in response.data


def test_sales_reports_calculates_sales_and_refunds(client):
    customer_id, product_id = setup_sales_data(client)

    client.post(
        "/sales",
        data={
            "customer_id": str(customer_id),
            "invoice_date": "2026-12-20",
            "notes": "",
            "product_id": [str(product_id)],
            "quantity": ["5"]
        }
    )

    from app import get_db

    with client.application.app_context():
        conn = get_db()

        invoice = conn.execute(
            "SELECT id FROM sales_invoices WHERE customer_id = ?",
            (customer_id,)
        ).fetchone()

        conn.execute(
            """
            INSERT INTO sales_returns
            (return_number, invoice_id, reason, return_date, total_refund)
            VALUES (?, ?, ?, ?, ?)
            """,
            ("RET-REPORT-001", invoice["id"], "Test refund", "2026-12-20", 100)
        )
        conn.commit()

    response = client.get("/sales-reports")

    assert response.status_code == 200
    assert b"500.00" in response.data
    assert b"100.00" in response.data
    assert b"400.00" in response.data

def test_sales_reports_date_filter(client):
    customer_id, product_id = setup_sales_data(client)

    client.post(
        "/sales",
        data={
            "customer_id": str(customer_id),
            "invoice_date": "2026-12-20",
            "notes": "",
            "product_id": [str(product_id)],
            "quantity": ["5"]
        }
    )

    response = client.get(
        "/sales-reports?start_date=2026-12-20&end_date=2026-12-20"
    )

    assert response.status_code == 200
    assert b"500.00" in response.data
    assert b"Sales Test Product" in response.data

    response = client.get(
        "/sales-reports?start_date=2026-12-21&end_date=2026-12-22"
    )

    assert response.status_code == 200
    assert b"Sales Test Product" not in response.data

def test_sales_reports_excludes_cancelled_invoices(client):
    customer_id, product_id = setup_sales_data(client)

    client.post(
        "/sales",
        data={
            "customer_id": str(customer_id),
            "invoice_date": "2026-12-20",
            "notes": "",
            "product_id": [str(product_id)],
            "quantity": ["5"]
        }
    )

    from app import get_db

    with client.application.app_context():
        conn = get_db()
        conn.execute(
            """
            UPDATE sales_invoices
            SET status = 'Cancelled'
            WHERE customer_id = ?
            """,
            (customer_id,)
        )
        conn.commit()

    response = client.get("/sales-reports")

    assert response.status_code == 200
    assert b"Sales Test Product" not in response.data
    assert b"500.00" not in response.data

def test_admin_can_export_sales_reports_csv(client):
    customer_id, product_id = setup_sales_data(client)

    client.post(
        "/sales",
        data={
            "customer_id": str(customer_id),
            "invoice_date": "2026-12-20",
            "notes": "",
            "product_id": [str(product_id)],
            "quantity": ["5"]
        }
    )

    response = client.get("/sales-reports/export")

    assert response.status_code == 200
    assert response.mimetype == "text/csv"
    assert b"Invoice Number" in response.data
    assert b"Invoice Date" in response.data
    assert b"Customer" in response.data
    assert b"Gross Sales" in response.data
    assert b"INV-000001" in response.data
    assert b"Sales Test Customer" in response.data

def test_staff_cannot_access_sales_reports(client):
    from app import create_user, get_db

    with client.application.app_context():
        assert create_user(
            "reports_staff",
            "StaffPassword123!"
        )

        conn = get_db()
        conn.execute(
            "UPDATE users SET role = 'staff' WHERE username = ?",
            ("reports_staff",)
        )
        conn.commit()

    client.post(
        "/login",
        data={
            "username": "reports_staff",
            "password": "StaffPassword123!"
        }
    )

    response = client.get("/sales-reports")

    assert response.status_code == 302
    assert "/" in response.location


def test_admin_can_open_inventory_forecast(client):
    setup_sales_data(client)

    response = client.get("/inventory-forecast")

    assert response.status_code == 200
    assert b"Inventory Forecasting" in response.data
    assert b"Sales Test Product" in response.data


def test_staff_cannot_access_inventory_forecast(client):
    from app import create_user, get_db

    with client.application.app_context():
        assert create_user(
            "forecast_staff",
            "StaffPassword123!"
        )

        conn = get_db()
        conn.execute(
            "UPDATE users SET role = 'staff' WHERE username = ?",
            ("forecast_staff",)
        )
        conn.commit()

    client.post(
        "/login",
        data={
            "username": "forecast_staff",
            "password": "StaffPassword123!"
        }
    )

    response = client.get("/inventory-forecast")

    assert response.status_code == 302
    assert "/" in response.location


def test_inventory_forecast_calculates_sales_demand(client):
    customer_id, product_id = setup_sales_data(client)

    from app import get_db
    from datetime import datetime

    today = datetime.utcnow().date().isoformat()

    client.post(
        "/sales",
        data={
            "customer_id": str(customer_id),
            "invoice_date": today,
            "notes": "Forecast test sale",
            "product_id": [str(product_id)],
            "quantity": ["10"]
        }
    )

    response = client.get("/inventory-forecast")

    assert response.status_code == 200
    assert b"Sales Test Product" in response.data
    assert b"40" in response.data
    assert b"10" in response.data
    assert b"Healthy" in response.data


def test_inventory_forecast_subtracts_returned_quantity(client):
    customer_id, product_id, invoice_id, invoice_item_id = (
        setup_sales_return_data(client)
    )

    client.post(
        "/sales-returns",
        data={
            "invoice_id": str(invoice_id),
            "invoice_item_id": [str(invoice_item_id)],
            "quantity": ["3"],
            "reason": "Forecast return test",
            "return_date": "2026-12-20"
        }
    )

    response = client.get("/inventory-forecast")

    assert response.status_code == 200
    assert b"Sales Test Product" in response.data
    assert b"43" in response.data
    assert b"7" in response.data
    assert b"Healthy" in response.data


def test_admin_can_open_inventory_valuation(client):
    setup_sales_data(client)

    response = client.get("/inventory-valuation")

    assert response.status_code == 200
    assert b"Inventory Valuation" in response.data
    assert b"Sales Test Product" in response.data


def test_inventory_valuation_calculates_stock_value(client):
    setup_sales_data(client)

    response = client.get("/inventory-valuation")

    assert response.status_code == 200

    # Quantity 50 x Selling price 100 = Stock value 5000
    assert b"5,000.00" in response.data
    assert b"Electronics" in response.data
    assert b"50" in response.data


def test_inventory_valuation_csv_export(client):
    setup_sales_data(client)

    response = client.get("/inventory-valuation/export")

    assert response.status_code == 200
    assert response.mimetype == "text/csv"
    assert "stocktrack_inventory_valuation.csv" in response.headers[
        "Content-Disposition"
    ]
    assert b"Sales Test Product" in response.data
    assert b"Electronics" in response.data
    assert b"5000.0" in response.data


def test_staff_cannot_access_inventory_valuation(client):
    from app import create_user, get_db

    with client.application.app_context():
        assert create_user(
            "valuation_staff",
            "StaffPassword123!"
        )

        conn = get_db()
        conn.execute(
            "UPDATE users SET role = 'staff' WHERE username = ?",
            ("valuation_staff",)
        )
        conn.commit()

    client.post(
        "/login",
        data={
            "username": "valuation_staff",
            "password": "StaffPassword123!"
        }
    )

    response = client.get("/inventory-valuation")

    assert response.status_code == 302
    assert "/" in response.location

def test_admin_can_open_batch_management(client):
    from app import get_db

    setup_sales_data(client)

    response = client.get("/batches")

    assert response.status_code == 200
    assert b"Batch Management" in response.data

def test_batch_management_search_and_status_filters(client):
    from app import get_db
    from datetime import datetime, timedelta

    setup_sales_data(client)

    today = datetime.utcnow().date()
    expiring_date = (today + timedelta(days=5)).isoformat()
    active_date = (today + timedelta(days=60)).isoformat()
    expired_date = (today - timedelta(days=5)).isoformat()

    with client.application.app_context():
        conn = get_db()

        product_id = conn.execute(
            "SELECT id FROM products WHERE name = ?",
            ("Sales Test Product",)
        ).fetchone()["id"]

        conn.executemany(
            """
            INSERT INTO product_batches (
                product_id, batch_number, expiry_date, quantity
            )
            VALUES (?, ?, ?, ?)
            """,
            [
                (product_id, "EXPIRING-001", expiring_date, 10),
                (product_id, "ACTIVE-001", active_date, 20),
                (product_id, "EXPIRED-001", expired_date, 5),
                (product_id, "DEPLETED-001", active_date, 0),
            ]
        )
        conn.commit()

    response = client.get("/batches?search=EXPIRING-001")
    assert response.status_code == 200
    assert b"EXPIRING-001" in response.data
    assert b"ACTIVE-001" not in response.data

    response = client.get("/batches?status=expiring")
    assert b"EXPIRING-001" in response.data
    assert b"ACTIVE-001" not in response.data

    response = client.get("/batches?status=expired")
    assert b"EXPIRED-001" in response.data
    assert b"EXPIRING-001" not in response.data

    response = client.get("/batches?status=depleted")
    assert b"DEPLETED-001" in response.data
    assert b"ACTIVE-001" not in response.data

def test_staff_cannot_access_batch_management(client):
    from app import create_user, get_db

    with client.application.app_context():
        assert create_user(
            "batch_staff",
            "StaffPassword123!"
        )

        conn = get_db()
        conn.execute(
            "UPDATE users SET role = 'staff' WHERE username = ?",
            ("batch_staff",)
        )
        conn.commit()

    client.post(
        "/login",
        data={
            "username": "batch_staff",
            "password": "StaffPassword123!"
        }
    )

    response = client.get("/batches")

    assert response.status_code == 302
    assert "/" in response.location

def test_admin_can_open_barcode_management(client):
    setup_sales_data(client)

    response = client.get("/barcodes")

    assert response.status_code == 200
    assert b"Barcode & QR Management" in response.data
    assert b"Sales Test Product" in response.data
    assert b"ST-" in response.data


def test_product_barcode_returns_png(client):
    _, product_id = setup_sales_data(client)

    response = client.get(
        f"/barcodes/{product_id}/barcode.png"
    )

    assert response.status_code == 200
    assert response.mimetype == "image/png"
    assert response.data.startswith(b"\x89PNG\r\n\x1a\n")


def test_product_qr_returns_png(client):
    _, product_id = setup_sales_data(client)

    response = client.get(
        f"/barcodes/{product_id}/qr.png"
    )

    assert response.status_code == 200
    assert response.mimetype == "image/png"
    assert response.data.startswith(b"\x89PNG\r\n\x1a\n")


def test_barcode_routes_return_404_for_missing_product(client):
    login_as_supplier_admin(client)

    barcode_response = client.get(
        "/barcodes/999999/barcode.png"
    )
    qr_response = client.get(
        "/barcodes/999999/qr.png"
    )

    assert barcode_response.status_code == 404
    assert qr_response.status_code == 404


def test_staff_cannot_access_barcode_management(client):
    from app import create_user, get_db

    with client.application.app_context():
        assert create_user(
            "barcode_staff",
            "StaffPassword123!"
        )

        conn = get_db()
        conn.execute(
            "UPDATE users SET role = 'staff' WHERE username = ?",
            ("barcode_staff",)
        )
        conn.commit()

    client.post(
        "/login",
        data={
            "username": "barcode_staff",
            "password": "StaffPassword123!"
        }
    )

    response = client.get("/barcodes")

    assert response.status_code == 302
    assert "/" in response.location