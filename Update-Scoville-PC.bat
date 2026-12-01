@echo off
echo ========================================================
echo   Scoville Overdue Alerts - Automatic PC Updater (v2.9)
echo ========================================================
echo.
powershell.exe -NoProfile -ExecutionPolicy Bypass -Command "$raw = [System.IO.File]::ReadAllText('%~f0'); $m = '#__' + 'POWERSHELL_PAYLOAD__#'; $ps = ($raw -split $m, 2)[1]; Invoke-Expression $ps"
if %ERRORLEVEL% neq 0 (
    echo.
    echo [ERROR] Update encountered a problem.
    pause
    exit /b 1
)
exit /b 0

#__POWERSHELL_PAYLOAD__#
$ErrorActionPreference = 'Stop'
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12

$targetDir = $null
$batFile = [Environment]::GetCommandLineArgs() | Select-Object -Last 1

# 1. Check existing Desktop or Startup shortcut WorkingDirectory
try {
    $ws = New-Object -ComObject WScript.Shell
    foreach ($lnkPath in @(
        (Join-Path ([Environment]::GetFolderPath('Desktop')) 'Scoville Overdue Alerts.lnk'),
        (Join-Path ([Environment]::GetFolderPath('Startup')) 'Scoville Overdue Alerts Helper.lnk')
    )) {
        if (Test-Path $lnkPath) {
            $wd = $ws.CreateShortcut($lnkPath).WorkingDirectory
            if ($wd -and (Test-Path (Join-Path $wd 'app.py'))) {
                $targetDir = $wd
                break
            }
        }
    }
} catch {}

# 2. Otherwise find most recently used scoville_alerts.db on this PC
if (-not $targetDir) {
    $searchRoots = @(
        [Environment]::GetFolderPath('Desktop'),
        (Join-Path $env:USERPROFILE 'Downloads'),
        $env:LOCALAPPDATA
    )
    $foundDb = Get-ChildItem -Path $searchRoots -Filter 'scoville_alerts.db' -Recurse -Depth 4 -ErrorAction SilentlyContinue |
        Sort-Object LastWriteTime -Descending |
        Select-Object -First 1
    if ($foundDb) {
        $candDir = Split-Path -Parent (Split-Path -Parent $foundDb.FullName)
        if (Test-Path (Join-Path $candDir 'app.py')) {
            $targetDir = $candDir
        }
    }
}

# 3. Clean fallback install directory if never installed before
if (-not $targetDir) {
    $targetDir = Join-Path $env:LOCALAPPDATA 'Scoville-Overdue-Alerts'
}
if (-not (Test-Path $targetDir)) {
    New-Item -ItemType Directory -Path $targetDir -Force | Out-Null
}

Write-Host "Target folder: $targetDir" -ForegroundColor Cyan
Write-Host "Downloading latest v2.9 update from GitHub..." -ForegroundColor Cyan

$tmpZip = Join-Path $env:TEMP 'scoville_update.zip'
$tmpExtract = Join-Path $env:TEMP 'scoville_update_extract'
Invoke-WebRequest -Uri 'https://github.com/QIW-Detailing/Scoville-Overdue-Alerts/archive/refs/heads/main.zip' -OutFile $tmpZip -UseBasicParsing

if (Test-Path $tmpExtract) { Remove-Item $tmpExtract -Recurse -Force }
Expand-Archive -Path $tmpZip -DestinationPath $tmpExtract -Force

$src = (Get-ChildItem $tmpExtract | Select-Object -First 1).FullName
Get-ChildItem $src -Exclude 'data' | Copy-Item -Destination $targetDir -Recurse -Force
Get-ChildItem -Path $targetDir -Recurse -File -ErrorAction SilentlyContinue | Unblock-File -ErrorAction SilentlyContinue

Remove-Item $tmpZip -Force -ErrorAction SilentlyContinue
Remove-Item $tmpExtract -Recurse -Force -ErrorAction SilentlyContinue

Write-Host "Files updated! Saved Scoville login & Auto-BOM settings preserved." -ForegroundColor Green
& powershell.exe -NoProfile -ExecutionPolicy Bypass -File (Join-Path $targetDir 'setup_helper.ps1')
