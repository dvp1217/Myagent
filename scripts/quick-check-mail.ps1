# quick-check-mail.ps1 — минимальная проверка одним файлом:
# домен почты, MX-записи и открытые почтовые порты на кандидатах.
#
# Запуск:  powershell -ExecutionPolicy Bypass -File .\quick-check-mail.ps1
# Файл целиком можно вставить в PowerShell и нажать Enter — результат тот же.

param([string]$Email = "")

$ErrorActionPreference = "SilentlyContinue"

$upn = (& whoami /upn 2>$null | Out-String).Trim()
$ad = $env:USERDNSDOMAIN
Write-Host "UPN:        $(if ($upn) { $upn } else { 'нет (ПК не в домене)' })"
Write-Host "AD-домен:   $(if ($ad) { $ad } else { 'нет' })"

if (-not $Email) {
    if ($upn -match "@") { $Email = $upn }
    else { $Email = Read-Host "Ваш рабочий адрес почты (например ivanov@company.ru)" }
}
$domain = ($Email -split "@")[-1]
Write-Host "Домен почты: $domain"

$domainsToCheck = @($domain, $ad) | Where-Object { $_ } | Select-Object -Unique
foreach ($d in $domainsToCheck) {
    Write-Host ""
    Write-Host "=== $d ===" -ForegroundColor Cyan

    $mx = @(Resolve-DnsName -Name $d -Type MX -ErrorAction SilentlyContinue |
            Where-Object { $_.NameExchange } |
            ForEach-Object { $_.NameExchange.TrimEnd(".") })
    if ($mx.Count -gt 0) {
        Write-Host "MX: $($mx -join ', ')" -ForegroundColor Green
        if ($mx -match "outlook|protection") { Write-Host "  -> Microsoft 365 / Exchange Online" }
        if ($mx -match "yandex") { Write-Host "  -> Яндекс 360" }
        if ($mx -match "mail\.ru|vk") { Write-Host "  -> Mail.ru / VK WorkMail" }
    } else {
        Write-Host "MX: нет записей (для внутреннего AD-домена это нормально)" -ForegroundColor DarkGray
    }

    $hosts = @($mx) + @("mail.$d", "imap.$d", "smtp.$d", "owa.$d") |
             Where-Object { $_ } | Select-Object -Unique

    foreach ($h in $hosts) {
        $open = @()
        foreach ($p in 993, 143, 443, 587, 465) {
            $client = New-Object System.Net.Sockets.TcpClient
            $connected = $false
            try {
                $connected = $client.ConnectAsync($h, $p).Wait(1500) -and $client.Connected
            } catch { $connected = $false }
            $client.Close()
            if ($connected) { $open += $p }
        }
        if ($open.Count -gt 0) {
            Write-Host ("  {0,-34} открыто: {1}" -f $h, ($open -join ", ")) -ForegroundColor Yellow
        }
    }
}

Write-Host ""
Write-Host "Готово. Пришлите этот вывод целиком — секретной информации тут нет." -ForegroundColor Cyan
