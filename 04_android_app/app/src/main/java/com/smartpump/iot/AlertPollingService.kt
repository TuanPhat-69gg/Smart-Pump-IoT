package com.smartpump.iot

import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.app.Service
import android.content.Context
import android.content.Intent
import android.content.pm.ServiceInfo
import android.media.AudioAttributes
import android.media.RingtoneManager
import android.os.Build
import android.os.IBinder
import androidx.core.app.NotificationCompat
import androidx.core.app.ServiceCompat
import org.json.JSONObject
import java.net.HttpURLConnection
import java.net.URL
import java.util.concurrent.atomic.AtomicBoolean

class AlertPollingService : Service() {

    companion object {
        const val PREFS_NAME = "smartpump_prefs"
        const val KEY_SERVER_URL = "server_url"
        const val KEY_TOKEN = "auth_token"
        const val KEY_USERNAME = "username"
        const val KEY_ROLE = "role"
        const val KEY_LAST_ALERT_ID = "last_alert_id"

        const val CHANNEL_STATUS_ID = "smart_pump_bg_status"
        const val CHANNEL_ALARM_ID = "smart_pump_alarm_v1"
        const val FOREGROUND_NOTIF_ID = 1001
    }

    private val running = AtomicBoolean(false)
    private var workerThread: Thread? = null

    override fun onCreate() {
        super.onCreate()
        createNotificationChannels()
    }

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        val statusNotif = buildForegroundNotification()
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
            ServiceCompat.startForeground(
                this,
                FOREGROUND_NOTIF_ID,
                statusNotif,
                ServiceInfo.FOREGROUND_SERVICE_TYPE_DATA_SYNC
            )
        } else {
            startForeground(FOREGROUND_NOTIF_ID, statusNotif)
        }

        if (running.compareAndSet(false, true)) {
            workerThread = Thread { pollLoop() }.apply {
                name = "SmartPumpAlertPoller"
                isDaemon = true
                start()
            }
        }
        return START_STICKY
    }

    override fun onDestroy() {
        running.set(false)
        workerThread?.interrupt()
        super.onDestroy()
    }

    override fun onBind(intent: Intent?): IBinder? = null

    private fun pollLoop() {
        while (running.get()) {
            try {
                pollServerOnce()
            } catch (_: Exception) {
                // Giữ vòng lặp ổn định khi mạng Wi-Fi chập chờn
            }
            try {
                Thread.sleep(4000)
            } catch (_: InterruptedException) {
                break
            }
        }
    }

    private fun pollServerOnce() {
        val prefs = getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)
        val serverUrl = prefs.getString(KEY_SERVER_URL, "")?.trim()?.trimEnd('/') ?: ""
        val token = prefs.getString(KEY_TOKEN, "")?.trim() ?: ""
        if (serverUrl.isEmpty() || token.isEmpty()) return

        val lastId = prefs.getLong(KEY_LAST_ALERT_ID, 0L)
        val url = URL("$serverUrl/api/mobile/alerts?since_id=$lastId")
        val conn = (url.openConnection() as HttpURLConnection).apply {
            requestMethod = "GET"
            connectTimeout = 4000
            readTimeout = 4000
            setRequestProperty("Authorization", "Bearer $token")
            setRequestProperty("Accept", "application/json")
        }

        try {
            if (conn.responseCode == 200) {
                val text = conn.inputStream.bufferedReader().use { it.readText() }
                val json = JSONObject(text)
                val latestId = json.optLong("latest_id", lastId)
                val alerts = json.optJSONArray("alerts")
                var maxSeen = lastId

                if (alerts != null) {
                    for (i in 0 until alerts.length()) {
                        val item = alerts.getJSONObject(i)
                        val id = item.optLong("id", 0L)
                        val title = item.optString("title", "Cảnh báo Trạm Bơm")
                        val body = item.optString("body", "Phát hiện sự cố tại tầng hầm.")
                        val severity = item.optString("severity", "WARNING")
                        if (id > maxSeen) maxSeen = id
                        showAlarmNotification(id.toInt(), title, body, severity)
                    }
                }
                if (latestId > maxSeen) {
                    maxSeen = latestId
                }
                if (maxSeen > lastId) {
                    prefs.edit().putLong(KEY_LAST_ALERT_ID, maxSeen).apply()
                }
            }
        } finally {
            conn.disconnect()
        }
    }

    private fun createNotificationChannels() {
        if (Build.VERSION.SDK_INT < Build.VERSION_CODES.O) return
        val nm = getSystemService(Context.NOTIFICATION_SERVICE) as NotificationManager

        val statusChannel = NotificationChannel(
            CHANNEL_STATUS_ID,
            "Giám sát nền Smart Pump",
            NotificationManager.IMPORTANCE_LOW
        ).apply {
            description = "Giữ kết nối nền để nhận cảnh báo ngập tức thời"
            setSound(null, null)
            enableVibration(false)
        }
        nm.createNotificationChannel(statusChannel)

        val alarmSound = RingtoneManager.getDefaultUri(RingtoneManager.TYPE_NOTIFICATION)
        val audioAttrs = AudioAttributes.Builder()
            .setUsage(AudioAttributes.USAGE_NOTIFICATION_EVENT)
            .setContentType(AudioAttributes.CONTENT_TYPE_SONIFICATION)
            .build()

        val alarmChannel = NotificationChannel(
            CHANNEL_ALARM_ID,
            "Cảnh báo khẩn cấp Trạm Bơm",
            NotificationManager.IMPORTANCE_HIGH
        ).apply {
            description = "Thông báo đẩy kèm rung, chuông và banner màn hình khóa khi có ngập hoặc sự cố"
            enableVibration(true)
            vibrationPattern = longArrayOf(0, 500, 200, 500, 200, 800)
            setSound(alarmSound, audioAttrs)
            lockscreenVisibility = Notification.VISIBILITY_PUBLIC
            enableLights(true)
        }
        nm.createNotificationChannel(alarmChannel)
    }

    private fun buildForegroundNotification(): Notification {
        val openIntent = Intent(this, MainActivity::class.java)
        val pi = PendingIntent.getActivity(
            this, 0, openIntent,
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE
        )
        return NotificationCompat.Builder(this, CHANNEL_STATUS_ID)
            .setSmallIcon(android.R.drawable.ic_dialog_info)
            .setContentTitle("Smart Pump đang giám sát cảnh báo")
            .setContentText("Sẵn sàng phát chuông & rung khi tầng hầm có sự cố")
            .setOngoing(true)
            .setSilent(true)
            .setContentIntent(pi)
            .build()
    }

    private fun showAlarmNotification(id: Int, title: String, body: String, severity: String) {
        val openIntent = Intent(this, MainActivity::class.java).apply {
            flags = Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_ACTIVITY_CLEAR_TOP
        }
        val pi = PendingIntent.getActivity(
            this, id, openIntent,
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE
        )
        val alarmSound = RingtoneManager.getDefaultUri(RingtoneManager.TYPE_NOTIFICATION)
        val notif = NotificationCompat.Builder(this, CHANNEL_ALARM_ID)
            .setSmallIcon(android.R.drawable.ic_dialog_alert)
            .setContentTitle(title)
            .setContentText(body)
            .setStyle(NotificationCompat.BigTextStyle().bigText(body))
            .setPriority(NotificationCompat.PRIORITY_HIGH)
            .setCategory(NotificationCompat.CATEGORY_ALARM)
            .setVisibility(NotificationCompat.VISIBILITY_PUBLIC)
            .setSound(alarmSound)
            .setVibrate(longArrayOf(0, 500, 200, 500, 200, 800))
            .setAutoCancel(true)
            .setContentIntent(pi)
            .build()

        val nm = getSystemService(Context.NOTIFICATION_SERVICE) as NotificationManager
        nm.notify(if (id > 0) 2000 + (id % 500) else 2999, notif)
    }
}
