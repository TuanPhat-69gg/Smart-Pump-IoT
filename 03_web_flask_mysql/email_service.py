"""Gửi Gmail SMTP, tạo email cảnh báo thân thiện, chống spam và lưu nhật ký MySQL."""
import html
import json
import os
import re
import smtplib
import ssl
import threading
from datetime import datetime, timedelta
from email.message import EmailMessage
from email.utils import formataddr
from urllib.parse import urlparse

from dotenv import load_dotenv

from database import fetch_one, fetch_all, execute

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
load_dotenv(os.path.join(BASE_DIR, ".env"))
print(f"[EMAIL] Đã nạp email_service.py từ: {os.path.abspath(__file__)}")


# Khớp đúng nhãn 3 checkbox trong templates/email_settings.html:
# - alert_water_level: Mực nước đạt/vượt ngưỡng bật
# - alert_rain: Mưa to (chỉ gửi email, không điều khiển bơm)
# - alert_pump_error: Lỗi bơm / failsafe / cảnh báo bất thường
ALERT_SETTINGS_FLAG = {
    "HIGH_WATER": "alert_water_level",
    "RAIN_FLOOD": "alert_rain",
    "ABNORMAL_FLOOD": "alert_pump_error",
    "PUMP_FAILSAFE": "alert_pump_error",
}

# Gom nhóm sự cố để tránh gửi trùng nhiều email cho cùng 1 đợt ngập/lỗi.
ALERT_INCIDENT_GROUP = {
    "HIGH_WATER": "FLOOD",
    "RAIN_FLOOD": "FLOOD",
    "ABNORMAL_FLOOD": "FLOOD",
    "PUMP_FAILSAFE": "FAILSAFE",
}

# Mức độ ưu tiên trong cùng nhóm: cho phép nâng cấp từ cảnh báo thường lên khẩn cấp.
ALERT_PRIORITY = {
    "HIGH_WATER": 1,
    "RAIN_FLOOD": 2,
    "ABNORMAL_FLOOD": 3,
    "PUMP_FAILSAFE": 2,
}

GROUP_ALERT_TYPES = {
    "FLOOD": ("HIGH_WATER", "RAIN_FLOOD", "ABNORMAL_FLOOD"),
    "FAILSAFE": ("PUMP_FAILSAFE",),
}

_ALERT_LOCK = threading.Lock()
# Lưu trạng thái đợt sự cố trong bộ nhớ để chống race-condition giữa các worker thread.
# Cấu trúc: {group: {"alert_type": str, "priority": int, "timestamp": datetime, "in_flight": bool}}
_INCIDENT_STATE = {}


def _env_int(name, default, minimum=0):
    try:
        return max(minimum, int(os.getenv(name, str(default)).strip()))
    except (TypeError, ValueError):
        return default


def _cooldown_seconds(group):
    if group == "FAILSAFE":
        return _env_int("EMAIL_FAILSAFE_COOLDOWN_SEC", 300, minimum=10)
    return _env_int("EMAIL_FLOOD_COOLDOWN_SEC", 300, minimum=10)


def _safe_web_url(value=None):
    """Chỉ đưa liên kết HTTP(S) hợp lệ vào nút trong email."""
    host = os.getenv("FLASK_HOST", "127.0.0.1").strip() or "127.0.0.1"
    if host == "0.0.0.0":
        host = "127.0.0.1"
    port = os.getenv("FLASK_PORT", "5000").strip() or "5000"
    default_url = f"http://{host}:{port}/login"

    candidate = (value or os.getenv("WEB_UI_URL", "")).strip() or default_url
    parsed = urlparse(candidate)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return default_url
    return candidate


def _get_system_settings_safe():
    """Đọc cấu hình ngưỡng/failsafe từ MySQL, có giá trị mặc định an toàn."""
    defaults = {
        "threshold_on_percent": 80,
        "threshold_off_percent": 20,
        "max_runtime_sec": 30,
        "cooldown_sec": 15,
    }
    try:
        rows = fetch_all("SELECT setting_key, setting_value FROM system_settings")
        for row in rows or []:
            key = row.get("setting_key")
            if key in defaults:
                try:
                    defaults[key] = int(float(row.get("setting_value")))
                except (TypeError, ValueError):
                    pass
    except Exception:
        pass
    return defaults


def _parse_embedded_json(*values):
    """Tách object JSON nếu body từ app.py chứa payload MQTT của ESP32."""
    for value in values:
        text = str(value or "")
        start = text.find("{")
        end = text.rfind("}")
        if start != -1 and end > start:
            try:
                parsed = json.loads(text[start:end + 1])
                if isinstance(parsed, dict):
                    return parsed
            except (ValueError, TypeError):
                pass
    return {}


def _rain_value_to_label(rain_value=None, rain_state=None):
    """Dịch giá trị cảm biến mưa hoặc trạng thái MQTT sang tiếng Việt tự nhiên."""
    if rain_value is not None:
        try:
            v = float(rain_value)
            if v > 3000:
                return "Trời tạnh ráo"
            if v >= 1000:
                return "Đang có mưa nhỏ"
            return "Đang có mưa lớn"
        except (TypeError, ValueError):
            pass

    key = str(rain_state or "").strip().upper()
    mapping = {
        "KHONG_MUA": "Trời tạnh ráo",
        "NO_RAIN": "Trời tạnh ráo",
        "MUA_NHO": "Đang có mưa nhỏ",
        "LIGHT_RAIN": "Đang có mưa nhỏ",
        "MUA_TO": "Đang có mưa lớn",
        "HEAVY_RAIN": "Đang có mưa lớn",
    }
    return mapping.get(key)


def _pump_state_to_label(pump_state=None, alert_type=None):
    key = str(pump_state or "").strip().upper()
    if alert_type == "PUMP_FAILSAFE":
        return "Tạm nghỉ làm mát"
    if key in ("ON", "RUNNING", "TRUE", "1"):
        return "Đang chạy xả nước"
    if key in ("OFF", "STOPPED", "FALSE", "0"):
        return "Đang tạm dừng"
    return "Đang hoạt động tự động"


def _get_latest_sensor_context():
    """Bổ sung bối cảnh mực nước/thời tiết/bơm mới nhất từ sensor_logs khi payload thiếu."""
    context = {"water_level": None, "rain_state": None, "pump_state": None}
    try:
        row_lvl = fetch_one(
            "SELECT water_level FROM sensor_logs "
            "WHERE topic='sump/sensor/level' AND water_level IS NOT NULL "
            "ORDER BY id DESC LIMIT 1"
        )
        if row_lvl and row_lvl.get("water_level") is not None:
            context["water_level"] = float(row_lvl["water_level"])

        row_rain = fetch_one(
            "SELECT rain_state FROM sensor_logs "
            "WHERE topic='sump/sensor/rain' AND rain_state IS NOT NULL "
            "ORDER BY id DESC LIMIT 1"
        )
        if row_rain:
            context["rain_state"] = row_rain.get("rain_state")

        row_pump = fetch_one(
            "SELECT pump_state FROM sensor_logs "
            "WHERE topic='sump/pump/state' AND pump_state IS NOT NULL "
            "ORDER BY id DESC LIMIT 1"
        )
        if row_pump:
            context["pump_state"] = row_pump.get("pump_state")
    except Exception:
        pass
    return context


def normalize_alert_type(alert_type=None, subject="", body=""):
    """Nhận diện chuẩn loại cảnh báo từ tên mới lẫn mã thô của ESP32/app.py."""
    requested = str(alert_type or "").strip().upper()
    candidates = " ".join(str(value or "") for value in (alert_type, subject, body)).upper()

    if "HEAVY_RAIN_FLOOD" in candidates or "RAIN_FLOOD" in candidates:
        return "RAIN_FLOOD"
    if (
        "ABNORMAL_FLOOD_PIPE_BURST" in candidates
        or "ABNORMAL_FLOOD" in candidates
        or "PIPE_BURST" in candidates
    ):
        return "ABNORMAL_FLOOD"
    if "TIMEOUT_FAILSAFE" in candidates or "PUMP_FAILSAFE" in candidates or "FAILSAFE" in candidates:
        return "PUMP_FAILSAFE"
    if requested in ("WATER_LEVEL", "HIGH_WATER"):
        return "HIGH_WATER"
    return requested if requested in ALERT_SETTINGS_FLAG else None


def extract_water_level(*values):
    """Đọc phần trăm mực nước từ payload JSON hoặc chuỗi văn bản."""
    payload = _parse_embedded_json(*values)
    if "water_level" in payload:
        try:
            return max(0.0, min(100.0, float(payload["water_level"])))
        except (TypeError, ValueError):
            pass

    text = " ".join(str(value or "") for value in values)
    patterns = (
        r'["\']?water_level["\']?\s*[:=]\s*([0-9]+(?:\.[0-9]+)?)',
        r'(?:mực nước[^\n]{0,100}?)(?:hiện(?: tại)?\s*)?(?:khoảng\s*)?([0-9]+(?:\.[0-9]+)?)\s*%',
    )
    for pattern in patterns:
        match = re.search(pattern, text, flags=re.IGNORECASE)
        if match:
            try:
                return max(0.0, min(100.0, float(match.group(1))))
            except ValueError:
                pass
    return None


def _extract_failsafe_runtime(*values):
    """Trích xuất số giây quá tải từ mã TIMEOUT_FAILSAFE_XXS."""
    text = " ".join(str(value or "") for value in values).upper()
    match = re.search(r"TIMEOUT_FAILSAFE_(\d+)S", text)
    if match:
        try:
            return int(match.group(1))
        except ValueError:
            pass
    return None


def _water_returned_to_safe(since_dt, threshold_off):
    """Kiểm tra xem mực nước đã từng rút xuống <= ngưỡng tắt kể từ sau lần báo trước chưa."""
    if not since_dt:
        return True
    try:
        row = fetch_one(
            "SELECT MIN(water_level) AS min_level FROM sensor_logs "
            "WHERE topic='sump/sensor/level' AND water_level IS NOT NULL AND recorded_at > %s",
            (since_dt,),
        )
        if row and row.get("min_level") is not None:
            return float(row["min_level"]) <= float(threshold_off)
    except Exception:
        pass
    return False


def _last_successful_group_log(group):
    """Lấy lần gửi thành công gần nhất trong MySQL của cùng nhóm sự cố."""
    types = GROUP_ALERT_TYPES.get(group, ())
    if not types:
        return None
    placeholders = ", ".join(["%s"] * len(types))
    try:
        return fetch_one(
            f"SELECT alert_type, COALESCE(sent_at, created_at) AS sent_time "
            f"FROM email_logs "
            f"WHERE status='SUCCESS' AND alert_type IN ({placeholders}) "
            f"ORDER BY id DESC LIMIT 1",
            types,
        )
    except Exception:
        return None


def _acquire_alert_slot(alert_type, threshold_off):
    """
    Quyết định có được phép gửi email hay không (chống spam, chống trùng, tự reset).
    Trả về (allowed: bool, reason: str, prev_state: dict|None).
    """
    group = ALERT_INCIDENT_GROUP.get(alert_type, alert_type)
    priority = ALERT_PRIORITY.get(alert_type, 1)
    cooldown_sec = _cooldown_seconds(group)
    now = datetime.now()

    with _ALERT_LOCK:
        state = _INCIDENT_STATE.get(group)

        # 1. Nếu có luồng khác đang gửi cùng nhóm với độ ưu tiên >= hiện tại -> bỏ qua ngay.
        if state and state.get("in_flight") and priority <= state.get("priority", 0):
            return False, f"nhóm {group} đang có luồng khác gửi", None

        # 2. Nếu trong bộ nhớ đã gửi gần đây trong thời gian cooldown:
        if state and not state.get("in_flight"):
            last_time = state.get("timestamp")
            within_cooldown = last_time and (now - last_time) < timedelta(seconds=cooldown_sec)
            if within_cooldown:
                if _water_returned_to_safe(last_time, threshold_off):
                    # Nước đã rút về mức an toàn -> coi như đợt sự cố mới, cho phép gửi lại.
                    _INCIDENT_STATE.pop(group, None)
                    state = None
                elif priority <= state.get("priority", 0):
                    remain = max(1, int(cooldown_sec - (now - last_time).total_seconds()))
                    return False, f"đã gửi nhóm {group} gần đây (chờ {remain}s hoặc khi nước rút <= {threshold_off}%)", None

        # 3. Kiểm tra bổ sung bảng email_logs (phòng trường hợp Flask vừa khởi động lại).
        if state is None:
            db_last = _last_successful_group_log(group)
            if db_last and db_last.get("sent_time"):
                sent_time = db_last["sent_time"]
                db_priority = ALERT_PRIORITY.get(str(db_last.get("alert_type", "")).upper(), 1)
                if (now - sent_time) < timedelta(seconds=cooldown_sec):
                    if not _water_returned_to_safe(sent_time, threshold_off) and priority <= db_priority:
                        _INCIDENT_STATE[group] = {
                            "alert_type": db_last.get("alert_type"),
                            "priority": db_priority,
                            "timestamp": sent_time,
                            "in_flight": False,
                        }
                        remain = max(1, int(cooldown_sec - (now - sent_time).total_seconds()))
                        return False, f"vừa gửi nhóm {group} theo lịch sử DB (còn {remain}s)", None

        prev_state = dict(state) if state else None
        _INCIDENT_STATE[group] = {
            "alert_type": alert_type,
            "priority": priority,
            "timestamp": now,
            "in_flight": True,
        }
        return True, "OK", prev_state


def _release_alert_slot(alert_type, succeeded, prev_state):
    """Cập nhật trạng thái sau khi gửi SMTP xong; hoàn tác nếu thất bại hoàn toàn."""
    group = ALERT_INCIDENT_GROUP.get(alert_type, alert_type)
    with _ALERT_LOCK:
        if succeeded:
            if group in _INCIDENT_STATE:
                _INCIDENT_STATE[group]["in_flight"] = False
                _INCIDENT_STATE[group]["timestamp"] = datetime.now()
        else:
            if prev_state is not None:
                _INCIDENT_STATE[group] = prev_state
            else:
                _INCIDENT_STATE.pop(group, None)


def _render_email_card(
    *,
    title,
    severity,
    color,
    pale,
    preheader,
    time_text,
    current,
    response,
    action,
    web_url,
    metrics=None,
):
    """Dựng khung HTML chuẩn, tương thích tốt với Gmail trên điện thoại và máy tính."""
    safe_title = html.escape(title)
    safe_severity = html.escape(severity)
    safe_preheader = html.escape(preheader)
    safe_time = html.escape(time_text)
    safe_current = html.escape(current)
    safe_response = html.escape(response)
    safe_action = html.escape(action)
    safe_url = html.escape(web_url, quote=True)

    metrics_html = ""
    if metrics:
        cells = []
        width_pct = max(33, 100 // len(metrics))
        for label, value in metrics:
            cells.append(
                f"""
                <td width="{width_pct}%" valign="top" style="padding:4px;">
                  <table role="presentation" cellpadding="0" cellspacing="0" border="0" width="100%" style="background:#ffffff;border:1px solid #e5e7eb;border-radius:10px;">
                    <tr>
                      <td style="padding:10px 12px;">
                        <div style="font-size:10px;line-height:1.4;color:#6b7280;font-weight:700;letter-spacing:.5px;text-transform:uppercase;">{html.escape(label)}</div>
                        <div style="font-size:16px;line-height:1.3;color:#111827;font-weight:700;margin-top:4px;">{html.escape(str(value))}</div>
                      </td>
                    </tr>
                  </table>
                </td>
                """
            )
        metrics_html = f"""
          <table role="presentation" cellpadding="0" cellspacing="0" border="0" width="100%" style="margin-top:14px;">
            <tr>{''.join(cells)}</tr>
          </table>
        """

    return f"""<!doctype html>
<html lang="vi">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <meta name="color-scheme" content="light">
  <title>{safe_title}</title>
</head>
<body style="margin:0;padding:0;background:#f3f4f6;font-family:Arial,Helvetica,sans-serif;color:#1f2937;-webkit-text-size-adjust:100%;">
  <div style="display:none;max-height:0;overflow:hidden;opacity:0;color:transparent;font-size:1px;line-height:1px;">{safe_preheader}</div>
  <table role="presentation" cellpadding="0" cellspacing="0" border="0" width="100%" style="background:#f3f4f6;width:100%;">
    <tr>
      <td align="center" style="padding:20px 12px;">
        <table role="presentation" cellpadding="0" cellspacing="0" border="0" width="100%" style="width:100%;max-width:600px;background:#ffffff;border:1px solid #e5e7eb;border-radius:16px;overflow:hidden;">
          <tr>
            <td style="background:{color};padding:22px 24px 20px;color:#ffffff;">
              <div style="font-size:11px;line-height:1.5;letter-spacing:1px;font-weight:700;color:#ffffff;">TRẠM BƠM THÔNG MINH</div>
              <table role="presentation" cellpadding="0" cellspacing="0" border="0" style="margin-top:10px;">
                <tr>
                  <td style="background:rgba(255,255,255,.18);border:1px solid rgba(255,255,255,.35);border-radius:20px;padding:4px 10px;color:#ffffff;font-size:11px;line-height:1.3;font-weight:700;letter-spacing:.5px;">{safe_severity}</td>
                </tr>
              </table>
              <div style="font-size:22px;line-height:1.35;font-weight:700;margin-top:12px;color:#ffffff;">{safe_title}</div>
              <div style="font-size:13px;line-height:1.5;margin-top:8px;color:#ffffff;opacity:.92;">Thời gian ghi nhận: {safe_time}</div>
              {metrics_html}
            </td>
          </tr>
          <tr>
            <td style="padding:20px 22px 8px;">
              <table role="presentation" cellpadding="0" cellspacing="0" border="0" width="100%" style="width:100%;background:{pale};border:1px solid #f1f5f9;border-radius:12px;">
                <tr><td style="padding:15px 16px;">
                  <div style="font-size:12px;line-height:1.5;font-weight:700;letter-spacing:.45px;color:{color};">01&nbsp;&nbsp; TÌNH HÌNH HIỆN TẠI</div>
                  <div style="font-size:15px;line-height:1.65;color:#273449;margin-top:6px;">{safe_current}</div>
                </td></tr>
              </table>
            </td>
          </tr>
          <tr>
            <td style="padding:8px 22px;">
              <table role="presentation" cellpadding="0" cellspacing="0" border="0" width="100%" style="width:100%;background:#f8fafc;border:1px solid #e5e7eb;border-radius:12px;">
                <tr><td style="padding:15px 16px;">
                  <div style="font-size:12px;line-height:1.5;font-weight:700;letter-spacing:.45px;color:#475569;">02&nbsp;&nbsp; PHẢN ỨNG CỦA HỆ THỐNG</div>
                  <div style="font-size:15px;line-height:1.65;color:#273449;margin-top:6px;">{safe_response}</div>
                </td></tr>
              </table>
            </td>
          </tr>
          <tr>
            <td style="padding:8px 22px 18px;">
              <table role="presentation" cellpadding="0" cellspacing="0" border="0" width="100%" style="width:100%;background:#f8fafc;border:1px solid #e5e7eb;border-radius:12px;">
                <tr><td style="padding:15px 16px;">
                  <div style="font-size:12px;line-height:1.5;font-weight:700;letter-spacing:.45px;color:#475569;">03&nbsp;&nbsp; VIỆC CẦN LÀM NGAY</div>
                  <div style="font-size:15px;line-height:1.65;color:#273449;margin-top:6px;">{safe_action}</div>
                </td></tr>
              </table>
            </td>
          </tr>
          <tr>
            <td align="center" style="padding:2px 22px 24px;">
              <table role="presentation" cellpadding="0" cellspacing="0" border="0">
                <tr>
                  <td align="center" bgcolor="#1d4ed8" style="background:#1d4ed8;border-radius:9px;">
                    <a href="{safe_url}" target="_blank" style="display:inline-block;padding:13px 24px;color:#ffffff;text-decoration:none;font-size:14px;line-height:1.3;font-weight:700;border-radius:9px;">Xem Trực Tiếp Trên Web</a>
                  </td>
                </tr>
              </table>
            </td>
          </tr>
          <tr>
            <td style="padding:14px 22px;background:#f9fafb;border-top:1px solid #e5e7eb;color:#6b7280;font-size:12px;line-height:1.6;text-align:center;">
              Đây là email thông báo tự động từ <strong style="color:#374151;">Trạm Bơm Thông Minh</strong>.<br>
              Vui lòng không trả lời email này.
            </td>
          </tr>
        </table>
      </td>
    </tr>
  </table>
</body>
</html>"""


def build_test_email(web_ui_url=None):
    """Tạo email kiểm tra cấu hình Gmail SMTP thân thiện cho quản lý."""
    now_text = datetime.now().strftime("%d/%m/%Y lúc %H:%M:%S")
    web_url = _safe_web_url(web_ui_url)
    subject = "[KIỂM TRA] Kết nối cảnh báo Gmail — Trạm Bơm Thông Minh"
    current = (
        "Hệ thống Trạm Bơm Thông Minh vừa gửi thư kiểm tra tới địa chỉ email này "
        "để xác nhận kênh gửi cảnh báo qua Gmail SMTP đang hoạt động bình thường."
    )
    response = (
        "Kết nối máy chủ gửi thư đã sẵn sàng. Khi tầng hầm có nước dâng, nghi vỡ ống "
        "hoặc máy bơm nghỉ bảo vệ quá tải, hệ thống sẽ tự động gửi thông báo tại đây."
    )
    action = (
        "Bạn không cần thực hiện thêm thao tác nào. Nếu thư rơi vào mục Quảng cáo/Spam, "
        "hãy đánh dấu tin cậy để luôn nhận cảnh báo kịp thời."
    )
    plain_body = (
        f"KIỂM TRA HỆ THỐNG: {subject}\n"
        f"Thời gian: {now_text}\n\n"
        f"{current}\n\n{response}\n\n{action}\n\n"
        f"Mở giao diện quản lý: {web_url}"
    )
    html_body = _render_email_card(
        title="Cấu hình cảnh báo Gmail hoạt động tốt",
        severity="KIỂM TRA KẾT NỐI",
        color="#15803d",
        pale="#f0fdf4",
        preheader="Email kiểm tra từ Trạm Bơm Thông Minh: kết nối Gmail SMTP đã sẵn sàng.",
        time_text=now_text,
        current=current,
        response=response,
        action=action,
        web_url=web_url,
        metrics=[("Trạng thái SMTP", "Đã sẵn sàng"), ("Kênh nhận", "Gmail")],
    )
    return subject, plain_body, html_body


def build_alert_email(
    alert_type,
    water_level=None,
    web_ui_url=None,
    *,
    runtime_sec=None,
    cooldown_sec=None,
    rain_label=None,
    pump_label=None,
    threshold_on=None,
):
    """Tạo email cảnh báo tiếng Việt tự nhiên, không chứa mã kỹ thuật thô."""
    now_text = datetime.now().strftime("%d/%m/%Y lúc %H:%M:%S")
    try:
        level = max(0, min(100, round(float(water_level))))
        level_text = f"khoảng {level}%"
        level_badge = f"{level}%"
    except (TypeError, ValueError):
        level = None
        level_text = "đang ở mức cao"
        level_badge = "Mức cao"

    threshold_note = f" (ngưỡng kích hoạt: {threshold_on}%)" if threshold_on else ""

    if alert_type == "RAIN_FLOOD":
        title = "Tầng hầm đang ngập do mưa lớn"
        subject = (
            f"[CẢNH BÁO NGẬP] Mực nước tầng hầm đạt {level}% — Đang mưa lớn"
            if level is not None
            else "[CẢNH BÁO NGẬP] Tầng hầm đang ngập do mưa lớn"
        )
        severity = "CẢNH BÁO NGẬP"
        color = "#c66a12"
        pale = "#fff7ed"
        current = (
            f"Mực nước tại hố thu tầng hầm đang dâng cao, hiện {level_text}{threshold_note}. "
            "Khu vực bên ngoài đang có mưa lớn nên lượng nước đổ xuống hầm có thể tiếp tục tăng."
        )
        response = (
            "Máy bơm thoát nước đã tự động bật để hút nước ra ngoài và sẽ tự ngắt "
            "khi mực nước rút về mức an toàn."
        )
        action = (
            "Quý cư dân vui lòng chủ động kiểm tra và di chuyển xe lên vị trí cao ráo. "
            "Ban quản lý theo dõi tình trạng thoát nước tầng hầm để kịp thời hỗ trợ."
        )
        weather_metric = rain_label or "Đang có mưa lớn"
        pump_metric = pump_label or "Đang chạy xả nước"

    elif alert_type == "ABNORMAL_FLOOD":
        title = "Nước dâng bất thường khi trời tạnh ráo"
        subject = (
            f"[KHẨN CẤP] Tầng hầm ngập {level}% dù trời không mưa (nghi vỡ ống)"
            if level is not None
            else "[KHẨN CẤP] Nước dâng bất thường tại tầng hầm khi trời tạnh ráo"
        )
        severity = "KHẨN CẤP"
        color = "#b42318"
        pale = "#fef2f2"
        current = (
            f"Mực nước tầng hầm đang dâng cao, hiện {level_text}{threshold_note}, "
            "trong khi thời tiết bên ngoài tạnh ráo. Tình trạng này nhiều khả năng do "
            "rò rỉ hoặc vỡ đường ống cấp/thoát nước dưới hầm."
        )
        response = (
            "Hệ thống đã tự động bật máy bơm cứu ngập và kích hoạt đèn cảnh báo tại chỗ "
            "nhằm hạn chế nước tiếp tục dâng."
        )
        action = (
            "Đề nghị kỹ thuật viên xuống kiểm tra ngay đường ống và khóa van tổng nếu phát hiện rò rỉ. "
            "Cư dân vui lòng tránh khu vực ngập và làm theo hướng dẫn của ban quản lý."
        )
        weather_metric = rain_label or "Trời tạnh ráo"
        pump_metric = pump_label or "Đang chạy cứu ngập"

    elif alert_type == "PUMP_FAILSAFE":
        runtime_text = f"liên tục {runtime_sec} giây" if runtime_sec else "liên tục đến giới hạn an toàn"
        cool_text = f"khoảng {cooldown_sec} giây" if cooldown_sec else "vài giây"
        title = "Máy bơm tạm nghỉ để bảo vệ động cơ"
        subject = (
            f"[BẢO TRÌ] Máy bơm tạm nghỉ làm mát (mực nước hầm {level}%)"
            if level is not None
            else "[BẢO TRÌ] Máy bơm tạm nghỉ để bảo vệ động cơ"
        )
        severity = "BẢO VỆ ĐỘNG CƠ"
        color = "#b91c1c"
        pale = "#fef2f2"
        current = (
            f"Máy bơm đã hoạt động {runtime_text} (mực nước hố thu hiện {level_text}). "
            f"Để tránh quá nhiệt hoặc cháy cuộn dây, hệ thống đã tạm ngắt điện bơm trong {cool_text}."
        )
        response = (
            f"Bơm đang trong chế độ nghỉ làm mát an toàn. Sau {cool_text}, hệ thống sẽ tự động "
            "mở khóa cho phép bơm chạy tiếp nếu mực nước vẫn còn cao."
        )
        action = (
            "Kỹ thuật viên vui lòng kiểm tra hố bơm để vớt rác hoặc vật cản gây nghẽn cửa hút, "
            "đồng thời kiểm tra lưu lượng thoát nước nếu sự cố lặp lại."
        )
        weather_metric = rain_label or "Đang theo dõi"
        pump_metric = "Tạm nghỉ làm mát"

    elif alert_type == "HIGH_WATER":
        weather_desc = (rain_label or "Đang theo dõi").lower()
        title = "Mực nước tầng hầm vượt ngưỡng an toàn"
        subject = (
            f"[CẢNH BÁO] Mực nước tầng hầm đạt {level}% — Đã kích hoạt bơm"
            if level is not None
            else "[CẢNH BÁO] Mực nước tầng hầm vượt ngưỡng an toàn"
        )
        severity = "CẢNH BÁO MỰC NƯỚC"
        color = "#c66a12"
        pale = "#fff7ed"
        current = (
            f"Mực nước tại hố thu tầng hầm đã đạt {level_text}{threshold_note} "
            f"(thời tiết bên ngoài: {weather_desc})."
        )
        response = (
            "Hệ thống đã kích hoạt máy bơm thoát nước theo chế độ tự động "
            "và đang tiếp tục theo dõi tốc độ rút nước."
        )
        action = (
            "Ban quản lý và cư dân lưu ý theo dõi mực nước trên Web; "
            "chủ động di dời phương tiện nếu nước tiếp tục dâng cao."
        )
        weather_metric = rain_label or "Đang theo dõi"
        pump_metric = pump_label or "Đang chạy xả nước"

    else:
        raise ValueError("Loại cảnh báo email không được hỗ trợ.")

    web_url = _safe_web_url(web_ui_url)
    plain_body = (
        f"{severity}: {title}\n"
        f"Thời gian: {now_text}\n"
        f"Mực nước: {level_badge} | Thời tiết: {weather_metric} | Máy bơm: {pump_metric}\n\n"
        f"TÌNH HÌNH HIỆN TẠI\n{current}\n\n"
        f"PHẢN ỨNG CỦA HỆ THỐNG\n{response}\n\n"
        f"VIỆC CẦN LÀM NGAY\n{action}\n\n"
        f"Xem Trực Tiếp Trên Web: {web_url}\n\n"
        "Email được gửi tự động từ Trạm Bơm Thông Minh. Vui lòng không trả lời email này."
    )
    html_body = _render_email_card(
        title=title,
        severity=severity,
        color=color,
        pale=pale,
        preheader=f"{current} {response}",
        time_text=now_text,
        current=current,
        response=response,
        action=action,
        web_url=web_url,
        metrics=[
            ("Mực nước hầm", level_badge),
            ("Thời tiết", weather_metric),
            ("Máy bơm", pump_metric),
        ],
    )
    return subject, plain_body, html_body


def _build_mime_message(sender, recipient, subject, body, html_body=None):
    message = EmailMessage()
    message["From"] = formataddr(("Trạm Bơm Thông Minh", sender))
    message["To"] = recipient
    message["Subject"] = subject
    message.set_content(body or "Thông báo từ Trạm Bơm Thông Minh.")
    if html_body:
        message.add_alternative(html_body, subtype="html")
    return message


def _open_smtp_connection(sender, app_password):
    smtp_host = os.getenv("GMAIL_SMTP_HOST", "smtp.gmail.com").strip() or "smtp.gmail.com"
    smtp_port = int(os.getenv("GMAIL_SMTP_PORT", "465"))
    context = ssl.create_default_context()

    if smtp_port == 465:
        smtp = smtplib.SMTP_SSL(smtp_host, smtp_port, context=context, timeout=15)
    else:
        smtp = smtplib.SMTP(smtp_host, smtp_port, timeout=15)
        smtp.ehlo()
        smtp.starttls(context=context)
        smtp.ehlo()

    smtp.login(sender, app_password)
    return smtp


def _log_email_result(recipient, alert_type, subject, status, error_message, sent_at):
    try:
        execute(
            "INSERT INTO email_logs (recipient_email, alert_type, subject, status, error_message, sent_at) "
            "VALUES (%s, %s, %s, %s, %s, %s)",
            (
                str(recipient)[:254],
                str(alert_type)[:80],
                str(subject)[:255],
                status,
                error_message[:2000] if error_message else None,
                sent_at,
            ),
        )
    except Exception as exc:
        print(f"[EMAIL] Không ghi được email_logs: {exc}")


def _prepare_email_content(alert_type, subject, body, html_body=None):
    """Chuẩn hóa nội dung email sang mẫu HTML thân thiện trước khi gửi."""
    req_type = str(alert_type or "TEST").strip().upper()

    if req_type == "TEST" and not html_body:
        test_subject, test_body, test_html = build_test_email()
        return "TEST", test_subject, test_body, test_html

    normalized_type = normalize_alert_type(alert_type, subject, body)
    raw_code_in_subject = any(
        code in str(subject or "").upper()
        for code in ("HEAVY_RAIN_FLOOD", "ABNORMAL_FLOOD_PIPE_BURST", "TIMEOUT_FAILSAFE")
    )

    if normalized_type and (not html_body or raw_code_in_subject):
        payload = _parse_embedded_json(body, subject)
        sys_cfg = _get_system_settings_safe()
        sensor_ctx = _get_latest_sensor_context()

        water_level = extract_water_level(body, subject)
        if water_level is None:
            water_level = sensor_ctx["water_level"]

        runtime_sec = _extract_failsafe_runtime(body, subject) or sys_cfg["max_runtime_sec"]
        cooldown_sec = sys_cfg["cooldown_sec"]
        rain_label = _rain_value_to_label(payload.get("rain_value"), sensor_ctx["rain_state"])
        pump_label = _pump_state_to_label(
            payload.get("pump_state") or sensor_ctx["pump_state"],
            alert_type=normalized_type,
        )

        subject, body, html_body = build_alert_email(
            normalized_type,
            water_level,
            os.getenv("WEB_UI_URL"),
            runtime_sec=runtime_sec,
            cooldown_sec=cooldown_sec,
            rain_label=rain_label,
            pump_label=pump_label,
            threshold_on=sys_cfg["threshold_on_percent"],
        )
        return normalized_type, subject, body, html_body

    return normalized_type or req_type, subject, body, html_body


def send_email(recipient, subject, body, alert_type="TEST", html_body=None):
    """Gửi một email qua Gmail SMTP và lưu nhật ký vào bảng email_logs."""
    sender = os.getenv("GMAIL_ADDRESS", "").strip()
    app_password = os.getenv("GMAIL_APP_PASSWORD", "").replace(" ", "").strip()
    status = "FAILED"
    error_message = None
    sent_at = None

    final_type, final_subject, final_body, final_html = _prepare_email_content(
        alert_type, subject, body, html_body
    )

    try:
        if not sender or not app_password:
            raise RuntimeError("Chưa cấu hình GMAIL_ADDRESS hoặc GMAIL_APP_PASSWORD trong tệp .env")
        message = _build_mime_message(sender, recipient, final_subject, final_body, final_html)
        with _open_smtp_connection(sender, app_password) as smtp:
            smtp.send_message(message)
        status = "SUCCESS"
        sent_at = datetime.now()
    except Exception as exc:
        error_message = str(exc)[:2000]
    finally:
        _log_email_result(recipient, final_type, final_subject, status, error_message, sent_at)

    return status == "SUCCESS", error_message


def _send_batch_emails(recipients, subject, body, alert_type, html_body):
    """Mở 1 phiên SMTP duy nhất để gửi cho danh sách người nhận, ghi log riêng từng địa chỉ."""
    sender = os.getenv("GMAIL_ADDRESS", "").strip()
    app_password = os.getenv("GMAIL_APP_PASSWORD", "").replace(" ", "").strip()

    if not sender or not app_password:
        err = "Chưa cấu hình GMAIL_ADDRESS hoặc GMAIL_APP_PASSWORD trong tệp .env"
        for address in recipients:
            _log_email_result(address, alert_type, subject, "FAILED", err, None)
        return False

    any_success = False
    try:
        with _open_smtp_connection(sender, app_password) as smtp:
            for address in recipients:
                status = "FAILED"
                err_msg = None
                sent_at = None
                try:
                    msg = _build_mime_message(sender, address, subject, body, html_body)
                    smtp.send_message(msg)
                    status = "SUCCESS"
                    sent_at = datetime.now()
                    any_success = True
                except Exception as exc:
                    err_msg = str(exc)[:2000]
                finally:
                    _log_email_result(address, alert_type, subject, status, err_msg, sent_at)
    except Exception as exc:
        err_msg = str(exc)[:2000]
        for address in recipients:
            _log_email_result(address, alert_type, subject, "FAILED", err_msg, None)
        return False

    return any_success


def send_configured_alert(alert_type, subject, body, html_body=None):
    """
    Điểm gọi chính từ app.py khi nhận MQTT.
    Kiểm tra cấu hình, lọc báo động giả, chống spam/trùng lặp rồi gửi mẫu HTML thân thiện.
    """
    requested_type = str(alert_type or "").strip().upper()
    normalized_type = normalize_alert_type(alert_type, subject, body)

    # Trời mưa to đơn lẻ (chưa ngập tầng hầm) không gửi báo động giả gây hoang mang.
    if requested_type == "RAIN" and not normalized_type:
        print("[EMAIL] Bỏ qua RAIN đơn lẻ (hầm chưa ngập, chờ sự kiện HEAVY_RAIN_FLOOD nếu nước dâng).")
        return False

    if not normalized_type:
        print(f"[EMAIL] Bỏ qua loại cảnh báo không hỗ trợ: {requested_type or 'UNKNOWN'}")
        return False

    settings = fetch_one("SELECT * FROM email_settings WHERE id=1")
    if not settings or not settings.get("enabled"):
        return False

    flag = ALERT_SETTINGS_FLAG.get(normalized_type)
    if flag and not settings.get(flag):
        print(f"[EMAIL] Loại cảnh báo {normalized_type} đang tắt trong cấu hình ({flag}=0).")
        return False

    recipients = fetch_all(
        "SELECT email FROM email_recipients WHERE is_active=1 ORDER BY id"
    )
    if not recipients:
        legacy = settings.get("recipient_email")
        recipients = [{"email": legacy}] if legacy else []

    unique_recipients = {}
    for item in recipients:
        address = (item.get("email") or "").strip()
        if address:
            unique_recipients[address.lower()] = address
    if not unique_recipients:
        return False

    sys_cfg = _get_system_settings_safe()
    allowed, reason, prev_state = _acquire_alert_slot(
        normalized_type,
        sys_cfg["threshold_off_percent"],
    )
    if not allowed:
        print(f"[EMAIL] Chống spam — bỏ qua {normalized_type}: {reason}.")
        return False

    succeeded = False
    try:
        final_type, final_subject, final_body, final_html = _prepare_email_content(
            normalized_type, subject, body, None
        )
        succeeded = _send_batch_emails(
            list(unique_recipients.values()),
            final_subject,
            final_body,
            final_type,
            final_html,
        )
        if succeeded:
            print(f"[EMAIL] Đã gửi cảnh báo {final_type} tới {len(unique_recipients)} địa chỉ.")
        return succeeded
    finally:
        _release_alert_slot(normalized_type, succeeded, prev_state)


def configured_alert_is_enabled(alert_type):
    """Kiểm tra nhanh cấu hình Gmail và người nhận trước khi kích hoạt gửi."""
    if not os.getenv("GMAIL_ADDRESS", "").strip() or not os.getenv("GMAIL_APP_PASSWORD", "").strip():
        return False
    settings = fetch_one("SELECT * FROM email_settings WHERE id=1")
    if not settings or not settings.get("enabled"):
        return False
    normalized = normalize_alert_type(alert_type)
    flag = ALERT_SETTINGS_FLAG.get(normalized or alert_type)
    if flag and not settings.get(flag):
        return False
    recipient = fetch_one("SELECT id FROM email_recipients WHERE is_active=1 LIMIT 1")
    if recipient:
        return True
    return bool(settings.get("recipient_email"))