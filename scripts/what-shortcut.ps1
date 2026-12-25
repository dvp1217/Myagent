# what-shortcut.ps1 — показывает, что за ярлыки лежат на рабочем столе:
# обычное приложение (.exe) или ссылка на сайт (браузер).
#
# Запуск:
#   powershell -ExecutionPolicy Bypass -File .\what-shortcut.ps1
#   powershell -ExecutionPolicy Bypass -File .\what-shortcut.ps1 -Filter "*Техэксперт*"

param([string]$Filter = "*")

$ErrorActionPreference = "SilentlyContinue"
$shell = New-Object -ComObject WScript.Shell
$places = @("$env:USERPROFILE\Desktop", "$env:PUBLIC\Desktop") | Where-Object { Test-Path $_ }

$browsers = "chrome", "msedge", "firefox", "opera", "browser", "yandex"

Write-Host "=== Ярлыки (.lnk) ===" -ForegroundColor Cyan
Get-ChildItem $places -Filter "$Filter*.lnk" -Recurse -Depth 1 |
    ForEach-Object {
        $sc = $shell.CreateShortcut($_.FullName)
        $target = $sc.TargetPath
        $args_ = $sc.Arguments
        $kind = "приложение"
        if ($target -match ($browsers -join "|") -or $args_ -match "^https?://|--app=") { $kind = "ССЫЛКА НА САЙТ (браузер)" }
        $color = if ($kind -eq "приложение") { "Gray" } else { "Yellow" }
        Write-Host ""
        Write-Host "  $($_.Name)" -ForegroundColor White
        Write-Host "    тип:      $kind" -ForegroundColor $color
        Write-Host "    объект:   $target"
        if ($args_) { Write-Host "    аргументы: $args_" }
        if ($kind -ne "приложение") {
            $url = if ($args_ -match "https?://\S+") { $Matches[0] } else { $args_ }
            Write-Host "    АДРЕС:    $url" -ForegroundColor Yellow
        }
    }

Write-Host ""
Write-Host "=== Ярлыки интернета (.url) — это всегда сайт ===" -ForegroundColor Cyan
Get-ChildItem $places -Filter "$Filter*.url" -Recurse -Depth 1 |
    ForEach-Object {
        $line = Get-Content $_.FullName | Where-Object { $_ -match "^URL=" } | Select-Object -First 1
        Write-Host ""
        Write-Host "  $($_.Name)" -ForegroundColor White
        Write-Host "    $line" -ForegroundColor Yellow
    }

Write-Host ""
Write-Host "Как читать результат:" -ForegroundColor Cyan
Write-Host "  * «приложение» + путь вида C:\Program Files\...\*.exe -> это десктопная программа,"
Write-Host "    с телефона её видно только через удалённый рабочий стол (RDP)."
Write-Host "  * «ССЫЛКА НА САЙТ» + адрес https://... -> это веб-версия. Тот же адрес открывается"
Write-Host "    в браузере телефона, ПК для работы не нужен."
