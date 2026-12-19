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

object AlertNotifier {
  const val CHANNEL_ID = "quant_premarket_alerts"
  private const val NOTIFICATION_ID = 1001

  fun ensureChannel(context: Context) {
    val channel = NotificationChannel(
      CHANNEL_ID,
      "每日美股槓鈴正偏度速報",
      NotificationManager.IMPORTANCE_HIGH,
    ).apply {
      description = "推送宏觀政權轉燈、Bull Call / Bear Put 槓鈴籃子及業績防雷提醒"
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
    val title = "${titlePrefix}QuantPulse v5.2 (${summary.runDate}) · ${summary.regimeShort} | T1:${summary.tier1Count}"

    val lines = buildList {
      add("多頭買升 ${summary.bullSymbols.size} 隻 / 空頭買跌 ${summary.bearSymbols.size} 隻")
      if (summary.basketSymbols.isNotEmpty()) {
        add("槓鈴籃子：${summary.basketSymbols.take(6).joinToString(" · ")}")
      }
      if (summary.earningsWarnings.isNotEmpty()) {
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
      .setContentText(lines.firstOrNull() ?: "點擊查看 v5.2 槓鈴正偏度價差（Bull Call / Bear Put）")
      .setStyle(NotificationCompat.BigTextStyle().bigText(body))
      .setPriority(NotificationCompat.PRIORITY_HIGH)
      .setAutoCancel(true)
      .setContentIntent(pendingIntent)
      .build()

    NotificationManagerCompat.from(context).notify(NOTIFICATION_ID, notification)
    return true
  }
}
