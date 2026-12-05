# Запуск и проверка конвейера

## Быстрая проверка через Docker

Из корня проекта заполните POSTGRES_PASSWORD в .env по образцу .env.example, если окружение ещё не настроено. Затем выполните команды в PowerShell.

~~~powershell
docker compose config -q
docker compose up -d --build --wait
docker compose ps -a
docker compose logs migrations
docker compose exec -T app python -m alembic current
docker compose exec -T -e LLM_URL= app python -m unittest discover -v
docker compose exec -T -e LLM_URL= app python main.py demo --out /app/runtime/check-demo
~~~

Ожидается здоровый PostgreSQL, завершение migrations с кодом 0 и запущенный app. Текущая ревизия проекта — 0002. Для первого прогона используйте новую папку. Чистое демо даёт 11 обработанных новостей, 5 валидных событий и 8 сигналов. Файлы появятся в runtime/docker/check-demo. Повторный запуск в той же папке сохраняет эти результаты без новых уведомлений.

Без Docker активируйте venv, задайте DATABASE_URL для своей PostgreSQL и выполните python -m unittest discover -v и python main.py demo --out runtime/check-demo.

## Реальная выгрузка ФНС с докачкой

Ссылка ниже указывает на архив размером 2 169 961 249 байт. Сервер проверенно отвечает 206 на запрос диапазона. Загрузчик сохраняет ZIP в .part и докачивает его после обрыва. Для нового URL используйте новую пару имён файла и кэша. Учитывайте место для ZIP, кэша частей и итогового CSV.

~~~powershell
New-Item -ItemType Directory -Force runtime/docker | Out-Null
$url = 'https://file.nalog.ru/opendata/7707329152-rsmp/data-10112026-structure-12052026.zip'
docker compose exec -T app python -m engine.registry_loader $url --cache /app/runtime/fns-10112026-cache --out /app/runtime/fns-10112026.csv
if ($LASTEXITCODE -ne 0) { throw 'Импорт не завершился. Проверьте лог и повторите ту же команду.' }
docker compose exec -T app python main.py once --registry /app/runtime/fns-10112026.csv --out /app/runtime/check-fns
~~~

Повторный запуск с тем же URL и кэшем использует готовый ZIP и завершённые XML-части. Вне Docker вызовите тот же модуль Python с локальными путями. Первую проверку можно провести на одном XML, передав его путь вместо ZIP. Готовые части сохраняются в кэше. При объединении нужен свободный диск для временных CSV. Маппер хранит только кандидатов, но перечитывает файл при проходе.

## Проверка отдельных блоков

Запускайте перечисленные этапы по порядку в одной изолированной схеме. Флаг --out определяет схему и папку файлов. Для рабочего прогона с ФНС используйте ту же схему check-fns и передавайте --registry, как указано выше. Для контролируемой проверки подготовьте JSON по data/input.example.json со свежей датой и конфиг с feeds=[] и trusted_sources, включающим имя источника этого JSON.

~~~powershell
docker compose exec -T app python main.py once --out /app/runtime/check-stages --stage collect --input /app/data/input.example.json
docker compose exec -T app python main.py once --out /app/runtime/check-stages --stage filter
docker compose exec -T -e LLM_URL= app python main.py once --out /app/runtime/check-stages --stage parse
docker compose exec -T app python main.py once --out /app/runtime/check-stages --stage map --registry /app/data/demo.csv
docker compose exec -T app python main.py once --out /app/runtime/check-stages --stage validate
docker compose exec -T app python main.py once --out /app/runtime/check-stages --stage rules
docker compose exec -T app python main.py once --out /app/runtime/check-stages --stage notify
~~~

Команды выше с исходным конфигом и шаблонным JSON показывают механику стадий и могут закончиться отказом валидации. Для положительного сценария используйте свежий пример и доверенный источник через --settings либо запустите demo.

| Этап | Что проверить |
|---|---|
| collect | Новые URL видны в news со статусом new |
| filter | Совпадения переходят в accepted. Отказы получают parsed с пустыми keywords |
| parse | События появляются в events, а исходная новость получает parsed. При ошибке модели остаётся accepted |
| map | map_status показывает результат поиска. У найденной единственной компании заполнен inn |
| validate | is_valid показывает допуск. Причина отказа видна в reason |
| rules | Есть активные записи triggers по допущенным событиям |
| notify | В папке вывода есть companies.csv и stream.csv. Новые уведомления добавляются в notifications.jsonl |

В логах CLI найдите имя PostgreSQL-схемы. Откройте psql командой docker compose exec postgres psql -U psb -d psb, подставив свои POSTGRES_USER и POSTGRES_DB. Используйте имя схемы из лога вместо msp_example.

~~~sql
SET search_path TO msp_example;
SELECT status, count(*) FROM news GROUP BY status;
SELECT event_type, inn, map_status, status, reason FROM events ORDER BY id DESC LIMIT 20;
SELECT * FROM stream ORDER BY id DESC LIMIT 20;
SELECT * FROM companies;
~~~

Для проверки всего конвейера на ФНС нужно реальное событие с ИНН из выгрузки и подтверждённым источником. Пустая выдача при отсутствии извлечённых событий или отказе валидатора допустима. Различить эти случаи помогают events и reason.
