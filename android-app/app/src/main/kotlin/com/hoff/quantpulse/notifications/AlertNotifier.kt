package com.hoff.quantpulse.notifications

import android.Manifest
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.os.Build
import androidx.core.app.NotificationCompat
import androidx.core.app.NotificationManagerCompat
import androidx.core.content.ContextCompat
import com.hoff.quantpulse.MainActivity
import com.hoff.quantpulse.R
import com.hoff.quantpulse.data.SyncSummary
import java.util.Locale

object AlertNotifier {
  const val CHANNEL_ID = "quant_premarket_alerts"
  private const val NOTIFICATION_ID = 1001

  fun ensureChannel(context: Context) {
    val channel = NotificationChannel(
      CHANNEL_ID,
      "每日美股雙軌與槓鈴速報",
      NotificationManager.IMPORTANCE_HIGH,
    ).apply {
      description = "推送雙軌正股精選、槓鈴期權籃子、債息議息警戒及持倉到價／止蝕提醒"
    }
    val manager = context.getSystemService(Context.NOTIFICATION_SERVICE) as NotificationManager
    manager.createNotificationChannel(channel)
  }

  fun notifySummary(context: Context, summary: SyncSummary, isManualTest: Boolean = false): Boolean {
    ensureChannel(context)
    if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
      val granted = ContextCompat.checkSelfPermission(
        context,
        Manifest.permission.POST_NOTIFICATIONS,
      ) == PackageManager.PERMISSION_GRANTED
      if (!granted) return false
    }

    val titlePrefix = if (isManualTest) "[測試] " else ""
    val title = "${titlePrefix}QuantPulse ${summary.appVersion} (${summary.runDate}) · ${summary.regimeShort} | 正股${summary.stockSleeveSymbols.size} · T1:${summary.tier1Count}"

    val lines = buildList {
      if (summary.positionAlerts.isNotEmpty()) {
        add("🔔 持倉提醒：${summary.positionAlerts.take(4).joinToString(" · ")}")
      }
      if (summary.stockSleeveSymbols.isNotEmpty()) {
        add("📈 雙軌正股：${summary.stockSleeveSymbols.take(6).joinToString(" · ")}")
      }
      if (summary.basketSymbols.isNotEmpty()) {
        add("🎯 槓鈴期權：${summary.basketSymbols.take(6).joinToString(" · ")}")
      } else {
        add("🛡️ 期權 T1 觀望（未動用預算留美債池收息）")
      }
      if (summary.rateRegime == "RATE_SHOCK_UP" || summary.fomcWindow) {
        val fomcPart = summary.daysToFomc?.let { " · 距FOMC ${it}日" } ?: ""
        add("🏦 ${summary.rateLabelZh} (10Y ${String.format(Locale.US, "%.2f", summary.tnxYield)}%)$fomcPart")
      } else if (summary.earningsWarnings.isNotEmpty()) {
        add("⚠️ " + summary.earningsWarnings.take(2).joinToString("｜"))
      }
    }
    val body = lines.joinToString("\n")

    val intent = Intent(context, MainActivity::class.java).apply {
      flags = Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_ACTIVITY_CLEAR_TOP
    }
    val pendingIntent = PendingIntent.getActivity(
      context,
      0,
      intent,
      PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE,
    )

    val notification = NotificationCompat.Builder(context, CHANNEL_ID)
      .setSmallIcon(R.mipmap.ic_launcher)
      .setContentTitle(title)
      .setContentText(lines.firstOrNull() ?: "點擊查看雙軌正股與槓鈴期權策略")
      .setStyle(NotificationCompat.BigTextStyle().bigText(body))
      .setPriority(NotificationCompat.PRIORITY_HIGH)
      .setAutoCancel(true)
      .setContentIntent(pendingIntent)
      .build()

    NotificationManagerCompat.from(context).notify(NOTIFICATION_ID, notification)
    return true
  }
}
