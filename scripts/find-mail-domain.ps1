# find-mail-domain.ps1 — сам находит, кто обслуживает вашу почту и что открыто.
#
# Особенность: ничего не надо подставлять вручную. Скрипт берёт ваш логин,
# UPN и домен Active Directory, спрашивает адрес почты, если не смог угадать,
# и проверяет ВСЕ разумные кандидаты: MX, autodiscover (SRV и CNAME), сами
# почтовые хосты из MX, а также imap./mail./smtp./owa. + порты 993/143/587/465/443.
#
# Запуск:
#   powershell -ExecutionPolicy Bypass -File .\find-mail-domain.ps1
#   powershell -ExecutionPolicy Bypass -File .\find-mail-domain.ps1 -Email ivanov@company.ru

param(
    [string]$Email = "",
    [int]$TimeoutMs = 2500
)

$ErrorActionPreference = "SilentlyContinue"

function Test-Tcp {
    param([string]$HostName, [int]$Port, [int]$Timeout = 2500)
    $client = New-Object System.Net.Sockets.TcpClient
    try {
        $task = $client.ConnectAsync($HostName, $Port)
        if (-not $task.Wait($Timeout)) { return $false }
        return $client.Connected
    } catch {
        return $false
    } finally {
        $client.Close()
    }
}

function Get-MxTargets {
    param([string]$Domain)
    $names = @()
    try {
        $names = (Resolve-DnsName -Name $Domain -Type MX -ErrorAction Stop |
                  Where-Object { $_.NameExchange } |
                  Sort-Object Preference |
                  Select-Object -ExpandProperty NameExchange)
    } catch { }
    return @($names | ForEach-Object { $_.TrimEnd('.') })
}

# ------------------------------------------------------------------ кто я
Write-Host "===== 1. Кто вы и в каком домене =====" -ForegroundColor Cyan
$upn = ""
try { $upn = (& whoami /upn 2>$null | Out-String).Trim() } catch { }
$adDomain = $env:USERDNSDOMAIN
$dnsServers = @()
try {
    $dnsServers = (Get-DnsClientServerAddress -AddressFamily IPv4 |
                   Where-Object { $_.ServerAddresses } |
                   Select-Object -ExpandProperty ServerAddresses -Unique)
} catch { }

Write-Host "  Пользователь : $env:USERDOMAIN\$env:USERNAME"
Write-Host "  UPN          : $(if ($upn) { $upn } else { 'нет (ПК не в домене)' })"
Write-Host "  AD-домен     : $(if ($adDomain) { $adDomain } else { 'нет' })"
Write-Host "  DNS-серверы  : $($dnsServers -join ', ')"

if (-not $Email) {
    if ($upn -match "@") {
        $Email = $upn
        Write-Host "  Адрес почты взят из UPN: $Email"
    } else {
        $Email = Read-Host "  Введите ваш рабочий адрес почты (например ivanov@company.ru)"
    }
}
$domain = ($Email -split "@")[-1].ToLower()
Write-Host "  Проверяем домен: $domain" -ForegroundColor Yellow
Write-Host ""

# ------------------------------------------------------- кандидаты в домены
$domains = New-Object System.Collections.Generic.List[string]
$domains.Add($domain)
$labels = $domain.Split('.')
for ($i = 1; $i -lt $labels.Count - 1; $i++) {
    $domains.Add(($labels[$i..($labels.Count - 1)] -join '.'))   # eprog.x.ru -> x.ru
}
if ($adDomain -and $adDomain -ne "" -and -not $domains.Contains($adDomain.ToLower())) {
    $domains.Add($adDomain.ToLower())
}
$domains = $domains | Select-Object -Unique

Write-Host "===== 2. Почтовые записи DNS =====" -ForegroundColor Cyan
$allMx = @()
foreach ($d in $domains) {
    $mx = Get-MxTargets -Domain $d
    $srv = @()
    try {
        $srv = (Resolve-DnsName -Name "_autodiscover._tcp.$d" -Type SRV -ErrorAction Stop |
                Where-Object { $_.NameTarget } |
                ForEach-Object { "$($_.NameTarget.TrimEnd('.')):$($_.Port)" })
    } catch { }
    $cname = ""
    try {
        $cname = (Resolve-DnsName -Name "autodiscover.$d" -Type CNAME -ErrorAction Stop |
                  Select-Object -First 1 -ExpandProperty NameHost)
    } catch { }

    Write-Host "  $d"
    if ($mx.Count -gt 0) {
        Write-Host "    MX:          $($mx -join ', ')" -ForegroundColor Green
        $allMx += $mx
    } else {
        Write-Host "    MX:          нет записей" -ForegroundColor DarkGray
    }
    if ($srv.Count -gt 0) { Write-Host "    autodiscover SRV: $($srv -join ', ')" }
    if ($cname) { Write-Host "    autodiscover CNAME: $cname" }
}

# провайдер по MX
$provider = "неизвестно"
if ($allMx -match "outlook|protection") { $provider = "Microsoft 365 / Exchange Online" }
elseif ($allMx -match "yandex") { $provider = "Яндекс 360" }
elseif ($allMx -match "mail\.ru|vk") { $provider = "Mail.ru / VK WorkMail" }
elseif ($allMx -match "google|aspmx") { $provider = "Google Workspace" }
elseif ($allMx.Count -gt 0) { $provider = "собственный / корпоративный сервер" }
Write-Host ""
Write-Host "  Поставщик почты: $provider" -ForegroundColor Yellow

# ------------------------------------------------------------- кандидаты хостов
$hosts = New-Object System.Collections.Generic.List[string]
foreach ($m in $allMx) { $hosts.Add($m) }                       # сам почтовый сервер
foreach ($d in $domains) {
    $hosts.Add("mail.$d")
    $hosts.Add("imap.$d")
    $hosts.Add("smtp.$d")
    $hosts.Add("owa.$d")
    $hosts.Add("exchange.$d")
}
try {
    $hosts.Add("sr-nt-001.$adDomain".ToLower())                 # сервер из вашей сети
} catch { }
$hosts = $hosts | Select-Object -Unique | Where-Object { $_ -and $_ -match "\." }

Write-Host ""
Write-Host "===== 3. Доступность портов (это самое важное) =====" -ForegroundColor Cyan
Write-Host "  хост                                993   143   443   587   465"
$imapCandidate = ""
$smtpCandidate = ""
foreach ($h in $hosts) {
    $p993 = Test-Tcp -HostName $h -Port 993 -Timeout $TimeoutMs
    $p143 = Test-Tcp -HostName $h -Port 143 -Timeout $TimeoutMs
    $p443 = Test-Tcp -HostName $h -Port 443 -Timeout $TimeoutMs
    $p587 = Test-Tcp -HostName $h -Port 587 -Timeout $TimeoutMs
    $p465 = Test-Tcp -HostName $h -Port 465 -Timeout $TimeoutMs
    if (-not ($p993 -or $p143 -or $p443 -or $p587 -or $p465)) { continue }   # не засоряем вывод

    $mark = if ($p993 -or $p143) { "Green" } else { "Yellow" }
    Write-Host ("  {0,-36} {1,-5} {2,-5} {3,-5} {4,-5} {5,-5}" -f `
        $h, $p993, $p143, $p443, $p587, $p465) -ForegroundColor $mark
    if (-not $imapCandidate -and ($p993 -or $p143)) { $imapCandidate = $h }
    if (-not $smtpCandidate -and ($p587 -or $p465)) { $smtpCandidate = $h }
}

# ------------------------------------------------------------------- вердикт
Write-Host ""
Write-Host "===== 4. Что с этим делать =====" -ForegroundColor Cyan
if ($imapCandidate) {
    Write-Host "  IMAP найден: $imapCandidate" -ForegroundColor Green
    Write-Host "    setx IMAP_HOST `"$imapCandidate`""
    Write-Host "    setx IMAP_PORT `"993`""
    if ($smtpCandidate) {
        Write-Host "    setx SMTP_HOST `"$smtpCandidate`""
        Write-Host "    setx SMTP_PORT `"587`"     # если 587 закрыт, а 465 открыт — 465"
    }
    Write-Host ""
    Write-Host "  Теперь проверьте вход (нужен пароль приложения, не обычный пароль):"
    Write-Host "    python scripts\imap_probe.py --email $Email --host $imapCandidate"
} elseif ($allMx -match "outlook|protection") {
    Write-Host "  Это Microsoft 365. IMAP-порты закрыты — так и задумано администратором." -ForegroundColor Yellow
    Write-Host "  Варианты: 1) попросить ИТ включить IMAP/SMTP для ящика;"
    Write-Host "            2) OAuth2 (регистрация приложения в Azure AD) — нужен ИТ;"
    Write-Host "            3) адаптер через Outlook COM: работает без IMAP, но нужен Outlook на ПК."
} else {
    Write-Host "  Ни один IMAP/SMTP-порт не открыт ни на одном кандидате." -ForegroundColor Yellow
    Write-Host "  Что проверить:"
    Write-Host "   - вы в корпоративной сети или подключены по рабочему VPN?"
    Write-Host "   - спросите ИТ: «какой у нас IMAP/SMTP-сервер и включён ли IMAP для ящика?»"
    Write-Host "   - если почта только в Outlook/веб — нужен адаптер через Outlook COM."
}
Write-Host ""
Write-Host "Подсказка: строку «Пользователь/UPN/AD-домен» и таблицу портов можно смело"
Write-Host "прислать мне — там нет ничего секретного."
