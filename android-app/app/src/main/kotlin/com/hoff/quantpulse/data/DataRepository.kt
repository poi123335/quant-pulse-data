package com.hoff.quantpulse.data

import android.content.Context
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.withContext
import org.json.JSONObject
import java.io.File
import java.net.HttpURLConnection
import java.net.URL

data class SyncSummary(
  val runDate: String,
  val totalStocks: Int,
  val passedSymbols: List<String>,
  val newPassedSymbols: List<String>,
  val earningsWarnings: List<String>,
  val fromRemote: Boolean,
)

class DataRepository(private val context: Context) {

  private val prefs = context.getSharedPreferences("quantpulse_prefs", Context.MODE_PRIVATE)
  private val cacheFile = File(context.filesDir, "cached_dashboard_data.json")

  fun getRemoteUrl(): String =
    prefs.getString(KEY_REMOTE_URL, DEFAULT_PLACEHOLDER_URL) ?: DEFAULT_PLACEHOLDER_URL

  fun setRemoteUrl(rawUrl: String) {
    prefs.edit().putString(KEY_REMOTE_URL, normalizeGitHubUrl(rawUrl.trim())).apply()
  }

  fun isAutoNotifyEnabled(): Boolean = prefs.getBoolean(KEY_AUTO_NOTIFY, true)

  fun setAutoNotifyEnabled(enabled: Boolean) {
    prefs.edit().putBoolean(KEY_AUTO_NOTIFY, enabled).apply()
  }

  fun loadCurrentDashboardJson(): String {
    if (cacheFile.exists() && cacheFile.length() > 64) {
      runCatching { return cacheFile.readText(Charsets.UTF_8) }
    }
    return context.assets.open("seed_dashboard_data.json").bufferedReader(Charsets.UTF_8).use {
      it.readText()
    }
  }

  fun parseSummaryFromCurrent(): SyncSummary =
    parseDashboardSummary(loadCurrentDashboardJson(), prevPassed = emptySet(), fromRemote = cacheFile.exists())

  suspend fun syncFromRemote(): Result<SyncSummary> = withContext(Dispatchers.IO) {
    runCatching {
      val urlStr = normalizeGitHubUrl(getRemoteUrl())
      require(urlStr.startsWith("https://") && !urlStr.contains("<YOUR_")) {
        "請先點右上角「設定」填入你嘅 GitHub Raw JSON 連結"
      }

      val prevSummary = runCatching { parseSummaryFromCurrent() }.getOrNull()
      val prevPassed = prevSummary?.passedSymbols?.toSet() ?: emptySet()

      val conn = (URL("$urlStr?t=${System.currentTimeMillis()}").openConnection() as HttpURLConnection).apply {
        requestMethod = "GET"
        connectTimeout = 15_000
        readTimeout = 20_000
        setRequestProperty("Accept", "application/json")
        setRequestProperty("Cache-Control", "no-cache")
      }

      try {
        val code = conn.responseCode
        if (code !in 200..299) {
          throw IllegalStateException("GitHub 回應錯誤 (HTTP $code)，請確認倉庫為 Public 或連結正確")
        }
        val body = conn.inputStream.bufferedReader(Charsets.UTF_8).use { it.readText() }
        val summary = parseDashboardSummary(body, prevPassed = prevPassed, fromRemote = true)

        val tmp = File(context.filesDir, "cached_dashboard_data.json.tmp")
        tmp.writeText(body, Charsets.UTF_8)
        if (!tmp.renameTo(cacheFile)) {
          cacheFile.writeText(body, Charsets.UTF_8)
          tmp.delete()
        }
        prefs.edit().putString(KEY_LAST_SYNC_DATE, summary.runDate).apply()
        summary
      } finally {
        conn.disconnect()
      }
    }
  }

  fun getLastNotifiedDate(): String? = prefs.getString(KEY_LAST_NOTIFIED_DATE, null)

  fun markNotifiedDate(runDate: String) {
    prefs.edit().putString(KEY_LAST_NOTIFIED_DATE, runDate).apply()
  }

  companion object {
    private const val KEY_REMOTE_URL = "remote_json_url"
    private const val KEY_AUTO_NOTIFY = "auto_notify_enabled"
    private const val KEY_LAST_SYNC_DATE = "last_sync_date"
    private const val KEY_LAST_NOTIFIED_DATE = "last_notified_date"

    const val DEFAULT_PLACEHOLDER_URL =
      "https://raw.githubusercontent.com/<YOUR_GITHUB_USER>/<YOUR_REPO>/main/reports/dashboard_data_latest.json"

    fun normalizeGitHubUrl(url: String): String {
      var u = url.trim()
      if (u.isEmpty() || u.contains("<YOUR_")) return u
      if (!u.startsWith("https://") && !u.startsWith("http://")) {
        u = "https://$u"
      } else if (u.startsWith("http://")) {
        u = "https://" + u.removePrefix("http://")
      }
      if (u.startsWith("https://github.com/")) {
        u = u.replaceFirst("https://github.com/", "https://raw.githubusercontent.com/")
          .replace("/blob/", "/")
          .replace("/raw/", "/")
      }
      return u
    }

    fun parseDashboardSummary(
      jsonText: String,
      prevPassed: Set<String>,
      fromRemote: Boolean,
    ): SyncSummary {
      val root = JSONObject(jsonText)
      val runDate = root.optString("run_date", "未知日期")
      val rows = root.optJSONArray("rows") ?: throw IllegalArgumentException("JSON 缺少 rows 欄位")

      val passed = mutableListOf<String>()
      for (i in 0 until rows.length()) {
        val item = rows.getJSONObject(i)
        if (item.optString("st") == "PASS") {
          passed.add(item.optString("s"))
        }
      }

      val newPassed = if (prevPassed.isEmpty()) emptyList() else passed.filter { it !in prevPassed }

      val warnings = mutableListOf<String>()
      val options = root.optJSONArray("options")
      if (options != null) {
        val earnOpt = mutableListOf<String>()
        for (i in 0 until options.length()) {
          val opt = options.getJSONObject(i)
          if (opt.optBoolean("earnings_before_exp", false)) {
            earnOpt.add(opt.optString("symbol"))
          }
        }
        if (earnOpt.isNotEmpty()) {
          warnings.add("期權跨業績避開：${earnOpt.joinToString(", ")}")
        }
      }

      val catalysts = root.optJSONArray("catalysts")
      if (catalysts != null) {
        for (i in 0 until catalysts.length()) {
          val cat = catalysts.getJSONObject(i)
          val sym = cat.optString("symbol")
          val flags = cat.optJSONArray("risk_flags")
          if (flags != null) {
            for (j in 0 until flags.length()) {
              val f = flags.optString(j)
              val fl = f.lowercase()
              if (fl.contains("earnings") || fl.contains("event")) {
                warnings.add("$sym 事件提醒 ($f)")
                break
              }
            }
          }
        }
      }

      return SyncSummary(
        runDate = runDate,
        totalStocks = rows.length(),
        passedSymbols = passed,
        newPassedSymbols = newPassed,
        earningsWarnings = warnings.distinct(),
        fromRemote = fromRemote,
      )
    }
  }
}
