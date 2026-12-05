package com.hoff.quantpulse.ui.main

import com.hoff.quantpulse.data.DataRepository
import org.junit.Assert.assertEquals
import org.junit.Test

class MainScreenViewModelTest {
  @Test
  fun normalizeGitHubBlobUrlToRawUrl() {
    val blob = "https://github.com/hoff/quant-repo/blob/main/reports/dashboard_data_latest.json"
    val noScheme = "github.com/hoff/quant-repo/blob/main/reports/dashboard_data_latest.json"
    val alreadyStrippedBlob = "github.com/hoff/quant-repo/main/reports/dashboard_data_latest.json"
    val expected = "https://raw.githubusercontent.com/hoff/quant-repo/main/reports/dashboard_data_latest.json"
    assertEquals(expected, DataRepository.normalizeGitHubUrl(blob))
    assertEquals(expected, DataRepository.normalizeGitHubUrl(noScheme))
    assertEquals(expected, DataRepository.normalizeGitHubUrl(alreadyStrippedBlob))
  }
}
