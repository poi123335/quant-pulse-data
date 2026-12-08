<#
.SYNOPSIS
    Full pre-market runner for QuantPulse:
    Stage 1 (70-Stock Data Collection) -> Stage 2 (Screening) -> Stage 3 (2Y v2 Backtest) ->
    Stage 3B (20 Sub-$100 US Options Income Scan) -> Stage 4 (Dashboard JSON/HTML Build) ->
    Stage 5 (GitHub Sync for Android App).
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
Write-Host "[$Today] === Stage 1: Market Data Collection (60 US + 10 HK) ===" -ForegroundColor Cyan

$collectArgs = @("src/collectors/run_collect.py", "--markets") + $Markets
if ($SkipFutu) { $collectArgs += "--no-futu" }
if ($SkipOrderbook) { $collectArgs += "--no-orderbook" }
python @collectArgs

Write-Host "[$Today] === Stage 2: Quantitative Stock Screening ===" -ForegroundColor Cyan
$screenArgs = @("src/screener/trend_screener.py", "--universe", $Universe, "--date", $Today, "--markets") + $Markets
python @screenArgs

Write-Host "[$Today] === Stage 3: 2-Year v2 Quantitative Backtest (All 70 Watchlist Stocks) ===" -ForegroundColor Cyan
python src/backtest/engine.py --all-watchlist --date $Today

if (-not $SkipOptions) {
    Write-Host "[$Today] === Stage 3B: Live 30-45 DTE Options Income Scan (20 Sub-`$100 US Stocks) ===" -ForegroundColor Cyan
    python src/options/premium_scanner.py --date $Today --symbols INTC UBER RKLB HPE ON PYPL BAC WFC SCHW HOOD SOFI NU PFE CVS BMY NKE OXY FCX NEE T
}

# Carry forward latest catalyst file if today's hasn't been created yet so Tab 4 stays populated
$TodayCat = Join-Path $ProjectRoot "data\catalysts\catalysts_$Today.json"
if (-not (Test-Path $TodayCat)) {
    $LatestCat = Get-ChildItem (Join-Path $ProjectRoot "data\catalysts\catalysts_20*.json") -ErrorAction SilentlyContinue |
        Where-Object { $_.Name -notlike "*raw*" } |
        Sort-Object Name -Descending |
        Select-Object -First 1
    if ($LatestCat) {
        Copy-Item $LatestCat.FullName $TodayCat -Force
    }
}

Write-Host "[$Today] === Stage 4: Build Interactive HTML & Mobile JSON Bundle ===" -ForegroundColor Cyan
python src/dashboard/build_dashboard.py --date $Today

if (-not $SkipGitHubSync) {
    Write-Host "[$Today] === Stage 5: Sync Latest Data to GitHub for Android App ===" -ForegroundColor Cyan
    & "$PSScriptRoot\sync_github_data.ps1"
}

Write-Host "[$Today] Pre-market quantitative pipeline completed." -ForegroundColor Green
