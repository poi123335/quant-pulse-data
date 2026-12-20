package com.hoff.quantpulse.data

import java.net.HttpURLConnection
import java.net.URL
import java.net.URLEncoder
import java.text.SimpleDateFormat
import java.util.Date
import java.util.Locale
import java.util.TimeZone
import org.json.JSONArray
import org.json.JSONObject

object YahooLiveChartClient {
  private val HOSTS = listOf(
    "https://query2.finance.yahoo.com",
    "https://query1.finance.yahoo.com",
  )
  private const val USER_AGENT =
    "Mozilla/5.0 (Linux; Android 14) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Mobile Safari/537.36"

  private fun fetchJson(pathAndQuery: String, timeoutMs: Int = 10_000): JSONObject {
    var lastErr: Exception? = null
    for (host in HOSTS) {
      var conn: HttpURLConnection? = null
      try {
        conn = (URL("$host$pathAndQuery").openConnection() as HttpURLConnection).apply {
          requestMethod = "GET"
          connectTimeout = timeoutMs
          readTimeout = timeoutMs
          setRequestProperty("User-Agent", USER_AGENT)
          setRequestProperty("Accept", "application/json,text/plain,*/*")
        }
        val code = conn.responseCode
        val stream = if (code in 200..299) conn.inputStream else conn.errorStream
        val body = stream?.bufferedReader(Charsets.UTF_8)?.use { it.readText() }.orEmpty()
        if (code in 200..299) {
          return JSONObject(body)
        }
        lastErr = IllegalStateException("HTTP $code")
        if (code != 429 && code < 500) {
          break
        }
      } catch (e: Exception) {
        lastErr = e
      } finally {
        conn?.disconnect()
      }
    }
    throw lastErr ?: IllegalStateException("Yahoo Finance request failed")
  }

  fun candidateSymbols(raw: String): List<String> {
    val base = raw.trim().uppercase(Locale.US)
    if (base.isEmpty()) return emptyList()
    if (base.all { it.isDigit() }) {
      return when {
        base.length <= 4 -> listOf("${base.padStart(4, '0')}.HK", "$base.TW", base)
        base.length == 5 -> listOf("$base.HK", base)
        else -> listOf(base)
      }
    }
    return listOf(base)
  }

  fun timeframeSpec(tf: String): Triple<String, String, String> = when (tf.lowercase(Locale.US)) {
    "weekly", "1wk" -> Triple("5y", "1wk", "1wk")
    "monthly", "1mo" -> Triple("10y", "1mo", "1mo")
    else -> Triple("1y", "1d", "1d")
  }

  fun searchSymbols(query: String): String {
    val q = query.trim()
    if (q.isEmpty()) return JSONObject().put("ok", true).put("results", JSONArray()).toString()
    return try {
      val enc = URLEncoder.encode(q, "UTF-8")
      val json = fetchJson("/v1/finance/search?q=$enc&quotesCount=10&newsCount=0", timeoutMs = 8_000)
      val quotes = json.optJSONArray("quotes") ?: JSONArray()
      val out = JSONArray()
      for (i in 0 until quotes.length()) {
        val item = quotes.optJSONObject(i) ?: continue
        val sym = item.optString("symbol").trim()
        if (sym.isEmpty()) continue
        out.put(
          JSONObject()
            .put("symbol", sym)
            .put("name", item.optString("shortname").ifBlank { item.optString("longname").ifBlank { sym } })
            .put("exchange", item.optString("exchDisp").ifBlank { item.optString("exchange") })
            .put("type", item.optString("quoteType")),
        )
      }
      JSONObject().put("ok", true).put("results", out).toString()
    } catch (e: Exception) {
      JSONObject().put("ok", false).put("error", e.message ?: "搜尋失敗").put("results", JSONArray()).toString()
    }
  }

  fun fetchChart(rawSymbol: String, tf: String): String {
    val candidates = candidateSymbols(rawSymbol)
    if (candidates.isEmpty()) {
      return JSONObject().put("ok", false).put("error", "請輸入有效股票代號").toString()
    }
    val (range, yInterval, outInterval) = timeframeSpec(tf)
    val dateFmt = SimpleDateFormat("yyyy-MM-dd", Locale.US).apply {
      timeZone = TimeZone.getTimeZone("UTC")
    }

    var lastErr: String? = null
    for (sym in candidates) {
      try {
        val enc = URLEncoder.encode(sym, "UTF-8").replace("%5E", "^").replace("%3D", "=")
        val json = fetchJson("/v8/finance/chart/$enc?range=$range&interval=$yInterval&includePrePost=false")
        val chart = json.optJSONObject("chart") ?: continue
        val errObj = chart.optJSONObject("error")
        if (errObj != null) {
          lastErr = errObj.optString("description").ifBlank { "找不到 $sym" }
          continue
        }
        val resArr = chart.optJSONArray("result") ?: continue
        val res = resArr.optJSONObject(0) ?: continue
        val timestamps = res.optJSONArray("timestamp") ?: continue
        val quoteArr = res.optJSONObject("indicators")?.optJSONArray("quote") ?: continue
        val quote = quoteArr.optJSONObject(0) ?: continue

        val opens = quote.optJSONArray("open") ?: continue
        val highs = quote.optJSONArray("high") ?: continue
        val lows = quote.optJSONArray("low") ?: continue
        val closes = quote.optJSONArray("close") ?: continue
        val volumes = quote.optJSONArray("volume")

        val bars = JSONArray()
        for (i in 0 until timestamps.length()) {
          if (opens.isNull(i) || highs.isNull(i) || lows.isNull(i) || closes.isNull(i)) continue
          val o = opens.optDouble(i)
          val h = highs.optDouble(i)
          val l = lows.optDouble(i)
          val c = closes.optDouble(i)
          if (!o.isFinite() || !h.isFinite() || !l.isFinite() || !c.isFinite()) continue
          if (o <= 0.0 || h <= 0.0 || l <= 0.0 || c <= 0.0) continue
          val v = if (volumes != null && !volumes.isNull(i)) volumes.optLong(i, 0L) else 0L
          val ts = timestamps.optLong(i) * 1000L
          val bar = JSONArray()
            .put(dateFmt.format(Date(ts)))
            .put(Math.round(o * 10000.0) / 10000.0)
            .put(Math.round(h * 10000.0) / 10000.0)
            .put(Math.round(l * 10000.0) / 10000.0)
            .put(Math.round(c * 10000.0) / 10000.0)
            .put(v)
          bars.put(bar)
        }
        if (bars.length() < 3) {
          lastErr = "$sym 有效 K 線數據不足"
          continue
        }

        val meta = res.optJSONObject("meta") ?: JSONObject()
        val resolvedSym = meta.optString("symbol").ifBlank { sym }
        val lastBar = bars.getJSONArray(bars.length() - 1)
        val price = if (meta.has("regularMarketPrice") && !meta.isNull("regularMarketPrice")) {
          meta.optDouble("regularMarketPrice", lastBar.getDouble(4))
        } else {
          lastBar.getDouble(4)
        }
        val prevClose = when {
          meta.has("regularMarketPreviousClose") && !meta.isNull("regularMarketPreviousClose") ->
            meta.optDouble("regularMarketPreviousClose")
          meta.has("previousClose") && !meta.isNull("previousClose") ->
            meta.optDouble("previousClose")
          bars.length() >= 2 -> bars.getJSONArray(bars.length() - 2).getDouble(4)
          else -> lastBar.getDouble(1)
        }

        return JSONObject()
          .put("ok", true)
          .put("source", "yahoo_live")
          .put("symbol", resolvedSym)
          .put("name", meta.optString("shortName").ifBlank { meta.optString("longName").ifBlank { resolvedSym } })
          .put("exchange", meta.optString("fullExchangeName").ifBlank { meta.optString("exchangeName") })
          .put("currency", meta.optString("currency").ifBlank { "USD" })
          .put("tf", tf)
          .put("interval", outInterval)
          .put("price", price)
          .put("prev_close", prevClose)
          .put("bars", bars)
          .toString()
      } catch (e: Exception) {
        lastErr = e.message ?: "無法取得 $sym 數據"
      }
    }
    return JSONObject().put("ok", false).put("error", lastErr ?: "找不到股票代號 $rawSymbol").toString()
  }
}
