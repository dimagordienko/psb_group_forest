const outcomeCharts = (() => {
  const stages = [
    ['filtered', 'Отсеялись на фильтре', '#6768a7'],
    ['later', 'Отсеялись на следующих этапах', '#da774c'],
    ['delivered', 'Дошли до конца — до уведомления', '#216759'],
    ['pending', 'В очереди, на проверке или ожидают выдачи', '#5487ad'],
    ['no_product', 'Подтверждены без действующего сигнала', '#a48757'],
    ['failed', 'Ошибка разбора', '#9d4e66'],
    ['withdrawn', 'Публикация отозвана', '#757682'],
  ]
  const channelNames = {news: 'Новости', market: 'Рынок', chat: 'Обсуждения', eis: 'Закупки ЕИС'}
  const num = new Intl.NumberFormat('ru-RU')
  const pct = new Intl.NumberFormat('ru-RU', {style: 'percent', maximumFractionDigits: 1})
  const percent = (n, total) => !total ? '—' :
    n > 0 && n / total < 0.0005 ? '<0,1%' : pct.format(n / total)
  const sum = counts => Object.values(counts).reduce((a, b) => a + b, 0)
  function node(tag, name, value) {
    const element = document.createElement(tag)
    if (name) element.className = name
    if (value !== undefined) element.textContent = value
    return element
  }
  function distribution(target, counts) {
    target.replaceChildren()
    if (!counts || !sum(counts)) {
      target.textContent = counts ? 'В этой выборке нет публикаций.' : 'Нет полного архивного прогона.'
      return
    }
    const total = sum(counts), delivered = counts.delivered || 0
    const header = node('div', 'outcome-hero')
    header.append(node('strong', '', percent(delivered, total)),
      node('span', '', 'до уведомления'), node('small', '', num.format(delivered) + ' из ' + num.format(total)))
    const plot = node('div', 'outcome-ring')
    plot.setAttribute('aria-hidden', 'true')
    plot.append(node('span', 'outcome-ring-total', num.format(total)), node('small', 'outcome-ring-caption', 'в выборке'))
    const list = node('ul', 'outcome-key'), stops = []
    const labelAngles = []
    let position = 0
    for (const [key, label, color] of stages) {
      const count = counts[key] || 0
      if (!count && !['filtered', 'later', 'delivered'].includes(key)) continue
      const end = position + 100 * count / total
      if (count) stops.push(color + ' ' + position + '% ' + end + '%')
      const angle = (position + end) * Math.PI / 100
      // Nearby small slices share too little space for two readable labels.
      if (count && labelAngles.every(other => Math.cos(angle - other) < 0.65)) {
        labelAngles.push(angle)
        const tag = node('span', 'outcome-arc-label', percent(count, total))
        tag.style.left = (50 + 39 * Math.sin(angle)) + '%'
        tag.style.top = (50 - 39 * Math.cos(angle)) + '%'
        plot.append(tag)
      }
      position = end
      const item = node('li'), dot = node('i')
      dot.style.backgroundColor = color
      item.append(dot, node('span', '', label), node('small', '', num.format(count)),
        node('b', '', percent(count, total)))
      list.append(item)
    }
    plot.style.background = 'conic-gradient(' + stops.join(',') + ')'
    const form = node('div', 'outcome-ring-row')
    form.append(plot, header)
    target.append(form, list)
  }
  function links(target, snapshots) {
    target.replaceChildren()
    if (!snapshots.length) {
      target.textContent = 'Для этого набора нет среза регионального спроса.'
      return
    }
    for (const snapshot of snapshots) {
      const total = sum(snapshot.counts), linked = snapshot.counts.linked || 0
      const known = total - (snapshot.counts.unknown || 0)
      const tile = node('article', 'links-tile')
      const label = snapshot.scope === 'live' ? 'Рабочий поток' : 'Архив'
      const date = new Date(snapshot.at)
      tile.append(node('h3', '', label + (snapshot.at && Number.isFinite(+date) ?
        ' · ' + date.toLocaleDateString('ru-RU', {timeZone:'Europe/Moscow'}) : '')))
      if (!total) {
        tile.append(node('p', '', 'В этом срезе нет готовых сигналов спроса.'))
      } else {
        const headline = node('div', 'link-ratio')
        headline.append(node('strong', '', percent(linked, known)),
          node('span', '', known ? num.format(linked) + ' из ' + num.format(known) +
            ' с двумя и более каналами' : 'Каналы сигналов не указаны'))
        tile.append(headline)
        const names = Object.entries(snapshot.channels).sort((a, b) => b[1] - a[1])
        for (const [key, count] of names) {
          const row = node('div', 'channel-row'), bar = node('progress')
          bar.max = known
          bar.value = count
          bar.setAttribute('aria-hidden','true')
          row.append(node('span', '', channelNames[key] || key), bar, node('b', '', num.format(count)))
          tile.append(row)
        }
        if (snapshot.counts.unknown) tile.append(node('small', '', 'Без данных о каналах — ' + num.format(snapshot.counts.unknown)))
      }
      target.append(tile)
    }
  }
  return {distribution, links}
})()
