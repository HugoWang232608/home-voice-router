import {icon} from './icons.js'
import {mountHistory} from './history.js'
import {mountASR, engineName, seconds} from './asr.js'

const $ = (s,el=document)=>el.querySelector(s)
const $$ = (s,el=document)=>[...el.querySelectorAll(s)]
const html = v => String(v??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]))
const menu = {overview:'运行概览',devices:'设备清单',music:'音乐',tasks:'定时任务',memory:'长期记忆',preview:'指令调试',asr:'语音识别',history:'对话记录',logs:'运行日志',settings:'系统设置'}
const session = $('meta[name=session]').content
const mode = $('meta[name=access]').content
const mobilePanel = $('#mobilePanel')
const view = $('#view'), tools = $('#tools'), dialog = $('#dialog')
let page, loaded, seq=0, timer, notice, busy=false, dirty=false
let hours=24, samples=20, disposePage
const fmt = (ts, date=false)=> new Date(ts*1000).toLocaleString('zh-CN',{timeZone:'Asia/Shanghai',hourCycle:'h23',month:date?'2-digit':undefined,day:date?'2-digit':undefined,hour:'2-digit',minute:'2-digit',second:'2-digit'}).replaceAll('/','-')
const timeLabel = row=>fmt(row.ts,true)
const ms = n => n==null?'—':n.toLocaleString('en-US')
const chip = (txt,status='ok') => `<span class="chip ${status}"><i></i>${html(txt)}</span>`
const tile = (sym,tone='violet')=>`<span class="tile ${tone}">${icon(sym,21)}</span>`
const btn = (id,label,sym,style='primary')=>`<button type="button" class="btn ${style}" id="${id}">${sym?icon(sym,17):''}${label}</button>`
const smallBtn = (id,sym,title)=>`<button id="${id}" type="button" class="square" aria-label="${title}" title="${title}">${icon(sym)}</button>`
const head = (name,aside='',id='')=>`<div class="head"><h2${id?' id="'+id+'"':''}>${name}</h2>${aside}</div>`
const link = (key,label)=>`<a href="#${key}" class="link">${label}${icon('right',15)}</a>`
const empty = (title,desc='',sym='layers')=>`<div class="empty">${tile(sym)}<strong>${html(title)}</strong>${desc?`<p>${html(desc)}</p>`:''}</div>`
const info = text=>`<p class="info">${icon('info',16)}<span>${text}</span></p>`
const options = (name,list,val)=>`<select id="${name}" aria-label="${html(({samples:'请求数量',range:'统计时段',kind:'请求类型',result:'处理状态',slot:'记忆类别'})[name]||'筛选')}">${list.map(([k,v])=>`<option value="${html(k)}" ${String(k)===String(val)?'selected':''}>${html(v)}</option>`).join('')}</select>`
function toast(text){
  const box=$('#toast')
  clearTimeout(notice)
  box.textContent=text
  box.hidden=false
  notice=setTimeout(()=>box.hidden=true,3600)
}
async function api(url, params, audioMode){
  const headers={'X-XiaoAI-Session':session}
  const init={headers,cache:'no-store',signal:AbortSignal.timeout(['settings','restart','asr'].includes(url)?190000:url==='asr/test'?65000:15000)}
  if(url==='music/action')init.redirect='error'
  if(url==='asr/test'){
    headers['Content-Type']='audio/wav'
    headers['X-XiaoAI-Audio']=audioMode
    init.method='POST'
    init.body=params
  } else if(params!==undefined) {
    headers['Content-Type']='application/json'
    init.method='POST'
    init.body=JSON.stringify(params)
  }
  let res
  try { res=await fetch('/api/'+url,init) }
  catch{ throw Error('未收到后台响应，请刷新页面核对结果。') }
  if(res.status===401&&mode==='mobile'&&url==='logout'){
    // 旧页面可能遇到后台重启。只为退出登录刷新一次页面令牌，其他写入不重试。
    const page=await fetch('/',{cache:'no-store',redirect:'error',signal:AbortSignal.timeout(10000)})
    if(!page.ok)throw Error('暂时无法核实登录状态，请刷新后重新退出。')
    const current=new DOMParser().parseFromString(await page.text(),'text/html')
    const token=$('meta[name=session]',current)?.content
    if(!token&&$('#pairForm',current))return {ok:true}
    if(!token)throw Error('无法核实登录状态，请刷新后再试。')
    headers['X-XiaoAI-Session']=token
    res=await fetch('/api/logout',init)
    if(res.status===401)throw Error('退出未完成，请刷新页面后重新退出。')
  }
  if(res.status===401){
    if(mode==='mobile'){dirty=false;location.reload()}
    throw Error('页面会话已失效，请重新加载。')
  }
  const data=await res.json()
  if(!res.ok) throw Error(data.error||'请求失败，请稍后重试。')
  return data
}
function showDialog(title,body,submit,callback,danger=false){
  dialog.innerHTML=`<form id="panel">${head(title,smallBtn('close','close','关闭'),'dialog-title')}
    ${body}<p class="warn" role="alert" hidden></p>
    <div class="end">${btn('back','返回',null,'secondary')}<button class="btn ${danger?'danger':'primary'}" id="submit">${submit}</button></div></form>`
  $('#close').onclick=$('#back').onclick=()=>dialog.close()
  dialog.oncancel=e=>{if(busy)e.preventDefault()}
  $('#panel').onsubmit=async e=>{
    e.preventDefault()
    if(busy)return
    const b=$('#submit'), warning=$('.warn',dialog), label=b.textContent
    busy=true
    warning.hidden=true
    b.textContent='处理中…'
    $$('button,input,select',dialog).forEach(x=>x.disabled=true)
    try {
      const result=await callback()
      if(result && result.next){result.next();return}
      dialog.close()
      dirty=false
      if(result)toast(result)
      await load()
    } catch(err){
      warning.hidden=false;warning.textContent=err.message
      b.textContent=label
    } finally{
      busy=false
      $$('button,input,select',dialog).forEach(x=>x.disabled=false)
    }
  }
  if(!dialog.open)dialog.showModal()
}
function confirmAction(title,desc,label,cb,danger=false){
  showDialog(title,`<p class="detail">${html(desc)}</p>`,label,cb,danger)
}
function sidebar(open){
  document.body.classList.toggle('expanded',open)
  $('#shade').hidden=!open
  $('#menu').setAttribute('aria-expanded',String(open))
}
$('#nav').innerHTML=Object.entries(menu).map(([id,text])=>{
  const section={overview:'总览',devices:'家庭管理',preview:'工具与维护'}[id]
  return `${section?`<small>${section}</small>`:''}<a href="#${id}" id="nav-${id}">${icon(id,19)}${text}</a>`
}).join('')
$('#host').innerHTML=`${icon('screen',19)}<span>家庭主机</span><span class="localmark">${mode==='mobile'?'局域网':'本机'}</span>`
if(mode==='mobile'){
  $('footer').insertAdjacentHTML('afterbegin',btn('logout','退出登录','logout','secondary'))
  $('#logout').onclick=async()=>{
    if(dirty&&!window.confirm('退出会放弃尚未保存的设置，继续吗？'))return
    try{
      await api('logout',{})
      dirty=false
      location.reload()
    }catch(err){toast(err.message)}
  }
  window.addEventListener('pageshow',event=>{if(event.persisted)location.reload()})
}

function connectPhone(){
  if(mode!=='local'||mobilePanel.open)return
  mobilePanel.innerHTML=`${head('连接手机',smallBtn('closePhone','close','关闭'),'mobileTitle')}
    <div id="phoneBody"><p class="detail">正在检查局域网连接…</p></div>
    <p class="warn" role="alert" hidden></p>`
  const body=$('#phoneBody'), warning=$('.warn',mobilePanel)
  let ticker,poll,version=0
  function stop(){
    clearInterval(ticker)
    clearInterval(poll)
  }
  function close(){
    stop()
    version++
    mobilePanel.replaceChildren()
  }
  $('#closePhone').onclick=()=>mobilePanel.close()
  mobilePanel.addEventListener('close',close,{once:true})
  mobilePanel.showModal()

  async function run(action='',payload){
    const current=++version
    warning.hidden=true
    $$('button,input',body).forEach(b=>b.disabled=true)
    try{
      const result=await api('mobile'+action,payload)
      if(!mobilePanel.open||current!==version)return
      if(action==='/code')showCode(result)
      else if((action==='/rename'||action==='/remove')&&result.enabled&&result.online===!!$('#generate',body)){
        showSessions(result,action==='/rename'?payload.id:null)
      }else render(result)
    }catch(err){
      if(!mobilePanel.open||current!==version)return
      warning.textContent=err.message
      warning.hidden=false
      if(!action){
        body.innerHTML=btn('retryPhone','重试','refresh','secondary')
        $('#retryPhone').onclick=()=>run()
      }
    }finally{
      if(current===version)$$('button,input',body).forEach(b=>b.disabled=false)
    }
  }
  function showSessions({count,sessions=[]},saved){
    $('#phoneCount',body).textContent=count
    const list=$('#pairedDevices',body)
    if(!list)return
    // 配对码轮询和单台设备操作只更新列表，保留未提交的设备名和正在显示的配对码。
    const old=new Map([...list.children].map(row=>[row.dataset.id,row]))
    for(const item of sessions){
      let row=old.get(item.id)
      old.delete(item.id)
      if(!row){
        row=document.createElement('li')
        row.dataset.id=item.id
        list.append(row)
      }
      if(item.id===saved||!$('form',row))showDevice(row,item)
    }
    for(const row of old.values())row.remove()
    list.parentElement.hidden=!sessions.length
  }
  function showDevice(row,item){
    const {id,name,browser,last_seen,expires_at}=item
    const now=Date.now()/1000
    const minutes=Math.floor((now-last_seen)/60)
    const seen=minutes<1?'刚刚':minutes<60?minutes+' 分钟前':minutes<1440?Math.floor(minutes/60)+' 小时前':fmt(last_seen,true).slice(0,11)+' '
    const left=expires_at-now
    const remaining=left<=0?'已过期':left<86400?'剩余不足 1 天':'剩余 '+Math.ceil(left/86400)+' 天'
    row.innerHTML=`${tile('phone')}
      <div class="pairedInfo"><strong><bdi>${html(name)}</bdi></strong>
      <small>${html(browser)} · ${seen}访问 · <span title="${fmt(expires_at,true)} 到期">${remaining}</span></small></div>
      <button type="button" class="textbtn rename" aria-label="重命名「${html(name)}」">重命名</button>
      <button type="button" class="textbtn red" aria-label="撤销「${html(name)}」">撤销</button>`
    $('.red',row).onclick=()=>{
      if(window.confirm(`确定撤销「${name}」的授权吗？这个浏览器需要重新配对，其他设备不受影响。`))run('/remove',{id})
    }
    $('.rename',row).onclick=()=>{
      row.innerHTML=`<form>
        <input type="text" aria-label="设备名称" required placeholder="设备名称，最多 32 个字符" autocomplete="off">
        <button type="button" class="textbtn">取消</button>
        <button type="submit" class="btn primary">保存</button></form>`
      const input=$('input',row)
      input.value=name
      input.focus()
      input.select()
      input.oninput=()=>input.setCustomValidity('')
      const cancel=()=>{
        warning.hidden=true
        showDevice(row,item)
        $('.rename',row).focus()
      }
      $('button',row).onclick=cancel
      input.onkeydown=e=>{
        if(e.key==='Escape'&&!e.isComposing){e.preventDefault();cancel()}
      }
      $('form',row).onsubmit=e=>{
        e.preventDefault()
        const value=input.value.trim()
        if(!value||[...value].length>32){
          input.setCustomValidity('设备名称应为 1 到 32 个字符。')
          input.reportValidity()
        }else if(value===name)cancel()
        else run('/rename',{id,name:value})
      }
    }
  }
  function showCode({code,ttl}){
    stop()
    const target=$('#phoneCode')
    const deadline=Date.now()+ttl*1000
    target.hidden=false
    target.innerHTML='<strong></strong><small></small>'
    $('strong',target).textContent=code.slice(0,4)+' '+code.slice(4)
    $('#generate').textContent='重新生成配对码'
    function expire(text){
      stop()
      target.textContent=text
      $('#generate').textContent='生成配对码'
    }
    function tick(){
      const left=Math.ceil((deadline-Date.now())/1000)
      if(left<=0)return expire('配对码已过期，请重新生成。')
      $('small',target).textContent=`一次有效 · ${Math.floor(left/60)}:${String(left%60).padStart(2,'0')} 后过期`
    }
    let polling=false
    ticker=setInterval(tick,1000)
    poll=setInterval(async()=>{
      if(polling||document.hidden||$('#generate')?.disabled)return
      const current=version
      polling=true
      try{
        const status=await api('mobile')
        if(!mobilePanel.open||current!==version||!target.isConnected)return
        if(!status.online||!status.enabled)return render(status)
        if(!status.code_active||String(status.count)!==$('#phoneCount',body).textContent)showSessions(status)
        if(!status.code_active)expire('配对码已使用或失效。')
      }catch{
        if(current===version&&target.isConnected)expire('暂时无法核实配对状态，请重新打开弹窗。')
      }finally{polling=false}
    },4000)
    tick()
  }
  function render(status){
    const {configured,enabled,online,url,qr,fingerprint}=status
    stop()
    if(!configured){
      body.innerHTML=`<div class="phoneStatus">${chip('尚未配置','idle')}</div>
        <p class="detail">手机访问默认关闭。请在运行管理后台的电脑上设置环境变量，再重启管理后台。</p>
        <div class="summary"><code>HOME_VOICE_ROUTER_LAN_CIDR=192.168.1.10/24</code></div>
        ${info('请将示例替换为本机的局域网 IPv4 地址和子网前缀长度。只在可信家庭网络中开启手机访问。')}`
      return
    }
    const ready=enabled&&online
    body.innerHTML=`<div class="phoneStatus">${chip(ready?'已开启':enabled?'等待连接':'已关闭',ready?'ok':'idle')}
      <span aria-live="polite">有效登录 <b id="phoneCount"></b> 个</span></div>
      ${ready?`<div class="phoneAddress">
        ${qr?'<img width="124" height="124" src="/assets/phone-qr.svg" alt="手机登录网址二维码">':''}
        <div><strong>让手机和电脑连接同一局域网</strong>
          <p class="detail">${qr?'扫码或':''}在手机浏览器打开下方地址，再输入一次性配对码。</p>
          <code>${html(url)}</code></div></div>
        <details><summary>核对证书 SHA-256 指纹 ${icon('down',16)}</summary>
          <p class="detail">如果浏览器提示证书不受信任，请核对证书详情。指纹不一致或无法核实时，请勿输入配对码。</p>
          <code>${html(fingerprint)}</code></details>
        <div id="phoneCode" hidden></div>
        ${btn('generate','生成配对码','phone')}
        ${info('配对后可查看对话记录、控制已绑定的音箱，管理任务、记忆、识别引擎和系统设置。授权有效期为 90 天，重启后台后仍有效。')}`:
        `<p class="detail">${enabled?'局域网服务尚未就绪，请检查主机网络、地址和 HTTPS 端口，稍后刷新。':'手机访问已关闭。本机控制台仍可正常使用。'}</p>`}
      <section id="pairedSection" hidden>
        <h3>已配对设备 <small>每个浏览器独立授权</small></h3>
        <ul id="pairedDevices"></ul>
      </section>
      <div class="phoneActions">
        ${enabled?btn('revoke','撤销所有手机',null,'textbtn red'):''}
        ${enabled&&!online?btn('retryPhone','刷新','refresh','secondary'):''}
        ${btn('togglePhone',enabled?'关闭手机访问':'开启手机访问',null,enabled?'secondary':'primary')}</div>`
    showSessions(status)
    const qrImage=$('img',body)
    if(qrImage)qrImage.onerror=()=>{
      if(!body.contains(qrImage))return
      qrImage.remove()
      $('.phoneAddress .detail',body).textContent='在手机浏览器打开下方地址，再输入一次性配对码。'
    }
    if(ready)$('#generate').onclick=()=>run('/code',{})
    if(enabled&&!online)$('#retryPhone').onclick=()=>run()
    if(enabled)$('#revoke').onclick=()=>{
      if(window.confirm('确定让所有手机退出登录并作废配对码吗？'))run('/revoke',{})
    }
    $('#togglePhone').onclick=()=>{
      if(!enabled||window.confirm('确定关闭手机访问并让所有手机退出登录吗？'))run('/toggle',{enabled:!enabled})
    }
  }
  run()
}
window.addEventListener('pagehide',()=>{if(mobilePanel.open)mobilePanel.close()})
$('#menu').innerHTML=icon('menu',21)
$('#menu').onclick=()=>sidebar(true)
$('#shade').onclick=$('#sidebar').onclick=()=>sidebar(false)
matchMedia('(max-width: 1010px)').addEventListener('change',()=>sidebar(false))
window.addEventListener('keydown',e=>{if(e.key==='Escape')sidebar(false)})
function route(){
  if(mobilePanel.open)mobilePanel.close()
  if(dialog.open&&!busy)dialog.close()
  page=Object.hasOwn(menu,location.hash.slice(1))?location.hash.slice(1):'overview'
  $('#title').textContent=menu[page]
  document.title=menu[page]+' · 语音控制台'
  $$('nav a').forEach(a=>a.removeAttribute('aria-current'))
  $('#nav-'+page).setAttribute('aria-current','page')
  dirty=false
  window.scrollTo(0,0)
  load()
}
function asr(data){
  disposePage=mountASR(data,{view,api,html,chip,btn,tile,head,table,ms,showDialog,confirmAction,
    setDirty:v=>{dirty=v},showLogs:()=>{logType='asr';location.hash='logs'}})
}
function showHistory(data){
  disposePage=mountHistory(data,{view,api,html,chip,btn,empty,fmt,ms,confirmAction,dialog,toast,routeLabel,requestResult})
}
function refreshControl(){
  return `<span id="sync">${loaded?.ts?'更新于 '+fmt(loaded.ts):''}</span>${smallBtn('refresh','refresh','刷新数据')}`
}
function failure(message){
  view.innerHTML=`<div class="card">${empty('暂时无法显示',message,'info')}<div class="center">${btn('retry','重新加载','refresh','secondary')}</div></div>`
  $('#retry').onclick=()=>location.reload()
}
async function load(silent=false){
  if(silent&&!['overview','tasks'].includes(page))return
  if(silent&&(busy||dialog.open||document.hidden)){
    clearTimeout(timer);timer=setTimeout(()=>load(true),30000);return
  }
  const n=++seq
  clearTimeout(timer)
  if(!silent){
    disposePage?.();disposePage=null
    loaded=null
    tools.innerHTML=''
    view.innerHTML='<div class="loading">正在读取数据…</div>'
    view.setAttribute('aria-busy','true')
  }
  try {
    const music=page==='music'?await import('./music.js'):null
    if(n!==seq)return
    const data=page==='preview'?{}:await api(page)
    if(n!==seq)return
    if(silent && (dialog.open||busy))return
    if(page==='overview'&&silent&&loaded&&
       data.metrics.router.filter(r=>data.ts-r.ts<=hours*3600).length===loaded.metrics.router.filter(r=>loaded.ts-r.ts<=hours*3600).length&&
       JSON.stringify({...data,ts:0})===JSON.stringify({...loaded,ts:0})){
      loaded=data
      $('#sync').textContent='更新于 '+fmt(data.ts)
      return
    }
    if(page==='tasks'&&silent&&JSON.stringify(data)===JSON.stringify(loaded))return
    loaded=data
    tools.innerHTML=page==='preview'?'':refreshControl()
    if($('#refresh'))$('#refresh').onclick=()=>{
      if(dirty&&!window.confirm('刷新会放弃尚未保存的设置，继续吗？'))return
      dirty=false;load()
    }
    if(music)disposePage=music.mountMusic(data,{view,api,html,chip,btn,tile,head,empty,fmt,smallBtn,confirmAction,dialog,toast})
    else ({overview,devices,tasks,memory,preview,asr,history:showHistory,logs,settings})[page](data)
  }catch(err){if(n===seq){loaded=null; failure(err.message)}}
  finally{
    if(n===seq){
      view.removeAttribute('aria-busy')
      if(['overview','tasks'].includes(page))timer=setTimeout(()=>load(true),30000)
    }
  }
}
const routes = {
  music:['音乐助手','mic','aqua'],
  local_time:['本地报时与日期','bolt','aqua'],
  web:['联网搜索','globe','violet'], local:['本地规则','bolt','aqua'],home:['智能家居','home','blue'],
  chat:['日常对话','chat','rose'],overview:['设备总览','devices','blue'],sensor:['传感器查询','activity','blue'],
  relative:['相对调节','layers','blue'],followup:['连续对话','chat','blue'],native:['原生工具','mic','orange'],
  native_result:['原生工具回传','mic','orange'],schedule_blocked:['定时拦截','tasks','orange'],
  schedule_create:['创建定时','tasks','orange'],schedule_list:['查询定时','tasks','orange'],schedule_cancel:['取消定时','tasks','orange'],
  memory:['长期记忆','memory','rose'], memory_save:['保存记忆','memory','rose'],memory_get:['查询记忆','memory','rose'],
  memory_list:['记忆清单','memory','rose'],memory_apply:['应用偏好','memory','rose'],memory_clear:['清空记忆','memory','rose'],
  memory_forget:['删除记忆','memory','rose'],busy:['请求繁忙','activity','orange'],other:['其他请求','layers','gray']
}
const routeLabel = r=>(routes[r]||routes.other)[0]
const category = route=>route==='web'?0:['local','local_time','music'].includes(route)?1:['home','overview','sensor','relative','followup'].includes(route)?2:route.startsWith('schedule')?3:4
const grouping=['联网搜索','本地规则','智能家居','定时任务','其他请求']
const paths={direct:'直接搜索',cache:'缓存命中',normal:'模型检索',timeout:'联网超时'}
const outcomes={
  ok:['已完成','ok'],verified:['已核实','ok'],sent:['已发送','idle'],unconfirmed:['未确认','bad'],
  failed:['失败','bad'],partial:['部分完成','warned'],unavailable:['不可用','bad'],timeout:['超时','bad'],
  empty:['无结果','idle'],blocked:['已拦截','idle'],pending:['待确认','warned'],busy:['繁忙','warned'],
  queued:['已登记','ok'],cancelled:['已取消','idle'],unknown:['未知','idle'],disabled:['已关闭','idle']
}
const stages={
  search:['联网搜索','检查联网服务和搜索设置。'],fetch:['读取网页','检查目标网页是否可用，或换一个来源。'],
  model:['模型请求','检查模型配置和网络连接。'],read:['读取设备','在 Home Assistant 中检查设备状态和可见范围。'],
  write:['发送指令','先核对实际设备状态，再决定是否重新操作。'],
  readback:['回读状态','先检查设备是否已执行，避免重复发送指令。'],
  scope:['权限校验','检查设备归属、可见范围和允许的操作。'],
  storage:['本机存储','检查可用磁盘空间和数据目录权限。'],
  scheduler:['定时调度','先查看待执行任务和执行记录。'],admission:['接收请求','当前请求较多，请稍后再试。']
}
function requestResult(row){
  if(row.outcome&&row.outcome!=='ok')return outcomes[row.outcome]||outcomes.unknown
  if(row.route==='schedule_blocked')return outcomes.blocked
  if(row.path==='timeout'||['TimeoutError','ReadTimeout','ConnectTimeout'].includes(row.status))return outcomes.timeout
  if(row.status==='Invalid')return outcomes.blocked
  if(row.status!=='ok')return outcomes.failed
  return row.outcome?outcomes.ok:['已响应','idle']
}
function webPath(row){
  if(row.path==='normal'&&row.search_calls===0&&row.fetch_calls===0)return '未调用联网工具'
  return paths[row.path]||''
}
function requestDetails(row){
  const [name,sym,tone]=routes[row.route]||routes.other
  const stage=stages[row.stage],path=webPath(row)
  const hint=({
    empty:({
      schedule_list:'没有符合本次查询条件的待执行任务。',
      schedule_cancel:'没有找到匹配的待执行任务，本次没有取消任何任务。'
    })[row.route]||'未查到匹配的内容，请换个说法。',
    disabled:'请核对系统设置中对应的功能开关。'
  })[row.outcome]||stage?.[1]||({
    sent:'指令已发送，未核实设备状态。',unconfirmed:'请先检查设备状态，避免重复操作。',
    queued:'任务已登记，到点后请在「定时执行」查看结果。',pending:'等待语音确认，尚未执行。',
    busy:'请求繁忙，请稍后再试。'
  })[row.outcome]||(!row.outcome?'旧日志仅记录请求处理状态，无法核实实际执行结果。':'')
  const item=(title,value,count)=>`<div><dt>${title}</dt>
    <dd>${count!=null?`<small>${ms(count)} 次</small>`:''}${value}</dd></div>`
  const duration=(title,value,count)=>item(title,ms(value)+' ms',count)
  dialog.innerHTML=`${head('请求详情',smallBtn('close','close','关闭'),'dialog-title')}
    <div class="requestTitle">${tile(sym,tone)}<div><strong>${name}</strong><small>${timeLabel(row)}</small></div>
    ${chip(...requestResult(row))}</div>
    <dl class="requestMetrics">
      ${stage?item('问题环节',stage[0]):''}
      ${path?item('联网方式',path):''}
      ${duration('模型',row.llm,row.model_calls)}
      ${duration('智能家居',row.ha)}
      ${duration('联网合计',row.web)}
      ${row.search_calls!=null?duration('搜索',row.search_ms,row.search_calls)+duration('网页抓取',row.fetch_ms,row.fetch_calls):''}
      ${duration('Router 总耗时',row.ms)}
    </dl>
    ${hint?info(hint):''}
    <p class="metricNote">耗时仅覆盖 Router，语音识别单独计时。</p>`
  $('#close',dialog).onclick=()=>dialog.close()
  dialog.oncancel=null
  dialog.showModal()
}
function table(headers,rows,caption,style=''){
  return `<div class="scroll" role="region" aria-label="${caption}，可左右滑动" tabindex="0"><table class="${style}" aria-label="${caption}"><thead><tr>${headers.map(t=>`<th>${t}</th>`).join('')}</tr></thead><tbody>${rows.join('')}</tbody></table></div>`
}
function requestTable(data,details=false){
  if(!data.length)return empty('暂无匹配的请求','换个筛选条件，或等下一次语音请求。','logs')
  return table(['请求类型','时间',...(details?['模型','家居','联网']:[]),'处理耗时','处理结果'],data.map(row=>{
    const [name,sym,tone]=routes[row.route]||routes.other,path=webPath(row)
    return `<tr><td><button type="button" class="inline" aria-haspopup="dialog" aria-label="查看${name}请求详情 ${timeLabel(row)}">
    ${tile(sym,tone)}${name}${path?`<small>${path}</small>`:''}</button></td>
    <td>${timeLabel(row)}</td>${details?['llm','ha','web'].map(k=>`<td>${ms(row[k])} ms</td>`).join(''):''}
    <td>${ms(row.ms)} ms</td><td>${chip(...requestResult(row))}${icon('right',15)}</td></tr>`
  }),'路由请求','requests')
}
function bindRequests(rows){
  $$('.requests tbody tr',view).forEach((tr,i)=>tr.onclick=()=>requestDetails(rows[i]))
}

const colors=['#605cf3','#44c8b3','#60a4fa','#ffb967','#b799ee']
function donut(rows){
  if(!rows.length)return empty('这段时间没有路由请求')
  const totals=grouping.map(()=>0)
  rows.forEach(r=>totals[category(r.route)]++)
  let offset=0
  const circles=totals.map((n,i)=>{
    const pct=n*100/rows.length
    const dash=Math.max(0,pct-(pct===100?0:0.65))
    const arc=`<circle cx="90" cy="90" r="74" fill="none" stroke="${colors[i]}" stroke-width="19" pathLength="100" stroke-dasharray="${dash} ${100-dash}" stroke-dashoffset="${-offset}" transform="rotate(-90 90 90)"/>`
    offset+=pct
    return arc
  }).join('')
  return `<div class="dist"><div class="donut"><svg viewBox="0 0 180 180" aria-hidden="true">${circles}</svg>
    <div><b>${rows.length}</b><small>总请求</small></div></div>
    <ul>${grouping.map((group,i)=>`<li title="${(totals[i]/rows.length*100).toFixed(1)}%"><svg width="9" height="9" aria-hidden="true"><circle cx="4.5" cy="4.5" r="4.5" fill="${colors[i]}"/></svg>${group}<b>${totals[i]}</b></li>`).join('')}</ul></div>`
}
function lineChart(rows){
  const box=$('#graph')
  if(!box)return
  const points=rows.slice(0,samples).reverse()
  if(!points.length){ box.innerHTML=empty('这段时间没有路由请求');return }
  const w=Math.max(240,box.clientWidth),h=box.clientHeight
  const peak=Math.max(40,...points.map(p=>p.ms))
  const base=10**Math.floor(Math.log10(peak/4))
  const step=Math.ceil(peak/4/base)*base
  const x=i=>points.length===1?w/2:43+(w-69)*i/(points.length-1)
  const y=v=>h-29-(h-43)*v/(step*4)
  const grid=Array.from({length:5},(_,i)=>`<text x="0" y="${y(step*i)+4}">${step*i}</text>
    <path d="M40 ${y(step*i)}H${w-12}" stroke="#e4e8f2" stroke-dasharray="${i?'4 4':'none'}"/>`).join('')
  const last=points.length-1
  const total=Math.max(2,Math.min(6,Math.floor(w/78),points.length))
  const indexes=new Set(Array.from({length:total},(_,i)=>Math.round(last*i/(total-1))))
  let curve=`M${x(0)} ${y(points[0].ms)}`
  points.slice(1).forEach(({ms},i)=>{
    const dx=(x(i+1)-x(i))*.39
    curve+=` C${x(i)+dx} ${y(points[i].ms)} ${x(i+1)-dx} ${y(ms)} ${x(i+1)} ${y(ms)}`
  })
  box.innerHTML=`<svg viewBox="0 0 ${w} ${h}" role="img" aria-label="按先后顺序排列的最近 ${points.length} 条路由请求耗时，单位毫秒">
  <defs><linearGradient id="area" x2="0" y2="1"><stop stop-color="#6966ff" stop-opacity=".22"/><stop offset="1" stop-color="#817aff" stop-opacity=".015"/></linearGradient></defs>
  ${grid}
  <path d="${curve}L${x(last)} ${y(0)}H${x(0)}Z" fill="url(#area)"/>
  <path d="${curve}" fill="none" stroke="#605cf4" stroke-width="2.6"/>
  ${points.map((p,i)=>`<circle cx="${x(i)}" cy="${y(p.ms)}" r="${i===last?4:2.8}" stroke="#605cf4" stroke-width="2" fill="#fff"/>`).join('')}
  ${[...indexes].map(i=>`<text text-anchor="middle" x="${x(i)}" y="${h-3}">${fmt(points[i].ts)}</text>`).join('')}
  </svg><div class="tooltip" hidden></div>`
  const tooltip=$('.tooltip',box)
  box.onpointermove=e=>{
    const i=Math.max(0,Math.min(last, Math.round((e.clientX-box.getBoundingClientRect().left-x(0))*last/(w-69))))
    const p=points[i]
    tooltip.hidden=false
    tooltip.classList.toggle('right',i<last/2)
    tooltip.textContent=`${timeLabel(p)}　${routeLabel(p.route)}　${ms(p.ms)} ms`
    $$('circle',box).forEach((dot,k)=>dot.setAttribute('r',i===k?5:2.8))
  }
  box.onpointerleave=()=>{tooltip.hidden=true;$$('circle',box).forEach((dot,k)=>dot.setAttribute('r',k===last?4:2.8))}
}
function serviceList(services){
  return services.map(s=>`<div class="service">${tile(s.key,s.key==='router'?'violet':'aqua')}
    <div><strong>${s.key==='router'?'Router 路由服务':'ASR 语音识别'}</strong>
    <small>端口 ${s.port}${s.pid?`<span class="sep"></span>PID ${s.pid}`:''}</small></div>
    ${s.online===null?chip('未知','idle'):s.online?chip('运行中'):chip('已离线','bad')}</div>`).join('')
}
function overview(d){
  if(mode==='local'){
    tools.insertAdjacentHTML('beforeend',btn('phone','连接手机','phone','secondary'))
    $('#phone').onclick=connectPhone
  }
  tools.insertAdjacentHTML('beforeend',btn('add','新建任务','plus'))
  $('#add').onclick=newTask
  const all=d.metrics.router
  const rows=all.filter(r=>d.ts-r.ts<=hours*3600)
  const avg=rows.length?Math.round(rows.reduce((sum,r)=>sum+r.ms,0)/rows.length):null
  const metrics=[
    ['devices','layers','blue','接入设备',d.devices,'台',d.entities==null?'当前设备清单不可用':d.entities+' 个实体'],
    ['tasks','calendar','orange','待执行任务',d.tasks,'项','当前定时任务数'],
    ['logs','chat','violet','路由请求',rows.length,'次','近 '+hours+' 小时的 Router 日志条数'],
    ['logs','bolt','aqua','平均响应',avg,'ms','近 '+hours+' 小时 Router 平均处理时间']
  ]
  view.innerHTML=`
  <div class="split">
    <section class="hero">
      <img src="/assets/speaker.svg" alt="" aria-hidden="true">
      <div class="heroText">
        <div class="eyebrow">${icon('asr',17)} HOME VOICE ROUTER</div>
        <div class="heroName">家庭语音助手</div>
        <p>${html(d.area)}<span class="sep"></span>${html(d.model)}</p>
        <a class="btn primary" href="#preview">${icon('preview',17)}指令调试</a>
      </div>
    </section>
    <section class="card servicebox">
      ${head('服务状态',link('settings','管理'))}${serviceList(d.services)}
    </section>
  </div>
  <div class="stats">${metrics.map(([id,sym,tone,name,num,unit,title])=>`<a href="#${id}" class="card metric" title="${html(title)}">
     ${tile(sym,tone)}<div><span>${name}</span><strong>${ms(num)}<small>${unit}</small></strong></div>${icon('right',15)}</a>`).join('')}</div>
  <div class="split">
    <section class="card chart">${head('响应耗时 <small>ms</small>',options('samples',[[10,'最近 10 次'],[20,'最近 20 次'],[40,'最近 40 次']],samples))}
      <div id="graph"></div></section>
    <section class="card chart">${head('路由分布',options('range',[[24,'近 24 小时'],[168,'近 7 天']],hours))}${donut(rows)}</section>
  </div>
  <section class="card listcard">${head('最近请求',link('logs','全部日志'))}${requestTable(all.slice(0,5))}</section>`
  bindRequests(all)
  $('#samples').onchange=e=>{samples=+e.target.value;lineChart(all)}
  $$('#view a[href="#logs"]').forEach(a=>a.onclick=()=>{logType='router'})
  $('#range').onchange=e=>{hours=+e.target.value;tools.innerHTML=refreshControl();$('#refresh').onclick=()=>load();overview(d)}
  lineChart(all)
}
let resize
window.addEventListener('resize',()=>{
  clearTimeout(resize)
  resize=setTimeout(()=>{if(page==='overview'&&loaded)lineChart(loaded.metrics.router)},100)
})

function deviceIcon(name){
  for(const [word,sym] of [['音箱','devices'],['灯','light'],['天气','weather'],['路由','router'],['插座','plug'],['充电','bolt']])if(name.includes(word))return sym
  return 'wind'
}
function devices(data){
  view.innerHTML=`<section class="card listcard">
    ${head(`已接入设备 <small>${data.length} 台</small>`,`<label class="search">${icon('search',17)}<input id="query" type="search" aria-label="搜索设备和实体" placeholder="搜索设备或实体"></label>`)}
    <div id="catalog"></div></section>
    ${info('仅列出 Router 当前有权访问的设备和实体。展开设备可以查看可用操作，页面不会下发指令。')}`
  function filter(){
    const q=$('#query').value.trim().toLowerCase()
    const match=v=>v.toLowerCase().includes(q)
    $('#catalog').innerHTML=data.map(({name,items})=>{
      const filtered=match(name)?items:items.filter(e=>[e.name,e.domain,...e.ops].some(match))
      if(!filtered.length)return ''
      return `<details ${q?'open':''}><summary>${tile(deviceIcon(name),'blue')}<strong>${html(name)}</strong>
        <small>${filtered.length} 个实体</small>${icon('down',17)}</summary>
        ${table(['实体名称','类型','可用操作'],filtered.map(e=>`<tr><td>${html(e.name)}</td><td>${html(e.domain)}</td>
        <td class="capabilities">${e.ops.length?e.ops.map(op=>`<span>${html(op)}</span>`).join(''):'只读'}</td></tr>`).map(String),'设备能力')}</details>`
    }).join('')||empty('找不到匹配的设备或实体','请尝试更短的名称。','search')
  }
  $('#query').oninput=filter
  filter()
}
function newTask(){
  const open=(text='')=>{
    const examples=['明天早上八点打开空调','十分钟后关风扇','每天晚上十点关灯']
    showDialog('新建定时任务',`<label>定时指令<input id="command" required maxlength="160" placeholder="例如，明早八点打开空调" value="${html(text)}" autofocus></label>
    <div class="prompts">${examples.map(s=>`<button type="button">${s}</button>`).join('')}</div>
    ${info('每条指令包含时间、一台设备和一个动作。使用北京时间，先预览再登记。')}`,'预览任务',async()=>{
      const command=$('#command').value.trim()
      const p=await api('tasks/preview',{text:command})
      return {next(){
        showDialog('核对定时任务',`<div class="summary"><b>${html(p.label)}</b>
          <p>${html(p.device)}　·　${html(p.repeat)}</p><p>下次执行　${fmt(p.due,true)}</p></div>
          ${info('保存后加入本机队列，到点才执行。预览有效期 5 分钟。')}`,'保存任务',async()=>{
            const res=await api('tasks/create',{text:command,revision:p.revision})
            return res.created?`已添加 ${res.task.id} 号任务`:'该任务已存在，未重复添加'
          })
        $('#back').onclick=()=>open(command)
        }}
    })
    $$('.prompts button',dialog).forEach(b=>b.onclick=()=>{$('#command').value=b.textContent;$('#command').focus()})
  }
  open()
}
function tasks(data){
  tools.insertAdjacentHTML('beforeend',btn('add','新建任务','plus'))
  $('#add').onclick=newTask
  view.innerHTML=`<section class="card listcard">${head('待执行任务 <small>'+data.length+' 项</small>',link('logs','执行记录'))}
  ${data.length?table(['编号','任务内容','下次执行','重复规则','操作'],data.map(t=>`<tr>
    <td>#${t.id}</td><td><strong>${html(t.label)}</strong></td><td>${fmt(t.due,true)}</td><td>${html(t.repeat)}</td>
    <td><button type="button" class="textbtn red" data-id="${t.id}">取消任务</button></td></tr>`),'当前任务'):
    empty('还没有定时任务','点击“新建任务”，也可以直接对音箱说“十分钟后关风扇”。','calendar')}</section>
    ${info('任务按北京时间执行，Router 和 Home Assistant 需要保持在线。取消周期任务会同时取消后续重复。')}`
  $$('.listcard button[data-id]').forEach(b=>b.onclick=()=>{
    const t=data.find(row=>row.id===Number(b.dataset.id))
    confirmAction('取消定时任务',`确定取消 ${t.id} 号任务「${t.description}」？${t.repeat!=='仅一次'?'以后也不会再重复。':''}`,'取消任务',async()=>{
      await api('tasks/cancel',{id:t.id,due:t.due})
      return '已取消定时任务'
    },true)
  })
  $('.listcard .link').onclick=()=>{logType='jobs'}
}
const slots=[
  ['name','称呼','chat','小明'],['drink','喜欢的饮品','memory','咖啡'],['music','喜欢的音乐','asr','民谣'],
  ['temperature','空调温度','wind','26','度'],['brightness','挂灯亮度','light','40','%'],
  ['speed','风扇风速','wind','50','%'],['volume','音箱音量','devices','30','%']
]
function memory(data){
  const saved=Object.fromEntries(data.map(r=>[r.slot,r]))
  const open=key=>{
    const [slot,label,sym,example,unit]=slots.find(r=>r[0]===key)
    const item=saved[key]
    const value=item?.value.replace(/[度%]$/,'')||''
    showDialog((item?'编辑':'添加')+'记忆',`<label>${label}${unit?' ('+unit+')':''}
    <input type="text" id="value" ${unit?'inputmode="decimal"':''} value="${html(value)}" placeholder="例如，${example}" required maxlength="12" autofocus></label>
    ${info(unit?'只输入数字，保存时会检查当前设备的权限和取值范围。此操作不会调节设备。':'仅限 1 到 12 个汉字或英文字母。请勿填写隐私、账号或密码。')}`,'保存记忆',async()=>{
      await api('memory/save',{slot,value:$('#value').value.trim(),revision:item?.revision||''})
      return '已保存'+label
    })
  }
  view.innerHTML=`<section class="card listcard">${head('本机偏好 <small>'+data.length+' / 7</small>',link('settings','记忆设置'))}
    ${slots.map(([key,label,sym])=>{
      const item=saved[key]
      return `<div class="pref">${tile(sym)}<strong>${label}</strong><span class="${!item?'muted':''}">${item?html(item.value):'未设置'}</span>
      <div class="inline">${item?`<button class="textbtn red" data-del="${key}">删除</button>`:''}<button class="textbtn" data-edit="${key}">${icon(item?'edit':'plus',15)}${item?'编辑':'添加'}</button></div></div>`
    }).join('')}</section>
    ${info('同一台音箱的使用者共享这些偏好。保存只会更新本机记录。要实际使用偏好，请说“把空调调到我喜欢的温度”。')}`
  $$('[data-edit]').forEach(b=>b.onclick=()=>open(b.dataset.edit))
  $$('[data-del]').forEach(b=>b.onclick=()=>{
    const item=saved[b.dataset.del]
    confirmAction('删除记忆',`要删除「${item.label}」吗？此操作无法撤销。`,'删除记忆',async()=>{
      await api('memory/forget',{slot:item.slot,revision:item.revision});return '已删除记忆'
    },true)
  })
}
function preview(){
  const examples=[
    ['home','设备控制','把空调调到二十六度',''],['chat','连续对话','再降一度','打开空调'],
    ['globe','联网搜索','今天有什么科技新闻',''],['tasks','定时任务','明早八点打开空调',''],
    ['memory','长期记忆','记住我喜欢空调二十六度','']]
  view.innerHTML=`<div class="split editor">
    <section class="card">${head('离线路由预览',chip('不会执行','idle'))}
    <form id="trial"><label>上一句 <small>选填</small><input id="previous" maxlength="180" placeholder="用于测试连续对话，例如“打开空调”"></label>
    <label>当前指令<input id="instruction" maxlength="180" placeholder="输入你会对音箱说的话" required autofocus></label>
    <div class="end">${btn('reset','清空',null,'secondary')}<button id="test" class="btn primary">${icon('preview',17)}预览路由</button></div></form>
    <div class="summary" id="answer" role="status" hidden></div>
    ${info('只运行本地解析逻辑，不联网、不调用大模型，也不会控制设备、保存记忆或创建定时任务。')}</section>
    <section class="card">${head('试试这些指令')}${examples.map(([sym,title,text],i)=>`<button class="sample" data-index="${i}">${icon(sym)}<span>${title}<small>${text}</small></span>${icon('right',15)}</button>`).join('')}</section>
    </div>`
  const previous=$('#previous'), instruction=$('#instruction'), answer=$('#answer'),submit=$('#test')
  let turn=0
  function clear(){turn++;answer.hidden=true;answer.textContent='';submit.disabled=false}
  $('#trial').oninput=clear
  $('#reset').onclick=()=>{previous.value=instruction.value='';clear();instruction.focus()}
  $$('.sample').forEach(b=>b.onclick=()=>{
    clear()
    const example=examples[+b.dataset.index]
    previous.value=example[3];instruction.value=example[2];$('#trial').requestSubmit()
  })
  $('#trial').onsubmit=async e=>{
    e.preventDefault()
    const id=++turn
    submit.disabled=true
    try {
      const response=await api('preview',{text:instruction.value,previous:previous.value})
      if(turn===id)answer.innerHTML='<b>解析结果</b><p>'+html(response.answer)+'</p>'
    }catch(err){if(turn===id)answer.textContent=err.message}
    finally {if(turn===id){answer.hidden=false;submit.disabled=false}}
  }
}
let logType='router'
function logs(data){
  let filter='all',state='all',index=0
  const names={router:'Router 请求',asr:'ASR 识别',jobs:'定时执行'}
  const outcome=row=>logType==='router'?requestResult(row)[0]:logType==='asr'?(row.status==='200'?'正常':'异常'):
    row.status==='verified'?'已核实':row.status==='missed'?'已错过':'异常'
  function render(){
    const rows=data[logType]
    const types=[...new Set(rows.map(r=>r.route))]
    const results=[...new Set(rows.map(outcome))]
    const matched=rows.filter(r=>(filter==='all'||r.route===filter)&&(state==='all'||state===outcome(r)))
    const part=matched.slice(index*12,index*12+12)
    function other(){
      if(!part.length)return empty('没有匹配的记录','','logs')
      if(logType==='asr')return table(['识别引擎','时间','处理耗时','音频时长','HTTP 状态'],
        part.map(r=>`<tr><td>${engineName(r.provider)}${r.slow==='failed'?' · 在线失败':r.slow?' · 慢请求':r.fallback?' · 备用':''}</td><td>${timeLabel(r)}</td>
          <td>${ms(r.ms)} ms</td><td>${seconds(r.audio_ms)}</td><td>${html(r.status)}</td></tr>`),names.asr)
      return table(['任务编号','时间','执行状态'],part.map(r=>`<tr><td>#${r.id}</td><td>${timeLabel(r)}</td>
        <td>${chip(outcome(r),r.status==='verified'?'ok':'bad')}</td></tr>`),names.jobs)
    }
    view.innerHTML=`<section class="card listcard">
      <div class="filters"><div class="tabs">${Object.entries(names).map(([k,v])=>`<button data-log="${k}" aria-pressed="${k===logType}">${v}</button>`).join('')}</div>
      <div class="inline">${logType==='router'?options('kind',[['all','全部类型'],...types.map(k=>[k,routeLabel(k)])],filter):''}
      ${options('result',[['all','全部状态'],...results.map(k=>[k,k])],state)}</div></div>
      ${logType==='router'?requestTable(part,true):other()}
      <div class="pager"><small>共 ${matched.length} 条</small>${smallBtn('prev','left','上一页')}<span>${index+1} / ${Math.max(1,Math.ceil(matched.length/12))}</span>${smallBtn('next','right','下一页')}</div></section>
      ${info('显示最近 7 天可用的计时与执行记录，每类最多 1,500 条。点击 Router 请求查看阶段耗时和处理结果。')}`
    if(logType==='router')bindRequests(part)
    $('#next').disabled=(index+1)*12>=matched.length
    $('#prev').disabled=index===0
    $('#next').onclick=()=>{index++;render()}
    $('#prev').onclick=()=>{index--;render()}
    if($('#kind'))$('#kind').onchange=e=>{filter=e.target.value;index=0;render()}
    $('#result').onchange=e=>{state=e.target.value;index=0;render()}
    $$('[data-log]').forEach(b=>b.onclick=()=>{logType=b.dataset.log;index=0;filter=state='all';render()})
  }
  render()
}
function settings(data){
  const v=data.values
  const canRestart=data.can_restart===true
  const toggle=(k,name,note)=>`<label class="setting"><span>${name}<small>${note}</small></span><input type="checkbox" role="switch" name="${k}" ${v[k]?'checked':''}></label>`
  const field=(k,name,unit,low,high)=>`<label class="setting"><span>${name}<small>${low} – ${high} ${unit}</small></span>
    <input type="number" name="${k}" value="${v[k]}" min="${low}" max="${high}" required></label>`
  view.innerHTML=`<form id="settings"><div class="columns"><section class="card">${head('联网搜索')}
    ${toggle('web_search','允许联网搜索','为模型提供搜索与网页读取工具')}
    ${toggle('web_fast','快速搜索','公开新闻和版本查询直接检索，再生成摘要')}
    ${field('web_cache_seconds','搜索缓存时间','秒，0 为关闭',0,600)}
    ${field('web_timeout_seconds','联网超时','秒',3,20)}
    </section><section class="card">${head('对话与记忆')}
    <div class="setting"><span>当前模型</span><strong>${html(data.model)}</strong></div>
    ${field('max_tokens','回复长度上限','tokens',1,4096)}
    ${field('history_chars','对话历史长度','字符',1,12000)}
    ${toggle('local_memory','本机长期记忆','关闭后暂停读写，原有记录保留')}
    </section></div>
    <div class="end">${btn('revert','还原修改',null,'secondary')}<button id="apply" class="btn primary" disabled>${canRestart?'保存并重启 Router':'保存设置'}</button></div></form>
    ${canRestart?`<section class="card control">${tile('router')}<div><strong>路由服务</strong><p>仅重启 Router，语音识别服务保持运行。60 秒内有任务到期时暂停重启。</p></div>
    ${btn('restart','重启 Router','refresh','secondary')}</section>`:''}
    ${info(canRestart?'保存会备份并更新 dialogue.yaml，然后重启 Router。应用失败时会尝试恢复原设置。':'保存会备份并更新 dialogue.yaml。请在主机上手动重启 Router 使新配置生效。')}`
  const form=$('#settings')
  const restart=$('#restart')
  function values(){return Object.fromEntries(Object.keys(v).map(k=>[k,typeof v[k]==='boolean'?form.elements[k].checked:form.elements[k].valueAsNumber]))}
  form.oninput=()=>{
    dirty=JSON.stringify(v)!==JSON.stringify(values())
    $('#apply').disabled=$('#revert').disabled=!dirty
    if(restart)restart.disabled=dirty
  }
  form.oninput()
  $('#revert').onclick=()=>{form.reset();form.oninput()}
  form.onsubmit=e=>{
    e.preventDefault()
    const payload={values:values(),revision:data.revision}
    const message=canRestart?'保存后将重启 Router，可能中断当前对话。是否继续？':'保存后需要手动重启 Router。确认写入新设置吗？'
    confirmAction('应用系统设置',message,canRestart?'保存并重启':'保存设置',async()=>{
      await api('settings',payload)
      return canRestart?'已保存设置并重启 Router':'设置已保存，请手动重启 Router'
    })
  }
  if(restart)restart.onclick=()=>confirmAction('重启路由服务','正在处理的语音请求可能中断。确定重启 Router 吗？','重启 Router',async()=>{
    await api('restart',{target:'router'});return 'Router 已重新启动'
  })
}
window.addEventListener('beforeunload',event=>{if(dirty){event.preventDefault();event.returnValue=true}})
window.addEventListener('hashchange',()=>{
  if(dirty&&!window.confirm('离开将放弃尚未保存的设置，继续吗？')){history.replaceState(null,'','#'+page);return}
  route()
})
document.addEventListener('visibilitychange',()=>{if(!document.hidden)load(true)})
route()
