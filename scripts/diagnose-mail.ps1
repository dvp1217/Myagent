# diagnose-mail.ps1 — проверка почтового домена без Python и без сторонних модулей.
#
# Что делает:
#   1. показывает MX-записи домена (кто обслуживает почту: M365, Яндекс, Mail.ru, свой сервер);
#   2. проверяет доступность IMAP-портов 993/143 на кандидатах imap.<домен>, mail.<домен>;
#   3. печатает готовую команду для проверки входа.
#
# Запуск (PowerShell, ничего устанавливать не нужно):
#   powershell -ExecutionPolicy Bypass -File .\diagnose-mail.ps1 -Email ivanov@company.ru

param(
    [Parameter(Mandatory = $true)][string]$Email,
    [string]$Host_ = "",          # Host — зарезервировано автоматической переменной
    [int]$Timeout = 4000
)

$ErrorActionPreference = "Continue"
$domain = ($Email -split "@")[-1].ToLower()

function Test-Port {
    param([string]$ComputerName, [int]$Port, [int]$TimeoutMs = 4000)
    $client = New-Object System.Net.Sockets.TcpClient
    try {
        $task = $client.ConnectAsync($ComputerName, $Port)
        if (-not $task.Wait($TimeoutMs)) { return $false }
        return $client.Connected
    } catch {
        return $false
    } finally {
        $client.Close()
    }
}

Write-Host "=== 1. Кто обслуживает домен $domain ===" -ForegroundColor Cyan
$mx = @()
try {
    $mx = (Resolve-DnsName -Name $domain -Type MX -ErrorAction Stop |
           Where-Object { $_.NameExchange } | Sort-Object Preference |
           Select-Object -ExpandProperty NameExchange)
} catch {
    Write-Host "  Resolve-DnsName не сработал, пробуем nslookup..." -ForegroundColor DarkGray
    $out = & nslookup -type=MX $domain 2>&1 | Out-String
    $mx = [regex]::Matches($out, 'mail exchanger = \d+\s+(\S+)') |
          ForEach-Object { $_.Groups[1].Value.TrimEnd('.') }
}

$provider = "неизвестно (возможно, свой сервер)"
if ($mx.Count -eq 0) {
    Write-Host "  MX-записи не найдены. Домен внутренний? Тогда проверяйте из корпоративной сети." -ForegroundColor Yellow
} else {
    foreach ($m in $mx) {
        $hint = ""
        if ($m -match "outlook|protection")  { $hint = "  <- Microsoft 365 / Exchange Online"; $provider = "Microsoft 365" }
        elseif ($m -match "yandex")          { $hint = "  <- Яндекс 360"; $provider = "Яндекс 360" }
        elseif ($m -match "mail\.ru|vk")     { $hint = "  <- Mail.ru / VK WorkMail"; $provider = "Mail.ru" }
        elseif ($m -match "google|aspmx")    { $hint = "  <- Google Workspace"; $provider = "Google" }
        else                                 { $hint = "  <- собственный/корпоративный сервер"; $provider = "свой сервер" }
        Write-Host "  $m$hint"
    }
}

Write-Host ""
Write-Host "=== 2. Открыт ли IMAP ===" -ForegroundColor Cyan
$candidates = @()
if ($Host_) { $candidates += $Host_ }
$candidates += "imap.$domain"
$candidates += "mail.$domain"
switch -Regex ($domain) {
    "^yandex\."          { $candidates += "imap.yandex.ru" }
    "^ya\.ru$"           { $candidates += "imap.yandex.ru" }
    "^(mail|inbox|list|bk|internet)\.ru$" { $candidates += "imap.mail.ru" }
    "^gmail\.com$"       { $candidates += "imap.gmail.com" }
    "^(outlook|hotmail|live)\.com$" { $candidates += "outlook.office365.com" }
}
$candidates = $candidates | Select-Object -Unique

$open = @()
foreach ($h in $candidates) {
    $p993 = Test-Port -ComputerName $h -Port 993 -TimeoutMs $Timeout
    $p143 = Test-Port -ComputerName $h -Port 143 -TimeoutMs $Timeout
    $state = if ($p993 -or $p143) { "открыт" } else { "закрыт/недоступен" }
    $color = if ($p993 -or $p143) { "Green" } else { "DarkGray" }
    Write-Host ("  {0,-28} 993:{1,-5} 143:{2,-5} {3}" -f $h, $p993, $p143, $state) -ForegroundColor $color
    if ($p993 -or $p143) { $open += $h }
}

Write-Host ""
Write-Host "=== 3. Итог ===" -ForegroundColor Cyan
Write-Host "  Провайдер: $provider"

$python = Get-Command python -ErrorAction SilentlyContinue
if ($open.Count -eq 0) {
    Write-Host "  IMAP-порты закрыты. Вероятные причины:" -ForegroundColor Yellow
    Write-Host "   - IMAP выключен администратором (типично для корпоративного Exchange/M365);"
    Write-Host "   - сервер доступен только из корпоративной сети: проверьте с рабочего VPN;"
    Write-Host "   - другое имя сервера: спросите ИТ «какой IMAP-сервер у нашей почты»."
} else {
    Write-Host "  IMAP-порт открыт на: $($open -join ', ')" -ForegroundColor Green
    Write-Host "  Осталось проверить вход (пароль приложения, не обычный пароль):"
    if ($python) {
        Write-Host ""
        Write-Host ('  python -c "import imaplib,getpass;c=imaplib.IMAP4_SSL(''' + $open[0] + ''',993);print(c.login(''' + $Email + ''', getpass.getpass(''pass: '')));print(c.list())"') -ForegroundColor White
        Write-Host ""
        Write-Host "  Если увидите 'OK' и список папок — IMAP работает, можно настраивать агента."
        Write-Host "  Если 'AUTHENTICATIONFAILED' — нужен пароль приложения."
        Write-Host "  Если 'LOGINDISABLED/PRIVACYREQUIRED' — сервер требует OAuth2, пароль не поможет."
    } else {
        Write-Host "  Python не найден. Поставьте его (winget install Python.Python.3.12),"
        Write-Host "  либо попросите ИТ проверить IMAP/SMTP-доступ для почтового клиента."
    }
}
Write-Host ""
Write-Host "Полная диагностика (с перебором папок и разбором ошибок):"
Write-Host "  python scripts\imap_probe.py --email $Email"
