;(() => {
  if (document.getElementById('preview-view').hidden) return
  const form = document.getElementById('preview-form')
  const fields = form.elements
  const status = document.getElementById('preview-status')
  const list = document.getElementById('preview-steps')
  const stages = {
    collect: 'Приём новости', filter: 'Фильтр', parse: 'Парсер', map: 'Маппер',
    validate: 'Валидатор', score: 'Скоринг', rules: 'Правила', output: 'Выдача',
  }
  const states = {
    wait: 'Ожидает', running: 'В работе', ok: 'Готово', warning: 'Есть замечания',
    error: 'Ошибка', skipped: 'Пропущено',
  }
  const rows = new Map()
  function node(tag, text, cls = '') {
    const el = document.createElement(tag)
    el.textContent = text
    el.className = cls
    return el
  }
  function duration(ms) {
    if (ms < 1) return '< 1 мс'
    if (ms < 1000) return Math.round(ms) + ' мс'
    const tenths = Math.round(ms / 100)
    const minutes = Math.floor(tenths / 600)
    return (minutes ? minutes + ' мин ' : '') +
      ((tenths % 600) / 10).toLocaleString('ru-RU') + ' с'
  }
  let timer
  function render(stage, state, message = '', lines = [], elapsed = null) {
    clearInterval(timer)
    const row = rows.get(stage)
    row.dataset.state = state
    const header = node('div', '', 'bar')
    const info = node('div', '', 'bar')
    const clock = node('span', '', 'preview-duration')
    if (state === 'running') {
      const start = performance.now()
      clock.textContent = '0 с'
      timer = setInterval(() => {
        clock.textContent = duration(performance.now() - start)
      }, 100)
    } else if (Number.isFinite(elapsed)) {
      clock.textContent = duration(elapsed)
      clock.title = 'По замеру сервера · ' + elapsed.toLocaleString('ru-RU') + ' мс'
    }
    if (clock.textContent) info.append(clock)
    info.append(node('span', states[state], 'tag ' + state))
    header.append(node('strong', stages[stage]), info)
    row.replaceChildren(header)
    if (message) row.append(node('p', message))
    for (const line of lines) row.append(node('p', line, 'preview-detail'))
  }
  for (const stage of Object.keys(stages)) {
    const row = document.createElement('li')
    rows.set(stage, row)
    list.append(row)
    render(stage, 'wait')
  }
  const example = JSON.parse(document.getElementById('preview-data').textContent)
  const source = document.getElementById('preview-source')
  const notice = document.getElementById('preview-notice')
  const title = fields.namedItem('title')
  const date = new Date(example.published)
  const localDate = new Date(date.getTime() - date.getTimezoneOffset() * 60000).toISOString().slice(0, 19)
  source.querySelector('a').href = example.url

  function resetResult() {
    notice.replaceChildren()
    for (const stage of rows.keys()) render(stage, 'wait')
  }
  function updateMode() {
    fields.published.required = fields.replay.checked
    document.getElementById('preview-date-mode').textContent = fields.replay.checked
      ? 'Исторический прогон. Валидатор оценит давность новости на момент публикации.'
      : 'Проверка на сегодня. Старая публикация может быть отклонена по сроку.'
    source.hidden = !(title.value.trim() === example.title && fields.text.value.trim() === example.body &&
      fields.published.value === localDate && fields.registry.value === 'live')
  }
  function fillExample() {
    title.value = example.title
    fields.text.value = example.body
    fields.registry.value = 'live'
    fields.published.value = localDate
    fields.trusted.checked = false
    fields.replay.checked = true
    updateMode()
    status.textContent = 'Пример РБК готов. Нажмите «Запустить проверку».'
    resetResult()
  }
  document.getElementById('preview-example').onclick = fillExample
  form.onreset = () => {
    requestAnimationFrame(updateMode)
    status.textContent = 'Введите свою новость для проверки на текущую дату.'
    resetResult()
  }
  form.oninput = () => {
    updateMode()
    status.textContent = source.hidden ? 'Ручная проверка без архивного подтверждения.' : 'Выбрана подтверждённая публикация РБК.'
    resetResult()
  }
  fillExample()

  function notify(products, failed) {
    const card = document.createElement('article')
    const close = node('button', '×')
    close.type = 'button'
    close.setAttribute('aria-label', 'Закрыть уведомление')
    close.onclick = () => notice.replaceChildren()
    const heading = failed ? 'Проверка прервана' : products.length ? 'Получен сигнал' : 'Проверка без сигналов'
    card.append(close, node('strong', heading), node('p', status.textContent))
    for (const product of products.slice(0, 3)) card.append(node('p', product))
    card.append(node('small', 'Пробный прогон. В кабинет клиента ничего не отправлено.'))
    notice.replaceChildren(card)
  }
  form.onsubmit = async event => {
    event.preventDefault()
    const data = {
      title: fields.namedItem('title').value, text: fields.text.value,
      published: fields.published.value === localDate ? example.published :
        (fields.published.value ? new Date(fields.published.value).toISOString() : ''),
      at_publication: fields.replay.checked,
      demo: fields.registry.value === 'demo', trusted: fields.trusted.checked,
    }
    for (const field of fields) field.disabled = true
    resetResult()
    status.textContent = 'Начинаем проверку…'
    let finished = false
    let products = [], failed = false
    try {
      const response = await fetch('/api/news-preview', {
        method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(data),
      })
      if (!response.ok) {
        status.textContent = (await response.json()).error
        return
      }
      const reader = response.body.pipeThrough(new TextDecoderStream()).getReader()
      let buffer = ''
      while (!finished) {
        const chunk = await reader.read()
        if (chunk.done) throw Error('Incomplete preview')
        const lines = (buffer + chunk.value).split('\n')
        buffer = lines.pop()
        for (const line of lines) {
          const result = JSON.parse(line)
          if (result.stage === 'done') {
            finished = true
            const total = Number.isFinite(result.duration_ms) ? ' Общее время · ' + duration(result.duration_ms) : ''
            status.textContent = result.message + total
          } else {
            render(result.stage, result.state, result.message, result.lines, result.duration_ms)
            if (result.stage === 'output') products = result.lines
            if (result.state === 'error') failed = true
            if (result.state === 'running') status.textContent = stages[result.stage] + ' · в работе'
          }
        }
      }
    } catch {
      status.textContent = 'Связь прервалась. Запустите проверку ещё раз.'
    } finally {
      clearInterval(timer)
      for (const [stage, row] of rows) {
        if (row.dataset.state === 'wait') render(stage, 'skipped')
        if (row.dataset.state === 'running') render(stage, 'error')
      }
      for (const field of fields) field.disabled = false
      notify(finished ? products : [], failed || !finished)
    }
  }
})()
