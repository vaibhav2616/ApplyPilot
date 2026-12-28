# ==============================================================================
# Windows Setup Script for Job Application & Cold Outreach Engine
# Usage:
#   .\setup.ps1                    # Install uv (if missing), sync venv, create .env
#   .\setup.ps1 -LaunchChrome      # Also launch Chrome with CDP on port 9222
# ==============================================================================
param(
    [switch]$LaunchChrome,
    [int]$CdpPort = 9222
)

$ErrorActionPreference = "Stop"
$ProjectRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $ProjectRoot

Write-Host "==> 1. Checking uv installation..." -ForegroundColor Cyan
if (-not (Get-Command uv -ErrorAction SilentlyContinue)) {
    $LocalUv = Join-Path $HOME ".local\bin\uv.exe"
    if (Test-Path $LocalUv) {
        $env:PATH = "$(Join-Path $HOME '.local\bin');$env:PATH"
    } else {
        Write-Host "Installing uv via official Astral installer..." -ForegroundColor Yellow
        powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"
        $env:PATH = "$(Join-Path $HOME '.local\bin');$env:PATH"
    }
}
uv --version

Write-Host "==> 2. Syncing Python 3.11+ dependencies with uv..." -ForegroundColor Cyan
uv sync --all-groups

Write-Host "==> 3. Ensuring runtime directories and .env exist..." -ForegroundColor Cyan
New-Item -ItemType Directory -Force -Path "resumes", "secrets", "data", "reports", "artifacts\screenshots" | Out-Null
if (-not (Test-Path ".env")) {
    Copy-Item ".env.example" ".env"
    Write-Host "Created .env from .env.example — please update GMAIL_SENDER_EMAIL and optional keys." -ForegroundColor Yellow
}

if ($LaunchChrome) {
    Write-Host "==> 4. Launching Chrome with remote debugging on port $CdpPort..." -ForegroundColor Cyan
    $ChromeCandidates = @(
        "$env:ProgramFiles\Google\Chrome\Application\chrome.exe",
        "${env:ProgramFiles(x86)}\Google\Chrome\Application\chrome.exe",
        "$env:LOCALAPPDATA\Google\Chrome\Application\chrome.exe"
    )
    $ChromeExe = $ChromeCandidates | Where-Object { Test-Path $_ } | Select-Object -First 1
    if (-not $ChromeExe) {
        throw "Could not find chrome.exe in standard Windows install paths."
    }

    # Note: Chrome 136+ blocks --remote-debugging-port on the default User Data dir.
    # Using a dedicated AutomationProfile directory preserves logins cleanly across runs,
    # or alternatively enable debugging via chrome://inspect/#remote-debugging in your main Chrome.
    $AutoProfile = Join-Path $env:LOCALAPPDATA "Google\Chrome\AutomationProfile"
    New-Item -ItemType Directory -Force -Path $AutoProfile | Out-Null

    Start-Process -FilePath $ChromeExe -ArgumentList @(
        "--remote-debugging-port=$CdpPort",
        "--user-data-dir=`"$AutoProfile`"",
        "--no-first-run",
        "--no-default-browser-check"
    )
    Write-Host "Chrome started with CDP at http://localhost:$CdpPort (Profile: $AutoProfile)." -ForegroundColor Green
    Write-Host "Log in once to LinkedIn, Naukri, Wellfound, Instahyre, Cutshort in this window." -ForegroundColor Yellow
}

Write-Host "`n==> Setup complete! Next commands:" -ForegroundColor Green
Write-Host "  1. Drop 4 PDF resumes into .\resumes\ and edit .\config\*.yaml"
Write-Host "  2. uv run job-engine doctor"
Write-Host "  3. uv run job-engine run-all --mode=draft"
Write-Host "  4. uv run job-engine dashboard"
