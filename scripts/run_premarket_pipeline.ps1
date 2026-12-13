<#
.SYNOPSIS
    Institutional US Barbell Convexity Desk v5 Pre-Market Runner (72 US Stocks & Liquid ETFs):
    Stage 1 (72 US Assets + VIX/TNX) -> Stage 2 (Bidirectional Bull/Bear Factor Screener) ->
    Stage 3 (100% Positive-Skew Bull Call / Bear Put Debit Spread Scanner) ->
    Stage 4 (2Y Walk-Forward $8k Barbell Backtest & Live Uncorrelated Spread Basket) ->
    Stage 5 (Automated Earnings Embargo & Macro Radar) ->
    Stage 6 (Unified Desktop & Mobile HTML/JSON Build) -> Stage 7 (Lightweight GitHub Sync).
#>
param(
    [string]$Universe = "watchlist",
    [switch]$SkipOptions,
    [switch]$SkipGitHubSync
)

$ErrorActionPreference = "Stop"
$ProjectRoot = Split-Path -Parent $PSScriptRoot
Set-Location $ProjectRoot

$Today = Get-Date -Format "yyyy-MM-dd"
Write-Host "[$Today] === Stage 1: US Equities & Macro/Sector ETF Collection (72 US Assets) ===" -ForegroundColor Cyan
python src/collectors/run_collect.py --markets US --no-futu

Write-Host "[$Today] === Stage 2: v5 Bidirectional Cross-Sectional Factor Screener ===" -ForegroundColor Cyan
python src/screener/trend_screener.py --universe $Universe --date $Today

if (-not $SkipOptions) {
    Write-Host "[$Today] === Stage 3: Positive-Skew Debit Spread Scan (Bull Call & Bear Put · MaxP > MaxL) ===" -ForegroundColor Cyan
    python src/options/premium_scanner.py --all-us --date $Today
}

Write-Host "[$Today] === Stage 4: 2-Year Walk-Forward `$8k Barbell Backtest & Spread Basket ===" -ForegroundColor Cyan
python src/backtest/engine.py --all-watchlist --date $Today

Write-Host "[$Today] === Stage 5: Automated Earnings Embargo & Macro Risk Radar ===" -ForegroundColor Cyan
python src/collectors/auto_catalysts.py --date $Today

Write-Host "[$Today] === Stage 6: Build Unified v5 Barbell Workstation HTML & Mobile JSON ===" -ForegroundColor Cyan
python src/dashboard/build_dashboard.py --date $Today

if (-not $SkipGitHubSync) {
    Write-Host "[$Today] === Stage 7: Sync Lightweight Live JSON/HTML to GitHub ===" -ForegroundColor Cyan
    & "$PSScriptRoot\sync_github_data.ps1"
}

Write-Host "[$Today] Institutional US Barbell Convexity Desk v5 completed." -ForegroundColor Green
