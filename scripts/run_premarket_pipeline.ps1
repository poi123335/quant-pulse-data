<#
.SYNOPSIS
    Institutional Quant & Vol Desk v4 Pre-Market Runner:
    Stage 1 (70 Equities + 5 Macro Benchmarks) -> Stage 2 (Cross-Sectional Residual Mom & QARP) ->
    Stage 3 (2Y Walk-Forward Portfolio Backtest & Risk-Parity Allocator) ->
    Stage 4 (All 60 US Option Chains: Slippage-Net & Fat-Tail EV) ->
    Stage 5 (Automated Corporate Event & Macro Catalysts) ->
    Stage 6 (Unified Desktop & Mobile HTML/JSON Build) -> Stage 7 (Lightweight GitHub Sync).
#>
param(
    [string]$Universe = "watchlist",
    [string[]]$Markets = @("US", "HK"),
    [switch]$SkipFutu,
    [switch]$SkipOrderbook,
    [switch]$SkipOptions,
    [switch]$SkipGitHubSync
)

$ErrorActionPreference = "Stop"
$ProjectRoot = Split-Path -Parent $PSScriptRoot
Set-Location $ProjectRoot

$Today = Get-Date -Format "yyyy-MM-dd"
Write-Host "[$Today] === Stage 1: Market & Macro Benchmark Collection (60 US + 10 HK + 5 Benchmarks) ===" -ForegroundColor Cyan

$collectArgs = @("src/collectors/run_collect.py", "--markets") + $Markets
if ($SkipFutu) { $collectArgs += "--no-futu" }
if ($SkipOrderbook) { $collectArgs += "--no-orderbook" }
python @collectArgs

Write-Host "[$Today] === Stage 2: v4 Cross-Sectional Residual Momentum & QARP Factor Screener ===" -ForegroundColor Cyan
$screenArgs = @("src/screener/trend_screener.py", "--universe", $Universe, "--date", $Today, "--markets") + $Markets
python @screenArgs

Write-Host "[$Today] === Stage 3: 2-Year Walk-Forward Portfolio Backtest & Risk-Parity Allocator ===" -ForegroundColor Cyan
python src/backtest/engine.py --all-watchlist --date $Today

if (-not $SkipOptions) {
    Write-Host "[$Today] === Stage 4: Vol Desk v4 Live Options Scan (All 60 US Stocks · Slippage-Net & Fat-Tail EV) ===" -ForegroundColor Cyan
    python src/options/premium_scanner.py --all-us --date $Today
}

Write-Host "[$Today] === Stage 5: Automated Corporate Earnings/Dividend & Macro Risk Radar ===" -ForegroundColor Cyan
python src/collectors/auto_catalysts.py --date $Today

Write-Host "[$Today] === Stage 6: Build Unified v4 Workstation HTML & Mobile JSON Bundle ===" -ForegroundColor Cyan
python src/dashboard/build_dashboard.py --date $Today

if (-not $SkipGitHubSync) {
    Write-Host "[$Today] === Stage 7: Sync Lightweight Live JSON/HTML to GitHub ===" -ForegroundColor Cyan
    & "$PSScriptRoot\sync_github_data.ps1"
}

Write-Host "[$Today] Institutional Quant & Vol Desk v4 pipeline completed." -ForegroundColor Green
