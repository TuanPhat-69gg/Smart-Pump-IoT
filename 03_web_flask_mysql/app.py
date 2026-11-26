import json
import os
import re
import secrets
import socket
import threading
import time
import uuid
from urllib.error import URLError, HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from datetime import datetime, timedelta
from functools import wraps

import paho.mqtt.client as mqtt
from dotenv import load_dotenv
from email_validator import validate_email, EmailNotValidError
from flask import Flask, flash, g, jsonify, redirect, render_template, request, send_from_directory, session, url_for
from flask_wtf.csrf import CSRFProtect
from werkzeug.security import check_password_hash, generate_password_hash

from database import execute, fetch_all, fetch_one, get_connection
from email_service import send_email, send_configured_alert

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
load_dotenv(os.path.join(BASE_DIR, ".env"))

app = Flask(__name__)
app.config["SECRET_KEY"] = os.getenv("SECRET_KEY", "change-me-before-use")
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
app.config["PERMANENT_SESSION_LIFETIME"] = 60 * 60 * 8
csrf = CSRFProtect(app)

mqtt_client = None
mqtt_lock = threading.Lock()
alert_executor = None
last_water_level = None
last_rain_state = None
weather_cache = {}
weather_cache_lock = threading.Lock()
WEATHER_CACHE_SECONDS = 15 * 60

# ================= CẤU HÌNH KEEP-ALIVE (HEARTBEAT) =================
HEARTBEAT_TOPIC = "sump/device/heartbeat"
HEARTBEAT_TIMEOUT_SECONDS = max(10, int(os.getenv("ESP32_HEARTBEAT_TIMEOUT_SEC", "30")))
WATCHDOG_INTERVAL_SECONDS = 2

keep_alive_lock = threading.Lock()
watchdog_thread = None
keep_alive_state = {
    "broker_online": False,
    "broker_ever_connected": False,
    "broker_host": os.getenv("MQTT_HOST", "broker.emqx.io"),
    "broker_port": int(os.getenv("MQTT_PORT", "1883")),
    "broker_last_change": None,
    "broker_offline_since": None,
    "broker_reconnected_mono": None,
    "esp32_online": False,
    "esp32_ever_seen": False,
    "esp32_last_seen_dt": None,
    "esp32_last_seen_mono": None,
    "esp32_offline_since": None,
    "esp32_uptime_sec": None,
    "esp32_rssi": None,
}

# ================= CẤU HÌNH APP MOBILE & PUSH NOTIFICATION =================
APK_FILENAME = "SmartPump.apk"
APK_DIR = os.path.join(BASE_DIR, "static", "downloads")
mobile_alert_lock = threading.Lock()
mobile_alert_cooldown_state = {}
MOBILE_ALERT_COOLDOWN_SECONDS = max(15, int(os.getenv("MOBILE_ALERT_COOLDOWN_SEC", "120")))


def get_lan_ip():
    """Lấy địa chỉ IP mạng LAN của máy tính để điện thoại cùng Wi-Fi kết nối."""
    override = os.getenv("PUBLIC_BASE_URL", "").strip()
    if override:
        return override
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect(("8.8.8.8", 80))
        ip = sock.getsockname()[0]
        if ip and not ip.startswith("127."):
            return ip
    except Exception:
        pass
    finally:
        sock.close()
    try:
        ip = socket.gethostbyname(socket.gethostname())
        if ip and not ip.startswith("127."):
            return ip
    except Exception:
        pass
    return "127.0.0.1"


def get_mobile_base_url():
    """Trả về URL gốc (http://<IP_LAN>:5000 hoặc PUBLIC_BASE_URL) để tạo QR tải App."""
    override = os.getenv("PUBLIC_BASE_URL", "").strip().rstrip("/")
    if override.startswith(("http://", "https://")):
        return override
    port = os.getenv("FLASK_PORT", "5000").strip() or "5000"
    return f"http://{get_lan_ip()}:{port}"


def is_apk_available():
    return os.path.isfile(os.path.join(APK_DIR, APK_FILENAME))


def get_user():
    if "current_user" not in g:
        user_id = session.get("user_id")
        g.current_user = fetch_one(
            "SELECT id, username, role, email, is_active FROM users WHERE id=%s AND is_active=1",
            (user_id,),
        ) if user_id else None
        if user_id and not g.current_user:
            session.clear()
    return g.current_user


@app.context_processor
def inject_user():
    base_url = get_mobile_base_url()
    return {
        "current_user": get_user(),
        "lan_base_url": base_url,
        "apk_download_url": f"{base_url}/download-apk",
        "apk_ready": is_apk_available(),
        "apk_filename": APK_FILENAME,
    }


def login_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if not get_user():
            flash("Vui lòng đăng nhập để tiếp tục.", "warning")
            return redirect(url_for("login"))
        return view(*args, **kwargs)
    return wrapped


def manager_required(view):
    @wraps(view)
    @login_required
    def wrapped(*args, **kwargs):
        user = get_user()
        if user["role"] != "MANAGER":
            try:
                log_activity(user["id"], "ACCESS_DENIED", request.path, result="DENIED", details="Cần vai trò MANAGER")
            except Exception:
                pass
            flash("Tài khoản cư dân không có quyền thực hiện chức năng này.", "danger")
            return redirect(url_for("dashboard"))
        return view(*args, **kwargs)
    return wrapped


def log_activity(actor_id, action, target=None, old_value=None, new_value=None, result="SUCCESS", details=None):
    ip = request.remote_addr if request else None
    execute(
        "INSERT INTO activity_logs (actor_user_id, action, target, old_value, new_value, result, ip_address, details) "
        "VALUES (%s,%s,%s,%s,%s,%s,%s,%s)",
        (actor_id, action, target, str(old_value)[:6000] if old_value is not None else None,
         str(new_value)[:6000] if new_value is not None else None, result, ip, details),
    )


def get_system_settings():
    rows = fetch_all("SELECT setting_key, setting_value FROM system_settings")
    return {r["setting_key"]: r["setting_value"] for r in rows}


def latest_payload(topic):
    row = fetch_one("SELECT raw_payload, recorded_at FROM sensor_logs WHERE topic=%s ORDER BY id DESC LIMIT 1", (topic,))
    if not row:
        return {}, None
    try:
        payload = json.loads(row["raw_payload"] or "{}")
        if not isinstance(payload, dict):
            payload = {"value": payload}
    except (TypeError, json.JSONDecodeError):
        payload = {"raw": row["raw_payload"]}
    return payload, row["recorded_at"]


def parse_percent(value):
    """Chuyển giá trị mực nước sang số phần trăm hợp lệ, nếu có."""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number or number in (float("inf"), float("-inf")):
        return None
    return max(0.0, min(100.0, number))


def format_alert_display(raw_alert):
    """Chuyển mã cảnh báo nội bộ sang câu mô tả tiếng Việt dễ đọc cho người dùng."""
    text = str(raw_alert or "").strip()
    if not text or text.lower() == "không có cảnh báo":
        return "Không có cảnh báo"

    upper = text.upper()
    failsafe_match = re.search(r"TIMEOUT_FAILSAFE_(\d+)S", upper)
    if failsafe_match:
        sec = failsafe_match.group(1)
        return f"Máy bơm tạm nghỉ làm mát (chạy liên tục quá {sec} giây)"
    if "TIMEOUT_FAILSAFE" in upper or "PUMP_FAILSAFE" in upper or "FAILSAFE" in upper:
        return "Máy bơm tạm nghỉ làm mát để bảo vệ động cơ"
    if "ABNORMAL_FLOOD_PIPE_BURST" in upper or "ABNORMAL_FLOOD" in upper or "PIPE_BURST" in upper:
        return "Nước dâng bất thường khi trời tạnh ráo (nghi rò rỉ hoặc vỡ ống)"
    if "HEAVY_RAIN_FLOOD" in upper or "RAIN_FLOOD" in upper:
        return "Mực nước tầng hầm dâng cao do mưa lớn"
    if "SENSOR_ERROR" in upper:
        return "Lỗi cảm biến đo mực nước"
    if "UNKNOWN_ALERT" in upper:
        return "Cảnh báo hệ thống cần kiểm tra"

    # Tránh hiển thị chuỗi JSON payload, topic MQTT hoặc mã nội bộ dạng CODE_NHU_VAY.
    if text.startswith("{") or "/" in text or re.fullmatch(r"[A-Z0-9_\-]+", text):
        return "Cảnh báo hệ thống cần kiểm tra"
    return text


def format_sensor_health(raw_health):
    """Hiển thị rõ Cảm biến thứ 1, thứ 2, thứ 3 thay cho S1, S2, S3."""
    text = str(raw_health or "").strip()
    if not text or text.lower() == "chưa có dữ liệu":
        return "Chưa có dữ liệu"

    matches = re.findall(r"S(\d+)\s*:\s*([0-9]+(?:\.[0-9]+)?)\s*cm", text, flags=re.IGNORECASE)
    if matches:
        parts = [f"Cảm biến thứ {idx}: {val} cm" for idx, val in matches]
        return ", ".join(parts)

    # Fallback nếu định dạng khác nhưng vẫn có ký hiệu S1/S2/S3
    replaced = re.sub(r"\bS(\d+)\s*:", r"Cảm biến thứ \1: ", text, flags=re.IGNORECASE)
    return re.sub(r"\s+", " ", replaced).strip()


def water_level_status(value, threshold_on=80, threshold_off=20, pump_status=None):
    """Hiển thị mực nước đơn giản; chỉ gọi là đang ngập khi máy bơm báo ON."""
    level = parse_percent(value)
    try:
        on_level = float(threshold_on)
    except (TypeError, ValueError):
        on_level = 80.0
    try:
        off_level = float(threshold_off)
    except (TypeError, ValueError):
        off_level = 20.0

    pump_on = str(pump_status or "").strip().upper() == "ON"
    if pump_on:
        label, css_class = "ĐANG NGẬP", "risk-danger"
        if level is None:
            detail = "Máy bơm đang hoạt động; chưa nhận được số đo mực nước mới."
        else:
            detail = f"Máy bơm đang hoạt động. Mực nước hiện tại là {level:g}%."
    elif level is None:
        label, css_class = "CHƯA CÓ DỮ LIỆU", "risk-neutral"
        detail = "Đang chờ số đo mực nước từ cảm biến."
    else:
        # Không phân loại nhiều cấp độ rủi ro theo phần trăm nữa.
        label, css_class = "MỰC NƯỚC HIỆN TẠI", "risk-neutral"
        if level < on_level:
            detail = f"Mực nước đang thấp hơn ngưỡng bật bơm {on_level:g}%."
        else:
            detail = f"Mực nước đã đạt hoặc vượt ngưỡng bật bơm {on_level:g}%; máy bơm hiện đang tắt."

    return {
        "label": label, "class": css_class, "detail": detail, "level": level,
        "threshold_on": on_level, "threshold_off": off_level,
    }


def latest_pump_activity(pump_status):
    """Lấy thời gian từ nhật ký vận hành, không dùng thời điểm nhận MQTT làm thời gian hoạt động."""
    state = str(pump_status or "").strip().upper()
    if state == "ON":
        row = fetch_one(
            "SELECT started_at, ended_at FROM pump_events "
            "WHERE ended_at IS NULL ORDER BY started_at DESC, id DESC LIMIT 1"
        )
        if row and row.get("started_at"):
            return {
                "time": row["started_at"].strftime("%d/%m/%Y %H:%M:%S"),
                "label": "Máy bơm đang chạy từ",
                "note": "",
            }
        return {"time": "Chưa ghi nhận", "label": "Hoạt động bơm gần nhất",
                "note": ""}

    if state == "OFF":
        row = fetch_one(
            "SELECT ended_at FROM pump_events WHERE ended_at IS NOT NULL "
            "ORDER BY ended_at DESC, id DESC LIMIT 1"
        )
        if row and row.get("ended_at"):
            return {
                "time": row["ended_at"].strftime("%d/%m/%Y %H:%M:%S"),
                "label": "Máy bơm dừng gần nhất lúc",
                "note": "",
            }
        return {"time": "Chưa ghi nhận", "label": "Hoạt động bơm gần nhất",
                "note": ""}

    row = fetch_one(
        "SELECT started_at, ended_at FROM pump_events "
        "ORDER BY COALESCE(ended_at, started_at) DESC, id DESC LIMIT 1"
    )
    if not row:
        return {"time": "Chưa ghi nhận", "label": "Hoạt động bơm gần nhất",
                "note": ""}
    activity_at = row.get("ended_at") or row.get("started_at")
    if not activity_at:
        return {"time": "Chưa ghi nhận", "label": "Hoạt động bơm gần nhất",
                "note": ""}
    return {
        "time": activity_at.strftime("%d/%m/%Y %H:%M:%S"),
        "label": "Hoạt động bơm gần nhất",
        "note": "",
    }


def ensure_email_recipients_table():
    """Create recipient list table and migrate the old single recipient if present."""
    execute("""CREATE TABLE IF NOT EXISTS email_recipients (
        id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
        email VARCHAR(254) NOT NULL,
        display_name VARCHAR(100) NULL,
        is_active TINYINT(1) NOT NULL DEFAULT 1,
        created_by BIGINT UNSIGNED NULL,
        created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
        updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
        PRIMARY KEY (id),
        UNIQUE KEY uq_email_recipients_email (email),
        KEY idx_email_recipients_active (is_active),
        CONSTRAINT fk_email_recipients_user FOREIGN KEY (created_by)
          REFERENCES users(id) ON DELETE SET NULL ON UPDATE CASCADE
    ) ENGINE=InnoDB""")
    old = fetch_one("SELECT recipient_email FROM email_settings WHERE id=1")
    if old and old.get("recipient_email"):
        execute("INSERT IGNORE INTO email_recipients (email) VALUES (%s)", (old["recipient_email"],))


def ensure_connection_events_table():
    """Tự tạo bảng connection_events trong MySQL để ghi lịch sử mất kết nối và khôi phục."""
    execute("""CREATE TABLE IF NOT EXISTS connection_events (
        id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
        component ENUM('ESP32', 'MQTT_BROKER') NOT NULL,
        event_type ENUM('OFFLINE', 'ONLINE') NOT NULL,
        occurred_at DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3),
        downtime_seconds INT UNSIGNED NULL,
        details VARCHAR(255) NULL,
        PRIMARY KEY (id),
        KEY idx_conn_events_occurred (occurred_at),
        KEY idx_conn_events_component_time (component, occurred_at)
    ) ENGINE=InnoDB""")


def ensure_mobile_tables():
    """Tự tạo bảng mobile_alerts và mobile_tokens cho App Android nhận Push Notification."""
    execute("""CREATE TABLE IF NOT EXISTS mobile_alerts (
        id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
        alert_type VARCHAR(60) NOT NULL,
        severity ENUM('INFO', 'WARNING', 'CRITICAL') NOT NULL DEFAULT 'WARNING',
        title VARCHAR(180) NOT NULL,
        body VARCHAR(500) NOT NULL,
        target_role ENUM('ALL', 'MANAGER') NOT NULL DEFAULT 'ALL',
        water_level DECIMAL(5,2) NULL,
        created_at DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3),
        PRIMARY KEY (id),
        KEY idx_mobile_alerts_created (created_at),
        KEY idx_mobile_alerts_role_id (target_role, id)
    ) ENGINE=InnoDB""")
    execute("""CREATE TABLE IF NOT EXISTS mobile_tokens (
        token VARCHAR(96) NOT NULL,
        user_id BIGINT UNSIGNED NOT NULL,
        device_name VARCHAR(120) NULL,
        created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
        last_used_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
        PRIMARY KEY (token),
        KEY idx_mobile_tokens_user (user_id),
        CONSTRAINT fk_mobile_tokens_user FOREIGN KEY (user_id)
          REFERENCES users(id) ON DELETE CASCADE ON UPDATE CASCADE
    ) ENGINE=InnoDB""")


def get_mobile_auth_user():
    """Xác thực App Mobile bằng Bearer Token hoặc phiên đăng nhập WebView hiện tại."""
    auth_header = request.headers.get("Authorization", "").strip()
    if auth_header.lower().startswith("bearer "):
        token = auth_header[7:].strip()
        if token:
            row = fetch_one(
                "SELECT u.id, u.username, u.role, u.email, u.is_active "
                "FROM mobile_tokens t JOIN users u ON u.id = t.user_id "
                "WHERE t.token=%s AND u.is_active=1",
                (token,),
            )
            if row:
                try:
                    execute("UPDATE mobile_tokens SET last_used_at=CURRENT_TIMESTAMP WHERE token=%s", (token,))
                except Exception:
                    pass
                return row
    return get_user()


def _mobile_water_returned_safe(since_dt, threshold_off):
    if not since_dt:
        return True
    try:
        row = fetch_one(
            "SELECT MIN(water_level) AS min_lvl FROM sensor_logs "
            "WHERE topic='sump/sensor/level' AND water_level IS NOT NULL AND recorded_at > %s",
            (since_dt,),
        )
        if row and row.get("min_lvl") is not None:
            return float(row["min_lvl"]) <= float(threshold_off)
    except Exception:
        pass
    return False


def create_mobile_push_alert(alert_type, water_level=None, runtime_sec=None, force=False):
    """
    Ghi cảnh báo tiếng Việt thân thiện vào bảng mobile_alerts để App Android bật chuông/rung.
    Có chống spam theo nhóm sự cố (tự reset khi nước rút <= ngưỡng tắt).
    Tuyệt đối không gọi hàm này cho sự kiện Keep-Alive Online/Offline.
    """
    code = str(alert_type or "").strip().upper()
    level_val = parse_percent(water_level)
    level_str = f"{round(level_val)}%" if level_val is not None else "mức cao"

    if code in ("HEAVY_RAIN_FLOOD", "RAIN_FLOOD"):
        group = "FLOOD"
        priority = 2
        severity = "WARNING"
        target_role = "ALL"
        title = f"Cảnh báo ngập tầng hầm ({level_str})"
        body = "Đang có mưa lớn, mực nước tầng hầm dâng cao và máy bơm đã tự động bật. Quý cư dân lưu ý di chuyển xe."
    elif code in ("ABNORMAL_FLOOD_PIPE_BURST", "ABNORMAL_FLOOD"):
        group = "FLOOD"
        priority = 3
        severity = "CRITICAL"
        target_role = "ALL"
        title = f"KHẨN CẤP: Ngập hầm ({level_str}) khi trời không mưa"
        body = "Mực nước tầng hầm dâng bất thường dù trời tạnh ráo, nghi rò rỉ hoặc vỡ đường ống. Kỹ thuật viên cần kiểm tra ngay."
    elif code.startswith("TIMEOUT_FAILSAFE") or code == "PUMP_FAILSAFE":
        group = "FAILSAFE"
        priority = 2
        severity = "CRITICAL"
        target_role = "MANAGER"
        sec_text = f"quá {runtime_sec} giây" if runtime_sec else "vượt giới hạn an toàn"
        title = "Bảo trì: Máy bơm tạm nghỉ làm mát"
        body = f"Bơm chạy liên tục {sec_text} (mực nước {level_str}) nên đã tự ngắt để bảo vệ động cơ. Vui lòng kiểm tra hố bơm."
    elif code in ("HIGH_WATER", "WATER_LEVEL"):
        group = "FLOOD"
        priority = 1
        severity = "WARNING"
        target_role = "ALL"
        title = f"Cảnh báo mực nước tầng hầm ({level_str})"
        body = "Mực nước hầm đã vượt ngưỡng bật bơm tự động. Vui lòng theo dõi tình hình thoát nước."
    elif code == "TEST_PUSH":
        group = "TEST"
        priority = 1
        severity = "INFO"
        target_role = "ALL"
        title = "Kiểm tra thông báo đẩy Smart Pump"
        body = "Thông báo đẩy (rung, chuông và banner màn hình khóa) trên điện thoại đang hoạt động bình thường!"
    else:
        return None

    if not force and group != "TEST":
        settings = get_system_settings()
        try:
            threshold_off = float(settings.get("threshold_off_percent", "20"))
        except (TypeError, ValueError):
            threshold_off = 20.0
        now = datetime.now()
        with mobile_alert_lock:
            prev = mobile_alert_cooldown_state.get(group)
            if prev:
                elapsed = (now - prev["time"]).total_seconds()
                if elapsed < MOBILE_ALERT_COOLDOWN_SECONDS:
                    if not _mobile_water_returned_safe(prev["time"], threshold_off) and priority <= prev["priority"]:
                        return None
            mobile_alert_cooldown_state[group] = {"time": now, "priority": priority}

    try:
        alert_id, _ = execute(
            "INSERT INTO mobile_alerts (alert_type, severity, title, body, target_role, water_level) "
            "VALUES (%s, %s, %s, %s, %s, %s)",
            (code[:60], severity, title[:180], body[:500], target_role, level_val),
        )
        print(f"[MOBILE-PUSH] Đã tạo thông báo #{alert_id} ({code} -> {target_role}): {title}")
        return alert_id
    except Exception as exc:
        print(f"[MOBILE-PUSH] Không lưu được mobile_alerts: {exc}")
        return None


def record_connection_event(component, event_type, downtime_seconds=None, details=None):
    """Ghi sự kiện mất kết nối / khôi phục vào MySQL. Không gửi email cho các sự kiện này."""
    try:
        execute(
            "INSERT INTO connection_events (component, event_type, downtime_seconds, details) "
            "VALUES (%s, %s, %s, %s)",
            (component, event_type, downtime_seconds, str(details)[:255] if details else None),
        )
    except Exception as exc:
        print(f"[KEEP-ALIVE] Không ghi được connection_events ({component}/{event_type}): {exc}")


def format_duration_vi(seconds):
    if seconds is None:
        return "—"
    sec = max(0, int(seconds))
    if sec >= 3600:
        h = sec // 3600
        m = (sec % 3600) // 60
        return f"{h} giờ {m} phút"
    if sec >= 60:
        m = sec // 60
        s = sec % 60
        return f"{m} phút {s} giây" if s else f"{m} phút"
    return f"{sec} giây"


def handle_broker_connected(host, port):
    event_to_log = None
    now = datetime.now()
    now_mono = time.monotonic()
    with keep_alive_lock:
        keep_alive_state["broker_host"] = host
        keep_alive_state["broker_port"] = port
        offline_since = keep_alive_state["broker_offline_since"]
        keep_alive_state["broker_online"] = True
        keep_alive_state["broker_ever_connected"] = True
        keep_alive_state["broker_last_change"] = now
        keep_alive_state["broker_offline_since"] = None
        keep_alive_state["broker_reconnected_mono"] = now_mono
        if offline_since is not None:
            downtime = max(0, int((now - offline_since).total_seconds()))
            event_to_log = (
                "MQTT_BROKER",
                "ONLINE",
                downtime,
                f"Đã khôi phục kết nối MQTT Broker ({host}:{port}) sau {format_duration_vi(downtime)}",
            )
    if event_to_log:
        record_connection_event(*event_to_log)
        print(f"[KEEP-ALIVE] {event_to_log[3]}")


def handle_broker_disconnected(reason_code):
    event_to_log = None
    now = datetime.now()
    with keep_alive_lock:
        if keep_alive_state["broker_online"]:
            keep_alive_state["broker_online"] = False
            keep_alive_state["broker_last_change"] = now
            keep_alive_state["broker_offline_since"] = now
            event_to_log = (
                "MQTT_BROKER",
                "OFFLINE",
                None,
                f"Mất kết nối tới MQTT Broker (lý do: {reason_code})",
            )
    if event_to_log:
        record_connection_event(*event_to_log)
        print(f"[KEEP-ALIVE] {event_to_log[3]}")


def handle_esp32_heartbeat(payload):
    """Cập nhật Last Seen khi nhận sump/device/heartbeat; tự chuyển Online và ghi log khôi phục."""
    event_to_log = None
    now = datetime.now()
    now_mono = time.monotonic()

    uptime_sec = None
    rssi_val = None
    if isinstance(payload, dict):
        try:
            if payload.get("uptime_sec") is not None:
                uptime_sec = max(0, int(payload.get("uptime_sec")))
        except (TypeError, ValueError):
            uptime_sec = None
        try:
            if payload.get("rssi") is not None:
                rssi_val = int(payload.get("rssi"))
        except (TypeError, ValueError):
            rssi_val = None

    with keep_alive_lock:
        was_online = keep_alive_state["esp32_online"]
        offline_since = keep_alive_state["esp32_offline_since"]
        ever_seen = keep_alive_state["esp32_ever_seen"]

        keep_alive_state["esp32_last_seen_dt"] = now
        keep_alive_state["esp32_last_seen_mono"] = now_mono
        keep_alive_state["esp32_uptime_sec"] = uptime_sec
        keep_alive_state["esp32_rssi"] = rssi_val
        keep_alive_state["esp32_ever_seen"] = True

        if not was_online:
            keep_alive_state["esp32_online"] = True
            keep_alive_state["esp32_offline_since"] = None
            if offline_since is not None:
                downtime = max(0, int((now - offline_since).total_seconds()))
                event_to_log = (
                    "ESP32",
                    "ONLINE",
                    downtime,
                    f"ESP32 đã kết nối lại (khôi phục sau {format_duration_vi(downtime)})",
                )
            elif not ever_seen:
                event_to_log = (
                    "ESP32",
                    "ONLINE",
                    None,
                    "ESP32 đã kết nối và bắt đầu gửi Heartbeat",
                )

    if event_to_log:
        record_connection_event(*event_to_log)
        print(f"[KEEP-ALIVE] {event_to_log[3]}")


def heartbeat_watchdog_loop():
    """Kiểm tra định kỳ; quá HEARTBEAT_TIMEOUT_SECONDS (30s) không có Heartbeat -> đánh dấu ESP32 Offline."""
    while True:
        time.sleep(WATCHDOG_INTERVAL_SECONDS)
        event_to_log = None
        now = datetime.now()
        now_mono = time.monotonic()
        with keep_alive_lock:
            broker_ok = keep_alive_state["broker_online"]
            esp_online = keep_alive_state["esp32_online"]
            last_mono = keep_alive_state["esp32_last_seen_mono"]
            reconn_mono = keep_alive_state["broker_reconnected_mono"] or 0.0

            if broker_ok and esp_online and last_mono is not None:
                ref_mono = max(last_mono, reconn_mono)
                elapsed = now_mono - ref_mono
                if elapsed > HEARTBEAT_TIMEOUT_SECONDS:
                    keep_alive_state["esp32_online"] = False
                    keep_alive_state["esp32_offline_since"] = now
                    event_to_log = (
                        "ESP32",
                        "OFFLINE",
                        None,
                        f"Quá {HEARTBEAT_TIMEOUT_SECONDS} giây không nhận Heartbeat từ ESP32",
                    )
        if event_to_log:
            record_connection_event(*event_to_log)
            print(f"[KEEP-ALIVE] {event_to_log[3]}")


def start_heartbeat_watchdog():
    global watchdog_thread
    if watchdog_thread is not None and watchdog_thread.is_alive():
        return
    watchdog_thread = threading.Thread(
        target=heartbeat_watchdog_loop,
        name="esp32-keepalive-watchdog",
        daemon=True,
    )
    watchdog_thread.start()


def get_keep_alive_snapshot():
    """Trả ảnh chụp trạng thái MQTT Broker & ESP32 cho Dashboard Manager."""
    now_mono = time.monotonic()
    with keep_alive_lock:
        broker_online = keep_alive_state["broker_online"]
        broker_host = keep_alive_state["broker_host"]
        broker_port = keep_alive_state["broker_port"]
        esp_online = keep_alive_state["esp32_online"]
        esp_ever_seen = keep_alive_state["esp32_ever_seen"]
        last_seen_dt = keep_alive_state["esp32_last_seen_dt"]
        last_seen_mono = keep_alive_state["esp32_last_seen_mono"]
        reconn_mono = keep_alive_state["broker_reconnected_mono"] or 0.0
        uptime_sec = keep_alive_state["esp32_uptime_sec"]
        rssi_val = keep_alive_state["esp32_rssi"]

    age_sec = max(0, int(now_mono - last_seen_mono)) if last_seen_mono is not None else None
    if broker_online and esp_online and last_seen_mono is not None:
        effective_esp_online = (now_mono - max(last_seen_mono, reconn_mono)) <= HEARTBEAT_TIMEOUT_SECONDS
    else:
        effective_esp_online = False

    if not broker_online:
        esp_detail = "Mất kết nối MQTT Broker nên chưa thể xác minh ESP32"
    elif effective_esp_online:
        esp_detail = f"Đang nhận Heartbeat mỗi 5 giây (timeout {HEARTBEAT_TIMEOUT_SECONDS} giây)"
    elif esp_ever_seen:
        esp_detail = f"Quá {HEARTBEAT_TIMEOUT_SECONDS} giây không nhận Heartbeat"
    else:
        esp_detail = "Chưa nhận được gói Heartbeat đầu tiên từ ESP32"

    return {
        "broker_online": broker_online,
        "broker_label": "ONLINE" if broker_online else "OFFLINE",
        "broker_detail": f"{broker_host}:{broker_port} · {'Đã kết nối' if broker_online else 'Đang mất kết nối'}",
        "esp32_online": effective_esp_online,
        "esp32_label": "ONLINE" if effective_esp_online else "OFFLINE",
        "esp32_detail": esp_detail,
        "last_seen": last_seen_dt.strftime("%d/%m/%Y %H:%M:%S") if last_seen_dt else "Chưa ghi nhận",
        "last_seen_ago": f"{age_sec} giây trước" if age_sec is not None else "Đang chờ Heartbeat",
        "last_seen_seconds": age_sec,
        "timeout_seconds": HEARTBEAT_TIMEOUT_SECONDS,
        "uptime_text": format_duration_vi(uptime_sec) if uptime_sec is not None else "—",
        "rssi_text": f"{rssi_val} dBm" if rssi_val is not None else "—",
    }


def current_email_settings():
    return fetch_one("SELECT * FROM email_settings WHERE id=1") or {
        "recipient_email": "", "enabled": 0, "alert_water_level": 1, "alert_rain": 1, "alert_pump_error": 1
    }


def publish_mqtt(topic, payload, retain=False):
    global mqtt_client
    if mqtt_client is None or not mqtt_client.is_connected():
        return False, "Backend chưa kết nối MQTT. Kiểm tra broker và mạng."
    try:
        info = mqtt_client.publish(topic, json.dumps(payload, ensure_ascii=False), qos=1, retain=retain)
        if info.rc != mqtt.MQTT_ERR_SUCCESS:
            return False, f"MQTT trả về mã lỗi {info.rc}"
        info.wait_for_publish(timeout=3)
        if not info.is_published():
            return False, "Lệnh chưa được xác nhận gửi đến broker."
        return True, None
    except Exception as exc:
        return False, str(exc)


def save_sensor_message(topic, payload):
    level = payload.get("water_level") if topic == "sump/sensor/level" else None
    rain_state = payload.get("weather") if topic == "sump/sensor/rain" else None
    sensor_status = payload.get("sensor_health") if topic == "sump/sensor/status" else None
    pump_state = payload.get("status") if topic == "sump/pump/state" else None
    pump_mode = payload.get("mode") if topic == "sump/pump/state" else None
    alert_code = payload.get("error") or payload.get("alert") if topic in ("sump/alert/status", "sump/pump/state") else None
    execute(
        "INSERT INTO sensor_logs (topic, water_level, rain_value, rain_state, sensor_status, pump_state, pump_mode, alert_code, raw_payload) "
        "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)",
        (topic, level, None, rain_state, str(sensor_status)[:255] if sensor_status is not None else None,
         pump_state, pump_mode, alert_code, json.dumps(payload, ensure_ascii=False)),
    )
    if topic == "sump/pump/state":
        update_pump_event(payload)


def update_pump_event(payload):
    state = str(payload.get("status", "")).upper()
    mode_value = str(payload.get("mode", "AUTO")).upper()
    event_mode = "AUTO" if mode_value == "AUTO" else "MANUAL"
    if state == "ON":
        open_event = fetch_one("SELECT id FROM pump_events WHERE ended_at IS NULL ORDER BY started_at DESC LIMIT 1")
        if not open_event:
            reason = "ABNORMAL_FLOOD_PIPE_BURST" if payload.get("alert") == "PIPE_BURST_WARNING" else ("MANUAL_START" if event_mode == "MANUAL" else "AUTO_THRESHOLD")
            execute(
                "INSERT INTO pump_events (reason, mode, source, notes) VALUES (%s,%s,'MQTT',%s)",
                (reason, event_mode, json.dumps(payload, ensure_ascii=False)),
            )
    elif state == "OFF":
        open_event = fetch_one("SELECT id FROM pump_events WHERE ended_at IS NULL ORDER BY started_at DESC LIMIT 1")
        if open_event:
            execute(
                "UPDATE pump_events SET ended_at=CURRENT_TIMESTAMP(3), duration_seconds=GREATEST(TIMESTAMPDIFF(SECOND, started_at, CURRENT_TIMESTAMP(3)),0), notes=%s WHERE id=%s",
                (json.dumps(payload, ensure_ascii=False), open_event["id"]),
            )


def schedule_alert(alert_type, subject, body):
    # Alert worker is configured in start_mqtt; fall back synchronously if needed.
    global alert_executor
    if alert_executor:
        alert_executor.submit(send_configured_alert, alert_type, subject, body)
    else:
        send_configured_alert(alert_type, subject, body)


def mqtt_on_connect(client, userdata, flags, reason_code, properties):
    if getattr(reason_code, "is_failure", False):
        print(f"[MQTT] Kết nối thất bại: {reason_code}")
        handle_broker_disconnected(reason_code)
        return
    host = os.getenv("MQTT_HOST", "broker.emqx.io")
    port = int(os.getenv("MQTT_PORT", "1883"))
    handle_broker_connected(host, port)
    topics = [
        ("sump/sensor/level", 0),
        ("sump/sensor/rain", 0),
        ("sump/sensor/status", 0),
        ("sump/pump/state", 0),
        ("sump/alert/status", 1),
        (HEARTBEAT_TOPIC, 0),
    ]
    client.subscribe(topics)
    print("[MQTT] Đã kết nối và đăng ký 6 topic (gồm Keep-Alive Heartbeat).")


def mqtt_on_disconnect(client, userdata, disconnect_flags, reason_code, properties=None):
    handle_broker_disconnected(reason_code)


def mqtt_on_message(client, userdata, message):
    global last_water_level, last_rain_state
    topic = message.topic
    try:
        payload = json.loads(message.payload.decode("utf-8", errors="replace"))
        if not isinstance(payload, dict):
            payload = {"value": payload}
        if topic == HEARTBEAT_TOPIC:
            # Chỉ cập nhật trạng thái Keep-Alive (không lưu sensor_logs, không gửi email).
            handle_esp32_heartbeat(payload)
            return
        save_sensor_message(topic, payload)

        settings = get_system_settings()
        threshold_on = int(settings.get("threshold_on_percent", "80"))

        if topic == "sump/sensor/level":
            try:
                level = float(payload.get("water_level"))
            except (ValueError, TypeError):
                level = None
            if level is not None:
                should_alert = level >= threshold_on and (last_water_level is None or last_water_level < threshold_on)
                if should_alert:
                    schedule_alert("WATER_LEVEL", "[CẢNH BÁO] Mực nước trạm bơm vượt ngưỡng",
                                   f"Mực nước hiện tại: {level:.1f}%\nNgưỡng bật bơm: {threshold_on}%\nThời gian máy chủ nhận: {datetime.now():%Y-%m-%d %H:%M:%S}\n\nĐây là email cảnh báo, không phải lệnh điều khiển bơm.")
                    create_mobile_push_alert("HIGH_WATER", water_level=level)
                last_water_level = level

        elif topic == "sump/sensor/rain":
            rain = str(payload.get("weather", "")).upper()
            if rain == "MUA_TO" and last_rain_state != "MUA_TO":
                schedule_alert("RAIN", "[CẢNH BÁO] Phát hiện mưa to tại trạm bơm",
                               f"ESP32 báo trạng thái thời tiết: {rain}.\nThời gian máy chủ nhận: {datetime.now():%Y-%m-%d %H:%M:%S}.")
            last_rain_state = rain

        elif topic == "sump/alert/status":
            error_code = str(payload.get("error", "UNKNOWN_ALERT"))
            schedule_alert("PUMP_ERROR", f"[CẢNH BÁO KHẨN] {error_code}",
                           f"Hệ thống trạm bơm phát sinh cảnh báo: {error_code}\nChi tiết: {json.dumps(payload, ensure_ascii=False)}\nThời gian máy chủ nhận: {datetime.now():%Y-%m-%d %H:%M:%S}")
            fs_match = re.search(r"TIMEOUT_FAILSAFE_(\d+)S", error_code.upper())
            fs_sec = int(fs_match.group(1)) if fs_match else None
            create_mobile_push_alert(error_code, water_level=payload.get("water_level"), runtime_sec=fs_sec)
    except Exception as exc:
        print(f"[MQTT] Không xử lý được thông điệp topic={topic}: {exc}")


def start_mqtt():
    global mqtt_client, alert_executor
    if mqtt_client is not None:
        return
    from concurrent.futures import ThreadPoolExecutor
    alert_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="email-alert")
    host = os.getenv("MQTT_HOST", "broker.emqx.io")
    port = int(os.getenv("MQTT_PORT", "1883"))
    client_id = os.getenv("MQTT_CLIENT_ID", f"tram-bom-layer4-{uuid.uuid4().hex[:8]}")
    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=client_id, protocol=mqtt.MQTTv311)
    username = os.getenv("MQTT_USERNAME", "").strip()
    password = os.getenv("MQTT_PASSWORD", "")
    if username:
        client.username_pw_set(username, password)
    client.on_connect = mqtt_on_connect
    client.on_disconnect = mqtt_on_disconnect
    client.on_message = mqtt_on_message
    client.reconnect_delay_set(min_delay=1, max_delay=30)
    mqtt_client = client
    try:
        # connect_async + loop_start cho phép tự kết nối lại nếu broker chưa sẵn sàng.
        client.connect_async(host, port, keepalive=60)
        client.loop_start()
        start_heartbeat_watchdog()
        print(f"[MQTT] Đang kết nối tới {host}:{port}")
    except Exception as exc:
        print(f"[MQTT] Chưa kết nối được broker: {exc}. Web vẫn có thể mở; chức năng MQTT sẽ chưa hoạt động.")


@app.route("/")
def index():
    return redirect(url_for("dashboard" if get_user() else "login"))


@app.route("/login", methods=["GET", "POST"])
def login():
    if get_user():
        return redirect(url_for("dashboard"))
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        user = fetch_one("SELECT * FROM users WHERE username=%s", (username,))
        if user and user["is_active"] and check_password_hash(user["password_hash"], password):
            session.clear()
            session["user_id"] = user["id"]
            session.permanent = True
            log_activity(user["id"], "LOGIN", "Web", result="SUCCESS")
            flash("Đăng nhập thành công.", "success")
            return redirect(url_for("dashboard"))
        try:
            log_activity(user["id"] if user else None, "LOGIN_FAILED", username, result="FAILED", details="Sai thông tin đăng nhập hoặc tài khoản bị khóa")
        except Exception:
            pass
        flash("Tên đăng nhập hoặc mật khẩu không đúng, hoặc tài khoản đã bị khóa.", "danger")
    return render_template("login.html")


@app.route("/logout", methods=["POST"])
@login_required
def logout():
    user = get_user()
    log_activity(user["id"], "LOGOUT", "Web")
    session.clear()
    flash("Bạn đã đăng xuất.", "success")
    return redirect(url_for("login"))


@app.route("/dashboard")
@login_required
def dashboard():
    level, level_time = latest_payload("sump/sensor/level")
    rain, rain_time = latest_payload("sump/sensor/rain")
    sensor, sensor_time = latest_payload("sump/sensor/status")
    pump, pump_time = latest_payload("sump/pump/state")
    alert, alert_time = latest_payload("sump/alert/status")
    settings = get_system_settings()
    try:
        threshold_on = float(settings.get("threshold_on_percent", "80"))
    except (TypeError, ValueError):
        threshold_on = 80.0
    try:
        threshold_off = float(settings.get("threshold_off_percent", "20"))
    except (TypeError, ValueError):
        threshold_off = 20.0
    level_status = water_level_status(level.get("water_level"), threshold_on, threshold_off, pump.get("status"))
    pump_activity = latest_pump_activity(pump.get("status"))
    open_events = fetch_all("SELECT * FROM pump_events ORDER BY started_at DESC LIMIT 8")
    summary = fetch_one("SELECT COUNT(*) AS total FROM sensor_logs") or {"total": 0}
    raw_alert = alert.get("error") or alert.get("alert") or pump.get("alert")
    alert_display = format_alert_display(raw_alert)
    sensor_health_display = format_sensor_health(sensor.get("sensor_health"))
    user = get_user()
    keep_alive = get_keep_alive_snapshot() if user and user["role"] == "MANAGER" else None
    return render_template("dashboard.html", level=level, level_time=level_time, rain=rain,
                           sensor=sensor, sensor_health_display=sensor_health_display,
                           pump=pump, pump_time=pump_time, pump_activity=pump_activity,
                           level_status=level_status, threshold_on=threshold_on, threshold_off=threshold_off,
                           alert=alert, alert_display=alert_display,
                           events=open_events, total_logs=summary["total"],
                           keep_alive=keep_alive)


@app.route("/api/overview")
@app.route("/api/levels")  # Giữ endpoint cũ để tương thích nếu còn được dùng ở nơi khác.
@login_required
def api_levels():
    """Trả toàn bộ chỉ số tổng quan và biểu đồ từ cùng một nguồn MySQL."""
    level, level_time = latest_payload("sump/sensor/level")
    rain, rain_time = latest_payload("sump/sensor/rain")
    sensor, sensor_time = latest_payload("sump/sensor/status")
    pump, pump_time = latest_payload("sump/pump/state")
    alert, alert_time = latest_payload("sump/alert/status")
    rows = fetch_all(
        "SELECT water_level, recorded_at FROM sensor_logs "
        "WHERE topic='sump/sensor/level' AND water_level IS NOT NULL "
        "ORDER BY id DESC LIMIT 60"
    )
    rows.reverse()
    summary = fetch_one("SELECT COUNT(*) AS total FROM sensor_logs") or {"total": 0}
    water_level = parse_percent(level.get("water_level"))
    settings = get_system_settings()
    try:
        threshold_on = float(settings.get("threshold_on_percent", "80"))
    except (TypeError, ValueError):
        threshold_on = 80.0
    try:
        threshold_off = float(settings.get("threshold_off_percent", "20"))
    except (TypeError, ValueError):
        threshold_off = 20.0
    level_status = water_level_status(water_level, threshold_on, threshold_off, pump.get("status"))
    pump_activity = latest_pump_activity(pump.get("status"))
    raw_alert = alert.get("error") or alert.get("alert") or pump.get("alert")
    last_alert = format_alert_display(raw_alert)
    user = get_user()
    response_payload = {
        "water_level": water_level,
        "water_status": level_status,
        "threshold_on": threshold_on,
        "threshold_off": threshold_off,
        "weather": rain.get("weather"),
        "pump_status": pump.get("status"),
        "pump_mode": pump.get("mode", "—"),
        "sensor_health": format_sensor_health(sensor.get("sensor_health")),
        "alert": last_alert,
        "pump_activity_time": pump_activity["time"],
        "pump_activity_label": pump_activity["label"],
        "pump_activity_note": pump_activity["note"],
        "total_logs": int(summary.get("total", 0)),
        "labels": [r["recorded_at"].strftime("%H:%M:%S") for r in rows],
        "values": [float(r["water_level"]) for r in rows],
        "last_updated": datetime.now().strftime("%d/%m/%Y %H:%M:%S"),
    }
    if user and user["role"] == "MANAGER":
        response_payload["keep_alive"] = get_keep_alive_snapshot()
    return jsonify(response_payload)


# Tọa độ đại diện của 34 tỉnh/thành cấp tỉnh hiện hành. Tọa độ dùng để lấy dự báo khu vực.
WEATHER_LOCATIONS = {
    "An Giang": (10.5216, 105.1259), "Bắc Ninh": (21.1861, 106.0763),
    "Cà Mau": (9.1769, 105.1524), "Cần Thơ": (10.0452, 105.7469),
    "Cao Bằng": (22.6666, 106.2639), "Đà Nẵng": (16.0544, 108.2022),
    "Đắk Lắk": (12.7100, 108.2378), "Điện Biên": (21.3860, 103.0230),
    "Đồng Nai": (10.9453, 106.8243), "Đồng Tháp": (10.4938, 105.6882),
    "Gia Lai": (13.9833, 108.0000), "Hà Nội": (21.0278, 105.8342),
    "Hà Tĩnh": (18.3559, 105.8877), "Hải Phòng": (20.8449, 106.6881),
    "Huế": (16.4637, 107.5909), "Hưng Yên": (20.6464, 106.0511),
    "Khánh Hòa": (12.2388, 109.1967), "Lai Châu": (22.3964, 103.4582),
    "Lâm Đồng": (11.9404, 108.4583), "Lạng Sơn": (21.8537, 106.7610),
    "Lào Cai": (22.4856, 103.9707), "Nghệ An": (18.6796, 105.6813),
    "Ninh Bình": (20.2506, 105.9745), "Phú Thọ": (21.3089, 105.2045),
    "Quảng Ngãi": (15.1205, 108.7923), "Quảng Ninh": (20.9712, 107.0448),
    "Quảng Trị": (16.7943, 106.9634), "Sơn La": (21.3256, 103.9188),
    "Tây Ninh": (11.3352, 106.1099), "Thái Nguyên": (21.5942, 105.8482),
    "Thanh Hóa": (19.8067, 105.7852), "TP. Hồ Chí Minh": (10.8231, 106.6297),
    "Tuyên Quang": (21.8236, 105.2142), "Vĩnh Long": (10.2397, 105.9572),
}


@app.route("/api/weather")
@login_required
def api_weather():
    """Dự báo 7 ngày theo tỉnh/thành được chọn; không điều khiển máy bơm."""
    location = request.args.get("province", "TP. Hồ Chí Minh").strip()
    if location not in WEATHER_LOCATIONS:
        return jsonify({"error": "Tỉnh/thành không hợp lệ. Vui lòng chọn trong danh sách."}), 400
    now = time.monotonic()
    with weather_cache_lock:
        cached_entry = weather_cache.get(location)
        if cached_entry and now - cached_entry.get("fetched_at", 0) < WEATHER_CACHE_SECONDS:
            response = dict(cached_entry["payload"])
            response["cached"] = True
            return jsonify(response)

    latitude, longitude = WEATHER_LOCATIONS[location]
    params = {
        "latitude": str(latitude), "longitude": str(longitude),
        "current": "temperature_2m,relative_humidity_2m,apparent_temperature,precipitation,rain,weather_code,wind_speed_10m",
        "daily": "weather_code,temperature_2m_max,temperature_2m_min,precipitation_probability_max,precipitation_sum",
        "forecast_days": "7", "timezone": "Asia/Ho_Chi_Minh",
        "temperature_unit": "celsius", "wind_speed_unit": "kmh", "precipitation_unit": "mm",
    }
    url = "https://api.open-meteo.com/v1/forecast?" + urlencode(params)
    try:
        req = Request(url, headers={"User-Agent": "SmartPump-Layer4/1.0", "Accept": "application/json"})
        with urlopen(req, timeout=8) as response:
            payload = json.loads(response.read().decode("utf-8"))
        current = payload.get("current", {})
        daily = payload.get("daily", {})
        dates = daily.get("time", [])
        forecast = []
        for i, date in enumerate(dates[:7]):
            forecast.append({
                "date": date,
                "weather_code": daily.get("weather_code", [None] * len(dates))[i],
                "temperature_max": daily.get("temperature_2m_max", [None] * len(dates))[i],
                "temperature_min": daily.get("temperature_2m_min", [None] * len(dates))[i],
                "precipitation_probability_max": daily.get("precipitation_probability_max", [None] * len(dates))[i],
                "precipitation_sum": daily.get("precipitation_sum", [None] * len(dates))[i],
            })
        result = {
            "location": location, "timezone": payload.get("timezone", "Asia/Ho_Chi_Minh"),
            "current": {
                "time": current.get("time"), "temperature": current.get("temperature_2m"),
                "humidity": current.get("relative_humidity_2m"), "apparent_temperature": current.get("apparent_temperature"),
                "precipitation": current.get("precipitation"), "rain": current.get("rain"),
                "weather_code": current.get("weather_code"), "wind_speed": current.get("wind_speed_10m"),
            },
            "forecast": forecast, "updated_at": datetime.now().strftime("%d/%m/%Y %H:%M:%S"),
            "source": "Open-Meteo", "source_url": "https://open-meteo.com/", "cached": False,
        }
        with weather_cache_lock:
            weather_cache[location] = {"fetched_at": time.monotonic(), "payload": result}
        return jsonify(result)
    except (HTTPError, URLError, TimeoutError, json.JSONDecodeError, OSError, ValueError) as exc:
        app.logger.warning("Open-Meteo không khả dụng cho %s: %s", location, exc)
        return jsonify({"error": "Không tải được dự báo thời tiết. Hãy kiểm tra kết nối Internet và thử lại.", "source": "Open-Meteo"}), 502


@app.route("/weather")
@login_required
def weather_page():
    return render_template("weather.html")


@app.route("/history")
@login_required
def history():
    # Lịch sử thân thiện: chỉ hiển thị các phiên bơm đã ghi nhận, không trộn log MQTT/cảm biến thử nghiệm.
    selected_date = (request.args.get("date") or "").strip()
    params = []
    where_sql = ""
    if selected_date:
        try:
            selected_day = datetime.strptime(selected_date, "%Y-%m-%d").date()
            from datetime import timedelta
            start_dt = datetime.combine(selected_day, datetime.min.time())
            end_dt = start_dt + timedelta(days=1)
            where_sql = "WHERE p.started_at >= %s AND p.started_at < %s"
            params.extend([start_dt, end_dt])
        except ValueError:
            selected_date = ""
    pump_events = fetch_all(
        "SELECT p.*, u.username FROM pump_events p LEFT JOIN users u ON u.id=p.operator_user_id "
        + where_sql + " ORDER BY p.started_at DESC LIMIT 200",
        tuple(params),
    )
    if selected_date:
        summary = fetch_one(
            "SELECT COUNT(*) AS total, SUM(ended_at IS NULL) AS running, "
            "COALESCE(SUM(duration_seconds),0) AS total_seconds FROM pump_events p "
            "WHERE p.started_at >= %s AND p.started_at < %s", tuple(params)
        ) or {"total": 0, "running": 0, "total_seconds": 0}
    else:
        summary = fetch_one(
            "SELECT COUNT(*) AS total, SUM(ended_at IS NULL) AS running, "
            "COALESCE(SUM(duration_seconds),0) AS total_seconds FROM pump_events"
        ) or {"total": 0, "running": 0, "total_seconds": 0}
    user = get_user()
    connection_events = []
    connection_summary = {"total": 0, "offline_count": 0, "online_count": 0}
    if user and user["role"] == "MANAGER":
        if selected_date:
            connection_events = fetch_all(
                "SELECT * FROM connection_events WHERE occurred_at >= %s AND occurred_at < %s "
                "ORDER BY occurred_at DESC, id DESC LIMIT 200",
                tuple(params),
            )
            connection_summary = fetch_one(
                "SELECT COUNT(*) AS total, "
                "COALESCE(SUM(event_type='OFFLINE'), 0) AS offline_count, "
                "COALESCE(SUM(event_type='ONLINE'), 0) AS online_count "
                "FROM connection_events WHERE occurred_at >= %s AND occurred_at < %s",
                tuple(params),
            ) or connection_summary
        else:
            connection_events = fetch_all(
                "SELECT * FROM connection_events ORDER BY occurred_at DESC, id DESC LIMIT 200"
            )
            connection_summary = fetch_one(
                "SELECT COUNT(*) AS total, "
                "COALESCE(SUM(event_type='OFFLINE'), 0) AS offline_count, "
                "COALESCE(SUM(event_type='ONLINE'), 0) AS online_count "
                "FROM connection_events"
            ) or connection_summary
    return render_template(
        "history.html",
        pump_events=pump_events,
        selected_date=selected_date,
        summary=summary,
        connection_events=connection_events,
        connection_summary=connection_summary,
    )


@app.route("/control", methods=["POST"])
@manager_required
def control():
    user = get_user()
    action = request.form.get("action", "")
    allowed = {"FORCE_START", "FORCE_STOP", "AUTO"}
    if action not in allowed:
        flash("Lệnh không hợp lệ.", "danger")
        return redirect(url_for("dashboard"))
    ok, error = publish_mqtt("sump/pump/command", {"action": action})
    log_activity(user["id"], "PUMP_COMMAND", "sump/pump/command", new_value={"action": action},
                 result="SUCCESS" if ok else "FAILED", details=error or "Lệnh được gửi theo thao tác của Manager trên Web")
    if ok:
        flash(f"Đã gửi lệnh {action} qua MQTT. Trạng thái thực tế sẽ cập nhật khi ESP32 phản hồi.", "success")
    else:
        flash(f"Không gửi được lệnh: {error}", "danger")
    return redirect(url_for("dashboard"))


@app.route("/settings", methods=["GET", "POST"])
@manager_required
def settings():
    user = get_user()
    if request.method == "POST":
        try:
            on_value = int(request.form.get("threshold_on_percent", "80"))
            off_value = int(request.form.get("threshold_off_percent", "20"))
            runtime = int(request.form.get("max_runtime_sec", "30"))
            if not (0 <= off_value < on_value <= 100):
                raise ValueError("Ngưỡng phải thỏa mãn 0 ≤ ngưỡng tắt < ngưỡng bật ≤ 100.")
            if not (1 <= runtime <= 86400):
                raise ValueError("Failsafe phải nằm trong khoảng 1 đến 86400 giây.")
            old = get_system_settings()
            settings_map = {"threshold_on_percent": on_value, "threshold_off_percent": off_value, "max_runtime_sec": runtime}
            conn = get_connection()
            try:
                with conn.cursor() as cur:
                    for key, value in settings_map.items():
                        cur.execute("INSERT INTO system_settings (setting_key,setting_value,updated_by) VALUES (%s,%s,%s) ON DUPLICATE KEY UPDATE setting_value=VALUES(setting_value),updated_by=VALUES(updated_by),updated_at=CURRENT_TIMESTAMP", (key, str(value), user["id"]))
            finally:
                conn.close()
            threshold_ok, threshold_error = publish_mqtt("sump/config/threshold", {"on_percent": on_value, "off_percent": off_value}, retain=True)
            timeout_ok, timeout_error = publish_mqtt("sump/config/timeout", {"max_runtime_sec": runtime}, retain=True)
            log_activity(user["id"], "UPDATE_SETTINGS", "system_settings", old, settings_map,
                         result="SUCCESS" if threshold_ok and timeout_ok else "FAILED",
                         details=f"Publish threshold: {threshold_error or 'OK'}; timeout: {timeout_error or 'OK'}")
            if threshold_ok and timeout_ok:
                flash("Đã lưu cấu hình MySQL và gửi cấu hình tới MQTT.", "success")
            else:
                flash("Đã lưu cấu hình vào MySQL nhưng chưa gửi đủ tới MQTT. Kiểm tra kết nối broker rồi lưu lại.", "warning")
            return redirect(url_for("settings"))
        except (ValueError, TypeError) as exc:
            flash(str(exc), "danger")
    values = get_system_settings()
    return render_template("settings.html", settings={
        "threshold_on_percent": values.get("threshold_on_percent", "80"),
        "threshold_off_percent": values.get("threshold_off_percent", "20"),
        "max_runtime_sec": values.get("max_runtime_sec", "30"),
    })


@app.route("/email-settings", methods=["GET", "POST"])
@manager_required
def email_settings():
    user = get_user()
    ensure_email_recipients_table()
    if request.method == "POST":
        action = request.form.get("action", "save_settings")
        recipient_id = request.form.get("recipient_id", type=int)
        email = request.form.get("recipient_email", "").strip().lower()
        display_name = request.form.get("display_name", "").strip() or None

        if action in ("add_recipient", "edit_recipient"):
            try:
                email = validate_email(email, check_deliverability=False).normalized.lower()
            except EmailNotValidError:
                flash("Địa chỉ email không hợp lệ.", "danger")
                return redirect(url_for("email_settings", edit=recipient_id) if action == "edit_recipient" else url_for("email_settings"))
            try:
                if action == "add_recipient":
                    execute("INSERT INTO email_recipients (email, display_name, created_by) VALUES (%s,%s,%s)", (email, display_name, user["id"]))
                    log_activity(user["id"], "ADD_EMAIL_RECIPIENT", email, new_value={"display_name": display_name})
                    flash("Đã thêm email nhận cảnh báo.", "success")
                else:
                    old = fetch_one("SELECT * FROM email_recipients WHERE id=%s", (recipient_id,)) if recipient_id else None
                    if not old:
                        flash("Không tìm thấy email cần sửa.", "warning")
                    else:
                        execute("UPDATE email_recipients SET email=%s, display_name=%s WHERE id=%s", (email, display_name, recipient_id))
                        log_activity(user["id"], "EDIT_EMAIL_RECIPIENT", email, old_value=old.get("email"), new_value={"email": email, "display_name": display_name})
                        flash("Đã cập nhật email nhận cảnh báo.", "success")
            except Exception as exc:
                if "Duplicate" in str(exc) or "1062" in str(exc):
                    flash("Email này đã có trong danh sách.", "warning")
                else:
                    app.logger.exception("Không lưu được email nhận")
                    flash("Không lưu được email. Kiểm tra cửa sổ CMD.", "danger")
            return redirect(url_for("email_settings"))

        if action == "delete_recipient":
            old = fetch_one("SELECT * FROM email_recipients WHERE id=%s", (recipient_id,)) if recipient_id else None
            if old:
                execute("DELETE FROM email_recipients WHERE id=%s", (recipient_id,))
                log_activity(user["id"], "DELETE_EMAIL_RECIPIENT", old["email"])
                flash("Đã xóa email khỏi danh sách.", "success")
            else:
                flash("Không tìm thấy email cần xóa.", "warning")
            return redirect(url_for("email_settings"))

        if action == "toggle_recipient":
            old = fetch_one("SELECT * FROM email_recipients WHERE id=%s", (recipient_id,)) if recipient_id else None
            if old:
                active = 0 if old["is_active"] else 1
                execute("UPDATE email_recipients SET is_active=%s WHERE id=%s", (active, recipient_id))
                log_activity(user["id"], "TOGGLE_EMAIL_RECIPIENT", old["email"], old_value=old["is_active"], new_value=active)
                flash("Đã cập nhật trạng thái email nhận.", "success")
            return redirect(url_for("email_settings"))

        enabled = int(request.form.get("enabled") == "on")
        water = int(request.form.get("alert_water_level") == "on")
        rain = int(request.form.get("alert_rain") == "on")
        pump_error = int(request.form.get("alert_pump_error") == "on")
        active_count = fetch_one("SELECT COUNT(*) AS n FROM email_recipients WHERE is_active=1")["n"]
        if enabled and active_count == 0:
            flash("Hãy thêm và bật ít nhất một email nhận trước khi bật cảnh báo.", "danger")
            return redirect(url_for("email_settings"))
        execute("UPDATE email_settings SET recipient_email=NULL, enabled=%s, alert_water_level=%s, alert_rain=%s, alert_pump_error=%s, updated_by=%s WHERE id=1", (enabled, water, rain, pump_error, user["id"]))
        log_activity(user["id"], "UPDATE_EMAIL_SETTINGS", "email_settings", new_value={"enabled": enabled, "alert_water_level": water, "alert_rain": rain, "alert_pump_error": pump_error})
        if action == "test_all":
            recipients_to_test = fetch_all("SELECT email FROM email_recipients WHERE is_active=1 ORDER BY id")
            if not recipients_to_test:
                flash("Chưa có email đang bật để thử gửi.", "danger")
            else:
                successes = 0
                for item in recipients_to_test:
                    ok, error = send_email(item["email"], "[KIỂM TRA] Trạm bơm thông minh", "Đây là email kiểm tra từ Tầng 4. Nếu nhận được thư này, cấu hình Gmail SMTP đang hoạt động.", "TEST")
                    successes += int(ok)
                    log_activity(user["id"], "EMAIL_TEST", item["email"], result="SUCCESS" if ok else "FAILED", details=error or "Email test")
                flash(f"Gửi thử thành công {successes}/{len(recipients_to_test)} địa chỉ. Hãy kiểm tra Inbox/Spam.", "success" if successes == len(recipients_to_test) else "warning")
        else:
            flash("Đã lưu cấu hình cảnh báo email.", "success")
        return redirect(url_for("email_settings"))

    settings_row = current_email_settings()
    mail_sender = os.getenv("GMAIL_ADDRESS", "").strip()
    mail_ready = bool(mail_sender and os.getenv("GMAIL_APP_PASSWORD", "").strip())
    recent_emails = fetch_all("SELECT * FROM email_logs ORDER BY id DESC LIMIT 10")
    recipients = fetch_all("SELECT * FROM email_recipients ORDER BY created_at DESC, id DESC")
    edit_id = request.args.get("edit", type=int)
    edit_recipient = fetch_one("SELECT * FROM email_recipients WHERE id=%s", (edit_id,)) if edit_id else None
    return render_template("email_settings.html", email_settings=settings_row, mail_sender=mail_sender, mail_ready=mail_ready,
                           recent_emails=recent_emails, recipients=recipients, edit_recipient=edit_recipient)


@app.route("/users", methods=["GET", "POST"])
@manager_required
def users():
    user = get_user()
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        role = request.form.get("role", "RESIDENT")
        email = request.form.get("email", "").strip() or None
        if not re.fullmatch(r"[A-Za-z0-9_.-]{3,50}", username):
            flash("Tên đăng nhập phải dài 3–50 ký tự và chỉ gồm chữ, số, dấu chấm, gạch ngang hoặc gạch dưới.", "danger")
        elif len(password) < 8:
            flash("Mật khẩu phải có ít nhất 8 ký tự.", "danger")
        elif role not in ("MANAGER", "RESIDENT"):
            flash("Vai trò không hợp lệ.", "danger")
        else:
            try:
                if email:
                    email = validate_email(email, check_deliverability=False).normalized
                execute("INSERT INTO users (username,password_hash,role,email) VALUES (%s,%s,%s,%s)",
                        (username, generate_password_hash(password), role, email))
                log_activity(user["id"], "CREATE_USER", username, new_value={"role": role, "email": email})
                flash(f"Đã tạo tài khoản {username} với vai trò {role}.", "success")
                return redirect(url_for("users"))
            except EmailNotValidError as exc:
                flash(f"Email không hợp lệ: {exc}", "danger")
            except Exception as exc:
                if "Duplicate" in str(exc):
                    flash("Tên đăng nhập đã tồn tại.", "danger")
                else:
                    app.logger.exception("Không tạo được user")
                    flash("Không tạo được tài khoản. Hãy kiểm tra thông tin và log ứng dụng.", "danger")
    all_users = fetch_all("SELECT id,username,role,email,is_active,created_at FROM users ORDER BY id")
    return render_template("users.html", users=all_users)


@app.route("/users/<int:user_id>/toggle", methods=["POST"])
@manager_required
def toggle_user(user_id):
    actor = get_user()
    if user_id == actor["id"]:
        flash("Không thể tự khóa tài khoản đang đăng nhập.", "danger")
        return redirect(url_for("users"))
    target = fetch_one("SELECT id,username,role,is_active FROM users WHERE id=%s", (user_id,))
    if not target:
        flash("Không tìm thấy tài khoản.", "danger")
    else:
        if target["role"] == "MANAGER" and target["is_active"]:
            count = fetch_one("SELECT COUNT(*) AS n FROM users WHERE role='MANAGER' AND is_active=1")
            if count["n"] <= 1:
                flash("Không thể khóa Manager cuối cùng đang hoạt động.", "danger")
                return redirect(url_for("users"))
        new_active = 0 if target["is_active"] else 1
        execute("UPDATE users SET is_active=%s WHERE id=%s", (new_active, user_id))
        log_activity(actor["id"], "TOGGLE_USER", target["username"], old_value=target["is_active"], new_value=new_active)
        flash("Đã cập nhật trạng thái tài khoản.", "success")
    return redirect(url_for("users"))


@app.route("/users/<int:user_id>/password", methods=["POST"])
@manager_required
def reset_user_password(user_id):
    actor = get_user()
    target = fetch_one("SELECT id, username, role FROM users WHERE id=%s", (user_id,))
    if not target:
        flash("Không tìm thấy tài khoản cần đổi mật khẩu.", "danger")
        return redirect(url_for("users"))

    new_password = request.form.get("new_password", "")
    confirm_password = request.form.get("confirm_password", "")
    if len(new_password) < 8 or len(new_password) > 128:
        flash("Mật khẩu mới phải có từ 8 đến 128 ký tự.", "danger")
        return redirect(url_for("users"))
    if new_password != confirm_password:
        flash("Mật khẩu xác nhận không khớp.", "danger")
        return redirect(url_for("users"))

    execute("UPDATE users SET password_hash=%s WHERE id=%s",
            (generate_password_hash(new_password), user_id))
    # Tuyệt đối không ghi mật khẩu thực vào activity log.
    log_activity(actor["id"], "RESET_USER_PASSWORD", target["username"],
                 new_value={"password_reset": True},
                 details="Manager đặt lại mật khẩu; mật khẩu không được ghi vào nhật ký.")
    flash(f"Đã đổi mật khẩu cho tài khoản {target['username']}.", "success")
    return redirect(url_for("users"))


@app.route("/users/<int:user_id>/delete", methods=["POST"])
@manager_required
def delete_user(user_id):
    actor = get_user()
    if user_id == actor["id"]:
        flash("Không thể xóa tài khoản đang đăng nhập.", "danger")
        return redirect(url_for("users"))

    target = fetch_one("SELECT id, username, role, is_active FROM users WHERE id=%s", (user_id,))
    if not target:
        flash("Không tìm thấy tài khoản cần xóa.", "danger")
        return redirect(url_for("users"))

    if target["role"] == "MANAGER" and target["is_active"]:
        active_managers = fetch_one("SELECT COUNT(*) AS n FROM users WHERE role='MANAGER' AND is_active=1")
        if active_managers and active_managers["n"] <= 1:
            flash("Không thể xóa Manager cuối cùng đang hoạt động.", "danger")
            return redirect(url_for("users"))

    # FK trong nhật ký/sự kiện dùng ON DELETE SET NULL, nên lịch sử vẫn được giữ.
    execute("DELETE FROM users WHERE id=%s", (user_id,))
    log_activity(actor["id"], "DELETE_USER", target["username"],
                 old_value={"role": target["role"], "is_active": target["is_active"]},
                 details="Đã xóa tài khoản; các nhật ký liên quan được giữ theo cấu hình khóa ngoại.")
    flash(f"Đã xóa tài khoản {target['username']}.", "success")
    return redirect(url_for("users"))


@app.route("/activity")
@manager_required
def activity():
    logs = fetch_all("SELECT a.*, u.username FROM activity_logs a LEFT JOIN users u ON u.id=a.actor_user_id ORDER BY a.id DESC LIMIT 200")
    return render_template("activity.html", logs=logs)


# ================= ROUTE TẢI APK & APP MOBILE LOCAL =================
@app.route("/download-apk")
def download_apk():
    """Cho phép điện thoại tải trực tiếp tệp SmartPump.apk từ máy chủ Flask local."""
    apk_path = os.path.join(APK_DIR, APK_FILENAME)
    if not os.path.isfile(apk_path):
        flash(
            "Chưa có tệp SmartPump.apk trong thư mục layer4/static/downloads/. "
            "Hãy build project smart_pump_android bằng Android Studio rồi chép tệp APK vào thư mục đó.",
            "warning",
        )
        return redirect(url_for("dashboard" if get_user() else "login"))
    return send_from_directory(
        APK_DIR,
        APK_FILENAME,
        as_attachment=True,
        download_name=APK_FILENAME,
        mimetype="application/vnd.android.package-archive",
    )


@app.route("/mobile")
def mobile_app():
    """Giao diện tối ưu riêng cho App Android (WebView) và trình duyệt điện thoại."""
    return render_template("mobile.html")


@app.route("/api/mobile/login", methods=["POST"])
@csrf.exempt
def api_mobile_login():
    data = request.get_json(silent=True) or {}
    username = str(data.get("username", "")).strip()
    password = str(data.get("password", ""))
    device_name = str(data.get("device_name", "Android App")).strip()[:120]

    user = fetch_one("SELECT * FROM users WHERE username=%s", (username,))
    if not user or not user["is_active"] or not check_password_hash(user["password_hash"], password):
        try:
            log_activity(user["id"] if user else None, "MOBILE_LOGIN_FAILED", username, result="FAILED", details="Sai thông tin đăng nhập từ Mobile App")
        except Exception:
            pass
        return jsonify({"success": False, "message": "Tên đăng nhập hoặc mật khẩu không đúng."}), 401

    token = secrets.token_urlsafe(48)
    execute(
        "INSERT INTO mobile_tokens (token, user_id, device_name) VALUES (%s, %s, %s)",
        (token, user["id"], device_name),
    )
    # Đồng bộ cả session WebView để người dùng mở lại không phải nhập lại mật khẩu.
    session.clear()
    session["user_id"] = user["id"]
    session.permanent = True
    log_activity(user["id"], "MOBILE_LOGIN", device_name, result="SUCCESS")

    latest_row = fetch_one("SELECT COALESCE(MAX(id), 0) AS max_id FROM mobile_alerts") or {"max_id": 0}
    return jsonify({
        "success": True,
        "token": token,
        "username": user["username"],
        "role": user["role"],
        "latest_alert_id": int(latest_row.get("max_id") or 0),
    })


@app.route("/api/mobile/logout", methods=["POST"])
@csrf.exempt
def api_mobile_logout():
    auth_header = request.headers.get("Authorization", "").strip()
    if auth_header.lower().startswith("bearer "):
        token = auth_header[7:].strip()
        if token:
            execute("DELETE FROM mobile_tokens WHERE token=%s", (token,))
    user = get_user()
    if user:
        try:
            log_activity(user["id"], "MOBILE_LOGOUT", "Android App", result="SUCCESS")
        except Exception:
            pass
    session.clear()
    return jsonify({"success": True})


@app.route("/api/mobile/overview", methods=["GET"])
def api_mobile_overview():
    user = get_mobile_auth_user()
    if not user:
        return jsonify({"error": "Chưa đăng nhập."}), 401

    level, _ = latest_payload("sump/sensor/level")
    rain, _ = latest_payload("sump/sensor/rain")
    sensor, _ = latest_payload("sump/sensor/status")
    pump, _ = latest_payload("sump/pump/state")
    alert, _ = latest_payload("sump/alert/status")
    settings = get_system_settings()
    try:
        threshold_on = float(settings.get("threshold_on_percent", "80"))
    except (TypeError, ValueError):
        threshold_on = 80.0
    try:
        threshold_off = float(settings.get("threshold_off_percent", "20"))
    except (TypeError, ValueError):
        threshold_off = 20.0

    water_level = parse_percent(level.get("water_level"))
    level_status = water_level_status(water_level, threshold_on, threshold_off, pump.get("status"))
    raw_alert = alert.get("error") or alert.get("alert") or pump.get("alert")

    recent_events_rows = fetch_all("SELECT started_at, ended_at, duration_seconds, reason, mode FROM pump_events ORDER BY started_at DESC LIMIT 8")
    reason_map = {
        "AUTO_THRESHOLD": "Đạt ngưỡng tự động",
        "MANUAL_START": "Bật thủ công",
        "ABNORMAL_FLOOD_PIPE_BURST": "Cảnh báo bất thường",
        "HEAVY_RAIN_FLOOD": "Ngập do mưa lớn",
        "UNKNOWN": "Chưa xác định",
    }
    recent_events = [
        {
            "started_at": e["started_at"].strftime("%d/%m %H:%M:%S") if e.get("started_at") else "—",
            "ended_at": e["ended_at"].strftime("%H:%M:%S") if e.get("ended_at") else "Đang chạy",
            "duration": format_duration_vi(e["duration_seconds"]) if e.get("duration_seconds") is not None else "—",
            "mode": "Tự động" if e.get("mode") == "AUTO" else "Thủ công",
            "reason": reason_map.get(e.get("reason"), e.get("reason") or "Chưa xác định"),
        }
        for e in recent_events_rows
    ]

    if user["role"] == "MANAGER":
        alert_rows = fetch_all("SELECT id, alert_type, severity, title, body, created_at FROM mobile_alerts ORDER BY id DESC LIMIT 10")
    else:
        alert_rows = fetch_all("SELECT id, alert_type, severity, title, body, created_at FROM mobile_alerts WHERE target_role='ALL' ORDER BY id DESC LIMIT 10")

    recent_alerts = [
        {
            "id": int(a["id"]),
            "alert_type": a["alert_type"],
            "severity": a["severity"],
            "title": a["title"],
            "body": a["body"],
            "time": a["created_at"].strftime("%d/%m %H:%M:%S") if a.get("created_at") else "—",
        }
        for a in alert_rows
    ]

    weather_map = {"KHONG_MUA": "Không mưa", "MUA_NHO": "Mưa nhỏ", "MUA_TO": "Mưa to"}
    rain_code = str(rain.get("weather", "")).upper()

    payload = {
        "user": {"username": user["username"], "role": user["role"]},
        "water_level": water_level,
        "water_status": level_status,
        "threshold_on": threshold_on,
        "threshold_off": threshold_off,
        "weather": weather_map.get(rain_code, "Chưa có dữ liệu"),
        "pump_status": str(pump.get("status", "")).upper() or "UNKNOWN",
        "pump_mode": pump.get("mode", "—"),
        "sensor_health": format_sensor_health(sensor.get("sensor_health")),
        "alert": format_alert_display(raw_alert),
        "recent_events": recent_events,
        "recent_alerts": recent_alerts,
        "updated_at": datetime.now().strftime("%H:%M:%S"),
    }
    if user["role"] == "MANAGER":
        payload["keep_alive"] = get_keep_alive_snapshot()
    return jsonify(payload)


@app.route("/api/mobile/alerts", methods=["GET"])
def api_mobile_alerts():
    """Endpoint nhẹ để Foreground Service của Android APK poll mỗi 4 giây nhận Push Notification."""
    user = get_mobile_auth_user()
    if not user:
        return jsonify({"error": "Unauthorized"}), 401

    since_id = request.args.get("since_id", default=0, type=int)
    if since_id is None or since_id < 0:
        since_id = 0

    if user["role"] == "MANAGER":
        rows = fetch_all(
            "SELECT id, alert_type, severity, title, body, created_at "
            "FROM mobile_alerts WHERE id > %s ORDER BY id ASC LIMIT 20",
            (since_id,),
        )
    else:
        rows = fetch_all(
            "SELECT id, alert_type, severity, title, body, created_at "
            "FROM mobile_alerts WHERE id > %s AND target_role='ALL' ORDER BY id ASC LIMIT 20",
            (since_id,),
        )

    latest_row = fetch_one("SELECT COALESCE(MAX(id), 0) AS max_id FROM mobile_alerts") or {"max_id": 0}
    alerts = [
        {
            "id": int(r["id"]),
            "alert_type": r["alert_type"],
            "severity": r["severity"],
            "title": r["title"],
            "body": r["body"],
            "created_at": r["created_at"].strftime("%d/%m/%Y %H:%M:%S") if r.get("created_at") else "",
        }
        for r in rows
    ]
    return jsonify({
        "latest_id": int(latest_row.get("max_id") or 0),
        "alerts": alerts,
    })


@app.route("/api/mobile/test-alert", methods=["POST"])
@csrf.exempt
def api_mobile_test_alert():
    """Gửi thử 1 thông báo đẩy để demo rung, chuông và banner màn hình khóa trên điện thoại."""
    user = get_mobile_auth_user()
    if not user:
        return jsonify({"success": False, "message": "Chưa đăng nhập."}), 401
    alert_id = create_mobile_push_alert("TEST_PUSH", force=True)
    return jsonify({"success": bool(alert_id), "alert_id": alert_id})


@app.route("/api/mobile/control", methods=["POST"])
@csrf.exempt
def api_mobile_control():
    """Cho phép Manager điều khiển máy bơm trực tiếp từ App Mobile."""
    user = get_mobile_auth_user()
    if not user:
        return jsonify({"success": False, "message": "Chưa đăng nhập."}), 401
    if user["role"] != "MANAGER":
        return jsonify({"success": False, "message": "Chỉ tài khoản Quản lý mới có quyền điều khiển bơm."}), 403

    data = request.get_json(silent=True) or {}
    action = str(data.get("action", "")).upper()
    if action not in ("FORCE_START", "FORCE_STOP", "AUTO"):
        return jsonify({"success": False, "message": "Lệnh điều khiển không hợp lệ."}), 400

    ok, error = publish_mqtt("sump/pump/command", {"action": action})
    log_activity(
        user["id"],
        "MOBILE_PUMP_COMMAND",
        "sump/pump/command",
        new_value={"action": action},
        result="SUCCESS" if ok else "FAILED",
        details=error or "Lệnh gửi từ App Mobile",
    )
    if ok:
        return jsonify({"success": True, "message": f"Đã gửi lệnh {action} xuống ESP32."})
    return jsonify({"success": False, "message": error or "Không gửi được lệnh MQTT."}), 500


@app.errorhandler(500)
def internal_error(error):
    app.logger.exception("Lỗi 500: %s", error)
    return render_template("error.html", message="Có lỗi nội bộ. Xem cửa sổ Terminal để biết chi tiết."), 500


if __name__ == "__main__":
    try:
        with get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT 1")
        print("[MySQL] Kết nối thành công tới database tram_bom.")
    except Exception as exc:
        raise SystemExit(f"Không kết nối được MySQL. Kiểm tra Laragon và file .env: {exc}")
    ensure_email_recipients_table()
    ensure_connection_events_table()
    ensure_mobile_tables()
    os.makedirs(APK_DIR, exist_ok=True)
    start_mqtt()
    bind_host = os.getenv("FLASK_HOST", "0.0.0.0").strip() or "0.0.0.0"
    bind_port = int(os.getenv("FLASK_PORT", "5000"))
    print(f"[WEB] Localhost : http://127.0.0.1:{bind_port}/login")
    print(f"[WEB] Mạng LAN  : http://{get_lan_ip()}:{bind_port}/mobile")
    print(f"[APK] Link tải  : http://{get_lan_ip()}:{bind_port}/download-apk")
    if bind_host == "127.0.0.1":
        print("[LƯU Ý] FLASK_HOST đang là 127.0.0.1 trong .env. Để điện thoại cùng Wi-Fi kết nối được, hãy đổi thành FLASK_HOST=0.0.0.0 hoặc chạy 3_chay_web_lan.bat.")
    app.run(host=bind_host, port=bind_port, debug=False)
