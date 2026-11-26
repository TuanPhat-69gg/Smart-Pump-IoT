# Smart Pump IoT — Hệ thống Giám sát Ngập Tầng hầm & Tự động Điều khiển Bơm Thoát nước

Đồ án môn học IoT xây dựng hệ thống giám sát mực nước tầng hầm và điều khiển máy bơm thoát nước theo kiến trúc **4 tầng IoT** khép kín hai chiều (End-to-End), kết hợp mô phỏng phần cứng trên **ESP32 (Wokwi)**, truyền thông **MQTT**, tầng xử lý trung gian **Node-RED**, máy chủ ứng dụng **Flask + MySQL + Gmail SMTP** và ứng dụng di động **Android (`SmartPump.apk`)** nhận cảnh báo đẩy qua **Ngrok HTTPS**.

---

## Tính năng nổi bật

- **Đo mực nước chống nhiễu (2/3 Median Filter):** Sử dụng cụm 3 cảm biến siêu âm `HC-SR04` cho hố thu 1 m, tự động bỏ qua 1 cảm biến lỗi và khóa an toàn khi lỗi từ 2/3 cảm biến trở lên.
- **Điều khiển tự động theo vùng trễ (Hysteresis):** Mặc định bật bơm ở ngưỡng `80%` và tắt bơm ở `20%` nhằm tránh hiện tượng đóng/ngắt Relay liên tục (chattering); hỗ trợ cấu hình động từ xa qua MQTT Retain.
- **Bảo vệ động cơ & An toàn hiện trường:**
  - Cơ chế **Failsafe** tự ngắt bơm và ép làm mát `15 giây` nếu chạy liên tục vượt ngưỡng thời gian tối đa (mặc định `30 giây`).
  - Phát hiện ngập bất thường nghi vỡ đường ống (mực nước cao khi trời không mưa).
  - Nút nhấn bảo trì vật lý tại tủ điện hỗ trợ chế độ chạy thử khô `10 giây` và khóa tạm thời khi vớt rác/bảo dưỡng.
- **Phân quyền & Kiểm toán (RBAC + Audit Log):** Tách bạch vai trò `RESIDENT` (xem giám sát, lịch sử, dự báo thời tiết 7 ngày) và `MANAGER` (điều khiển thủ công, chỉnh ngưỡng/Failsafe, quản lý tài khoản, cấu hình Gmail và tra cứu nhật ký quản trị).
- **Giám sát kết nối (Keep-Alive Watchdog):** ESP32 gửi nhịp tim Heartbeat mỗi `5 giây`; máy chủ tự động đánh dấu `OFFLINE` nếu quá `30 giây` mất tín hiệu.
- **Cảnh báo đa kênh thời gian thực:** Đồng thời ghi tệp cục bộ `C:\Temp\log_bom.txt`, gửi thư điện tử định dạng **HTML qua Gmail SMTP (SSL 465)** đến nhiều người nhận và bắn **Push Notification** (rung, chuông, banner màn hình khóa) trên ứng dụng **Android APK** qua đường hầm **Ngrok HTTPS**.

---

## Kiến trúc 4 tầng hệ thống

| Tầng | Thành phần chính | Vai trò |
| :--- | :--- | :--- |
| **Tầng 1 — Sensing / Physical** | ESP32 DevKitC v4, 3× HC-SR04, cảm biến mưa ADC, Relay 5V, Buzzer, LED Đỏ/Xanh, nút nhấn bảo trì | Thu thập dữ liệu hiện trường, chạy State Machine nhúng & kích hoạt cơ cấu chấp hành |
| **Tầng 2 — Network / Connectivity** | Wi-Fi, TCP/IP, MQTT (`broker.emqx.io:1883`), HTTP/HTTPS (Ngrok TLS 1.3) | Truyền tải bản tin Uplink/Downlink nhẹ, độ trễ thấp và kết nối bảo mật cho Web/App |
| **Tầng 3 — Middleware / Processing** | Node-RED (`flows.json`, 3 trạm `/ui`), Flask MQTT Worker & Watchdog | Chuẩn hóa dữ liệu, ghi nhật ký sự cố `log_bom.txt`, xử lý cảnh báo và đồng bộ CSDL |
| **Tầng 4 — Application / Storage** | Web Dashboard (Flask + Chart.js + Open-Meteo), MySQL (`tram_bom` — 11 bảng), Gmail SMTP, Android App (`SmartPump.apk`) | Giao diện giám sát/điều khiển theo RBAC, lưu trữ lịch sử và cảnh báo đa kênh |

---

## Cấu trúc thư mục

```text
Smart-Pump-IoT/
├── .gitignore
├── README.md
├── 01_esp32_wokwi/            # Mã nguồn ESP32 (main.cpp) & sơ đồ mạch Wokwi (diagram.json)
├── 02_node_red/               # Luồng Middleware & Dashboard 3 trạm (flows.json)
├── 03_web_flask_mysql/        # Máy chủ Flask, MQTT Worker, Gmail SMTP, MySQL (.sql), .env.example
└── 04_android_app/            # Mã nguồn Android Studio bằng Kotlin (WebView + Foreground Service)