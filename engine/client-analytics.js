// The feed contains one row per product or risk. event_key groups those rows
// when a chart describes events rather than signals.
function renderClientAnalytics(signals, loaded, error, eventNames) {
  const get = id => document.getElementById(id)
  const status = get('analytics-status')
  const charts = get('analytics-charts')
  charts.hidden = !loaded || !signals.length
  status.textContent = error || (!loaded ? 'Загружаем сигналы…' :
    signals.length ? '' : 'В выбранном источнике пока нет сигналов.')
  if (error && loaded && signals.length) status.textContent += ' Показаны последние загруженные данные.'
  status.hidden = !status.textContent
  get('analytics-totals').hidden = charts.hidden
  if (charts.hidden) return

  const number = new Intl.NumberFormat('ru-RU')
  const percent = new Intl.NumberFormat('ru-RU', {style: 'percent', maximumFractionDigits: 1})
  const share = (n, total) => n > 0 && n / total < 0.0005 ? '<0,1%' : percent.format(n / total)
  function node(tag, className, value) {
    const element = document.createElement(tag)
    if (className) element.className = className
    if (value !== undefined) element.textContent = value
    return element
  }
  const companies = new Set()
  const events = new Map()
  const kinds = new Map()
  const levels = new Map()
  function count(map, key) { map.set(key, (map.get(key) || 0) + 1) }
  for (const row of signals) {
    if (row.inn) companies.add(row.inn)
    if (row.event_key) events.set(row.event_key, row.event_type)
    count(kinds, ['sale', 'risk'].includes(row.kind) ? row.kind : 'unknown')
    count(levels, ['very_high', 'high', 'medium', 'low'].includes(row.significance) ? row.significance : 'unknown')
  }
  const totals = [
    ['Сигналы', signals.length],
    ['Уникальные события', events.size],
    ['Компании с ИНН', companies.size],
  ]
  get('analytics-totals').replaceChildren(...totals.map(([label, total]) => {
    const tile = node('div', 'analytics-total')
    tile.append(node('span', '', label), node('strong', '', number.format(total)))
    return tile
  }))

  function donut(id, counts, categories) {
    const layout = node('div', 'donut-layout')
    const ring = node('div', 'donut-ring')
    ring.setAttribute('aria-hidden', 'true')
    const legend = node('ul', 'donut-legend')
    const stops = []
    let position = 0
    let largest = null
    for (const [key, label, color] of categories) {
      const value = counts.get(key) || 0
      if (!value && key === 'unknown') continue
      const end = position + 100 * value / signals.length
      if (value) stops.push(color + ' ' + position + '% ' + end + '%')
      position = end
      if (!largest || value > largest.value) largest = {label, value}
      const item = node('li')
      const swatch = node('i', 'legend-swatch')
      swatch.style.backgroundColor = color
      const name = node('span', 'legend-name', label)
      name.append(node('small', '', number.format(value) + ' из ' + number.format(signals.length)))
      item.append(swatch, name, node('strong', '', share(value, signals.length)))
      legend.append(item)
    }
    ring.style.background = 'conic-gradient(' + stops.join(',') + ')'
    const center = node('div', 'donut-center')
    center.append(node('strong', '', share(largest.value, signals.length)), node('span', '', largest.label))
    ring.append(center)
    layout.append(ring, legend)
    get(id).replaceChildren(layout)
  }
  donut('kind-chart', kinds, [
    ['sale', 'Предложения', '#353486'], ['risk', 'Риски', '#eb672d'],
    ['unknown', 'Без типа', '#a5a9bd'],
  ])
  donut('level-chart', levels, [
    ['very_high', 'Очень высокая', '#93234a'], ['high', 'Высокая', '#353486'], ['medium', 'Средняя', '#7770c2'],
    ['low', 'Низкая', '#b6b5e3'], ['unknown', 'Без оценки', '#9ba6b7'],
  ])

  const types = new Map()
  for (const type of events.values()) count(types, eventNames[type] || type || 'Без типа')
  const top = [...types.entries()].sort((a, b) => b[1] - a[1] || a[0].localeCompare(b[0], 'ru'))
  const groups = top.slice(0, 5)
  if (top.length > 5) groups.push(['Остальные типы', top.slice(5).reduce((sum, item) => sum + item[1], 0)])
  get('event-chart').replaceChildren(...groups.map(([label, value]) => {
    const row = node('div', 'event-share')
    const bar = node('div', 'event-track')
    const fill = node('i')
    fill.style.width = (100 * value / events.size) + '%'
    bar.append(fill)
    row.append(node('span', '', label), bar, node('strong', '', share(value, events.size)))
    return row
  }))
  if (!groups.length) get('event-chart').textContent = 'Нет событий для расчёта долей.'
}

let linksDataset = null
let linksRequest = 0
async function loadClientLinks(dataset, refresh = false) {
  const panel = document.getElementById('client-links')
  const grid = document.getElementById('client-outcome-grid')
  if (linksDataset === dataset && !refresh) return
  if (linksDataset !== dataset) {
    panel.textContent = 'Загружаем данные…'
    grid.textContent = 'Загружаем исходы публикаций…'
  }
  linksDataset = dataset
  const request = ++linksRequest
  loadOutcomes()
  async function loadOutcomes() {
    try {
      const response = await fetch('/api/client/outcomes?dataset=' + encodeURIComponent(dataset), {cache:'no-store'})
      if (!response.ok) throw Error()
      const data = await response.json()
      if (request !== linksRequest) return
      const cards = []
      for (const [key, title, caption] of [
        ['live', 'Новости рабочего потока', 'Публикации за последние 30 дней'],
        ['demo', 'Демонстрационные новости', 'Публикации за последние 30 дней'],
        ['rbc', 'Архив РБК', 'Полный прогон после проверки источников'],
        ['eis', 'Контракты ЕИС', data.eis ? data.eis.start + ' — ' + data.eis.end : 'Месячный архив'],
      ]) {
        if (!Object.hasOwn(data, key)) continue
        const card = document.createElement('article')
        card.className = 'chart-card'
        card.dataset.cohort = key
        const heading = document.createElement('h3')
        heading.textContent = title
        const note = document.createElement('p')
        note.className = 'chart-caption'
        note.textContent = caption
        const plot = document.createElement('div')
        if (data[key] == null) plot.textContent = 'Нет данных по этой выборке.'
        else outcomeCharts.distribution(plot, key === 'eis' ? data.eis.counts : data[key])
        card.append(heading, note, plot)
        cards.push(card)
      }
      grid.replaceChildren(...cards)
    } catch {
      if (request === linksRequest) grid.textContent = 'Не удалось загрузить исходы публикаций.'
    }
  }
  try {
    const response = await fetch('/api/client/signal-links?dataset=' + encodeURIComponent(dataset), {cache:'no-store'})
    if (!response.ok) throw Error()
    const snapshots = await response.json()
    if (request === linksRequest) outcomeCharts.links(panel, snapshots)
  } catch {
    if (request === linksRequest) panel.textContent = 'Не удалось загрузить данные о связках.'
  }
}

// This service metric always describes the live pipeline, independently of feed filters.
document.addEventListener('DOMContentLoaded', () => {
  const value = document.getElementById('cycle-mean')
  const cycles = document.getElementById('cycle-sample')
  const sample = document.getElementById('decision-sample')
  const number = new Intl.NumberFormat('ru-RU', {maximumFractionDigits: 1})
  let loading = false
  async function refresh() {
    if (loading) return
    loading = true
    try {
      const response = await fetch('/api/client/decision-time', {cache:'no-store'})
      if (!response.ok) throw Error()
      const metric = await response.json()
      function duration(seconds) {
        if (seconds == null) return '—'
        if (seconds < 1) return number.format(seconds * 1000) + ' мс'
        if (seconds < 60) return number.format(seconds) + ' с'
        return number.format(seconds / 60) + ' мин'
      }
      value.textContent = duration(metric.cycle_seconds)
      cycles.textContent = metric.cycles ? 'успешных полных запусков: ' + number.format(metric.cycles) :
        'пока нет завершённых полных запусков'
      sample.textContent = metric.measured ? 'От поступления публикации до первого решения — ' +
        duration(metric.mean_seconds) + ' в среднем · замеров: ' + number.format(metric.measured) : ''
    } catch {
      value.textContent = '—'
      cycles.textContent = 'замеры временно недоступны'
      sample.textContent = ''
    } finally { loading = false }
  }
  refresh()
  setInterval(refresh, 30000)
})
