import {icon} from './icons.js'

const states={
  playing:['正在播放','ok'],paused:['已暂停','idle'],idle:['空闲','idle'],
  stopped:['已停止','idle'],unknown:['状态未知','warned']
}
const modes={order:'顺序播放',loop:'列表循环',random:'随机播放',single:'单曲循环',singlePlay:'单曲播放'}
const labels={previous:'上一首',play:'继续播放',pause:'暂停',next:'下一首',track:'播放',random:'随机播放'}
const outcomes={
  sent:'指令已发送，正在更新播放状态。',
  stale:'播放状态、歌曲或授权已变化，请核对后重新操作。',
  blocked:'未发送指令，请检查音箱权限、绑定和本地歌单。',
  busy:'音箱或控制台正忙，本次操作未排队。',
  unavailable:'未能读取音箱或歌单，未发送指令。',
  unconfirmed:'结果未确认，未自动重试。请先核对音箱的实际状态。'
}
function clock(n){
  if(n==null)return '—'
  const pad=x=>String(x).padStart(2,'0')
  const h=Math.floor(n/3600),m=Math.floor(n%3600/60)
  return (h?h+':'+pad(m):m)+':'+pad(n%60)
}

export function mountMusic(initial,ui){
  const {view,api,html,chip,btn,tile,head,empty,fmt,smallBtn,confirmAction,dialog,toast}=ui
  const $=selector=>view.querySelector(selector)
  let snapshot=initial,playlist='Music',query='',page=1
  let active=true,pending=null,sending=false,version=0,tracks=[]
  let lastSelection=null,lastClick=0

  view.innerHTML=`<section class="card musicNow">
      ${head('当前播放','<span id="musicState"></span>')}
      <div id="musicPlayer"></div>
      <div class="musicFooter">
        <div class="musicFacts"></div>
        <div class="musicControls" role="group" aria-label="智能音箱播放控制">
          ${btn('musicPrevious','上一首','previous','secondary')}
          ${btn('musicToggle','播放','play')}
          ${btn('musicSkip','下一首','next','secondary')}
        </div>
      </div>
      <p class="warn" id="musicNotice" role="status" hidden></p>
    </section>
    <section class="card listcard musicLibrary" aria-label="本地歌单">
      <div class="filters musicFilters">
        <div class="musicSources">
          <div class="tabs" role="group" aria-label="选择歌单">
            ${['Music','收藏'].map(name=>`<button type="button" data-playlist="${name}">${name} <small></small></button>`).join('')}
          </div>
          ${btn('musicRandom','随机播放','shuffle','secondary')}
        </div>
        <form id="musicSearch" class="musicSearch" role="search">
          <label class="search">${icon('search',16)}
            <input id="musicQuery" type="search" maxlength="80" autocomplete="off"
              aria-label="搜索本地歌单" placeholder="搜索歌名或歌手">
          </label>
          <button class="btn secondary" type="submit">搜索</button>
        </form>
      </div>
      <div id="musicResults"></div>
    </section>`
  const tabs=[...view.querySelectorAll('[data-playlist]')]
  const input=$('#musicQuery'),box=$('#musicResults')

  function renderTabs(){
    tabs.forEach(button=>{
      const name=button.dataset.playlist
      const row=snapshot.playlists.find(r=>r.name===name)
      button.setAttribute('aria-pressed',String(name===playlist))
      button.querySelector('small').textContent=row?.count??'—'
    })
  }
  function allowed(action){
    return !sending&&snapshot.available&&snapshot.revision&&snapshot.actions?.includes(action)
  }
  function primaryAction(){
    if(snapshot.state==='playing')return 'pause'
    if(snapshot.state==='paused')return 'play'
    return 'track'
  }
  function renderControls(){
    const action=primaryAction()
    const toggle=$('#musicToggle')
    const label=labels[action]
    if(toggle.textContent!==label)toggle.innerHTML=icon(action==='pause'?'pause':'play',17)+label
    toggle.disabled=!allowed(action)||(action==='track'&&!tracks[0]?.selection)
    $('#musicPrevious').disabled=!allowed('previous')
    $('#musicSkip').disabled=!allowed('next')
    const count=snapshot.playlists.find(r=>r.name===playlist)?.count
    $('#musicRandom').disabled=!allowed('random')||!(count>0)
    $('#musicRandom').title=`随机播放整个「${playlist}」歌单`
    box.querySelectorAll('[data-track]').forEach(b=>{
      b.disabled=!allowed('track')||!tracks[b.dataset.track]?.selection
    })
  }
  function renderStatus(){
    const {song,state,position,duration,volume,mode,as_of}=snapshot
    document.querySelector('#sync').textContent=as_of?'更新于 '+fmt(as_of):''
    renderTabs()
    renderControls()
    $('#musicState').innerHTML=snapshot.available?chip(...(states[state]||states.unknown)):chip('未连接','warned')
    $('.musicFooter').hidden=!snapshot.available
    if(!snapshot.available){
      $('#musicPlayer').innerHTML=`<div class="musicHero">
        ${tile('music')}<div class="musicSong"><strong>播放状态暂不可用</strong>
        <span>${html(snapshot.reason)}</span></div></div>`
      return
    }
    const title=song?.title||(state==='idle'||state==='stopped'?'暂无播放':'未提供歌曲信息')
    const artist=song?(song.artist||'未知歌手'):''
    $('#musicPlayer').innerHTML=`<div class="musicHero">
        ${tile('music')}
        <div class="musicSong"><strong>${html(title)}</strong>
          <span>${html([artist,'智能音箱','Songloft 已连接'].filter(Boolean).join(' · '))}</span>
        </div>
      </div>
      ${position!=null&&duration>0?`<div class="musicProgress">
        ${clock(position)}<progress aria-label="播放进度" value="${Math.min(position,duration)}" max="${duration}"></progress>${clock(duration)}
      </div>`:''}`
    $('.musicFacts').innerHTML=`<div>歌单<strong>${html(snapshot.playlist||'—')}</strong></div>
        <div>音量<strong>${volume==null?'—':html(volume)+'%'}</strong></div>
        <div>播放模式<strong>${html(modes[mode]||'—')}</strong></div>`
  }

  function renderResults(result){
    page=result.page
    tracks=result.items
    const {total,items,page_size:size}=result
    const pages=Math.ceil(total/size),start=(page-1)*size
    const summary=query?`“${html(query)}” 匹配 ${total} 首`:`共 ${total} 首`
    box.innerHTML=`<div class="pager">
      <small role="status">${summary}</small>
      ${pages>1?smallBtn('musicPrev','left','上一页')+`<span>${page} / ${pages}</span>`+smallBtn('musicNext','right','下一页'):''}
    </div>`
    if(!items.length){
      box.insertAdjacentHTML('beforeend',empty(query?'没有匹配的歌曲':'歌单为空',
        query?'换个关键词或清空搜索框，查看全部歌曲。':'这份歌单中还没有本地歌曲。','music'))
      return
    }
    box.insertAdjacentHTML('beforeend',`<ol class="musicTracks" aria-label="${html(playlist)} 歌单歌曲" start="${start+1}">
      ${items.map((track,index)=>`<li>
        <span class="musicIndex" aria-hidden="true">${start+index+1}</span>
        <strong>${html(track.title)}</strong><span class="musicArtist">${html(track.artist||'未知歌手')}</span>
        <button class="musicPlay" type="button" data-track="${index}" disabled
          aria-label="播放《${html(track.title)}》 ${html(track.artist)}" title="立即在智能音箱上播放，替换当前队列">${icon('play',17)}</button>
      </li>`).join('')}
    </ol>`)
    if(pages>1){
      $('#musicPrev').disabled=page===1
      $('#musicNext').disabled=page===pages
      $('#musicPrev').onclick=()=>loadLibrary(page-1)
      $('#musicNext').onclick=()=>loadLibrary(page+1)
    }
  }

  async function loadLibrary(requested=1){
    const id=++version
    tracks=[]
    renderControls()
    box.setAttribute('aria-busy','true')
    box.innerHTML='<div class="loading">正在读取本地歌单…</div>'
    try{
      const result=await api('music/search',{playlist,query,page:requested})
      if(active&&id===version)renderResults(result)
    }catch(err){
      if(!active||id!==version)return
      box.innerHTML=`${empty('暂时无法读取歌单',err.message,'info')}
        <div class="center">${btn('musicRetry','重试','refresh','secondary')}</div>`
      $('#musicRetry').onclick=()=>loadLibrary(requested)
    }finally{
      if(active&&id===version){
        box.removeAttribute('aria-busy')
        renderControls()
      }
    }
  }

  async function refreshStatus(){
    if(!active||pending||sending)return
    const request=pending=api('music')
    try{
      const fresh=await request
      if(active&&pending===request)snapshot=fresh
    }catch(err){
      if(active&&pending===request)snapshot={available:false,reason:err.message,playlists:[]}
    }finally{
      if(active&&pending===request){
        pending=null
        renderStatus()
      }
    }
  }
  async function send(command,fromDialog=false){
    // 点歌和弹窗确认共用单次提交。忽略操作前发出的状态查询。
    sending=true
    pending=null
    renderControls()
    let outcome
    try{outcome=(await api('music/action',command)).outcome}
    catch{outcome='unconfirmed'}
    function finish(){
      if(fromDialog)dialog.close()
      if(!active)return
      sending=false
      snapshot.revision=null
      const message=outcomes[outcome]||outcomes.unconfirmed
      toast(message)
      const notice=$('#musicNotice')
      notice.hidden=outcome==='sent'
      notice.textContent=message
      refreshStatus()
      if(outcome==='stale'&&command.playlist===playlist)loadLibrary(page)
    }
    if(fromDialog)return {next:finish}
    finish()
  }
  function confirmMusic(action,track){
    if(!active||!allowed(action)||dialog.open)return
    const command={action,revision:snapshot.revision}
    const label=labels[action]
    let description
    if(action==='track'){
      if(!track?.selection)return
      Object.assign(command,{playlist,selection:track.selection})
      description=`在智能音箱上播放《${track.title}》${track.artist?'（'+track.artist+'）':''}。将替换当前队列，从这首歌开始顺序播放「${playlist}」歌单。`
    }else if(action==='random'){
      if($('#musicRandom').disabled)return
      command.playlist=playlist
      description=`智能音箱将替换当前队列，随机播放整个「${playlist}」歌单，不受搜索和分页限制。`
    }else{
      const current=snapshot.song?'《'+snapshot.song.title+'》':'当前歌曲'
      description=action==='previous'||action==='next'?
        `智能音箱将从${current}切换到${label}并播放。`:`在智能音箱上${label}${current}。`
    }
    confirmAction('确认'+label,description,label,()=>send(command,true))
  }
  $('#musicRandom').onclick=()=>confirmMusic('random')
  $('#musicPrevious').onclick=()=>confirmMusic('previous')
  $('#musicSkip').onclick=()=>confirmMusic('next')
  $('#musicToggle').onclick=()=>confirmMusic(primaryAction(),tracks[0])
  box.addEventListener('click',event=>{
    const b=event.target.closest('[data-track]')
    if(!b||b.disabled||!active||dialog.open||!allowed('track'))return
    const selection=tracks[b.dataset.track]?.selection
    const now=performance.now()
    // 即使状态很快刷新，双击同一首也只发一次。
    if(!selection||(selection===lastSelection&&now-lastClick<650))return
    lastSelection=selection
    lastClick=now
    send({action:'track',revision:snapshot.revision,playlist,selection})
  })
  $('#musicSearch').onsubmit=event=>{
    event.preventDefault()
    query=input.value.trim()
    loadLibrary()
  }
  input.oninput=()=>{
    if(!input.value&&query){query='';loadLibrary()}
  }
  tabs.forEach(button=>button.onclick=()=>{
    playlist=button.dataset.playlist
    query=input.value=''
    renderTabs()
    loadLibrary()
  })
  document.querySelector('#refresh').onclick=()=>{
    refreshStatus()
    loadLibrary(page)
  }
  renderStatus()
  loadLibrary()
  const timer=setInterval(()=>{
    if(!document.hidden&&!document.querySelector('dialog[open]')&&window.getSelection()?.isCollapsed!==false)refreshStatus()
  },5000)
  return ()=>{active=false;clearInterval(timer)}
}
