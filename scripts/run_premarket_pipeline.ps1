<#
.SYNOPSIS
    Pre-market runner for Stage 1 (Data Collection), Stage 2 (Stock Screening), and Stage 3 (Batch Backtest).
    Suitable for Windows Task Scheduler or manual pre-market execution.
#>
param(
    [string]$Universe = "watchlist",
    [string[]]$Markets = @("US", "HK"),
    [switch]$SkipFutu,
    [switch]$SkipOrderbook,
    [switch]$SkipGitHubSync
)

$ErrorActionPreference = "Stop"
$ProjectRoot = Split-Path -Parent $PSScriptRoot
Set-Location $ProjectRoot

$Today = Get-Date -Format "yyyy-MM-dd"
Write-Host "[$Today] === Stage 1: Data Collection ===" -ForegroundColor Cyan

$collectArgs = @("src/collectors/run_collect.py", "--markets") + $Markets
if ($SkipFutu) { $collectArgs += "--no-futu" }
if ($SkipOrderbook) { $collectArgs += "--no-orderbook" }
python @collectArgs

Write-Host "[$Today] === Stage 2: Quantitative Stock Screening ===" -ForegroundColor Cyan
$screenArgs = @("src/screener/trend_screener.py", "--universe", $Universe, "--date", $Today, "--markets") + $Markets
python @screenArgs

Write-Host "[$Today] === Stage 3: 2-Year Quantitative Backtest (All 50 Watchlist Stocks) ===" -ForegroundColor Cyan
python src/backtest/engine.py --all-watchlist --date $Today

Write-Host "[$Today] === Stage 4: Build Interactive HTML Dashboard ===" -ForegroundColor Cyan
python src/dashboard/build_dashboard.py --date $Today

if (-not $SkipGitHubSync) {
    Write-Host "[$Today] === Stage 5: Sync Latest Data to GitHub for Android App ===" -ForegroundColor Cyan
    & "$PSScriptRoot\sync_github_data.ps1"
}

Write-Host "[$Today] Pre-market quantitative pipeline completed." -ForegroundColor Green
