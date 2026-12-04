# SportTracker

Локальный агрегатор соревнований по армрестлингу и стритлифтингу в Москве и Московской области. Сканер собирает анонсы с настроенных сайтов и через глобальный поиск, сохраняет карточки в SQLite. Telegram-бот ведёт личную ленту, избранное, напоминания и очередь уведомлений.

## Быстрый запуск

Текущая рабочая папка — `C:\Users\levmine\Documents\programming\projects\SportTracker`. В ней уже подготовлена `.venv` на Python 3.15.1 и SQLite 3.53.4. Системный Python может использовать другую SQLite.

```powershell
Set-Location -LiteralPath 'C:\Users\levmine\Documents\programming\projects\SportTracker'
.\.venv\Scripts\python.exe -m sporttracker init
.\.venv\Scripts\python.exe -m sporttracker status
.\.venv\Scripts\python.exe -m sporttracker scan --manual
.\.venv\Scripts\python.exe -m pytest
```

Для чистой установки используйте Python x64 со SQLite 3.51.3 или новее. Проверьте встроенную SQLite, затем установите пакет из корня проекта. Для Windows x64 проверенные версии записаны в `requirements-win-x64.lock`.

```powershell
py -3.15 -m venv .venv
.\.venv\Scripts\python.exe -c "import sqlite3; print(sqlite3.sqlite_version)"
.\.venv\Scripts\python.exe -m pip install -c requirements-win-x64.lock -e ".[dev,documents]"
.\.venv\Scripts\python.exe -m pip check
```

## Telegram

Создайте собственного бота в @BotFather командой `/newbot`. Запустите локальную привязку. Она принимает токен со скрытым вводом, показывает одноразовую ссылку и заполняет Telegram ID владельца в `.env`. Если токен уже указан в `SPORTTRACKER_BOT_TOKEN`, команда использует его из файла. После привязки можно запустить бота и написать `/start` в личном чате.

```powershell
.\.venv\Scripts\python.exe -m sporttracker setup-bot
.\.venv\Scripts\python.exe -m sporttracker bot
```

Команды `/events`, `/calendar`, `/armwrestling`, `/streetlifting` и `/favorites` показывают карточки. `/events 2026-12 possible` фильтрует по месяцу и неоднозначному допуску. Команды `/sources`, `/status`, `/stats`, `/settings` и `/scan` управляют поиском и уведомлениями. `/scan` сохраняет запрос в SQLite и пробует запустить существующее задание Windows. Вручную диспетчер можно запустить командой `python -m sporttracker scan`.

## Планировщик Windows

`SportTracker-Bot` запускается при загрузке Windows. `SportTracker-Scan` после загрузки или выхода из сна проверяет календарную дату Windows. При непрерывной работе лёгкая проверка повторяется **каждые два часа**. Успешный автозапуск в текущие сутки исключает повторный поиск. Ручной запуск имеет собственную историю. На батарее автоматический поиск откладывается, если это включено в конфигурации.

Для предварительной проверки без регистрации заданий используйте `-ExportOnly`. Шаблоны сохранятся в `data\tasks`.

```powershell
.\scripts\windows\register-tasks.ps1 -ExportOnly
```

Для регистрации откройте PowerShell от имени администратора. Укажите локальную учётную запись с доступом к папке проекта и интернету. Скрипт запросит пароль в диалоге Windows для запуска до входа в систему.

```powershell
.\scripts\windows\register-tasks.ps1 -TaskUser 'ИМЯ-ПК\ПОЛЬЗОВАТЕЛЬ'
Start-ScheduledTask -TaskName 'SportTracker-Bot'
Start-ScheduledTask -TaskName 'SportTracker-Scan'
Get-ScheduledTaskInfo -TaskName 'SportTracker-Scan'
```

После изменения `check_interval_hours` зарегистрируйте задания заново. Доступность события пробуждения проверяется реальным циклом сна. Журналы по умолчанию находятся в `data\logs`. История запуска и модули доступны через `status` и `/status`.

## Источники и анализ

- `config/settings.yaml` содержит бюджеты, поисковые backends, интервал, тайм-ауты и настройки питания. `config/sources.yaml` задаёт начальные сайты. `config/sports` и `config/geography.csv` расширяют перечень дисциплин и населённых пунктов. Справочник содержит начальный набор алиасов Москвы и области. Неизвестное место сохраняется для проверки и исключается из автоматической рассылки.
- Доступность DDGS зависит от поисковиков. Загрузчик проверяет robots.txt, адрес назначения, перенаправления и размер ответа. На этом ПК DNS для сайтов возвращает адреса прокси из диапазона `198.18.0.0/15`. Для известных доменов федераций предусмотрен точный список HTTPS-хостов `proxy_mapped_hosts`. Для прочих сайтов действуют обычные проверки публичных адресов.
- Для VK укажите собственный разрешённый токен и запустите `python -m sporttracker probe-vk ИМЯ_ПУБЛИЧНОЙ_ГРУППЫ`. После проверки можно включить `vk_enabled`. Telegram-каналы в поисковый контур не включены.
- PDF с текстовым слоем обрабатывается после установки группы `documents`. Для сканов и афиш отдельно установите Tesseract с языками `rus` и `eng`, затем включите `ocr_enabled`. `tesseract --list-langs` проверяет установку.
- Для локального анализа установите Ollama, скачайте модель командой `ollama pull qwen3:8b`, убедитесь, что локальный сервер Ollama запущен, и включите `ollama_enabled`. Для каждого разрешённого источника установите `local_ai: true` в `config/sources.yaml`. Ответы валидируются и кешируются. Вызовы Ollama используют loopback и выгружают модель после запроса.
- Проект работает в режиме локального анализа без API-ключей облачных моделей. SearXNG, сбор каналов через Telethon и анализатор Codex CLI остаются опциональными расширениями в проекте архитектуры.

Резервная копия и проверка её целостности выполняются командой `python -m sporttracker backup data\sporttracker-backup.sqlite3`. Целевой файл должен иметь новое имя. Для восстановления сначала остановите процессы бота и сканера.

[Архитектура и этапы](SportTracker-architecture.md) · [JSON-схема анализа](SportTracker-analysis.schema.json)
