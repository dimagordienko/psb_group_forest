// Display labels shared by the feed, prospects and notifications.
// Preserve registry values in details and use the original identifiers for grouping.
const clientLabels=(()=>{
  const regions={
    '01':'Адыгея','02':'Башкортостан','03':'Бурятия','04':'Республика Алтай','05':'Дагестан',
    '06':'Ингушетия','07':'Кабардино-Балкария','08':'Калмыкия','09':'Карачаево-Черкесия',
    10:'Карелия',11:'Коми',12:'Марий Эл',13:'Мордовия',14:'Якутия',15:'Северная Осетия — Алания',
    16:'Татарстан',17:'Тыва',18:'Удмуртия',19:'Хакасия',20:'Чечня',21:'Чувашия',
    22:'Алтайский край',23:'Краснодарский край',24:'Красноярский край',25:'Приморский край',
    26:'Ставропольский край',27:'Хабаровский край',28:'Амурская область',29:'Архангельская область',
    30:'Астраханская область',31:'Белгородская область',32:'Брянская область',33:'Владимирская область',
    34:'Волгоградская область',35:'Вологодская область',36:'Воронежская область',37:'Ивановская область',
    38:'Иркутская область',39:'Калининградская область',40:'Калужская область',41:'Камчатский край',
    42:'Кемеровская область',43:'Кировская область',44:'Костромская область',45:'Курганская область',
    46:'Курская область',47:'Ленинградская область',48:'Липецкая область',49:'Магаданская область',
    50:'Московская область',51:'Мурманская область',52:'Нижегородская область',53:'Новгородская область',
    54:'Новосибирская область',55:'Омская область',56:'Оренбургская область',57:'Орловская область',
    58:'Пензенская область',59:'Пермский край',60:'Псковская область',61:'Ростовская область',
    62:'Рязанская область',63:'Самарская область',64:'Саратовская область',65:'Сахалинская область',
    66:'Свердловская область',67:'Смоленская область',68:'Тамбовская область',69:'Тверская область',
    70:'Томская область',71:'Тульская область',72:'Тюменская область',73:'Ульяновская область',
    74:'Челябинская область',75:'Забайкальский край',76:'Ярославская область',77:'Москва',
    78:'Санкт-Петербург',79:'Еврейская автономная область',83:'Ненецкий АО',86:'Ханты-Мансийский АО — Югра',
    87:'Чукотский АО',89:'Ямало-Ненецкий АО',91:'Крым',92:'Севастополь',95:'Чечня'
  }
  function region(value){
    const raw=String(value??'').trim()
    return /^\d{1,2}$/.test(raw)?regions[raw.padStart(2,'0')]||'Регион '+raw:raw||'—'
  }
  function company(value){
    const name=String(value||'').trim().replace(/\s+/g,' ')
      .replace(/^общество с ограниченной ответственностью(?=\s|["«]|$)/iu,'ООО')
      .replace(/^((?:публичное|закрытое|открытое) )?акционерное общество(?=\s|["«]|$)/iu,
        (_,prefix)=>(prefix?prefix[0].toUpperCase():'')+'АО')
      .replace(/^индивидуальный предприниматель(?=\s|$)/iu,'ИП')
      .replace(/"([^"]+)"/g,'«$1»')
      .replace(/«строительная компания\s+/iu,'«СК ')
      .replace(/«([А-ЯЁ0-9 .-]+)»/gu,(_,title)=>
        '«'+title.replace(/[А-ЯЁ]{6,}/gu,word=>word[0]+word.slice(1).toLowerCase())+'»')
    // Initials are safe for a clearly structured full personal name.
    return name.replace(/^ИП ([А-ЯЁа-яё-]+) ([А-ЯЁа-яё])[А-ЯЁа-яё-]+ ([А-ЯЁа-яё])[А-ЯЁа-яё-]+$/u,
      (_,surname,a,b)=>'ИП '+surname.split('-').map(x=>x.slice(0,1)+x.slice(1).toLowerCase()).join('-')+' '+a+'. '+b+'.')
  }
  return {company,region}
})();

// Shared by both client pages. Browser-local preferences, no OS permissions.
(() => {
  const toggle=document.getElementById('notify-enabled')
  const status=document.getElementById('notify-state')
  const enabledKey='psb.notifications.enabled',cursorKey='psb.notifications.cursor'
  const tray=document.createElement('div')
  tray.className='notice-tray'
  tray.setAttribute('aria-live','polite')
  document.body.append(tray)
  let busy=false, generation=0
  function display(items){
    const first=items[items.length-1]
    const box=document.createElement('article')
    const close=document.createElement('button')
    close.textContent='×'
    close.setAttribute('aria-label','Закрыть уведомление')
    close.onclick=()=>box.remove()
    const title=document.createElement('strong')
    title.textContent=items.length===1?'Новое событие':'Новых событий · '+items.length
    const company=document.createElement('p')
    company.textContent=clientLabels.company(first.company)+' · ИНН '+first.inn
    const quote=document.createElement('p')
    quote.textContent=(first.quote||'').slice(0,200)
    const link=document.createElement('a')
    link.href=items.length===1?'/client?inn='+encodeURIComponent(first.inn)+'#events':'/client#events'
    link.textContent='Открыть события →'
    box.append(close,title,company,quote,link)
    tray.append(box)
    setTimeout(()=>box.remove(),20000)
  }
  async function poll(){
    if(busy||!toggle.checked)return
    busy=true
    const version=generation
    try{
      const cursor=localStorage.getItem(cursorKey)
      const response=await fetch('/api/client/notifications'+(cursor===null?'':'?after='+encodeURIComponent(cursor)),{cache:'no-store'})
      if(!response.ok)throw Error()
      const data=await response.json()
      if(version!==generation||!toggle.checked||localStorage.getItem(cursorKey)!==cursor)return
      localStorage.setItem(cursorKey,String(data.cursor))
      if(cursor!==null&&data.items.length)display(data.items)
      status.textContent=''
    }catch{status.textContent='Уведомления временно недоступны'}
    finally{busy=false}
  }
  function sync(){
    generation++
    toggle.checked=localStorage.getItem(enabledKey)!=='off'
    if(!toggle.checked){tray.replaceChildren();status.textContent='Отключены в этом браузере'}
    else poll()
  }
  toggle.onchange=()=>{
    localStorage.removeItem(cursorKey)
    localStorage.setItem(enabledKey,toggle.checked?'on':'off')
    sync()
  }
  window.addEventListener('storage',e=>{if(e.key===enabledKey)sync()})
  sync()
  setInterval(poll,10000)
})()
