# Local Proxy API — multi-modem edition

Локальный HTTP/HTTPS- и SOCKS5-прокси (TCP CONNECT + UDP ASSOCIATE) и API
управления для нескольких USB-модемов Huawei HiLink на одной Windows-машине
(по умолчанию — 20 модемов, порты 8080–8099).

Каждый модем живёт в своей LAN-подсети, поэтому админки не конфликтуют, а
исходящие соединения каждого прокси-порта привязываются к IP-интерфейсу
соответствующего модема.

## Схема по умолчанию (`modems.json`)

| Модем | Админка (modem_ip) | IP ПК (source_ip) | Порт прокси |
|-------|--------------------|-------------------|-------------|
| m01   | 192.168.9.1        | 192.168.9.100     | 8080        |
| m02   | 192.168.10.1       | 192.168.10.100    | 8081        |
| m03   | 192.168.11.1       | 192.168.11.100    | 8082        |
| ...   | ...                | ...               | ...         |
| m20   | 192.168.28.1       | 192.168.28.100    | 8099        |

Общая формула: `mN` → `192.168.(8+N).1`, порт `8079+N` (m01…m20 → шлюзы
`192.168.9.1`…`192.168.28.1`, порты `8080`…`8099`). В каждой записи есть
поле `number` — номер модема (`9`…`28`), совпадающий с третьим октетом
подсети `modem_ip` (m01 → `192.168.9.1` → `number: 9`, m20 → `192.168.28.1`
→ `number: 28`); поле отображается в API (`/modems`), `diagnose.py`,
`events.jsonl` и `list_proxies.py`. В шаблоне `modems.example.json` поля
`expected_imei` пустые — IMEI заполняются автоматически через
`provision_modem.py`.

`source_ip` в конфиге можно не указывать: он определяется автоматически как
IPv4-адрес ПК в `/24` подсети `modem_ip`. Если адаптер модема отключён,
прокси вернёт `502 Bad Gateway`.

Настройки в секции `settings`:

- `api_host`, `api_port` — адрес/порт Flask API (в примере `0.0.0.0:5000`, чтобы API смены IP был доступен извне; для локального использования можно `127.0.0.1`);
- `api_key` — ключ доступа к API для внешних запросов (обязателен для не-loopback клиентов);
- `api_require_key` / `api_allow_local_without_key` — требовать ключ для внешних запросов и разрешать локальные (с `127.0.0.1`) без ключа;
- `proxy_bind_host` — на каком адресе слушать прокси-порты (`0.0.0.0` или IP LAN);
- `proxy_auth_required` — требовать логин/пароль для каждого прокси-порта (по умолчанию `true`);
- `public_ip` — внешний белый IP машины (например, `YOUR_PUBLIC_IP`; подставьте свой — используется `list_proxies.py` и для SOCKS5 UDP ASSOCIATE);
- `status_timeout`, `http_timeout` — таймауты обращений к админке модема;
- `proxy_connect_timeout`, `proxy_idle_timeout`, `http_read_timeout`;
- `switch_wait_3g_seconds`, `switch_wait_auto_seconds`, `switch_poll_interval` —
  тайминги переключения сети.

## Файлы

- `modems.json` — рабочий реестр модемов и настроек (создаётся из `modems.example.json`, не коммитится — содержит пароли и `api_key`).
- `modems.example.json` — шаблон конфигурации с заглушками.
- `modem_common.py` — загрузка/валидация конфига, определение `source_ip`.
- `hilink.py` — клиент HiLink API (токен, статус сети, режим сети, DHCP).
- `proxy_server.py` — мультипорт-прокси: HTTP (включая CONNECT) и SOCKS5 (CONNECT + UDP ASSOCIATE) на одних и тех же портах, с авторизацией.
- `api_server.py` — Flask API управления модемами.
- `provision_modem.py` — смена LAN-подсети одного модема и запись IMEI в конфиг.
- `discover_modems.py` — поиск модемов на всех локальных подсетях (`192.168.X.1`).
- `diagnose.py` — диагностика всех модемов и прокси-портов.
- `list_proxies.py` — список прокси-URL с логинами/паролями (внешний или локальный IP).
- `modem_map.py` — таблица соответствия «номер наклейки ↔ id ↔ IP ↔ порт ↔ IMEI».
- `export_proxy_files.py` — генерация единого `switch_links.txt` (SWITCH/HTTP/SOCKS5 по номеру наклейки).
- `switch_network.ps1` / `switch_network.bat` — переключение сети и проверка IP.
- `start_pm2.bat`, `ecosystem.config.js` — запуск/перезапуск сервисов через PM2.
- `install_prereqs.ps1` — установка Python 3.12, Node.js LTS, Flask/requests, PM2.

## Развёртывание на чистой машине (кратко)

Предполагается, что проект скопирован в `D:\proxy`.

0. Создать рабочий конфиг из шаблона и заполнить его:

   ```powershell
   Copy-Item modems.example.json modems.json
   ```

   В `modems.json` замените пароли прокси (`username`/`password`), укажите
   `settings.public_ip` (ваш белый IP), при необходимости `expected_imei`.
   Для внешнего API задайте случайный `settings.api_key`, например:

   ```powershell
   python -c "import secrets,string; print(''.join(secrets.choice(string.ascii_letters+string.digits) for _ in range(40)))"
   ```

1. Открыть PowerShell **от администратора** и выполнить:

   ```powershell
   powershell -ExecutionPolicy Bypass -File D:\proxy\install_prereqs.ps1
   ```

   Скрипт поставит Python 3.12.10 (в `C:\Program Files\Python312`, с добавлением
   в PATH), пакеты `flask`, `requests`, Node.js LTS и глобально `pm2`.

2. Открыть **новое** окно PowerShell и проверить:

   ```powershell
   cd D:\proxy
   python --version
   pip --version
   pm2.cmd -v
   ```

3. Подключить первый модем (по умолчанию он на `192.168.8.1`) и запустить
   диагностику:

   ```powershell
   python diagnose.py
   ```

4. Запустить сервисы:

   ```powershell
   .\start_pm2.bat
   ```

   Проверить API: `http://127.0.0.1:5000/modems`.

### Автозапуск PM2 после перезагрузки

После того как сервисы запущены и сделаны `pm2 save`, создать задачу
планировщика (в PowerShell от администратора). `pm2` должен быть доступен в PATH
пользователя (после установки Node.js откройте новое окно PowerShell):

```powershell
schtasks /Create /TN "PM2Resurrect" /SC ONLOGON /RL HIGHEST /F /TR 'cmd /c cd /d D:\proxy && pm2 resurrect'
```

Проверить задачу без перезагрузки можно так: `schtasks /Run /TN "PM2Resurrect"`.

Проверить после перезагрузки: `pm2.cmd list` — оба процесса (`modem-api`,
`modem-proxy`) должны быть `online`.

## Если модемы уже настроены на другие подсети

Некоторые USB-свистки могут уже иметь нестандартные LAN-адреса (например,
`192.168.22.1`, `192.168.23.1`). Найти всё, что реально подключено и отвечает на
админки, можно командой:

```powershell
python discover_modems.py
```

Она проходит по локальным IPv4-адресам ПК, проверяет соответствующий шлюз
`192.168.X.1` как HiLink-админку и печатает модель, IMEI, тип сети и показывает,
сопоставлен ли этот шлюз с каким-либо `id` из `modems.json`. После этого при
необходимости поправьте `modem_ip` (и при желании `proxy_port`) в `modems.json`
или переведите модем на плановую подсеть через `provision_modem.py`. Если
менять `modem_ip` в конфиге для уже настроенного модема — порт прокси можно
оставить прежним, `source_ip` определится сам.

## Подготовка модемов (по одному!)

Новый модем подключается к ПК **отдельно** (остальные лучше отключить) и
обычно имеет заводской адрес `192.168.8.1`. Скрипт `provision_modem.py`
настраивает ему LAN-подсеть из `modems.json` (например, для `m12` это
`192.168.20.1`) и записывает IMEI в `expected_imei`:

```powershell
python provision_modem.py --id m12
```

Если модем уже настроен на свой шлюз и отвечает на `192.168.20.1`, выполните
проверку и запись IMEI:

```powershell
python provision_modem.py --id m12 --from-ip 192.168.20.1
```

Если по новому адресу таймаут: передёрните USB-модем (чтобы Windows получил
новый DHCP-адрес) и повторите проверку с `--from-ip` новым адресом. На
некоторых прошивках E3372 API `/api/dhcp/settings` недоступен — тогда смените
LAN IP через веб-интерфейс/ bookmark-скрипт и выполните проверку с `--from-ip`.
После настройки подпишите модемы физически (m01…m20).

## Авторизация и доступ из внешней сети

У каждого модема в `modems.json` свои `username` и `password` (в шаблоне
`modems.example.json` стоят заглушки `CHANGE_ME_STRONG_PASSWORD` — замените их
на уникальные сильные пароли). Прокси использует стандартную Basic-авторизацию
HTTP-прокси:

- без заголовка `Proxy-Authorization` или с неверным паролем возвращается
  `407 Proxy Authentication Required` с `Proxy-Authenticate: Basic realm="modem-proxy-<id>"`;
- логин/пароль одного модема не подходит к порту другого;
- для plain HTTP заголовок `Proxy-Authorization` удаляется перед отправкой на
  целевой сайт;
- API не отдаёт пароли прокси; внешние запросы к API требуют `api_key`, локальные с `127.0.0.1` могут работать без ключа.

В качестве логина прокси также принимается номер наклейки (`9`…`28`) с тем же
паролем — старые логины `m01`…`m20` продолжают работать. Например,
`http://9:ПАРОЛЬ@PUBLIC_IP:8080` и `http://m01:ПАРОЛЬ@PUBLIC_IP:8080`
равнозначны.

Клиенты подключаются так (пример с `curl.exe`):

```powershell
curl.exe -x http://m01:PASSWORD@YOUR_PUBLIC_IP:8080 https://api.ipify.org
```

Список всех URL с паролями можно получить локально на машине:

```powershell
python list_proxies.py --urls-only > proxies.txt
python list_proxies.py --local          # через 127.0.0.1
```

Единый файл для клиентов и переключения IP по номеру наклейки:

```powershell
cd D:\proxy
python export_proxy_files.py
```

Создаёт один файл `switch_links.txt` с блоками по каждому включённому модему:

```text
#9
SWITCH: http://PUBLIC_IP:5000/modems/9/switch_network?key=API_KEY
HTTP: http://9:PROXY_PASSWORD@PUBLIC_IP:8080
SOCKS5: socks5://9:PROXY_PASSWORD@PUBLIC_IP:8080
```

В логине прокси используется номер наклейки (`9`); прокси также продолжает
принимать старые логины `m01`…`m20`. Старые файлы `proxies_http*.txt`,
`proxies_socks5*.txt`, `proxies_by_sticker.csv` при запуске скрипта удаляются,
если присутствуют. Файл `switch_links.txt` содержит пароли и API-ключ — не
публикуйте его.

`proxies.txt` с паролями не публикуйте; `modems.json` тоже лучше не выкладывать
в открытый доступ.

### Чтобы прокси были доступны из интернета

Машина сейчас за роутером `192.168.1.1` и имеет LAN-адрес `192.168.1.50`.
Нужно:

1. На роутере `192.168.1.1` сделать проброс на `192.168.1.50` (те же порты):
   - TCP `8080–8099` — HTTP/HTTPS и SOCKS5 TCP;
   - **UDP `8080–8099`** — SOCKS5 UDP ASSOCIATE (если роутер позволяет выбрать
     протокол «TCP+UDP/Both» для правила — включить оба, иначе добавить
     отдельное UDP-правило на диапазон `8080–8099`);
   - TCP `5000` — API смены IP.
   Если белый IP не статический — настроить DDNS или уточнить у провайдера.
2. На машине открыть входящие порты в брандмауэре Windows (PowerShell от
   администратора):

   ```powershell
   New-NetFirewallRule -DisplayName "Modem proxy 8080-8099" -Direction Inbound -Action Allow -Protocol TCP -LocalPort 8080-8099
   New-NetFirewallRule -DisplayName "Modem proxy UDP 8080-8099" -Direction Inbound -Action Allow -Protocol UDP -LocalPort 8080-8099
   New-NetFirewallRule -DisplayName "Modem API 5000" -Direction Inbound -Action Allow -Protocol TCP -LocalPort 5000
   ```

3. Проверить с **другой** машины из внешней сети (не из этой LAN):

   ```powershell
   curl.exe -x http://m01:PASSWORD@YOUR_PUBLIC_IP:8080 https://api.ipify.org
   ```

   Должен вернуться внешний IP соответствующего модема; без логина/пароля или с
   неверным паролем — `407 Proxy Authentication Required`.

### SOCKS5 и UDP

На тех же портах `8080–8099` прокси понимает и HTTP, и SOCKS5: протокол
определяется по первому байту (`0x05` — SOCKS5, иначе HTTP). Для SOCKS5
используется та же пара логин/пароль модема (`username`/`password` из
`modems.json`, RFC 1928 + RFC 1929), без неё подключение отклоняется.

Поддерживаются команды:
- `CONNECT` (TCP, в том числе доменные имена);
- `UDP ASSOCIATE` (UDP поверх IPv4 и доменных имён; фрагментированные
  датаграммы `FRAG != 0` отбрасываются, IPv6-цели не поддерживаются);
- `BIND` не поддерживается (ответ `Command not supported`).

Примеры для клиентов (`socks5h://` — чтобы DNS тоже резолвился на стороне
прокси):

```powershell
curl.exe -x "socks5h://m01:PASSWORD@YOUR_PUBLIC_IP:8080" https://api.ipify.org
curl.exe -x "socks5://m01:PASSWORD@localhost:8080" https://api.ipify.org   # локально
```

Список SOCKS5-URL:

```powershell
python list_proxies.py --protocol socks5 --urls-only > proxies_socks5.txt
```

Особенности UDP ASSOCIATE:
- UDP-релей каждого модема слушает тот же номер порта, что и TCP-прокси, но по
  **UDP** (`8080/udp` … `8099/udp`); исходящие UDP-пакеты привязываются к
  `source_ip` модема.
- Для внешних клиентов в ответе `UDP ASSOCIATE` возвращается `settings.public_ip`
  и порт релея (`YOUR_PUBLIC_IP:8080`), поэтому на роутере обязателен проброс
  **UDP `8080–8099`** на `192.168.1.50` и UDP-правило брандмауэра Windows.
- Для локальных/loopback-клиентов возвращается локальный адрес
  (`127.0.0.1` или LAN-IP), так что локальные тесты работают без проброса.

### Внешний доступ к API смены IP

API слушает `0.0.0.0:5000` и доступен извне по адресу
`http://YOUR_PUBLIC_IP:5000` (после проброса порта `5000` на роутере).
Запросы с `127.0.0.1` (локальные скрипты `switch_network.ps1`/`diagnose.py`)
работают без ключа, а все внешние запросы обязаны передать ключ
`settings.api_key` из `modems.json` одним из способов:

- заголовок `X-API-Key: <api_key>`;
- заголовок `Authorization: Bearer <api_key>`;
- параметр запроса `?key=<api_key>` (удобно для простой ссылки в браузере).

Без ключа или с неверным ключом API отвечает `401 Unauthorized`.

Примеры для внешнего клиента:

```powershell
# Простая GET-ссылка смены IP для модема m01 (ключ подставить из modems.json)
Invoke-RestMethod "http://YOUR_PUBLIC_IP:5000/switch_network?id=m01&key=API_KEY"

# Одиночное переключение через /modems/<id>/switch_network
Invoke-RestMethod -Uri "http://YOUR_PUBLIC_IP:5000/modems/m01/switch_network" `
  -Headers @{ "X-API-Key" = "API_KEY" }

# Пакетное переключение (POST, ключ в заголовке)
Invoke-RestMethod -Uri "http://YOUR_PUBLIC_IP:5000/modems/switch_network" `
  -Method Post -ContentType "application/json" `
  -Headers @{ "X-API-Key" = "API_KEY" } `
  -Body '{"ids":["m01","m02"],"mode":"parallel"}'
```

```powershell
# curl.exe
curl.exe -s "http://YOUR_PUBLIC_IP:5000/switch_network?id=m01&key=API_KEY"
curl.exe -s -H "X-API-Key: API_KEY" "http://YOUR_PUBLIC_IP:5000/modems"
```

Локальный `switch_network.ps1` сам читает `api_key` из `modems.json`; при
необходимости ключ можно передать параметром `-ApiKey` (и указать внешний
`-ApiUrl http://YOUR_PUBLIC_IP:5000`).

## API

Базовый URL локально: `http://127.0.0.1:5000`; извне:
`http://YOUR_PUBLIC_IP:5000` с ключом `X-API-Key` / `Authorization: Bearer` /
`?key=...`.

- `GET /modems` — сводка по всем модемам: `id`, `modem_ip`, `proxy_port`,
  `source_ip`, `reachable`, `network_type`, `busy`, `last_switch`, `error`.
- `GET /modems/<id>/status` — живой статус одного модема.
- `GET|POST /modems/<id>/switch_network` — переключение 3G → Auto для одного
  модема. Пока идёт переключение, повторный запрос к тому же модему вернёт `409`.
  Успех — `200`, ошибка переключения — `500` (в теле JSON с полями `success`,
  `message`, `before_type`, `after_type`, `duration_seconds`).
- `POST /modems/switch_network` — пакетное переключение. Тело JSON:
  `{"ids": ["m01", "m02"], "mode": "parallel"}` или `{"all": true, "mode": "parallel"}`.
  `mode` — `parallel` (по умолчанию) или `sequential`. Ответ содержит `results`
  по каждому модему.
- `GET /switch_network?id=<id>` — старый эндпоинт (без `id` — первый модем
  конфига), формат ответа как раньше: `{"status": ..., "message": ...}`.

Вместо `id` (`m08`) в любых эндпоинтах и скриптах можно указывать **номер
наклейки** (`16` или `#16`) — API и `diagnose.py`/`switch_network.bat`
принимают оба варианта. Например, `/modems/16/status` и
`/switch_network?id=16` работают так же, как `/modems/m08/status`.

Таблица соответствий:

```powershell
python modem_map.py
python modem_map.py --markdown
python modem_map.py --csv > modem_mapping.csv
```

Пример:

```powershell
Invoke-RestMethod http://127.0.0.1:5000/modems | ConvertTo-Json -Depth 5
Invoke-RestMethod http://127.0.0.1:5000/modems/m02/status | ConvertTo-Json -Depth 5
Invoke-RestMethod http://127.0.0.1:5000/modems/10/status | ConvertTo-Json -Depth 5
Invoke-RestMethod -Method Post http://127.0.0.1:5000/modems/m02/switch_network | ConvertTo-Json -Depth 5
```

## Переключение сети и проверка IP

```powershell
.\switch_network.bat -Modem m02     # один модем по id
.\switch_network.bat -Modem 10      # один модем по номеру наклейки (#10)
.\switch_network.bat -All           # все модемы параллельно
.\switch_network.bat m02            # то же, что -Modem m02
```

Скрипт запрашивает `api.ipify.org` через прокси-порт до и после переключения,
вызывает параллельное переключение на API, ждёт `SettleSeconds` (по умолчанию
10 с) и печатает таблицу «ID / порт / статус / IP до / IP после / изменился».
Без аргументов выбирается первый модем (m01), как в старой версии.

## Диагностика

```powershell
python diagnose.py
python diagnose.py --no-proxy-check
python diagnose.py --json
```

Показывает локальные IPv4, для каждого модема: номер наклейки на физическом
модеме (`STICKER` = `#9`…`#28`, поле `number` из `modems.json`), `id`,
определённый `source_ip`, доступность админки (OK/DOWN), модель, IMEI,
совпадение с `expected_imei`, тип сети и внешний IP через прокси-порт.

В конце выводится блок `ATTENTION - non-working modems`: для каждого
нерабочего модема указан номер наклейки, `id`, порт и причина
(`ADMIN DOWN` — модем не отвечает, `ADMIN OK but no internet` — сеть/SIM,
`IMEI MISMATCH` — не тот модем). По этому номеру сразу видно, какой модем
передёрнуть/заменить. В `--json` те же данные содержат поле `number`.

## Логи и мониторинг

Все файлы лежат в `logs/` рядом с проектом (каталог создаётся автоматически,
в git не попадает):

- `logs/api_server.log` — подробный лог API: старт, запросы переключения,
  каждый шаг и опрос статуса сети, ошибки модема (с ротацией: 10 МБ × 5);
- `logs/proxy_server.log` — лог прокси: новые соединения, ошибки
  CONNECT/HTTP/SOCKS5 с указанием `source_ip` модема (с ротацией);
- `logs/events.jsonl` — машиночитаемая история событий (JSON Lines):
  `service_start`, `switch_start`, `switch_finish`, `switch_rejected_busy`,
  `monitor_started`, `modem_baseline`, `modem_state_change`,
  `monitor_heartbeat`, `monitor_error` (с ротацией);
- `logs/modem_health_latest.json` — последний срез по всем модемам:
  `source_ip`, `admin_ok`, `admin_error`, `network_type`, `connection_status`,
  `signal_icon`, `signal_strength`, `service_domain`, `sim_status`,
  `proxy_ok`, `proxy_ip`, `proxy_error`, `proxy_checked_at`.

Фоновый монитор (`monitor.py`) запускается внутри процесса `modem-api`:

- каждые `monitor_interval_seconds` (по умолчанию 60 с) опрашивает все
  включённые модемы по админке (статус, тип сети, сигнал, SIM) и наличие
  локального адаптера/`source_ip`;
- каждые `monitor_proxy_check_interval_seconds` (по умолчанию 300 с) проверяет
  внешний IP через прокси-порт модема;
- при изменении любого из полей `source_ip`, `admin_ok`, `network_type`,
  `connection_status`, `signal_icon`, `sim_status`, `proxy_ok` пишет событие
  `modem_state_change` с блоком `changes` (что было → что стало) и полным
  состоянием модема;
- раз в `monitor_heartbeat_seconds` (1800 с) пишет `monitor_heartbeat` со
  сводкой, чтобы было видно, что мониторинг жив.

Настройки монитора и логов в `settings` (необязательны, значения по умолчанию):

```json
"monitor_enabled": true,
"monitor_interval_seconds": 60.0,
"monitor_status_timeout": 2.0,
"monitor_proxy_check": true,
"monitor_proxy_check_interval_seconds": 300.0,
"monitor_proxy_timeout_seconds": 8.0,
"monitor_heartbeat_seconds": 1800.0,
"log_max_bytes": 10485760,
"log_backup_count": 5
```

Просмотр логов на машине:

```powershell
# последние события по всем модемам
Get-Content D:\proxy\logs\events.jsonl -Tail 100

# только события по m08
Get-Content D:\proxy\logs\events.jsonl | Select-String '"id": "m08"' | Select-Object -Last 50

# последний срез состояния
Get-Content D:\proxy\logs\modem_health_latest.json -Raw

# хвосты логов процессов
Get-Content D:\proxy\logs\api_server.log -Tail 100
Get-Content D:\proxy\logs\proxy_server.log -Tail 100
pm2.cmd logs modem-api --lines 100 --nostream
pm2.cmd logs modem-proxy --lines 100 --nostream
```

API-эндпоинты истории (локально без ключа, извне с `X-API-Key` / `?key=`):

```powershell
Invoke-RestMethod "http://127.0.0.1:5000/modems/m08/events?limit=200"
Invoke-RestMethod "http://127.0.0.1:5000/events?limit=200&id=m08&event=modem_state_change"
```

## Обновление через GitHub

Публичный репозиторий: `https://github.com/coderbara/local_proxy_api`
(в нём нет `modems.json` — он в `.gitignore`).

Первичная настройка существующей папки `D:\proxy` под git (конфиг сохраняется):

```powershell
cd D:\proxy
Copy-Item modems.json modems.json.bak -Force
git init -b main
git remote add origin https://github.com/coderbara/local_proxy_api.git
git fetch origin
git reset origin/main --mixed
git checkout -- .
git status
```

`modems.json` остаётся на месте и в git не попадает. Дальнейшие обновления:

```powershell
cd D:\proxy
Copy-Item modems.json modems.json.bak -Force   # подстраховка
git pull --ff-only
```

Затем из PowerShell **от администратора** перезапустить сервисы и проверить:

```powershell
cd D:\proxy
.\start_pm2.bat
python diagnose.py
```

Если на новой машине git ещё не установлен — поставь Git for Windows
(`https://git-scm.com/download/win`) или скачай архив ветки `main` с GitHub,
распакуй его во временную папку и скопируй файлы в `D:\proxy`, **не затирая
`modems.json`**.

## Примечания

- Прокси требует логин/пароль модема (Basic для HTTP, RFC 1929 для SOCKS5);
  внешние запросы к API требуют `api_key`, локальные с `127.0.0.1` работают
  без ключа (если `api_allow_local_without_key=true`). При необходимости
  ограничьте `proxy_bind_host` IP из локальной сети или закройте порты
  брандмауэром.
- Прокси не поддерживает chunked-тела запросов в plain HTTP (вернёт `501`);
  HTTPS идёт через CONNECT-туннель и работает как обычно.
- SOCKS5 работает на тех же портах, что и HTTP; отдельные порты не нужны.
- Исходящие TCP/UDP-сокеты модемов привязываются к интерфейсу модема не только
  по `source_ip`, но и через Windows `IP_UNICAST_IF`, поэтому VPN-клиент,
  меняющий маршрут по умолчанию (например, Outline TAP), не должен уводить
  трафик прокси в VPN-туннель.
- Долгие простои HTTPS/SOCKS5-туннеля закрываются через `proxy_idle_timeout` (300 с).
- Во время переключения сети модем может несколько секунд не отвечать — это
  нормально; статус `None` никогда не считается успешным переключением.
