<#
.SYNOPSIS
    Commits and pushes `reports/dashboard_data_latest.json` (and `dashboard_latest.html`) to GitHub
    so the Quant Research Android App automatically pulls the latest daily data & triggers notifications.
#>
param(
    [string]$Remote = "origin",
    [string]$Branch = "main"
)

$ErrorActionPreference = "Stop"
$ProjectRoot = Split-Path -Parent $PSScriptRoot
Set-Location $ProjectRoot

$Today = Get-Date -Format "yyyy-MM-dd"
$Remotes = git remote
if (-not ($Remotes -contains $Remote)) {
    Write-Host "[GitHub Sync] Remote '$Remote' is not configured yet." -ForegroundColor Yellow
    Write-Host "Run once to link your GitHub repository:" -ForegroundColor Cyan
    Write-Host "  git remote add origin https://github.com/<YOUR_USERNAME>/<YOUR_REPO>.git"
    Write-Host "  git push -u origin main"
    exit 0
}

git add reports/dashboard_data_latest.json reports/dashboard_latest.html
$Diff = git diff --cached --name-only
if ($Diff) {
    git commit -m "chore(v5-data): daily Barbell Debit Spread sync ($Today)"
    git pull --rebase --autostash $Remote $Branch
    git push $Remote $Branch
    Write-Host "[$Today] Pushed latest dashboard_data_latest.json to $Remote/$Branch." -ForegroundColor Green
} else {
    Write-Host "[$Today] dashboard_data_latest.json is already up to date on GitHub." -ForegroundColor Gray
}
