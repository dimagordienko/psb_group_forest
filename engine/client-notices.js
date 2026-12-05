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
    company.textContent=first.company+' · ИНН '+first.inn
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
