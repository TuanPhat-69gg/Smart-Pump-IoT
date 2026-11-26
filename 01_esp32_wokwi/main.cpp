#include <WiFi.h>
#include <PubSubClient.h>
#include <ArduinoJson.h>

// ================= CẤU HÌNH MẠNG =================
const char* ssid = "Wokwi-GUEST";
const char* password = "";
const char* mqtt_server = "broker.emqx.io";

WiFiClient espClient;
PubSubClient client(espClient);

// ================= CẤU HÌNH CHÂN PHẦN CỨNG =================
const int TRIG1 = 5, ECHO1 = 18;
const int TRIG2 = 19, ECHO2 = 21;
const int TRIG3 = 22, ECHO3 = 23;
const int RAIN_PIN = 34;      
const int RELAY_PIN = 25;     
const int BUZZER_PIN = 26;    
const int LED_RED = 27;       // Lỗi / Vỡ ống / Failsafe
const int LED_GREEN = 14;     // Bơm đang chạy
const int BTN_MANUAL = 32;    

// ================= BIẾN HỆ THỐNG & KỊCH BẢN =================
unsigned long lastPublish = 0;
unsigned long lastLogTime = 0;
const long publishInterval = 5000; 

int threshold_ON = 80;
int threshold_OFF = 20;

unsigned long max_runtime_ms = 30000; // Giới hạn chạy mặc định 30s
unsigned long cooldown_ms = 15000;    // Làm mát 15s
unsigned long failsafeTriggerTime = 0;

int waterLevel = 0; 
bool isPumpOn = false;
bool isManualOverride = false; 
bool isFailsafeTriggered = false; 
unsigned long pumpStartTime = 0;

// Các tính năng Bảo trì đặc biệt
bool isTestMode = false;
bool isMaintenancePause = false; 
unsigned long testStartTime = 0;

// Biến cho Nút nhấn
int debouncedBtnState = HIGH;
int lastReading = HIGH;
unsigned long lastDebounceTime = 0;

// ================= HÀM ĐỌC & TÍNH TRUNG VỊ =================
float readDistance(int trig, int echo) {
  digitalWrite(trig, LOW); delayMicroseconds(2);
  digitalWrite(trig, HIGH); delayMicroseconds(10);
  digitalWrite(trig, LOW);
  long duration = pulseIn(echo, HIGH, 30000); 
  if (duration == 0) return 400.0; 
  return duration * 0.034 / 2;
}

float getMedian(float a, float b, float c) {
  if ((a <= b && b <= c) || (c <= b && b <= a)) return b;
  if ((b <= a && a <= c) || (c <= a && a <= b)) return a;
  return c;
}

// Gửi cảnh báo kèm mực nước được đo ngay tại thời điểm phát sinh sự kiện.
// Flask không phải dùng lại số đo cũ từ lần nhận MQTT trước đó.
void publishAlert(const String& errorCode) {
  if (!client.connected()) {
    Serial.println("[MQTT] Không thể gửi cảnh báo vì ESP32 chưa kết nối Broker.");
    return;
  }

  JsonDocument alertDoc;
  alertDoc["error"] = errorCode;
  alertDoc["water_level"] = waterLevel;
  alertDoc["pump_state"] = isPumpOn ? "ON" : "OFF";
  alertDoc["rain_value"] = analogRead(RAIN_PIN);

  char alertBuf[256];
  serializeJson(alertDoc, alertBuf);
  if (!client.publish("sump/alert/status", alertBuf)) {
    Serial.println("[MQTT] Gửi cảnh báo thất bại.");
  } else {
    Serial.printf("[MQTT] Đã gửi cảnh báo %s tại mực nước %d%%.\r\n", errorCode.c_str(), waterLevel);
  }
}

// Gửi gói Keep-Alive Heartbeat mỗi 5 giây để Dashboard Manager giám sát Online/Offline.
void publishHeartbeat() {
  if (!client.connected()) {
    return;
  }

  JsonDocument hbDoc;
  hbDoc["device"] = "ESP32-Sump";
  hbDoc["status"] = "ONLINE";
  hbDoc["uptime_sec"] = millis() / 1000;
  hbDoc["rssi"] = WiFi.RSSI();

  char hbBuf[192];
  serializeJson(hbDoc, hbBuf);
  client.publish("sump/device/heartbeat", hbBuf);
}

// ================= XỬ LÝ MQTT =================
void setup_wifi() {
  Serial.print("Đang kết nối Wi-Fi...");
  WiFi.begin(ssid, password);
  while (WiFi.status() != WL_CONNECTED) { delay(500); Serial.print("."); }
  Serial.println(" OK!");
}

void callback(char* topic, byte* payload, unsigned int length) {
  String message;
  for (int i = 0; i < length; i++) message += (char)payload[i];
  JsonDocument doc; deserializeJson(doc, message);

  if (String(topic) == "sump/pump/command") {
    const char* action = doc["action"];
    Serial.println(); 
    if (String(action) == "FORCE_START") {
      isPumpOn = true; isManualOverride = true; 
      isFailsafeTriggered = false; isMaintenancePause = false;
      pumpStartTime = millis(); 
      
      if (waterLevel <= threshold_OFF) {
        isTestMode = true;
        testStartTime = millis();
        Serial.println("[LỆNH MẠNG] Hầm cạn -> Chạy thử (10s)!");
      } else {
        isTestMode = false;
        Serial.println("[LỆNH MẠNG] Nước đang ngập -> Ép bơm hút cạn hầm!");
      }

    } else if (String(action) == "FORCE_STOP") {
      isPumpOn = false; 
      if (waterLevel > threshold_OFF) {
        isManualOverride = true; isMaintenancePause = true; isTestMode = false;
        Serial.println("[LỆNH MẠNG] KHÓA BƠM TỪ XA ĐỂ VỚT RÁC/BẢO TRÌ!");
      } else {
        isManualOverride = false; isMaintenancePause = false; isTestMode = false;
        Serial.println("[LỆNH MẠNG] ÉP TẮT BƠM -> ĐÃ TRẢ VỀ TỰ ĐỘNG!");
      }
    } else if (String(action) == "AUTO") {
      isManualOverride = false; isTestMode = false; isMaintenancePause = false;
      Serial.println("[LỆNH MẠNG] TRẢ VỀ TỰ ĐỘNG");
    }
  }

  if (String(topic) == "sump/config/threshold") {
    threshold_ON = doc["on_percent"] | threshold_ON;
    threshold_OFF = doc["off_percent"] | threshold_OFF;
    Serial.printf("\n[CẤU HÌNH] Đổi thành công: Bật > %d%%, Tắt < %d%%\r\n", threshold_ON, threshold_OFF);
  }

  if (String(topic) == "sump/config/timeout") {
    int new_timeout_sec = doc["max_runtime_sec"] | (max_runtime_ms / 1000);
    max_runtime_ms = (unsigned long)new_timeout_sec * 1000;
    Serial.printf("\n[CẤU HÌNH] Đã đổi Failsafe Timeout thành: %d giây\r\n", new_timeout_sec);
  }
}

void reconnect() {
  while (!client.connected()) {
    String clientId = "ESP32-Sump-" + String(random(0xffff), HEX);
    if (client.connect(clientId.c_str())) {
      client.subscribe("sump/pump/command");
      client.subscribe("sump/config/threshold");
      client.subscribe("sump/config/timeout");
      // Gửi Heartbeat ngay khi kết nối/khôi phục để Dashboard chuyển Online tức thì.
      publishHeartbeat();
    } else { delay(3000); }
  }
}

// ================= SETUP =================
void setup() {
  Serial.begin(115200);
  pinMode(TRIG1, OUTPUT); pinMode(ECHO1, INPUT);
  pinMode(TRIG2, OUTPUT); pinMode(ECHO2, INPUT);
  pinMode(TRIG3, OUTPUT); pinMode(ECHO3, INPUT);
  pinMode(RAIN_PIN, INPUT);
  pinMode(RELAY_PIN, OUTPUT); digitalWrite(RELAY_PIN, LOW);
  pinMode(BUZZER_PIN, OUTPUT); digitalWrite(BUZZER_PIN, LOW);
  pinMode(LED_RED, OUTPUT); digitalWrite(LED_RED, LOW);
  pinMode(LED_GREEN, OUTPUT); digitalWrite(LED_GREEN, LOW);
  pinMode(BTN_MANUAL, INPUT_PULLUP);
  setup_wifi();
  client.setServer(mqtt_server, 1883);
  client.setCallback(callback);
}

// ================= VÒNG LẶP CHÍNH =================
void loop() {
  if (!client.connected()) reconnect();
  client.loop();

  // 1. NÚT NHẤN (TÍCH HỢP CHẾ ĐỘ VỚT RÁC & TEST CẠN)
  int reading = digitalRead(BTN_MANUAL);
  if (reading != lastReading) lastDebounceTime = millis();
  
  if ((millis() - lastDebounceTime) > 50) {
    if (reading != debouncedBtnState) {
      debouncedBtnState = reading;
      if (debouncedBtnState == LOW) { 
        if (!isPumpOn) {
          isPumpOn = true; 
          isManualOverride = true; 
          isFailsafeTriggered = false;
          isMaintenancePause = false; 
          pumpStartTime = millis();

          if (waterLevel <= threshold_OFF) {
            isTestMode = true;
            testStartTime = millis();
            Serial.println("\r\n[BẢO TRÌ] Hầm đang cạn -> Kích hoạt CHẾ ĐỘ CHẠY THỬ (10s)!");
          } else {
            isTestMode = false;
            Serial.println("\r\n[THỦ CÔNG] Đã xong bảo trì -> Ép bơm chạy để hút cạn hầm!");
          }
        } else {
          isPumpOn = false;
          if (waterLevel > threshold_OFF) {
            isManualOverride = true;
            isMaintenancePause = true; 
            isTestMode = false;
            Serial.println("\r\n[DỪNG KHẨN CẤP] KHÓA AUTO ĐỂ AN TOÀN BẢO TRÌ!");
          } else {
            isManualOverride = false;
            isMaintenancePause = false;
            isTestMode = false;
            Serial.println("\r\n[THỦ CÔNG] TẮT BƠM -> ĐÃ TRẢ VỀ TỰ ĐỘNG!");
          }
        }
      }
    }
  }
  lastReading = reading;

  // 2. CẢM BIẾN & LỌC NHIỄU 2/3 (Ngưỡng 395cm chống sai số Wokwi)
  float d1 = readDistance(TRIG1, ECHO1);
  float d2 = readDistance(TRIG2, ECHO2);
  float d3 = readDistance(TRIG3, ECHO3);
  
  int activeSensors = 0;
  if (d1 < 395.0) activeSensors++;
  if (d2 < 395.0) activeSensors++;
  if (d3 < 395.0) activeSensors++;
  bool isSensorError = (activeSensors < 2); 

  float medianDistance = getMedian(d1, d2, d3);
  waterLevel = map(medianDistance, 100, 20, 0, 100);
  waterLevel = constrain(waterLevel, 0, 100);

  // 3. ĐỐI CHIẾU MƯA (PHÁT HIỆN VỠ ỐNG)
  int rainAnalog = analogRead(RAIN_PIN);
  bool isAbnormalFlood = (waterLevel >= threshold_ON && rainAnalog > 3000);

  // 4. FAILSAFE QUÁ TẢI
  if (isFailsafeTriggered) {
    if (millis() - failsafeTriggerTime >= cooldown_ms) {
      isFailsafeTriggered = false; 
      Serial.println("\r\n>>> [PHỤC HỒI] Động cơ đã làm mát xong -> MỞ KHÓA!");
    }
  } 
  else if (isPumpOn && !isTestMode) {
    if (millis() - pumpStartTime >= max_runtime_ms) {
      isPumpOn = false; 
      isFailsafeTriggered = true;
      isManualOverride = false; 
      failsafeTriggerTime = millis(); 
      
      // Tính số giây từ biến max_runtime_ms để hiển thị động vào log
      int runtimeSec = max_runtime_ms / 1000;
      Serial.println("\r\n>>> [CẢNH BÁO] Quá tải -> NGẮT ĐIỆN ÉP LÀM MÁT " + String(runtimeSec) + "s!");
      
      publishAlert("TIMEOUT_FAILSAFE_" + String(runtimeSec) + "S");
    }
  }

  // 5. BUSINESS RULES VÀ TỰ TRẢ QUYỀN
  if (isManualOverride) {
    if (isMaintenancePause) {
      // Đang khóa vớt rác -> Giữ nguyên
    } 
    else if (isTestMode) {
      if (millis() - testStartTime >= 10000) {
        isPumpOn = false; isManualOverride = false; isTestMode = false;
        Serial.println("\r\n>>> [BẢO TRÌ] Đã hoàn thành test 10s -> Tắt bơm, tránh cháy khô, trả về AUTO!");
      }
    } 
    else {
      if (waterLevel <= threshold_OFF && isPumpOn) {
        isPumpOn = false; isManualOverride = false;
        Serial.println("\r\n>>> [TỰ TRẢ QUYỀN] Đã hút cạn hầm -> Tắt bơm, trả về AUTO!");
      }
    }
  } 
  else if (!isFailsafeTriggered && !isSensorError) {
    if (waterLevel >= threshold_ON && !isPumpOn) {
      isPumpOn = true; pumpStartTime = millis();
      if (isAbnormalFlood) {
        Serial.println("\r\n>>> [CẢNH BÁO] Nước dâng khi trời tạnh ráo -> BẬT BƠM & GỬI EMAIL CẢNH BÁO!");
        publishAlert("ABNORMAL_FLOOD_PIPE_BURST");
      } else if (rainAnalog < 1000) {
        // Mưa lớn + nước đạt ngưỡng bật: gửi email cảnh báo ngập do mưa lớn.
        Serial.println("\r\n>>> [CẢNH BÁO] Mưa lớn, nước dâng -> BẬT BƠM & GỬI EMAIL CẢNH BÁO!");
        publishAlert("HEAVY_RAIN_FLOOD");
      } else {
        // Mưa nhỏ hoặc điều kiện chưa thuộc hai loại cảnh báo email.
        Serial.println("\r\n>>> [AUTO] Nước dâng -> BẬT BƠM");
      }
    } 
    else if (waterLevel <= threshold_OFF && isPumpOn) {
      isPumpOn = false;
      Serial.println("\r\n>>> [AUTO] Nước cạn -> TẮT BƠM");
    }
  }

  // 6. TRẠNG THÁI PHẦN CỨNG
  digitalWrite(RELAY_PIN, isPumpOn ? HIGH : LOW);
  digitalWrite(LED_GREEN, isPumpOn ? HIGH : LOW);
  digitalWrite(LED_RED, (isAbnormalFlood || isSensorError || isFailsafeTriggered) ? HIGH : LOW);
  digitalWrite(BUZZER_PIN, isFailsafeTriggered ? HIGH : LOW);

  // ================= IN TERMINAL THỂ HIỆN CHI TIẾT 3 SENSOR =================
  if (millis() - lastLogTime >= 2000) {
    lastLogTime = millis();
    
    String rainStatus = (rainAnalog > 3000) ? "KHÔNG MƯA" : (rainAnalog >= 1000 ? "MƯA NHỎ  " : "MƯA TO   ");

    String pumpStateStr = isPumpOn ? "BẬT" : "TẮT";
    if (isFailsafeTriggered) pumpStateStr = "KHÓA (Đang làm mát)";
    else if (isMaintenancePause) pumpStateStr = "DỪNG (Đang bảo trì)";
    else if (isTestMode) pumpStateStr = "TEST (Chạy thử 10s)";
    else if (isManualOverride) pumpStateStr = "BẬT (Ép hút cạn)   ";
    else if (isAbnormalFlood && isPumpOn) pumpStateStr = "BẬT (Xử lý nước tồn dư)";
    else if (!isPumpOn && isSensorError) pumpStateStr = "CHẶN (Lỗi 2/3)     ";

    Serial.printf("[Cảm biến] S1:%3.0fcm | S2:%3.0fcm | S3:%3.0fcm | Nước: %3d%% | Mưa: %s | Bơm: %s\r\n", 
                  d1, d2, d3, waterLevel, rainStatus.c_str(), pumpStateStr.c_str());
  }

  // ================= PUBLISH MQTT (MỖI 5 GIÂY) =================
  if (millis() - lastPublish >= publishInterval) {
    lastPublish = millis();
    JsonDocument doc; char jsonBuffer[256];

    doc.clear(); doc["water_level"] = waterLevel;
    serializeJson(doc, jsonBuffer); client.publish("sump/sensor/level", jsonBuffer);

    String rainMQTT = (rainAnalog > 3000) ? "KHONG_MUA" : (rainAnalog >= 1000 ? "MUA_NHO" : "MUA_TO");
    doc.clear(); doc["weather"] = rainMQTT;
    serializeJson(doc, jsonBuffer); client.publish("sump/sensor/rain", jsonBuffer);

    String sensorDetails = "S1:" + String(d1, 0) + "cm, S2:" + String(d2, 0) + "cm, S3:" + String(d3, 0) + "cm";
    doc.clear(); doc["sensor_health"] = sensorDetails;
    serializeJson(doc, jsonBuffer); client.publish("sump/sensor/status", jsonBuffer);

    doc.clear(); doc["status"] = isPumpOn ? "ON" : "OFF";
    if (isMaintenancePause) doc["mode"] = "MAINTENANCE_PAUSE";
    else if (isTestMode) doc["mode"] = "MAINTENANCE_TEST";
    else doc["mode"] = isManualOverride ? "MANUAL_FORCE" : "AUTO";
    
    if (isAbnormalFlood && isPumpOn) doc["alert"] = "PIPE_BURST_WARNING";
    
    serializeJson(doc, jsonBuffer); client.publish("sump/pump/state", jsonBuffer);

    // Gửi Keep-Alive Heartbeat mỗi 5 giây
    publishHeartbeat();
  }
}
