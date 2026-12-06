# Запуск и проверка конвейера

Для первого запуска команды используйте `python start.py`. Подробно о двух вариантах поставки, подготовке полного реестра и проверке содержимого панелей написано в [инструкции по предзагрузке](preload.md). Обычный Compose тоже запускает импорт автоматически.

## Быстрая проверка через Docker

Из корня проекта заполните POSTGRES_PASSWORD в .env по образцу .env.example, если окружение ещё не настроено. Затем выполните команды в PowerShell.

~~~powershell
docker compose config -q
docker compose up -d --build --wait
docker compose ps -a
docker compose logs migrations
docker compose exec -T app python -m alembic current
docker compose exec -T -e LLM_URL= app python main.py demo --out /app/runtime/check-demo
~~~

Проверьте здоровый PostgreSQL, завершение migrations с кодом 0 и запущенные app, monitor, early и contacts. Вывод `alembic current` должен содержать head текущего checkout. В версии со справочником контактов это 0008. Для первого прогона используйте новую папку. Чистое демо даёт 11 обработанных новостей, 5 валидных событий и 6 сигналов. Файлы появятся в runtime/docker/check-demo. Повторный запуск в той же папке сохраняет эти результаты без новых уведомлений.

Для тестов создайте отдельную временную БД. Команда ниже сохраняет адрес PostgreSQL и реквизиты подключения из контейнера и подменяет только имя БД.

~~~powershell
$db = 'test_' + [guid]::NewGuid().ToString('N')
docker compose exec -T -e TEST_DB=$db postgres sh -ec 'createdb -U "$POSTGRES_USER" "$TEST_DB"'
if ($LASTEXITCODE) { throw 'Не удалось создать временную БД' }
try {
    docker compose exec -T -e TEST_DB=$db -e LLM_URL= app python -c "import os,sys,unittest;os.environ['DATABASE_URL']=os.environ['DATABASE_URL'].rsplit('/',1)[0]+'/'+os.environ['TEST_DB'];sys.exit(not unittest.TextTestRunner(verbosity=2).run(unittest.defaultTestLoader.discover('tests',top_level_dir='.')).wasSuccessful())"
    if ($LASTEXITCODE) { throw 'Тесты завершились с ошибкой' }
} finally {
    docker compose exec -T -e TEST_DB=$db postgres sh -ec 'dropdb -U "$POSTGRES_USER" "$TEST_DB"'
}
~~~

### Проверка установки на чистой машине

1. Клонируйте зафиксированную ревизию в пустую папку. Если версия ещё не закоммичена, укажите отдельно SHA коммита, патч с новыми файлами и его SHA-256. В этом случае результат относится только к сочетанию коммита и патча.
2. Создайте новый `.env` по `.env.example` с непустым `POSTGRES_PASSWORD`. Оставьте ключи провайдеров пустыми для проверки структурированных записей и локальных правил. Не переносите рабочие `runtime/`, реестр, том PostgreSQL или старые контакты.
3. Выполните команды запуска выше. В отдельной копии на том же Docker Engine задайте уникальный Compose project name, уникальный тег общей сборки у migrations, app, monitor и early через override, а также свободный `MONITOR_PORT`. База не требует публикации порта 5432. Если выбран порт 0, фактический адрес покажет `docker compose port monitor 8080`. Используйте одинаковые `-p`, `--env-file` и `-f` во всех командах проверки.
4. Откройте `/admin`, `/client` и `/api/client/triggers?dataset=all`. В чистой БД архивная выдача пуста до импорта. Запросите `docker compose logs contacts` и `docker compose exec -T contacts python -c "import pymupdf"`. При пустой очереди отсутствие обращений за выписками ФНС ожидаемо.
5. Проверьте разделение данных: уведомления учебного прогона должны оставаться в папке демо. Для проверки сохранности контактов тесты используют отдельную БД и адрес в тестовом домене. Рабочую адресную книгу такими записями не пополняйте.

### Локальные тесты

Активируйте окружение и установите зависимости из `requirements.txt`. Нужны работающий PostgreSQL, утилиты `createdb` и `dropdb` в PATH и право создавать базы. Пример PowerShell использует один сервер и одну роль для всех команд. Приглашение ввода принимает адрес вида `postgresql://user@localhost:5432` без имени базы и завершающего слеша. Для пароля можно использовать pgpass.

~~~powershell
$server = Read-Host 'Адрес PostgreSQL'
$db = 'msp_test_' + [guid]::NewGuid().ToString('N')
$previous = $env:DATABASE_URL
createdb --maintenance-db="$server/postgres" $db
if ($LASTEXITCODE) { throw 'Не удалось создать тестовую БД' }
try {
    $env:DATABASE_URL = "$server/$db"
    python -X utf8 -m unittest discover -v
    if ($LASTEXITCODE) { throw 'Ошибка тестов' }
    python -X utf8 main.py demo --out "runtime/$db"
    if ($LASTEXITCODE) { throw 'Ошибка демо' }
} finally {
    $env:DATABASE_URL = $previous
    dropdb --maintenance-db="$server/postgres" $db
    if ($LASTEXITCODE) { Write-Warning "Проверьте удаление базы $db" }
}
~~~

Файлы демо останутся в `runtime`. Для повторной проверки создайте новую базу.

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
| filter | Совпадения переходят в accepted. Отказы получают parsed и пояснение с префиксом «Отсеяно» в keywords |
| parse | После успешного разбора новость получает parsed, даже если событий нет. При отложенном повторе проверьте parse_after и parse_error |
| map | map_status показывает результат поиска. У найденной единственной компании заполнен inn |
| validate | Проверьте status и JSON в reason. При needs_manual_review поле is_valid остаётся NULL |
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
