package com.hoff.quantpulse

import android.Manifest
import android.annotation.SuppressLint
import android.os.Build
import android.os.Bundle
import android.webkit.JavascriptInterface
import android.webkit.WebChromeClient
import android.webkit.WebSettings
import android.webkit.WebView
import android.webkit.WebViewClient
import android.widget.Toast
import androidx.activity.ComponentActivity
import androidx.activity.compose.BackHandler
import androidx.activity.compose.rememberLauncherForActivityResult
import androidx.activity.compose.setContent
import androidx.activity.enableEdgeToEdge
import androidx.activity.result.contract.ActivityResultContracts
import androidx.compose.foundation.background
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.WindowInsets
import androidx.compose.foundation.layout.asPaddingValues
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.navigationBars
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.statusBars
import androidx.compose.material3.AlertDialog
import androidx.compose.material3.CircularProgressIndicator
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.Surface
import androidx.compose.material3.Switch
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.material3.darkColorScheme
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import androidx.compose.ui.viewinterop.AndroidView
import com.hoff.quantpulse.data.DataRepository
import com.hoff.quantpulse.data.YahooLiveChartClient
import com.hoff.quantpulse.notifications.AlertNotifier
import com.hoff.quantpulse.worker.PreMarketSyncWorker
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.launch
import org.json.JSONObject

class QuantJsBridge(
  private val repo: DataRepository,
  private val webViewProvider: () -> WebView?,
  private val scope: CoroutineScope,
  private val onPositionsSynced: () -> Unit,
) {
  @JavascriptInterface
  fun getDashboardJson(): String = repo.loadCurrentDashboardJson()

  @JavascriptInterface
  fun hasLiveChartBridge(): Boolean = true

  @JavascriptInterface
  fun syncTrackedPositions(stocksJson: String, optionsJson: String) {
    repo.saveMirroredPositions(stocksJson, optionsJson)
    onPositionsSynced()
  }

  @JavascriptInterface
  fun searchSymbolsAsync(reqId: Int, query: String) {
    scope.launch(Dispatchers.IO) {
      val payload = YahooLiveChartClient.searchSymbols(query)
      val quoted = JSONObject.quote(payload)
      webViewProvider()?.post {
        webViewProvider()?.evaluateJavascript("window.onLiveSearchResult && window.onLiveSearchResult($reqId, $quoted);", null)
      }
    }
  }

  @JavascriptInterface
  fun fetchChartAsync(reqId: Int, symbol: String, tf: String) {
    scope.launch(Dispatchers.IO) {
      val payload = YahooLiveChartClient.fetchChart(symbol, tf)
      val quoted = JSONObject.quote(payload)
      webViewProvider()?.post {
        webViewProvider()?.evaluateJavascript("window.onLiveChartResult && window.onLiveChartResult($reqId, $quoted);", null)
      }
    }
  }
}

private val InstitutionalDarkScheme = darkColorScheme(
  primary = Color(0xFF818CF8),
  onPrimary = Color.White,
  surface = Color(0xFF1E1B4B),
  background = Color(0xFF1E1B4B),
  onSurface = Color(0xFFFDF4FF),
  onBackground = Color(0xFFFDF4FF),
)

class MainActivity : ComponentActivity() {
  override fun onCreate(savedInstanceState: Bundle?) {
    super.onCreate(savedInstanceState)
    AlertNotifier.ensureChannel(this)
    val repo = DataRepository(this)
    PreMarketSyncWorker.schedule(this, repo.isAutoNotifyEnabled())

    enableEdgeToEdge()
    setContent {
      MaterialTheme(colorScheme = InstitutionalDarkScheme) {
        Surface(modifier = Modifier.fillMaxSize(), color = MaterialTheme.colorScheme.background) {
          QuantPulseAppScreen(repo)
        }
      }
    }
  }
}

@SuppressLint("SetJavaScriptEnabled")
@Composable
fun QuantPulseAppScreen(repo: DataRepository) {
  val context = LocalContext.current
  val scope = rememberCoroutineScope()

  var summary by remember { mutableStateOf(runCatching { repo.parseSummaryFromCurrent() }.getOrNull()) }
  var isSyncing by remember { mutableStateOf(false) }
  var showSettings by remember { mutableStateOf(false) }
  var webViewRef by remember { mutableStateOf<WebView?>(null) }

  val notifPermLauncher = rememberLauncherForActivityResult(
    contract = ActivityResultContracts.RequestPermission(),
  ) { /* user responded */ }

  LaunchedEffect(Unit) {
    if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
      notifPermLauncher.launch(Manifest.permission.POST_NOTIFICATIONS)
    }
    // Auto-sync silently on launch if user configured a real GitHub URL
    if (!repo.getRemoteUrl().contains("<YOUR_")) {
      isSyncing = true
      repo.syncFromRemote().onSuccess { updated ->
        summary = updated
        if (!updated.notModified) {
          webViewRef?.evaluateJavascript("window.reloadFromBridge && window.reloadFromBridge();", null)
        }
      }
      isSyncing = false
    }
  }

  BackHandler(enabled = webViewRef?.canGoBack() == true) {
    webViewRef?.goBack()
  }

  val statusPadding = WindowInsets.statusBars.asPaddingValues()
  val navPadding = WindowInsets.navigationBars.asPaddingValues()

  Column(
    modifier = Modifier
      .fillMaxSize()
      .background(Color(0xFF1E1B4B))
      .padding(top = statusPadding.calculateTopPadding(), bottom = navPadding.calculateBottomPadding()),
  ) {
    // Native Header Bar
    Row(
      modifier = Modifier
        .fillMaxWidth()
        .background(Color(0xFF2E1065))
        .padding(horizontal = 12.dp, vertical = 8.dp),
      verticalAlignment = Alignment.CenterVertically,
      horizontalArrangement = Arrangement.SpaceBetween,
    ) {
      Column(modifier = Modifier.weight(1f)) {
        val verTag = summary?.appVersion ?: "v6.0"
        Text(
          text = "QuantPulse ✨ 雙軌 $verTag",
          color = Color(0xFFFDF4FF),
          fontSize = 15.sp,
          fontWeight = FontWeight.Bold,
        )
        val subText = summary?.let {
          val src = if (it.fromRemote) "GitHub" else "本機"
          val rateWarn = if (it.rateRegime == "RATE_SHOCK_UP" || it.fomcWindow) " · ⚠️債息" else ""
          "${it.runDate} · ${it.regimeShort} · 正股${it.stockSleeveSymbols.size}/T1:${it.tier1Count}$rateWarn ($src)"
        } ?: "載入中..."
        Text(
          text = subText,
          color = Color(0xFFE9D5FF),
          fontSize = 11.sp,
        )
      }

      Row(verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(2.dp)) {
        TextButton(
          enabled = !isSyncing,
          onClick = {
            scope.launch {
              isSyncing = true
              val res = repo.syncFromRemote()
              isSyncing = false
              res.fold(
                onSuccess = { updated ->
                  summary = updated
                  if (!updated.notModified) {
                    webViewRef?.evaluateJavascript("window.reloadFromBridge && window.reloadFromBridge();", null)
                  }
                  val toastMsg = if (updated.notModified) {
                    "⚡ 已是最新 ${updated.runDate} 數據（304 免流量秒回）"
                  } else {
                    "已同步 ${updated.runDate} 最新數據！"
                  }
                  Toast.makeText(context, toastMsg, Toast.LENGTH_SHORT).show()
                },
                onFailure = { err ->
                  Toast.makeText(context, err.message ?: "同步失敗", Toast.LENGTH_LONG).show()
                  if (repo.getRemoteUrl().contains("<YOUR_")) {
                    showSettings = true
                  }
                },
              )
            }
          },
        ) {
          if (isSyncing) {
            CircularProgressIndicator(modifier = Modifier.size(14.dp), strokeWidth = 2.dp, color = Color(0xFFF472B6))
          } else {
            Text("同步", fontSize = 12.sp, color = Color(0xFFF9A8D4))
          }
        }

        TextButton(
          onClick = {
            val cur = runCatching { repo.parseSummaryFromCurrent() }.getOrNull() ?: summary
            if (cur != null) {
              summary = cur
              val ok = AlertNotifier.notifySummary(context, cur, isManualTest = true)
              val msg = if (ok) "已發送雙軌速報與持倉檢查通知！" else "請先允許應用程式通知權限"
              Toast.makeText(context, msg, Toast.LENGTH_SHORT).show()
            }
          },
        ) {
          Text("通知", fontSize = 12.sp, color = Color(0xFF34D399))
        }

        TextButton(onClick = { showSettings = true }) {
          Text("設定", fontSize = 12.sp, color = Color(0xFFDDD6FE))
        }
      }
    }

    // Full-Featured Dashboard WebView
    Box(modifier = Modifier.fillMaxSize()) {
      AndroidView(
        modifier = Modifier.fillMaxSize(),
        factory = { ctx ->
          WebView(ctx).apply {
            setBackgroundColor(android.graphics.Color.parseColor("#FDF8FF"))
            settings.apply {
              javaScriptEnabled = true
              domStorageEnabled = true
              allowFileAccess = true
              cacheMode = WebSettings.LOAD_DEFAULT
              useWideViewPort = true
              loadWithOverviewMode = true
              builtInZoomControls = false
              displayZoomControls = false
            }
            webViewClient = WebViewClient()
            webChromeClient = WebChromeClient()
            addJavascriptInterface(
              QuantJsBridge(
                repo = repo,
                webViewProvider = { webViewRef },
                scope = scope,
                onPositionsSynced = {
                  webViewRef?.post {
                    runCatching { repo.parseSummaryFromCurrent() }.getOrNull()?.let { summary = it }
                  }
                },
              ),
              "QuantBridge",
            )
            loadUrl("file:///android_asset/mobile_dashboard.html")
            webViewRef = this
          }
        },
      )
    }
  }

  if (showSettings) {
    SettingsDialog(
      initialUrl = repo.getRemoteUrl(),
      initialAutoNotify = repo.isAutoNotifyEnabled(),
      onDismiss = { showSettings = false },
      onSave = { newUrl, autoNotify ->
        repo.setRemoteUrl(newUrl)
        repo.setAutoNotifyEnabled(autoNotify)
        PreMarketSyncWorker.schedule(context, autoNotify)
        showSettings = false
        Toast.makeText(context, "已儲存 GitHub 同步與通知設定", Toast.LENGTH_SHORT).show()
      },
    )
  }
}

@Composable
private fun SettingsDialog(
  initialUrl: String,
  initialAutoNotify: Boolean,
  onDismiss: () -> Unit,
  onSave: (String, Boolean) -> Unit,
) {
  var urlText by remember { mutableStateOf(initialUrl) }
  var autoNotify by remember { mutableStateOf(initialAutoNotify) }

  AlertDialog(
    onDismissRequest = onDismiss,
    title = { Text("GitHub 同步與盤前通知設定", fontSize = 16.sp, fontWeight = FontWeight.Bold) },
    text = {
      Column {
        Text(
          text = "貼上你 GitHub 倉庫內 dashboard_data_latest.json 嘅連結（支援一般 blob 連結或 raw 連結，系統會自動轉換）：",
          fontSize = 12.sp,
          color = Color(0xFF9CA3AF),
        )
        Spacer(modifier = Modifier.height(8.dp))
        OutlinedTextField(
          value = urlText,
          onValueChange = { urlText = it },
          modifier = Modifier.fillMaxWidth(),
          singleLine = false,
          maxLines = 4,
          label = { Text("GitHub JSON URL", fontSize = 12.sp) },
        )
        Spacer(modifier = Modifier.height(12.dp))
        Row(
          modifier = Modifier.fillMaxWidth(),
          verticalAlignment = Alignment.CenterVertically,
          horizontalArrangement = Arrangement.SpaceBetween,
        ) {
          Column(modifier = Modifier.weight(1f)) {
            Text("每日開市前背景通知", fontSize = 13.sp, fontWeight = FontWeight.SemiBold)
            Text("背景自動檢查新達標股與業績地雷", fontSize = 11.sp, color = Color(0xFF9CA3AF))
          }
          Switch(checked = autoNotify, onCheckedChange = { autoNotify = it })
        }
      }
    },
    confirmButton = {
      TextButton(onClick = { onSave(urlText, autoNotify) }) {
        Text("儲存")
      }
    },
    dismissButton = {
      TextButton(onClick = onDismiss) {
        Text("取消")
      }
    },
  )
}
