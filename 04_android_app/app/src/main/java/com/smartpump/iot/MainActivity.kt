package com.smartpump.iot

import android.Manifest
import android.annotation.SuppressLint
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.os.Build
import android.os.Bundle
import android.webkit.JavascriptInterface
import android.webkit.WebResourceError
import android.webkit.WebResourceRequest
import android.webkit.WebSettings
import android.webkit.WebView
import android.webkit.WebViewClient
import android.widget.Button
import android.widget.EditText
import android.widget.TextView
import android.widget.Toast
import androidx.appcompat.app.AlertDialog
import androidx.appcompat.app.AppCompatActivity
import androidx.core.app.ActivityCompat
import androidx.core.content.ContextCompat

class MainActivity : AppCompatActivity() {

    private lateinit var webView: WebView
    private lateinit var tvServerUrl: TextView

    @SuppressLint("SetJavaScriptEnabled")
    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        setContentView(R.layout.activity_main)

        tvServerUrl = findViewById(R.id.tvServerUrl)
        webView = findViewById(R.id.webView)

        findViewById<Button>(R.id.btnRefresh).setOnClickListener { loadMobilePage() }
        findViewById<Button>(R.id.btnServerConfig).setOnClickListener { showServerUrlDialog() }

        requestNotificationPermissionIfNeeded()

        webView.settings.apply {
            javaScriptEnabled = true
            domStorageEnabled = true
            cacheMode = WebSettings.LOAD_DEFAULT
            mixedContentMode = WebSettings.MIXED_CONTENT_ALWAYS_ALLOW
        }
        webView.addJavascriptInterface(AndroidJsBridge(), "SmartPumpAndroid")
        webView.webViewClient = object : WebViewClient() {
            override fun onReceivedError(
                view: WebView?,
                request: WebResourceRequest?,
                error: WebResourceError?
            ) {
                if (request?.isForMainFrame == true) {
                    val savedUrl = getSavedServerUrl()
                    val html = """
                        <html><body style="font-family:sans-serif;padding:24px;background:#f1f5f9;color:#0f172a;">
                        <h2>Không kết nối được máy chủ</h2>
                        <p>Địa chỉ hiện tại: <b>$savedUrl</b></p>
                        <p>Hãy kiểm tra:</p>
                        <ol>
                          <li>Điện thoại và máy tính đã kết nối chung Wi-Fi chưa?</li>
                          <li>Máy tính đã chạy <b>3_chay_web_lan.bat</b> chưa?</li>
                          <li>Bấm nút <b>Đổi IP</b> góc trên phải để nhập lại địa chỉ máy chủ.</li>
                        </ol>
                        </body></html>
                    """.trimIndent()
                    view?.loadDataWithBaseURL(null, html, "text/html", "UTF-8", null)
                }
            }
        }

        val savedUrl = getSavedServerUrl()
        if (savedUrl.isEmpty()) {
            showServerUrlDialog()
        } else {
            loadMobilePage()
            maybeStartPollingService()
        }
    }

    private fun requestNotificationPermissionIfNeeded() {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
            if (ContextCompat.checkSelfPermission(this, Manifest.permission.POST_NOTIFICATIONS)
                != PackageManager.PERMISSION_GRANTED
            ) {
                ActivityCompat.requestPermissions(
                    this,
                    arrayOf(Manifest.permission.POST_NOTIFICATIONS),
                    101
                )
            }
        }
    }

    private fun getSavedServerUrl(): String {
        val prefs = getSharedPreferences(AlertPollingService.PREFS_NAME, Context.MODE_PRIVATE)
        return prefs.getString(AlertPollingService.KEY_SERVER_URL, "")?.trim()?.trimEnd('/') ?: ""
    }

    private fun loadMobilePage() {
        val url = getSavedServerUrl()
        if (url.isEmpty()) {
            showServerUrlDialog()
            return
        }
        tvServerUrl.text = url
        webView.loadUrl("$url/mobile")
    }

    private fun maybeStartPollingService() {
        val prefs = getSharedPreferences(AlertPollingService.PREFS_NAME, Context.MODE_PRIVATE)
        val token = prefs.getString(AlertPollingService.KEY_TOKEN, "") ?: ""
        val server = prefs.getString(AlertPollingService.KEY_SERVER_URL, "") ?: ""
        if (token.isNotEmpty() && server.isNotEmpty()) {
            val svcIntent = Intent(this, AlertPollingService::class.java)
            ContextCompat.startForegroundService(this, svcIntent)
        }
    }

    private fun showServerUrlDialog() {
        val input = EditText(this).apply {
            hint = "Ví dụ: http://192.168.1.15:5000"
            setText(getSavedServerUrl().ifEmpty { "http://192.168.1.10:5000" })
            setSingleLine(true)
        }
        AlertDialog.Builder(this)
            .setTitle("Địa chỉ máy chủ Smart Pump")
            .setMessage("Nhập địa chỉ LAN hiển thị trong mục 'Tải App (.APK)' trên Web (cùng mạng Wi-Fi):")
            .setView(input)
            .setPositiveButton("Lưu & Kết nối") { _, _ ->
                var raw = input.text.toString().trim().trimEnd('/')
                if (raw.isNotEmpty() && !raw.startsWith("http://") && !raw.startsWith("https://")) {
                    raw = "http://$raw"
                }
                if (raw.isEmpty()) {
                    Toast.makeText(this, "Vui lòng nhập địa chỉ máy chủ.", Toast.LENGTH_SHORT).show()
                    return@setPositiveButton
                }
                getSharedPreferences(AlertPollingService.PREFS_NAME, Context.MODE_PRIVATE)
                    .edit()
                    .putString(AlertPollingService.KEY_SERVER_URL, raw)
                    .apply()
                loadMobilePage()
                maybeStartPollingService()
            }
            .setNegativeButton("Hủy", null)
            .show()
    }

    inner class AndroidJsBridge {
        @JavascriptInterface
        fun onLoginSuccess(token: String, username: String, role: String, latestAlertId: Long) {
            getSharedPreferences(AlertPollingService.PREFS_NAME, Context.MODE_PRIVATE)
                .edit()
                .putString(AlertPollingService.KEY_TOKEN, token)
                .putString(AlertPollingService.KEY_USERNAME, username)
                .putString(AlertPollingService.KEY_ROLE, role)
                .putLong(AlertPollingService.KEY_LAST_ALERT_ID, latestAlertId)
                .apply()
            runOnUiThread {
                maybeStartPollingService()
                Toast.makeText(this@MainActivity, "Đã bật dịch vụ nhận cảnh báo nền!", Toast.LENGTH_SHORT).show()
            }
        }

        @JavascriptInterface
        fun onLogout() {
            getSharedPreferences(AlertPollingService.PREFS_NAME, Context.MODE_PRIVATE)
                .edit()
                .remove(AlertPollingService.KEY_TOKEN)
                .remove(AlertPollingService.KEY_USERNAME)
                .remove(AlertPollingService.KEY_ROLE)
                .apply()
            runOnUiThread {
                stopService(Intent(this@MainActivity, AlertPollingService::class.java))
            }
        }

        @JavascriptInterface
        fun openServerSettings() {
            runOnUiThread { showServerUrlDialog() }
        }
    }
}
