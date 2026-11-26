"""
order-service (Cổng 8003) - Application Zone (Order & Payment)
- Kết nối tới database riêng `order_db` (chứa `orders`, `order_items`, `user_wallets`, `payments`).
- Cô lập hoàn toàn theo mô hình Bắc - Nam (North-South Only, Zero East-West).
- Dùng tài khoản MySQL `order_user` (Least Privilege & Column-Level Privilege):
    + CRUD trên `order_db.orders` và `order_db.order_items`.
    + SELECT, INSERT trên `order_db.payments` (không xóa/sửa được lịch sử giao dịch).
    + SELECT trên `order_db.user_wallets` và CHỈ UPDATE được cột `balance` (không sửa được `credit_limit` hay `status`).
    + SELECT trên `ecommerce.products` và CHỈ UPDATE được cột `stock` (không sửa được `price`).
    + Hoàn toàn không có quyền truy cập `ecommerce.users`.
"""
import os
import time
import uuid
import mysql.connector
import jwt
from fastapi import FastAPI, HTTPException, Header
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
from typing import List, Optional

app = FastAPI(title="order-service")
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])

DB_CONFIG = {
    "host": os.getenv("DB_HOST", "mysql-db"),
    "port": int(os.getenv("DB_PORT", "3306")),
    "user": os.getenv("DB_USER", "order_user"),
    "password": os.getenv("DB_PASSWORD", "Order#Lab2026"),
    "database": os.getenv("DB_NAME", "order_db"),
    "charset": "utf8mb4",
    "use_unicode": True,
}

JWT_SECRET = os.getenv("JWT_SECRET", "zta-lab-super-secret-change-me")
JWT_ALGORITHM = "HS256"


def get_connection():
    return mysql.connector.connect(**DB_CONFIG)


def require_user(authorization: Optional[str] = Header(None)):
    """
    *** CÀI CẮM CHO ZTA ***
    Middleware kiểm tra header Authorization: Bearer <JWT>.
    Luôn trích xuất user_id từ JWT đã xác thực để chống giả mạo định danh (IDOR).
    """
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Thiếu hoặc sai định dạng header Authorization")
    token = authorization.split(" ", 1)[1]
    try:
        payload = jwt.decode(token, JWT_SECRET, algorithms=[JWT_ALGORITHM])
    except jwt.ExpiredSignatureError:
        raise HTTPException(status_code=401, detail="Token đã hết hạn")
    except jwt.InvalidTokenError:
        raise HTTPException(status_code=401, detail="Token không hợp lệ")
    return payload


def mask_card(card_number: Optional[str], method: str, default_masked: str = "****-****-****-4242") -> str:
    """Che giấu số thẻ theo chuẩn PCI-DSS, chỉ giữ 4 số cuối."""
    if method == "cod":
        return "COD-CASH"
    if method == "vietqr":
        return "VIETQR-NAPAS"
    if card_number:
        digits = "".join(ch for ch in card_number if ch.isdigit())
        if len(digits) >= 4:
            return f"****-****-****-{digits[-4:]}"
    return default_masked


class OrderItemIn(BaseModel):
    product_id: int
    quantity: int


class OrderIn(BaseModel):
    items: List[OrderItemIn]
    payment_method: str = "credit_card"
    card_number: Optional[str] = "4111222233334242"


@app.get("/health")
def health():
    return {"status": "ok", "service": "order-service", "database": DB_CONFIG["database"]}


@app.get("/api/orders/wallet")
def get_user_wallet(authorization: Optional[str] = Header(None)):
    """Truy vấn thông tin Ví & Thẻ của người dùng trực tiếp từ order_db.user_wallets."""
    payload = require_user(authorization)
    user_id = payload["user_id"]

    conn = get_connection()
    cursor = conn.cursor(dictionary=True)
    try:
        cursor.execute(
            """
            SELECT user_id, balance, credit_limit, card_holder, card_masked, bank_name, status, updated_at
            FROM user_wallets
            WHERE user_id = %s
            """,
            (user_id,),
        )
        wallet = cursor.fetchone()
        if not wallet:
            raise HTTPException(status_code=404, detail="Không tìm thấy ví thanh toán của người dùng")
        wallet["balance"] = float(wallet["balance"])
        wallet["credit_limit"] = float(wallet["credit_limit"])
        return {"wallet": wallet}
    finally:
        cursor.close()
        conn.close()


@app.post("/api/orders")
def create_order(order: OrderIn, authorization: Optional[str] = Header(None)):
    payload = require_user(authorization)
    user_id = payload["user_id"]

    if not order.items:
        raise HTTPException(status_code=400, detail="Đơn hàng không có sản phẩm")

    for item in order.items:
        if item.quantity <= 0:
            raise HTTPException(status_code=400, detail="Số lượng sản phẩm phải lớn hơn 0")

    method = order.payment_method if order.payment_method in ("credit_card", "vietqr", "cod") else "credit_card"

    conn = get_connection()
    cursor = conn.cursor(dictionary=True)
    try:
        conn.start_transaction()

        total_price = 0.0
        checked_items = []
        for item in order.items:
            cursor.execute(
                "SELECT id, price, stock FROM ecommerce.products WHERE id = %s FOR UPDATE",
                (item.product_id,),
            )
            product = cursor.fetchone()
            if not product:
                raise HTTPException(status_code=404, detail=f"Sản phẩm id={item.product_id} không tồn tại")
            if product["stock"] < item.quantity:
                raise HTTPException(
                    status_code=400,
                    detail=f"Sản phẩm id={item.product_id} không đủ tồn kho (còn {product['stock']})",
                )
            unit_price = float(product["price"])
            total_price += unit_price * item.quantity
            checked_items.append((item.product_id, item.quantity, unit_price))

        # Khóa dòng Ví thanh toán của người dùng trong order_db.user_wallets
        cursor.execute(
            """
            SELECT id, user_id, balance, credit_limit, card_holder, card_masked, bank_name, status
            FROM user_wallets
            WHERE user_id = %s
            FOR UPDATE
            """,
            (user_id,),
        )
        wallet = cursor.fetchone()
        if not wallet:
            raise HTTPException(status_code=404, detail="Tài khoản người dùng chưa có ví thanh toán")

        balance_before = float(wallet["balance"])
        card_masked = mask_card(order.card_number, method, wallet["card_masked"])

        # Nếu Ví bị khóa hoặc Không đủ số dư: bảo toàn tồn kho (không trừ stock), ghi nhận đơn cancelled & payment failed
        if wallet["status"] != "active" or balance_before < total_price:
            cursor.execute(
                """
                INSERT INTO orders (user_id, total_price, status)
                VALUES (%s, %s, 'cancelled')
                """,
                (user_id, total_price),
            )
            order_id = cursor.lastrowid

            for product_id, quantity, unit_price in checked_items:
                cursor.execute(
                    "INSERT INTO order_items (order_id, product_id, quantity, unit_price) VALUES (%s, %s, %s, %s)",
                    (order_id, product_id, quantity, unit_price),
                )

            tx_ref = f"TX-{int(time.time())}-{order_id}-{uuid.uuid4().hex[:6].upper()}"
            cursor.execute(
                """
                INSERT INTO payments (order_id, user_id, amount, balance_after, payment_method, card_masked, transaction_ref, status)
                VALUES (%s, %s, %s, %s, %s, %s, %s, 'failed')
                """,
                (order_id, user_id, total_price, balance_before, method, card_masked, tx_ref),
            )
            conn.commit()

            if wallet["status"] != "active":
                raise HTTPException(
                    status_code=403,
                    detail=f"Ví thanh toán của bạn đang bị khóa (Đã tự động bảo toàn tồn kho và hủy đơn #{order_id})",
                )
            raise HTTPException(
                status_code=400,
                detail=f"Số dư ví thanh toán không đủ (Hiện có: {balance_before:,.0f} đ, Cần: {total_price:,.0f} đ) (Đã tự động bảo toàn tồn kho và hủy đơn #{order_id})",
            )

        # Thanh toán hợp lệ: thực hiện đồng bộ ACID trong cùng Transaction
        cursor.execute(
            """
            INSERT INTO orders (user_id, total_price, status)
            VALUES (%s, %s, 'paid')
            """,
            (user_id, total_price),
        )
        order_id = cursor.lastrowid

        for product_id, quantity, unit_price in checked_items:
            cursor.execute(
                "INSERT INTO order_items (order_id, product_id, quantity, unit_price) VALUES (%s, %s, %s, %s)",
                (order_id, product_id, quantity, unit_price),
            )
            cursor.execute(
                "UPDATE ecommerce.products SET stock = stock - %s WHERE id = %s",
                (quantity, product_id),
            )

        cursor.execute(
            "UPDATE user_wallets SET balance = balance - %s WHERE user_id = %s",
            (total_price, user_id),
        )
        balance_after = round(balance_before - total_price, 2)

        tx_ref = f"TX-{int(time.time())}-{order_id}-{uuid.uuid4().hex[:6].upper()}"
        cursor.execute(
            """
            INSERT INTO payments (order_id, user_id, amount, balance_after, payment_method, card_masked, transaction_ref, status)
            VALUES (%s, %s, %s, %s, %s, %s, %s, 'success')
            """,
            (order_id, user_id, total_price, balance_after, method, card_masked, tx_ref),
        )
        payment_id = cursor.lastrowid

        conn.commit()

        return {
            "order_id": order_id,
            "total_price": total_price,
            "status": "paid",
            "payment": {
                "payment_id": payment_id,
                "order_id": order_id,
                "amount": total_price,
                "balance_before": balance_before,
                "balance_after": balance_after,
                "card_holder": wallet["card_holder"],
                "bank_name": wallet["bank_name"],
                "payment_method": method,
                "card_masked": card_masked,
                "transaction_ref": tx_ref,
                "status": "success",
            },
        }
    except HTTPException:
        if conn.in_transaction:
            conn.rollback()
        raise
    except mysql.connector.Error as e:
        if conn.in_transaction:
            conn.rollback()
        raise HTTPException(status_code=500, detail=f"Lỗi cơ sở dữ liệu: {e}")
    finally:
        cursor.close()
        conn.close()


@app.get("/api/orders/my-orders")
def my_orders(authorization: Optional[str] = Header(None)):
    payload = require_user(authorization)
    user_id = payload["user_id"]

    conn = get_connection()
    cursor = conn.cursor(dictionary=True)
    try:
        cursor.execute(
            """
            SELECT id, total_price, status, created_at
            FROM orders
            WHERE user_id = %s
            ORDER BY created_at DESC
            """,
            (user_id,),
        )
        orders = cursor.fetchall()
        return {"orders": orders}
    finally:
        cursor.close()
        conn.close()


@app.get("/api/orders/{order_id}/payment")
def get_order_payment(order_id: int, authorization: Optional[str] = Header(None)):
    """Tra cứu biên lai thanh toán trực tiếp từ order_db.payments (chống IDOR theo user_id)."""
    payload = require_user(authorization)
    user_id = payload["user_id"]

    conn = get_connection()
    cursor = conn.cursor(dictionary=True)
    try:
        cursor.execute(
            """
            SELECT id, order_id, user_id, amount, balance_after, payment_method, card_masked, transaction_ref, status, created_at
            FROM payments
            WHERE order_id = %s AND user_id = %s
            ORDER BY id DESC LIMIT 1
            """,
            (order_id, user_id),
        )
        payment = cursor.fetchone()
        if not payment:
            raise HTTPException(status_code=404, detail="Không tìm thấy giao dịch thanh toán")
        payment["amount"] = float(payment["amount"])
        if payment["balance_after"] is not None:
            payment["balance_after"] = float(payment["balance_after"])
        return {"payment": payment}
    finally:
        cursor.close()
        conn.close()
