"""Tạo tài khoản MANAGER đầu tiên một cách an toàn."""
import getpass
from werkzeug.security import generate_password_hash
from database import get_connection


def main():
    print("=== TẠO TÀI KHOẢN MANAGER CHO TRẠM BƠM ===")
    username = input("Tên đăng nhập (3-50 ký tự): ").strip()
    password = getpass.getpass("Mật khẩu (ít nhất 8 ký tự): ")
    confirm = getpass.getpass("Nhập lại mật khẩu: ")
    if len(username) < 3 or len(username) > 50:
        raise SystemExit("Tên đăng nhập phải dài từ 3 đến 50 ký tự.")
    if len(password) < 8:
        raise SystemExit("Mật khẩu phải có ít nhất 8 ký tự.")
    if password != confirm:
        raise SystemExit("Hai mật khẩu không khớp.")
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("INSERT INTO users (username,password_hash,role) VALUES (%s,%s,'MANAGER')",
                        (username, generate_password_hash(password)))
        print(f"Đã tạo Manager '{username}'. Mở http://127.0.0.1:5000/login để đăng nhập.")
    except Exception as exc:
        if "Duplicate" in str(exc):
            raise SystemExit("Tên đăng nhập đã tồn tại. Chạy lại và chọn tên khác.")
        raise SystemExit(f"Không tạo được Manager: {exc}")
    finally:
        conn.close()

if __name__ == "__main__":
    main()
