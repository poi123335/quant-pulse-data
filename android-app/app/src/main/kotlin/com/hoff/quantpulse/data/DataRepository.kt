package com.hoff.quantpulse.data

import android.content.Context
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.withContext
import org.json.JSONArray
import org.json.JSONObject
import java.io.File
import java.net.HttpURLConnection
import java.net.URL
import java.time.LocalDate
import java.time.temporal.ChronoUnit
import java.util.zip.GZIPInputStream

data class SyncSummary(
  val runDate: String,
  val appVersion: String,
  val totalStocks: Int,
  val usRegime: String,
  val regimeShort: String,
  val rateRegime: String,
  val rateLabelZh: String,
  val tnxYield: Double,
  val daysToFomc: Int?,
  val fomcWindow: Boolean,
  val bullSymbols: List<String>,
  val bearSymbols: List<String>,
  val stockSleeveSymbols: List<String>,
  val basketSymbols: List<String>,
  val tier1Count: Int,
  val passedSymbols: List<String>,
  val newPassedSymbols: List<String>,
  val earningsWarnings: List<String>,
  val positionAlerts: List<String>,
  val fromRemote: Boolean,
  val notModified: Boolean = false,
)

class DataRepository(private val context: Context) {

  private val prefs = context.getSharedPreferences("quantpulse_prefs", Context.MODE_PRIVATE)
  private val cacheFile = File(context.filesDir, "cached_dashboard_data.json")

  fun getRemoteUrl(): String =
    prefs.getString(KEY_REMOTE_URL, DEFAULT_PLACEHOLDER_URL) ?: DEFAULT_PLACEHOLDER_URL

  fun setRemoteUrl(rawUrl: String) {
    val normalized = normalizeGitHubUrl(rawUrl.trim())
    val editor = prefs.edit().putString(KEY_REMOTE_URL, normalized)
    if (normalized != getRemoteUrl()) {
      editor.remove(KEY_REMOTE_ETAG)
    }
    editor.apply()
  }

  fun isAutoNotifyEnabled(): Boolean = prefs.getBoolean(KEY_AUTO_NOTIFY, true)

  fun setAutoNotifyEnabled(enabled: Boolean) {
    prefs.edit().putBoolean(KEY_AUTO_NOTIFY, enabled).apply()
  }

  fun saveMirroredPositions(stocksJson: String, optionsJson: String) {
    prefs.edit()
      .putString(KEY_TRACKED_STOCKS, stocksJson)
      .putString(KEY_TRACKED_OPTIONS, optionsJson)
      .apply()
  }

  fun getMirroredStocksJson(): String = prefs.getString(KEY_TRACKED_STOCKS, "[]") ?: "[]"

  fun getMirroredOptionsJson(): String = prefs.getString(KEY_TRACKED_OPTIONS, "[]") ?: "[]"

  fun loadCurrentDashboardJson(): String {
    if (cacheFile.exists() && cacheFile.length() > 64) {
      runCatching { return cacheFile.readText(Charsets.UTF_8) }
    }
    return context.assets.open("seed_dashboard_data.json").bufferedReader(Charsets.UTF_8).use {
      it.readText()
    }
  }

  fun parseSummaryFromCurrent(): SyncSummary =
    parseDashboardSummary(
      loadCurrentDashboardJson(),
      prevPassed = emptySet(),
      fromRemote = cacheFile.exists(),
      trackedStocksJson = getMirroredStocksJson(),
      trackedOptionsJson = getMirroredOptionsJson(),
    )

  suspend fun syncFromRemote(): Result<SyncSummary> = withContext(Dispatchers.IO) {
    runCatching {
      val urlStr = normalizeGitHubUrl(getRemoteUrl())
      require(urlStr.startsWith("https://") && !urlStr.contains("<YOUR_")) {
        "請先點右上角「設定」填入你嘅 GitHub Raw JSON 連結"
      }

      val prevSummary = runCatching { parseSummaryFromCurrent() }.getOrNull()
      val prevPassed = prevSummary?.passedSymbols?.toSet() ?: emptySet()

      val hasValidCache = cacheFile.exists() && cacheFile.length() > 64
      val savedEtag = if (hasValidCache) prefs.getString(KEY_REMOTE_ETAG, null) else null

      val conn = (URL("$urlStr?t=${System.currentTimeMillis()}").openConnection() as HttpURLConnection).apply {
        requestMethod = "GET"
        connectTimeout = 15_000
        readTimeout = 20_000
        setRequestProperty("Accept", "application/json")
        setRequestProperty("Accept-Encoding", "gzip")
        setRequestProperty("Cache-Control", "no-cache")
        if (!savedEtag.isNullOrBlank()) {
          setRequestProperty("If-None-Match", savedEtag)
        }
      }

      try {
        val code = conn.responseCode
        if (code == HttpURLConnection.HTTP_NOT_MODIFIED && hasValidCache) {
          return@runCatching parseDashboardSummary(
            loadCurrentDashboardJson(),
            prevPassed = emptySet(),
            fromRemote = true,
            trackedStocksJson = getMirroredStocksJson(),
            trackedOptionsJson = getMirroredOptionsJson(),
          ).copy(notModified = true)
        }
        if (code !in 200..299) {
          throw IllegalStateException("GitHub 回應錯誤 (HTTP $code)，請確認倉庫為 Public 或連結正確")
        }
        val rawStream = conn.inputStream
        val decodedStream = if ("gzip".equals(conn.contentEncoding, ignoreCase = true)) {
          GZIPInputStream(rawStream)
        } else {
          rawStream
        }
        val body = decodedStream.bufferedReader(Charsets.UTF_8).use { it.readText() }
        val summary = parseDashboardSummary(
          body,
          prevPassed = prevPassed,
          fromRemote = true,
          trackedStocksJson = getMirroredStocksJson(),
          trackedOptionsJson = getMirroredOptionsJson(),
        )

        val tmp = File(context.filesDir, "cached_dashboard_data.json.tmp")
        tmp.writeText(body, Charsets.UTF_8)
        if (!tmp.renameTo(cacheFile)) {
          cacheFile.writeText(body, Charsets.UTF_8)
          tmp.delete()
        }
        val newEtag = conn.getHeaderField("ETag")
        prefs.edit().apply {
          putString(KEY_LAST_SYNC_DATE, summary.runDate)
          if (!newEtag.isNullOrBlank()) {
            putString(KEY_REMOTE_ETAG, newEtag)
          }
        }.apply()
        summary
      } finally {
        conn.disconnect()
      }
    }
  }

  fun getLastNotifiedDate(): String? = prefs.getString(KEY_LAST_NOTIFIED_DATE, null)

  fun getLastNotifiedRegime(): String? = prefs.getString(KEY_LAST_NOTIFIED_REGIME, null)

  fun getLastPositionAlertSig(): String? = prefs.getString(KEY_LAST_POS_ALERT_SIG, null)

  fun markNotified(runDate: String, usRegime: String, posAlertSig: String = "") {
    prefs.edit()
      .putString(KEY_LAST_NOTIFIED_DATE, runDate)
      .putString(KEY_LAST_NOTIFIED_REGIME, usRegime)
      .putString(KEY_LAST_POS_ALERT_SIG, posAlertSig)
      .apply()
  }

  companion object {
    private const val KEY_REMOTE_URL = "remote_json_url"
    private const val KEY_REMOTE_ETAG = "remote_json_etag"
    private const val KEY_AUTO_NOTIFY = "auto_notify_enabled"
    private const val KEY_LAST_SYNC_DATE = "last_sync_date"
    private const val KEY_LAST_NOTIFIED_DATE = "last_notified_date"
    private const val KEY_LAST_NOTIFIED_REGIME = "last_notified_regime"
    private const val KEY_LAST_POS_ALERT_SIG = "last_pos_alert_sig"
    private const val KEY_TRACKED_STOCKS = "tracked_stocks_json"
    private const val KEY_TRACKED_OPTIONS = "tracked_options_json"

    const val DEFAULT_PLACEHOLDER_URL =
      "https://raw.githubusercontent.com/poi123335/quant-pulse-data/main/reports/dashboard_data_latest.json"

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

    private fun evalTrackedPositionAlerts(
      runDate: String,
      spotMap: Map<String, Double>,
      activeLeaders: Set<String>,
      trackedStocksJson: String,
      trackedOptionsJson: String,
    ): List<String> {
      val alerts = mutableListOf<String>()
      val today = runCatching { LocalDate.parse(runDate.take(10)) }.getOrNull()

      runCatching {
        val stkArr = JSONArray(trackedStocksJson)
        for (i in 0 until stkArr.length()) {
          val p = stkArr.getJSONObject(i)
          val sym = p.optString("symbol")
          val live = spotMap[sym] ?: p.optDouble("entry_price", 0.0)
          val sl = p.optDouble("stock_sl", 0.0)
          val revStr = p.optString("exit_review_date", "")
          if (sl > 0 && live > 0 && live <= sl) {
            alerts.add("$sym(正股破止蝕)")
          } else if (today != null && revStr.length >= 10) {
            val revDt = runCatching { LocalDate.parse(revStr.take(10)) }.getOrNull()
            if (revDt != null && !today.isBefore(revDt) && sym !in activeLeaders) {
              alerts.add("$sym(24日換股)")
            }
          }
        }
      }

      runCatching {
        val optArr = JSONArray(trackedOptionsJson)
        for (i in 0 until optArr.length()) {
          val p = optArr.getJSONObject(i)
          val sym = p.optString("symbol")
          val live = spotMap[sym] ?: p.optDouble("entry_spot", 0.0)
          val isCall = p.optString("opt_type") == "CALL"
          val shortK = p.optDouble("short_strike", 0.0)
          val stkSl = p.optDouble("stock_sl", 0.0)
          val expStr = p.optString("expiry", "")
          val remDte = if (today != null && expStr.length >= 10) {
            runCatching { ChronoUnit.DAYS.between(today, LocalDate.parse(expStr.take(10))).toInt() }.getOrNull()
          } else null

          if (remDte != null && remDte <= 0) {
            alerts.add("$sym(期權到期)")
          } else if (shortK > 0 && ((isCall && live >= shortK * 0.996) || (!isCall && live <= shortK * 1.004))) {
            alerts.add("$sym(期權達標止盈)")
          } else if (stkSl > 0 && live > 0 && ((isCall && live <= stkSl) || (!isCall && live >= stkSl))) {
            alerts.add("$sym(期權破正股止蝕)")
          } else if (remDte != null && remDte <= 14) {
            alerts.add("$sym(剩${remDte}日換月)")
          }
        }
      }
      return alerts.distinct()
    }

    fun parseDashboardSummary(
      jsonText: String,
      prevPassed: Set<String>,
      fromRemote: Boolean,
      trackedStocksJson: String = "[]",
      trackedOptionsJson: String = "[]",
    ): SyncSummary {
      val root = JSONObject(jsonText)
      val runDate = root.optString("run_date", "未知日期")
      val appVersion = root.optString("app_version", "v6.0").ifBlank { "v6.0" }
      val rows = root.optJSONArray("rows") ?: throw IllegalArgumentException("JSON 缺少 rows 欄位")

      val macroObj = root.optJSONObject("macro_regime")
      val usRegime = macroObj?.optString("us_regime", "NEUTRAL_CHOP") ?: "NEUTRAL_CHOP"
      val regimeShort = when (usRegime) {
        "RISK_ON" -> "多頭"
        "RISK_OFF" -> "高波防禦"
        else -> "均衡"
      }
      val rateRegime = macroObj?.optString("rate_regime", "RATE_STABLE") ?: "RATE_STABLE"
      val rateLabelZh = macroObj?.optString("rate_label_zh", "利率平穩") ?: "利率平穩"
      val tnxYield = macroObj?.optDouble("tnx_yield", 0.0) ?: 0.0
      val daysToFomc = if (macroObj != null && !macroObj.isNull("days_to_fomc")) macroObj.optInt("days_to_fomc", -1).takeIf { it >= 0 } else null
      val fomcWindow = macroObj?.optBoolean("fomc_window", false) ?: false

      val passed = mutableListOf<String>()
      val bulls = mutableListOf<String>()
      val bears = mutableListOf<String>()
      val spotMap = mutableMapOf<String, Double>()
      for (i in 0 until rows.length()) {
        val item = rows.getJSONObject(i)
        val sym = item.optString("s")
        val px = item.optDouble("c", 0.0)
        if (sym.isNotBlank() && px > 0) spotMap[sym] = px
        val act = item.optString("act")
        if (act == "BULL_ALPHA") {
          bulls.add(sym)
          passed.add(sym)
        } else if (act == "BEAR_SHORT") {
          bears.add(sym)
          passed.add(sym)
        } else if (item.optString("st") == "PASS") {
          passed.add(sym)
        }
      }

      val stockSleeveSymbols = mutableListOf<String>()
      val stkAllocs = root.optJSONObject("stock_sleeve")?.optJSONArray("allocations")
      if (stkAllocs != null) {
        for (i in 0 until stkAllocs.length()) {
          val sym = stkAllocs.getJSONObject(i).optString("symbol")
          if (sym.isNotBlank()) stockSleeveSymbols.add(sym)
        }
      }

      val basketSymbols = mutableListOf<String>()
      val targetPort = root.optJSONObject("target_portfolio")
      val allocs = targetPort?.optJSONArray("allocations")
      if (allocs != null) {
        for (i in 0 until allocs.length()) {
          val a = allocs.getJSONObject(i)
          val dirTag = if (a.optString("payoff_type") == "DEBIT_BEAR") "空" else "多"
          basketSymbols.add("${a.optString("symbol")}($dirTag)")
        }
      }

      val newPassed = if (prevPassed.isEmpty()) emptyList() else passed.filter { it !in prevPassed }

      val warnings = mutableListOf<String>()
      var tier1Count = 0
      val options = root.optJSONArray("options")
      if (options != null) {
        val earnOpt = mutableListOf<String>()
        for (i in 0 until options.length()) {
          val opt = options.getJSONObject(i)
          if (opt.optString("tier") == "TIER_1") {
            tier1Count++
          }
          if (opt.optBoolean("earnings_before_exp", false)) {
            earnOpt.add(opt.optString("symbol"))
          }
        }
        if (earnOpt.isNotEmpty()) {
          warnings.add("跨財報避開：${earnOpt.joinToString(", ")}")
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
                warnings.add("$sym 事件 ($f)")
                break
              }
            }
          }
        }
      }

      val posAlerts = evalTrackedPositionAlerts(
        runDate = runDate,
        spotMap = spotMap,
        activeLeaders = stockSleeveSymbols.toSet(),
        trackedStocksJson = trackedStocksJson,
        trackedOptionsJson = trackedOptionsJson,
      )

      return SyncSummary(
        runDate = runDate,
        appVersion = appVersion,
        totalStocks = rows.length(),
        usRegime = usRegime,
        regimeShort = regimeShort,
        rateRegime = rateRegime,
        rateLabelZh = rateLabelZh,
        tnxYield = tnxYield,
        daysToFomc = daysToFomc,
        fomcWindow = fomcWindow,
        bullSymbols = bulls,
        bearSymbols = bears,
        stockSleeveSymbols = stockSleeveSymbols,
        basketSymbols = basketSymbols,
        tier1Count = tier1Count,
        passedSymbols = passed,
        newPassedSymbols = newPassed,
        earningsWarnings = warnings.distinct(),
        positionAlerts = posAlerts,
        fromRemote = fromRemote,
      )
    }
  }
}
