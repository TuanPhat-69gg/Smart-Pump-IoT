# Tầng 4 — Smart Pump (Flask + MySQL + MQTT + Gmail)

## Điểm tích hợp với firmware hiện tại
- Broker mặc định: `broker.emqx.io:1883` (khớp `main.cpp`/`flows.json`).
- Subscribe: `sump/sensor/level`, `sump/sensor/rain`, `sump/sensor/status`, `sump/pump/state`, `sump/alert/status`.
- Publish điều khiển: `sump/pump/command` với `{"action":"FORCE_START"}`, `{"action":"FORCE_STOP"}`, `{"action":"AUTO"}`.
- Publish cấu hình: `sump/config/threshold` và `sump/config/timeout`.
- `MUA_TO` chỉ có thể tạo email cảnh báo. Flask không tạo `FORCE_STOP` từ trạng thái mưa. Lệnh `FORCE_STOP` chỉ được gửi khi Manager bấm nút dừng thủ công trong Web.

## 1. Chuẩn bị
1. Trong Laragon, khởi động MySQL. Kiểm tra cổng `3306`.
2. Đã chạy `schema.sql` và database `tram_bom` với các bảng tương ứng.
3. Cài Python 3.11 hoặc mới hơn và chọn **Add Python to PATH** khi cài.
4. Giải nén thư mục `layer4` vào nơi dễ tìm, ví dụ `D:\Laragon\layer4`.

## 2. Tạo môi trường Python
Mở thư mục đã giải nén, nhấp đúp `1_cai_dat_thu_vien.bat`. Script tự tạo môi trường Python, cài thư viện và tạo/mở file `.env`. Nếu Windows báo không có Python, hãy cài Python 3.11+ và đánh dấu **Add Python to PATH**, rồi chạy lại script.

## 3. Tạo file .env
Script `1_cai_dat_thu_vien.bat` tự tạo `.env` và sinh một `SECRET_KEY` ngẫu nhiên. Dùng Notepad mở `.env`, kiểm tra/cấu hình:

```dotenv
SECRET_KEY=thay-bang-mot-chuoi-ngau-nhien-dai
MYSQL_HOST=127.0.0.1
MYSQL_PORT=3306
MYSQL_USER=root
MYSQL_PASSWORD=
MYSQL_DATABASE=tram_bom
MQTT_HOST=broker.emqx.io
MQTT_PORT=1883
MQTT_USERNAME=
MQTT_PASSWORD=
MQTT_CLIENT_ID=tram-bom-layer4-local
GMAIL_ADDRESS=
GMAIL_APP_PASSWORD=
GMAIL_SMTP_HOST=smtp.gmail.com
GMAIL_SMTP_PORT=465
```

Nếu MySQL root có mật khẩu, nhập mật khẩu đó vào `MYSQL_PASSWORD`. Không đưa `.env` lên Git hoặc gửi cho người khác. Gmail gửi cần địa chỉ Gmail và Google App Password; không sử dụng mật khẩu Gmail thường.

## 4. Tạo tài khoản Manager
Chạy `2_tao_manager.bat`. Cửa sổ sẽ hỏi tên đăng nhập, mật khẩu từ 8 ký tự và xác nhận mật khẩu.

Nhập tên đăng nhập, mật khẩu từ 8 ký tự và xác nhận mật khẩu. Mật khẩu được băm trước khi lưu MySQL.

## 5. Chạy ứng dụng
Chạy `3_chay_web.bat`. Mở trình duyệt: `http://127.0.0.1:5000/login`. Để dừng, quay lại cửa sổ đang chạy và nhấn `Ctrl+C`. Những lần sau chỉ cần chạy lại `3_chay_web.bat`.

## 6. Thứ tự kiểm thử
1. Đăng nhập Manager.
2. Mở Dashboard; khi Wokwi/ESP32 đang chạy và gửi MQTT, mực nước/trạng thái sẽ cập nhật và được lưu MySQL.
3. Mở **Lịch sử hệ thống** để kiểm tra log cảm biến và sự kiện bơm.
4. Tạo một user `RESIDENT`; đăng xuất rồi đăng nhập user đó, kiểm tra không xuất hiện nút điều khiển/cấu hình.
5. Cấu hình Gmail trong `.env`, sau đó vào **Cảnh báo Gmail**, nhập Gmail nhận, bật cảnh báo, nhấn **Lưu và gửi email thử**.
6. Chỉ kiểm thử bơm trong môi trường mô phỏng an toàn. Broker công khai không phù hợp điều khiển thiết bị thật.

## Ghi chú
- Thư viện biểu đồ Chart.js được tải từ CDN, nên cần Internet để vẽ biểu đồ. Các bảng và chức năng cơ bản vẫn do Flask/MySQL phục vụ.
- MQTT broker hiện là broker công khai không TLS theo code gốc. Dùng cho demo; sản phẩm thật nên chuyển sang broker riêng có xác thực, TLS và ACL.
- `pump_events` được tạo từ các chuyển trạng thái ON/OFF nhìn thấy qua MQTT. Nếu Flask ngừng chạy thì thời điểm chuyển trạng thái trong khoảng đó có thể không ghi nhận đầy đủ.
- Mưa to không tự dừng bơm. Email mưa to chỉ là cảnh báo. Lệnh `FORCE_STOP` từ Web chỉ được gửi theo thao tác chủ động của Manager.


### Đồng bộ dữ liệu ở trang Tổng quan

Trang Tổng quan truy vấn endpoint `/api/overview` mỗi 5 giây. Thẻ mực nước, thời tiết, trạng thái bơm, tổng bản ghi, thông tin cảm biến, cảnh báo và biểu đồ đều được cập nhật từ dữ liệu đã lưu trong cùng database MySQL (`sensor_logs` và các bản ghi MQTT mới nhất). Trang Lịch sử cũng truy vấn bảng `sensor_logs`, nên hai trang dùng chung nguồn dữ liệu lưu trữ.

Nếu biểu đồ đã có đường dữ liệu nhưng vẫn phủ thông báo trạng thái rỗng, hãy dùng bản cập nhật này: CSS đã bổ sung quy tắc để thuộc tính HTML `hidden` thực sự ẩn thông báo khi có dữ liệu. Hai ghi chú hiển thị về `MUA_TO`/`FORCE_STOP` đã được bỏ khỏi giao diện; cảnh báo mưa vẫn có thể gửi email theo cấu hình, không tạo lệnh dừng bơm tự động.

## Quản lý nhiều email nhận cảnh báo (bản cập nhật)

- Mở mục **Cảnh báo Gmail** bằng tài khoản `MANAGER`.
- Có thể thêm nhiều địa chỉ nhận, sửa địa chỉ/tên hiển thị, xóa hoặc tạm ngừng/bật lại từng địa chỉ.
- Cảnh báo tự động chỉ gửi tới những địa chỉ đang bật và loại cảnh báo được chọn trong cấu hình chung.
- Nút **Lưu và gửi email thử đến tất cả** gửi một thư thử tới mỗi địa chỉ đang bật; chỉ bấm khi thật sự muốn kiểm tra.
- Bảng `email_recipients` được ứng dụng tự tạo khi khởi động. Nếu database cũ có một địa chỉ trong `email_settings.recipient_email`, ứng dụng sẽ nhập địa chỉ đó vào danh sách một lần mà không xóa dữ liệu cũ.
- Không cần xóa database hoặc chạy lại toàn bộ `schema.sql` để nâng cấp bản cũ. Sao lưu database trước khi cập nhật vẫn là thực hành tốt.


## 7. Dự báo thời tiết Open-Meteo
- Trang **Lịch sử hệ thống** có thêm khu vực dự báo thời tiết TP. Hồ Chí Minh trong 7 ngày, lấy từ Open-Meteo Forecast API.
- Không cần API key cho mức sử dụng thông thường; ứng dụng lấy nhiệt độ, độ ẩm, cảm giác như, lượng mưa, gió và dự báo theo ngày.
- Backend lưu đệm kết quả 15 phút để giảm số lần gọi API. Cần kết nối Internet để tải dữ liệu mới.
- Dữ liệu dự báo chỉ để tham khảo, không được dùng để điều khiển bơm hoặc tạo lệnh MQTT. Nếu API lỗi, trang sẽ hiển thị thông báo và nút cập nhật để thử lại.
- Nguồn dữ liệu: https://open-meteo.com/ (ghi công theo CC BY 4.0).
- Không cần thay đổi `.env`, không cần cài thư viện mới và không cần sửa database.
