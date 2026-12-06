;(() => {
  const byId = id => document.getElementById(id)
  const view = byId('stats-view')
  if (view.hidden) return
  const number = new Intl.NumberFormat('ru-RU')
  const date = new Intl.DateTimeFormat('ru-RU', {
    timeZone: 'Europe/Moscow', dateStyle: 'medium', timeStyle: 'short',
  })
  const fmt = value => value == null ? 'Нет данных' : number.format(value)
  const timestamp = value => value ? date.format(new Date(value)) + ' МСК' : '—'
  const statuses = {
    ok: 'Ок', warning: 'Предупреждение', partial: 'Частично',
    running: 'В работе', error: 'Ошибка',
  }
  const status = value => '<span class="status-' + esc(value) + '">' +
    esc(statuses[value] || value) + '</span>'
  let period = '30d'
  let data
  let request

  function table(id, headers, rows) {
    byId(id).innerHTML = rows.length ? '<table><thead><tr>' +
      headers.map(label => '<th scope="col">' + esc(label) + '</th>').join('') +
      '</tr></thead><tbody>' + rows.map(row => '<tr>' +
        row.map(value => '<td>' + value + '</td>').join('') +
      '</tr>').join('') + '</tbody></table>' : '<p class="muted">Нет записей за этот период.</p>'
  }

  function bars(id, heading, rows) {
    const max = Math.max(1, ...rows.map(row => row.count))
    byId(id).innerHTML = '<h3>' + esc(heading) + '</h3>' +
      (rows.map(row => '<div class="bar-row"><span>' + esc(row.name) +
        '</span><progress max="' + max + '" value="' + row.count + '"></progress><strong>' +
        fmt(row.count) + '</strong></div>').join('') || '<p class="muted">Нет записей.</p>')
  }

  function metrics(id, entries) {
    byId(id).innerHTML = '<dl class="metric-list">' + entries.map(([label, value]) =>
      '<dt>' + esc(label) + '</dt><dd>' + fmt(value) + '</dd>').join('') + '</dl>'
  }

  function render(stats) {
    const registry = stats.registry
    byId('registry-status').textContent = !registry ? 'Учебный поток использует отдельный справочник.' :
      !registry.has_rows ? 'Нет записей в рабочем реестре МСП. Архив доступен. Для обработки новых компаний выполните python start.py --full.' :
      registry.release ? 'Реестр МСП от ' + registry.release + '. Актуальность по паспорту до ' + registry.valid_until + '.' :
      'Используется локальный справочник data/registry.csv. Дата и полнота среза неизвестны.'
    const duration = value => value == null ? '—' : fmt(value) + ' с'
    const labels = {
      filter: 'До отсева фильтром', empty: 'До разбора без фактов', failure: 'До остановки разбора',
      event: 'До первого решения по событию', delivery: 'От одобрения до кабинета',
      received_to_cabinet: 'Положительное событие · от записи в БД до ленты кабинета',
      waiting: 'Ожидают ручной проверки', review: 'Завершённое ожидание проверки',
    }
    const timing = stats.timing || {groups: {}, records: []}
    table('timing-summary', ['Интервал', 'Замеров', 'Медиана', '95-й процентиль'],
      Object.entries(timing.groups).map(([key, values]) => [
        esc(labels[key] || key), fmt(values.count), duration(values.median), duration(values.p95),
      ]))
    table('timing-records', ['Поступление', 'Источник', 'Запись', 'До решения', 'Ручная проверка', 'От одобрения до кабинета', 'От поступления до кабинета'],
      timing.records.map(r => [esc(timestamp(r.received)), esc(r.source),
        esc(r.title) + (r.event_id ? ' · №' + r.event_id : ''), duration(r.decision),
        duration(r.review) + (r.reviewing ? ' · ожидает' : ''), duration(r.delivery), duration(r.received_to_cabinet)]))
    const demand = stats.demand_hypotheses
    metrics('hypothesis-counts', [['Внутренние записи по компаниям',demand.records],
      ['События-гипотезы',demand.events], ['Прошли проверку оснований',demand.eligible_events],
      ['Уникальные ИНН для проверки спроса',demand.eligible_companies]])
    const demo = byId('stats-dataset').value === 'demo'
    byId('news-cohort-title').textContent = demo ? 'Новости демопотока' : 'Новости рабочего потока'
    outcomeCharts.distribution(byId('news-outcomes'), stats.news_outcomes)
    byId('rbc-cohort').hidden = demo
    if (!demo) {
      const archive = stats.rbc_outcomes
      outcomeCharts.distribution(byId('rbc-outcomes'), archive?.counts)
      const link = byId('rbc-run-link')
      link.hidden = !archive?.counts?.delivered
      if (!link.hidden) link.href = '/admin?' + new URLSearchParams({view:'history', run:archive.run, filter:'signal'})
    }
    const archive = stats.eis_outcomes
    byId('eis-cohort').textContent = archive ?
      'Последний полный месячный архив · ' + archive.start + ' — ' + archive.end + '. Доли от импортированных контрактов.' :
      'Архивная выборка отдельно от периода новостей.'
    outcomeCharts.distribution(byId('eis-outcomes'), archive?.counts)
    outcomeCharts.links(byId('admin-links'), stats.channel_links)
    byId('stats-updated').textContent = 'Данные обновлены ' + timestamp(stats.updated_at)
    byId('summary-cards').innerHTML = stats.summary.map(card =>
      '<article class="summary-card"><span>' + esc(card.label) + '</span><strong>' +
      fmt(card.value) + '</strong><small>' + (card.change == null ?
        'Нет сравнения за прошлый период' :
        (card.change > 0 ? '+' : '') + fmt(card.change) + '% к прошлому периоду') +
      '</small></article>').join('')
    byId('stats-funnel').innerHTML = stats.funnel.map(step =>
      '<div class="funnel-step"><span>' + esc(step.label) + '</span><b>' +
      fmt(step.value) + '</b></div>').join('')
    table('rejections', ['Этап', 'Причина', 'Количество'],
      stats.rejections.map(row => [esc(row.stage), esc(row.reason), fmt(row.count)]))
    table('sources', ['Источник', 'Собрано', 'Ошибки', 'Последний успех', 'Статус'],
      stats.sources.map(row => [
        esc(row.source), fmt(row.collected),
        fmt(row.errors) + (row.error_ratio == null ? '' : ' / ' + fmt(row.error_ratio) + '%'),
        esc(timestamp(row.last_success)), status(row.status),
      ]))
    bars('event-types', 'Типы событий', stats.events.types)
    bars('trigger-types', 'Типы триггеров и рисков', stats.events.triggers)
    table('top-companies', ['Компания', 'ИНН', 'Сигналов'],
      stats.events.top_companies.map(row => [esc(row.company), esc(row.inn), fmt(row.n)]))
    table('stats-runs', ['ID', 'Старт', 'Длительность', 'Статус', 'Публикаций в базе', 'Ошибок', 'Модель'],
      stats.runs.map(row => [
        '<details><summary>#' + esc(row.id) + '</summary>' + esc(row.stage_stats || '') + '</details>',
        esc(timestamp(row.started_at)), row.duration_ms == null ? '—' : fmt(row.duration_ms / 1000) + ' с',
        status(row.status), row.status === 'running' ? '—' : fmt(row.processed),
        fmt(row.errors), esc(row.model || '—'),
      ]))
    metrics('quality', [
      ['Вызовы LLM', stats.quality.llm_calls],
      ['Неуспешные вызовы LLM', stats.quality.llm_failures],
      ['Сохранённые попытки разбора', stats.quality.retry_count],
      ['Дубликаты по источникам', stats.quality.duplicates],
    ])
    metrics('coverage', [
      ['Компаний в реестре', stats.coverage.registry_companies],
      ['Компаний с сигналами', stats.coverage.companies_with_signals],
      ['Публикаций с неразрешённым сопоставлением факта', stats.coverage.publications_with_unresolved_mapping],
    ])
    table('errors', ['Время', 'Этап', 'Источник', 'Ошибка', 'Запуск'],
      stats.errors.map(row => [
        esc(timestamp(row.occurred_at)), esc(row.stage), esc(row.source || '—'),
        esc(row.error), row.run_id == null ? '—' : '#' + esc(row.run_id),
      ]))
  }

  function allowExport(enabled) {
    byId('stats-csv').disabled = byId('stats-json').disabled = !enabled
  }

  async function load() {
    if (view.hidden) return
    request?.abort()
    const controller = new AbortController()
    request = controller
    const query = new URLSearchParams({dataset: byId('stats-dataset').value, scope:'direct', period})
    byId('stats-loading').hidden = false
    byId('stats-error').hidden = true
    byId('stats-content').hidden = true
    byId('stats-updated').textContent = ''
    allowExport(false)
    try {
      const response = await fetch('/api/stats?' + query, {
        signal: controller.signal, cache: 'no-store',
      })
      const result = await response.json()
      if (request !== controller) return
      if (!response.ok) throw new Error(result.error)
      render(result)
      data = result
      byId('stats-content').hidden = false
      allowExport(true)
    } catch (error) {
      if (request !== controller || error.name === 'AbortError') return
      byId('stats-message').textContent = error.message || 'Не удалось загрузить статистику.'
      byId('stats-error').hidden = false
    } finally {
      if (request === controller) byId('stats-loading').hidden = true
    }
  }

  function download(name, mime, content) {
    const link = document.createElement('a')
    link.href = URL.createObjectURL(new Blob([content], {type: mime}))
    link.download = name
    link.click()
    setTimeout(() => URL.revokeObjectURL(link.href), 1000)
  }

  byId('stats-period').addEventListener('click', event => {
    const selected = event.target.closest('button[data-period]')
    if (!selected) return
    period = selected.dataset.period
    for (const button of byId('stats-period').querySelectorAll('button')) {
      button.classList.toggle('active', button === selected)
      button.setAttribute('aria-pressed', String(button === selected))
    }
    load()
  })
  byId('stats-dataset').addEventListener('change', load)
  byId('stats-refresh').addEventListener('click', load)
  byId('stats-retry').addEventListener('click', load)
  byId('stats-json').addEventListener('click', () =>
    download('psb-statistics.json', 'application/json', JSON.stringify(data, null, 2)))
  byId('stats-csv').addEventListener('click', () => {
    const rows = [['Метрика', 'Значение'], ...data.summary.map(card => [card.label, card.value])]
    rows.push(['Гипотезы · записей по компаниям',data.demand_hypotheses.records],
      ['Гипотезы · уникальных ИНН для проверки',data.demand_hypotheses.eligible_companies])
    const csv = rows.map(row => row.map(value => '"' + String(value).replaceAll('"', '""') +
      '"').join(';')).join('\r\n')
    download('psb-statistics.csv', 'text/csv;charset=utf-8', '\uFEFF' + csv)
  })
  window.addEventListener('hashchange', () => {
    if (view.hidden) request?.abort()
    else load()
  })
  setInterval(() => { if (byId('stats-auto').checked) load() }, 30000)
  load()
})()
