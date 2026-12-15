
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
            "price": "50000"
        }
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
            ("Test Laptop",)
        ).fetchone()

        assert product is not None
        assert product["category"] == "Electronics"
        assert product["quantity"] == 10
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
            "price": "250"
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