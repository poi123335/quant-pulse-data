package com.hoff.quantpulse.worker

import android.content.Context
import androidx.work.Constraints
import androidx.work.CoroutineWorker
import androidx.work.ExistingPeriodicWorkPolicy
import androidx.work.NetworkType
import androidx.work.PeriodicWorkRequestBuilder
import androidx.work.WorkManager
import androidx.work.WorkerParameters
import com.hoff.quantpulse.data.DataRepository
import com.hoff.quantpulse.notifications.AlertNotifier
import java.util.concurrent.TimeUnit

class PreMarketSyncWorker(
  appContext: Context,
  params: WorkerParameters,
) : CoroutineWorker(appContext, params) {

  override suspend fun doWork(): Result {
    val repo = DataRepository(applicationContext)
    if (!repo.isAutoNotifyEnabled()) return Result.success()

    val remoteUrl = repo.getRemoteUrl()
    if (remoteUrl.contains("<YOUR_")) return Result.success()

    return repo.syncFromRemote().fold(
      onSuccess = { summary ->
        val lastNotified = repo.getLastNotifiedDate()
        val lastRegime = repo.getLastNotifiedRegime()
        val alertSig = if (summary.positionAlerts.isNotEmpty()) {
          "${summary.runDate}:${summary.positionAlerts.sorted().joinToString("|")}"
        } else ""
        val hasNewPosAlert = alertSig.isNotEmpty() && alertSig != repo.getLastPositionAlertSig()

        // Notify once per new trading date, macro regime flip, OR new tracked position TP/SL/roll alert!
        if (lastNotified != summary.runDate || (lastRegime != null && lastRegime != summary.usRegime) || hasNewPosAlert) {
          AlertNotifier.notifySummary(applicationContext, summary, isManualTest = false)
          repo.markNotified(summary.runDate, summary.usRegime, alertSig)
        }
        Result.success()
      },
      onFailure = {
        Result.retry()
      },
    )
  }

  companion object {
    private const val WORK_NAME = "quantpulse_periodic_premarket_sync"

    fun schedule(context: Context, enabled: Boolean) {
      val wm = WorkManager.getInstance(context)
      if (!enabled) {
        wm.cancelUniqueWork(WORK_NAME)
        return
      }
      val constraints = Constraints.Builder()
        .setRequiredNetworkType(NetworkType.CONNECTED)
        .build()

      val request = PeriodicWorkRequestBuilder<PreMarketSyncWorker>(4, TimeUnit.HOURS)
        .setConstraints(constraints)
        .build()

      wm.enqueueUniquePeriodicWork(
        WORK_NAME,
        ExistingPeriodicWorkPolicy.UPDATE,
        request,
      )
    }
  }
}
