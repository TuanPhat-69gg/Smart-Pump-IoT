-- Schema Tầng 4 cho hệ thống trạm bơm thông minh
-- Dành cho MySQL 8.4.x chạy trong Laragon

CREATE DATABASE IF NOT EXISTS tram_bom
  CHARACTER SET utf8mb4
  COLLATE utf8mb4_unicode_ci;

USE tram_bom;

CREATE TABLE IF NOT EXISTS users (
    id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
    username VARCHAR(50) NOT NULL,
    password_hash VARCHAR(255) NOT NULL,
    role ENUM('MANAGER', 'RESIDENT') NOT NULL DEFAULT 'RESIDENT',
    email VARCHAR(254) NULL,
    is_active TINYINT(1) NOT NULL DEFAULT 1,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    PRIMARY KEY (id),
    UNIQUE KEY uq_users_username (username),
    KEY idx_users_role_active (role, is_active)
) ENGINE=InnoDB;

CREATE TABLE IF NOT EXISTS sensor_logs (
    id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
    topic VARCHAR(150) NOT NULL,
    water_level DECIMAL(5,2) NULL,
    rain_value INT NULL,
    rain_state VARCHAR(40) NULL,
    sensor_status VARCHAR(40) NULL,
    pump_state VARCHAR(30) NULL,
    pump_mode VARCHAR(30) NULL,
    alert_code VARCHAR(120) NULL,
    raw_payload LONGTEXT NULL,
    recorded_at DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3),
    PRIMARY KEY (id),
    KEY idx_sensor_logs_recorded_at (recorded_at),
    KEY idx_sensor_logs_topic_time (topic, recorded_at),
    KEY idx_sensor_logs_water_time (recorded_at, water_level)
) ENGINE=InnoDB;

CREATE TABLE IF NOT EXISTS pump_events (
    id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
    started_at DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3),
    ended_at DATETIME(3) NULL,
    duration_seconds INT UNSIGNED NULL,
    reason VARCHAR(160) NOT NULL DEFAULT 'UNKNOWN',
    mode ENUM('AUTO', 'MANUAL') NOT NULL DEFAULT 'AUTO',
    operator_user_id BIGINT UNSIGNED NULL,
    source VARCHAR(40) NOT NULL DEFAULT 'SYSTEM',
    notes TEXT NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (id),
    KEY idx_pump_events_started_at (started_at),
    KEY idx_pump_events_ended_at (ended_at),
    KEY idx_pump_events_mode (mode),
    CONSTRAINT fk_pump_events_user FOREIGN KEY (operator_user_id)
      REFERENCES users(id) ON DELETE SET NULL ON UPDATE CASCADE
) ENGINE=InnoDB;

CREATE TABLE IF NOT EXISTS activity_logs (
    id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
    actor_user_id BIGINT UNSIGNED NULL,
    action VARCHAR(80) NOT NULL,
    target VARCHAR(120) NULL,
    old_value TEXT NULL,
    new_value TEXT NULL,
    result ENUM('SUCCESS', 'DENIED', 'FAILED') NOT NULL DEFAULT 'SUCCESS',
    ip_address VARCHAR(45) NULL,
    details TEXT NULL,
    created_at DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3),
    PRIMARY KEY (id),
    KEY idx_activity_logs_created_at (created_at),
    KEY idx_activity_logs_actor_time (actor_user_id, created_at),
    CONSTRAINT fk_activity_logs_user FOREIGN KEY (actor_user_id)
      REFERENCES users(id) ON DELETE SET NULL ON UPDATE CASCADE
) ENGINE=InnoDB;

CREATE TABLE IF NOT EXISTS system_settings (
    setting_key VARCHAR(80) NOT NULL,
    setting_value VARCHAR(255) NOT NULL,
    updated_by BIGINT UNSIGNED NULL,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    PRIMARY KEY (setting_key),
    CONSTRAINT fk_system_settings_user FOREIGN KEY (updated_by)
      REFERENCES users(id) ON DELETE SET NULL ON UPDATE CASCADE
) ENGINE=InnoDB;

CREATE TABLE IF NOT EXISTS email_settings (
    id TINYINT UNSIGNED NOT NULL,
    recipient_email VARCHAR(254) NULL,
    enabled TINYINT(1) NOT NULL DEFAULT 0,
    alert_water_level TINYINT(1) NOT NULL DEFAULT 1,
    alert_rain TINYINT(1) NOT NULL DEFAULT 1,
    alert_pump_error TINYINT(1) NOT NULL DEFAULT 1,
    updated_by BIGINT UNSIGNED NULL,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    PRIMARY KEY (id),
    CONSTRAINT chk_email_settings_singleton CHECK (id = 1),
    CONSTRAINT fk_email_settings_user FOREIGN KEY (updated_by)
      REFERENCES users(id) ON DELETE SET NULL ON UPDATE CASCADE
) ENGINE=InnoDB;

CREATE TABLE IF NOT EXISTS email_recipients (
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
) ENGINE=InnoDB;

CREATE TABLE IF NOT EXISTS email_logs (
    id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
    recipient_email VARCHAR(254) NOT NULL,
    alert_type VARCHAR(80) NOT NULL,
    subject VARCHAR(255) NOT NULL,
    status ENUM('SUCCESS', 'FAILED') NOT NULL,
    error_message TEXT NULL,
    created_at DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3),
    sent_at DATETIME(3) NULL,
    PRIMARY KEY (id),
    KEY idx_email_logs_created_at (created_at),
    KEY idx_email_logs_status_time (status, created_at)
) ENGINE=InnoDB;

CREATE TABLE IF NOT EXISTS connection_events (
    id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
    component ENUM('ESP32', 'MQTT_BROKER') NOT NULL,
    event_type ENUM('OFFLINE', 'ONLINE') NOT NULL,
    occurred_at DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3),
    downtime_seconds INT UNSIGNED NULL,
    details VARCHAR(255) NULL,
    PRIMARY KEY (id),
    KEY idx_conn_events_occurred (occurred_at),
    KEY idx_conn_events_component_time (component, occurred_at)
) ENGINE=InnoDB;

CREATE TABLE IF NOT EXISTS mobile_alerts (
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
) ENGINE=InnoDB;

CREATE TABLE IF NOT EXISTS mobile_tokens (
    token VARCHAR(96) NOT NULL,
    user_id BIGINT UNSIGNED NOT NULL,
    device_name VARCHAR(120) NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    last_used_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (token),
    KEY idx_mobile_tokens_user (user_id),
    CONSTRAINT fk_mobile_tokens_user FOREIGN KEY (user_id)
      REFERENCES users(id) ON DELETE CASCADE ON UPDATE CASCADE
) ENGINE=InnoDB;

INSERT IGNORE INTO system_settings (setting_key, setting_value) VALUES
  ('threshold_on_percent', '80'),
  ('threshold_off_percent', '20'),
  ('max_runtime_sec', '30'),
  ('cooldown_sec', '15');

INSERT IGNORE INTO email_settings (id, recipient_email, enabled) VALUES (1, NULL, 0);

-- Chua tao tai khoan Manager o day: ung dung Flask se tao tai khoan voi password hash an toan.
