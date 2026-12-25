# Почтовый агент: просмотр и пересылка с телефона

Задача: посмотреть с телефона, что пришло и что ушло по рабочей почте, найти нужное письмо и переслать его на личный адрес.

Реализовано в `scripts/mail_agent.py`. Канал управления — **свой веб-интерфейс** (см. `docs/no-telegram-phone-access.md`); Telegram-бот остался опцией, но он вам не нужен.

| Режим | Команда | Что это |
|---|---|---|
| Консоль | `--scan` | быстро глянуть последние входящие/исходящие на ПК |
| **Веб (PWA)** | `--web` | чат-агент + просмотрщик, работает с телефона через VPN |
| Telegram | `--bot` | опционально, если понадобится |

## Как это устроено

```
Телефон (браузер / иконка на главном экране)
      │  /find счёт ромашка          (HTTPS через Tailscale)
      ▼
mail_agent.py  ──IMAP readonly──►  рабочий ящик (INBOX + Отправленные)
      │  /send INBOX:101 → код
      │  /confirm 4F2A9C
      └──SMTP──►  ваш личный ящик (с вложениями)
```

Решения, которые приняты осознанно:

- **IMAP только на чтение** (`select(readonly=True)`, `BODY.PEEK[]`) — агент физически не может удалить письмо или снять флаг «непрочитано».
- **Пересылка в два шага**: `/send` → код → `/confirm`. Код живёт 10 минут, одноразовый.
- **Белый список адресов**: пересылать можно только на один заранее заданный адрес. Подмена получателя не проходит (есть тест).
- **Токен доступа** на веб-интерфейсе: без него — 401 и запись в аудит.
- **Аудит**: каждое действие в `logs/mail_agent_audit.jsonl`, команда `/log` показывает историю.

## Команды (одинаковы в вебе и в боте)

```
/in [n]          последние входящие
/out [n]         последние исходящие
/find <текст>    поиск по теме, отправителю, получателю и телу
/show INBOX:101  письмо целиком
/send INBOX:101  подготовить пересылку на личную почту
/confirm 4F2A9C  подтвердить
/status          подключение, папки, разрешённые адреса
/log             последние действия
```

Вложения пересылаются вместе с письмом (лимит 20 МБ).

---

> **Самый быстрый путь:** скачать `MailAgent.exe` (см. `docs/desktop-app.md`) и заполнить
> настройки в окне — без Python, PowerShell и команд. Всё, что ниже, нужно для случая
> «хочу понимать, что происходит» и для веб/телефонного доступа.

# Шаг -1: файлы должны быть на ПК

Скрипты живут в этом репозитории, а не в `C:\Users\<вы>`. Ошибка
`can't open file 'scripts\imap_probe.py'` означает именно это — файла нет на диске.

```powershell
git clone -b arena/866e8201-myagent https://github.com/dvp1217/Myagent.git C:\agent
cd C:\agent
python scripts\imap_probe.py --email ivanov@company.ru
```

Нет git — скачайте ZIP: страница репозитория → выбор ветки → `Code` → `Download ZIP` → распаковать в `C:\agent`.
Устанавливать зависимости для диагностики не нужно: `imap_probe.py` использует только стандартную библиотеку.

Если ставить Python не хочется, та же проверка есть на PowerShell:

```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\diagnose-mail.ps1 -Email ivanov@company.ru
```

А совсем без файлов работают три команды, которые всегда под рукой:

```powershell
nslookup -type=MX company.ru                 # кто хостит почту
Test-NetConnection imap.company.ru -Port 993 # открыт ли IMAP-порт
# проверка входа (нужен Python):
python -c "import imaplib,getpass;c=imaplib.IMAP4_SSL('imap.company.ru',993);print(c.login('ivanov@company.ru',getpass.getpass('pass: ')));print(c.list())"
```

**Как читать ответ последней команды:**
- `('OK', [...])` и список папок → IMAP работает, можно настраивать агента;
- `AUTHENTICATIONFAILED` → нужен пароль приложения (или IMAP выключен для ящика);
- `LOGINDISABLED` / `PRIVACYREQUIRED` → сервер требует OAuth2, пароль не поможет;
- таймаут/`Connection refused` → порт закрыт, IMAP выключен администратором или доступен только из корпоративной сети.

# Шаг 0 (главный): открыт ли у вас IMAP

Это тот вопрос, от которого зависит всё остальное. Проверяется одной командой:

```powershell
python scripts\imap_probe.py --email ivanov@company.ru
# затем, если порты открыты:
python scripts\imap_probe.py --email ivanov@company.ru --password "пароль-приложения"
```

Скрипт делает три вещи: смотрит MX-запись домена (кто обслуживает почту), проверяет доступность IMAP-портов на кандидатах (`imap.<домен>`, `mail.<домен>`, известные провайдеры) и, если дали пароль, пытается войти и перечислить папки. Ничего не отправляет и не меняет.

Если домен неизвестен (частый случай в корпоративной сети), используйте версию, которая
определяет всё сама — логин, UPN, домен Active Directory, MX, autodiscover и порты:

```powershell
powershell -ExecutionPolicy Bypass -File .\find-mail-domain.ps1
powershell -ExecutionPolicy Bypass -File .\find-mail-domain.ps1 -Email ivanov@company.ru
```

#### Если консоль зависла на `>>` — это не ошибка

Значит при вставке потерялась закрывающая скобка. Нажмите **Ctrl+C** (отменит незакрытый блок)
и пользуйтесь однострочной версией ниже — её вставка не рвётся:

```powershell
$e=Read-Host 'Адрес почты'; $d0=($e -split '@')[-1].ToLower(); $doms=@($d0); $p=$d0.Split('.'); for($i=1;$i -le $p.Count-2;$i++){ $doms+=($p[$i..($p.Count-1)] -join '.') }; $doms+="$env:USERDNSDOMAIN".ToLower(); $doms | Where-Object { $_ } | Select-Object -Unique | ForEach-Object { $d=$_; Write-Host "=== $d ===" -ForegroundColor Cyan; $mx=@(Resolve-DnsName $d -Type MX -ErrorAction SilentlyContinue | Where-Object NameExchange | ForEach-Object{$_.NameExchange.TrimEnd('.')}); if($mx){Write-Host "MX: $($mx -join ', ')" -ForegroundColor Green}else{Write-Host 'MX: нет' -ForegroundColor DarkGray}; (@($mx)+@("mail.$d","imap.$d","smtp.$d","owa.$d")) | Where-Object{$_} | Select-Object -Unique | ForEach-Object { $h=$_; $o=@(); foreach($port in 993,143,587,465,443){ $c=New-Object Net.Sockets.TcpClient; $k=$false; try{$k=$c.ConnectAsync($h,$port).Wait(1200) -and $c.Connected}catch{}; $c.Close(); if($k){$o+=$port} }; if($o){Write-Host ("  {0,-34} {1}" -f $h,($o -join ',')) -ForegroundColor Yellow} } }
```

Она сама берёт домен из адреса, добавляет родительские домены (`nt.eprog.xxx.ru` → `eprog.xxx.ru` → `xxx.ru`),
домен Windows, затем проверяет MX и порты 993/143/587/465/443.

### Многострочный вариант (если вставляете файлом, а не в консоль)

Откройте PowerShell (Пуск → набрать `PowerShell` → Enter) и вставьте блок целиком
(правый клик в окне = вставка), затем Enter:

```powershell
$ErrorActionPreference='SilentlyContinue'
$upn=(whoami /upn 2>$null | Out-String).Trim(); $ad=$env:USERDNSDOMAIN
"UPN: $upn"; "AD-домен: $ad"
$email=Read-Host "Ваш рабочий адрес почты"
$dom=($email -split '@')[-1]; "Проверяем домен: $dom"
foreach($d in @($dom,$ad) | ?{$_} | Select-Object -Unique){
  "=== $d ==="
  $mx=@(Resolve-DnsName $d -Type MX -EA SilentlyContinue | ? NameExchange | %{$_.NameExchange.TrimEnd('.')})
  "MX: " + ($mx -join ', ')
  foreach($h in (@($mx)+@("mail.$d","imap.$d","smtp.$d")) | ?{$_} | Select-Object -Unique){
    $open=@()
    foreach($p in 993,143,587,465,443){
      $c=New-Object Net.Sockets.TcpClient; $ok=$false
      try{$ok=$c.ConnectAsync($h,$p).Wait(1500) -and $c.Connected}catch{$ok=$false}
      $c.Close(); if($ok){$open+=$p}
    }
    if($open){"  {0,-30} открыто: {1}" -f $h,($open -join ',')}
  }
}
```

То же самое одним файлом (проще копировать из чата нельзя — но зато есть история и подсказки):

**https://github.com/dvp1217/Myagent/releases/download/tools-latest/quick-check-mail.ps1**

```powershell
# скачать и запустить
iwr https://github.com/dvp1217/Myagent/releases/download/tools-latest/quick-check-mail.ps1 -OutFile "$env:TEMP\check.ps1"
powershell -ExecutionPolicy Bypass -File "$env:TEMP\check.ps1"
```

Полная версия (SRV-записи autodiscover, сервер из вашей сети, вердикт):
**https://github.com/dvp1217/Myagent/releases/download/tools-latest/find-mail-domain.ps1**

## Как понять, кто хостит вашу почту

Три независимых способа, любой даёт ответ:

1. **MX-запись** (скрипт делает это сам). Домен берите из своего адреса — часть после `@`:
   ```powershell
   nslookup -type=MX ваш-домен.ru
   ```
   Если в ответе только `primary name server` / `responsible mail addr` и нет строк
   `mail exchanger =`, значит MX-записей нет: либо домен не почтовый (например, внутренний
   Active Directory домен вида `eprog.company.ru`), либо почта ходит через другой домен.
   Тогда смотрите домен после `@` в рабочем адресе и MX именно для него.
   - `*.mail.protection.outlook.com` → Microsoft 365 / Exchange Online;
   - `mx.yandex.net` → Яндекс 360;
   - `*.mail.ru` → Mail.ru / VK WorkMail;
   - `aspmx.l.google.com` → Google Workspace;
   - `mail.company.ru` (ваш домен) → Exchange on-premise или свой сервер.

2. **Заголовки любого письма.** В Outlook: открыть письмо → Файл → Свойства → «Заголовки Интернета». В веб-клиенте: «Показать оригинал» / «Свойства письма». Смотрите строки `Received:` и `X-MS-Exchange-*` (Exchange), `X-Yandex-*` (Яндекс).

3. **Внутренний сервер из вашей сети.** Если ПК в домене, имя контроллера/DNS подсказывает,
   где живёт почта: `Resolve-DnsName -Type A sr-nt-001.eprog.company.ru`, затем
   `Test-NetConnection sr-nt-001.eprog.company.ru -Port 993` и `-Port 443`.
   Открытый 993 на внутреннем сервере = IMAP on-premise, но работает только из корпоративной сети.

4. **Адрес веб-почты**, которым вы пользуетесь: `outlook.office.com` → M365, `mail.yandex.ru` → Яндекс, `e.mail.ru` → Mail.ru, `mail.company.ru/owa` → Exchange on-premise.

Полезная проверка для M365: `nslookup -type=CNAME autodiscover.company.ru` → если ведёт на `autodiscover.outlook.com`, это точно Exchange Online.

## Как читать результат

| Итог скрипта | Что это значит | Что делать |
|---|---|---|
| `IMAP работает, вход выполнен` | всё открыто, папки видны | печатайте `IMAP_HOST`/`IMAP_PORT` из отчёта и настраивайте агента |
| `логин отклонён: ... нужен пароль приложения` | IMAP включён, но обычный пароль не годится | включить 2FA и создать пароль приложения (Mail.ru/Яндекс/Gmail) |
| `сервер требует OAuth2 / современную аутентификацию` | basic auth выключен — типично для M365 | пароль не поможет: либо OAuth2 (регистрация приложения в Azure AD), либо Outlook-адаптер |
| `порт закрыт` на всех кандидатах | IMAP выключен администратором или доступен только из корпоративной сети | см. ниже «Если IMAP закрыт» |

## Если IMAP закрыт

По возрастанию усилий:

1. **Спросить ИТ.** Формулировка: «нужен IMAP/SMTP-доступ для почтового клиента на моём рабочем ПК». Иногда включают точечно.
2. **Проверить из корпоративной сети.** Если вы дома, а сервер `mail.company.ru` — внутренний, IMAP может работать только в офисе/VPN. Прогоните скрипт ещё раз, подключившись к рабочему VPN.
3. **Правила авто-пересылки на стороне сервера.** В Mail.ru/Яндексе/Google Workspace это фильтры: «всё от бухгалтерии → на личный адрес». Не «по запросу с телефона», но 80% рутины закрывает без ПК.
4. **Адаптер через Outlook COM** (`pywin32`): читать локальный кэш Outlook и отправлять через сам Outlook. Работает там, где IMAP закрыт, но нужен установленный Outlook и включённый ПК. Скажите — напишу адаптер, интерфейс `MailStore` уже отделён от логики.

⚠️ **Юридический момент.** Пересылка рабочей переписки на личный ящик может нарушать политику ИБ, NDA и (при персональных данных) 152-ФЗ. Это ваша ответственность: уточните у ИБ. Агент специально ограничен — только чтение и пересылка на **один заранее заданный** адрес.

---

# Настройка

## Переменные окружения

```powershell
setx IMAP_HOST "outlook.office365.com"    # из отчёта imap_probe.py
setx IMAP_PORT "993"
setx SMTP_HOST "smtp.office365.com"
setx SMTP_PORT "587"                      # 587 = STARTTLS, 465 = сразу TLS
setx MAIL_USER "ivanov@company.ru"
setx MAIL_PASSWORD "пароль-приложения"
setx MAIL_SENT "Отправленные"             # Sent / Отправленные / Sent Items
setx MAIL_TOKEN "длинная-случайная-строка"
setx ALLOWED_FORWARD_TO "ivanov.personal@mail.ru"
setx MAIL_MODE "imap"
```

`MAIL_TOKEN` сгенерируйте так: `python -c "import secrets;print(secrets.token_urlsafe(24))"`.

## Запуск по шагам

```powershell
# 1. логика без почты и без сети
$env:MAIL_MODE="demo"
python scripts\mail_agent.py --scan
python scripts\mail_agent.py --demo-command "/find договор"

# 2. реальный ящик, только чтение
python scripts\mail_agent.py --scan

# 3. веб-интерфейс (основной режим)
python scripts\mail_agent.py --web
```

Дальше — доступ с телефона и установка «приложения» на главный экран: `docs/no-telegram-phone-access.md`.

## Автозапуск

```powershell
$action  = New-ScheduledTaskAction -Execute "cmd.exe" `
  -Argument "/c C:\agent\venv\Scripts\pythonw.exe C:\agent\scripts\mail_agent.py --web >> C:\agent\logs\mail_agent.log 2>&1"
$trigger = New-ScheduledTaskTrigger -AtLogOn
Register-ScheduledTask -TaskName "mail-agent-web" -Action $action -Trigger $trigger -RunLevel Limited
```

В Планировщике: «Не запускать новый экземпляр, если задача уже выполняется».

## Провайдеры: шпаргалка

| Провайдер | IMAP | SMTP | Что включить |
|---|---|---|---|
| Mail.ru / VK WorkMail | `imap.mail.ru:993` | `smtp.mail.ru:465` | «Пароль для внешнего приложения» |
| Яндекс 360 | `imap.yandex.ru:993` | `smtp.yandex.ru:465` | IMAP в настройках + пароль приложений (2FA) |
| Gmail / Workspace | `imap.gmail.com:993` | `smtp.gmail.com:465` | 2FA + App password |
| Microsoft 365 | `outlook.office365.com:993` | `smtp.office365.com:587` | чаще всего закрыто; нужен OAuth2 или разрешение ИТ |
| Exchange on-premise | `mail.company.ru:993` | `mail.company.ru:587` | спросить ИТ; часто только внутри сети |

## Тесты

`python tests\test_mail_agent.py` — 13 проверок на демо-ящике, фейковых SMTP и HTTP:

```
ok test_authorization · test_forward_two_step · test_forward_refuses_foreign_address
ok test_forward_keeps_attachments · test_code_expires · test_list_and_search
ok test_web_requires_token · test_web_command_flow · test_viewer_http
ok test_status_and_log · test_no_forward_config_blocks_everything
ok test_forward_builder_preserves_content · test_unknown_command
```

`python tests\test_imap_probe.py` — 7 проверок диагностики на фейковом IMAP-сервере (успешный вход, неверный пароль, сервер только с OAuth, закрытый порт, отчёт).

## Чего пока нет

| Нет | Почему / что дальше |
|---|---|
| Массовая пересылка нескольких писем | сознательно: одна команда — одно письмо |
| Пересылка без подтверждения | сознательно: два шага |
| Поиск по всему ящику за все годы | ищем в последних 200 письмах папки (`RECENT_SCAN`), чтобы не ждать минутами |
| Понимание фраз «перешли письма про договор за ноябрь» | следующий шаг: локальная модель переводит фразу в критерии `from/subject/since`. Ollama у вас есть |
| Push-уведомления о новых письмах | ntfy + режим `--watch`, ~20 строк поверх существующего кода |
| Адаптер Outlook COM | нужен, только если IMAP закрыт и ИТ не помогает |
