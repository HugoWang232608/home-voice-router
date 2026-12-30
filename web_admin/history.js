import {icon} from './icons.js'
import {engineName} from './asr.js'

const batch=12
const playbackStates={
  pending:['等待音箱回传','idle'], started:['已启动播报','active'],
  returned:['播放器正常返回','ok'], interrupted:['播报中断','warned'],
  synthesis:['语音合成失败','bad'], audio:['音频文件无效','bad'],
  player:['播放器报错','bad'], failed:['播报异常','bad'], missing:['未收到播报结果','warned']
}
const playbackOf=row=>Object.hasOwn(playbackStates,row.playback)?playbackStates[row.playback]:null
const measured=n=>Number.isSafeInteger(n)&&n>=0
const shortTime=n=>n<1000?n+' ms':(n/1000).toFixed(2)+' 秒'

// Missing receipts and interruptions do not by themselves indicate failure.
function playbackStats(records){
  const waits=[]
  let failures=0,interruptions=0,missing=0,completed=0
  for(const row of records){
    const status=playbackOf(row)
    if(!status||['pending','started'].includes(row.playback))continue
    if(measured(row.timings?.before_play_ms))waits.push(row.timings.before_play_ms)
    if(status[1]==='bad')failures++
    if(row.playback==='returned')completed++
    if(row.playback==='interrupted')interruptions++
    if(row.playback==='missing')missing++
  }
  const parts=[]
  if(waits.length){
    waits.sort((a,b)=>a-b)
    const mid=Math.floor(waits.length/2)
    const median=waits.length%2?waits[mid]:Math.round((waits[mid-1]+waits[mid])/2)
    parts.push(`<span>${icon('tasks',15)}等待开播中位数 <strong>${shortTime(median)}</strong>（${waits.length} 条）</span>`)
  }
  if(completed+failures)parts.push(`<span>播报失败 <strong class="${failures?'bad':''}">${failures} 条</strong></span>`)
  if(interruptions)parts.push(`<span>中断 <strong>${interruptions} 条</strong></span>`)
  if(missing)parts.push(`<span>缺少回执 <strong>${missing} 条</strong></span>`)
  return parts.join('')
}

function stateOf(row,now,requestResult){
  const age=now-row.ts
  switch(row.state){
    case 'empty': return [row.text?'已过滤':'未识别到文字','idle',
      row.text?'识别到的内容已过滤，未发送给模型。':'没有有效文字，未发送给模型。']
    case 'asr_error': return ['识别失败','bad']
    case 'heard':
      // 暂停记录也会将未完成的请求置为 heard，不能据此断定音箱没有发送。
      if(!row.provider&&row.asr_ms==null||row.router_ms!=null)return ['记录不完整','idle','未记录到最终回复。']
      return age>30?['未见路由请求','warned','有识别文字，但未匹配到对应的路由请求。']:['已识别','idle','等待路由请求…']
    case 'thinking': return age>45?['未见回复','warned','路由已收到请求，尚未记录到回复。']:['处理中','idle','正在处理…']
    case 'native': return age>120?['未见工具回传','warned','未匹配到音箱工具的返回结果。']:['音箱原生工具','idle','等待音箱回传工具结果…']
    case 'ended': return ['已请求结束','idle','已生成结束指令，尚未收到音箱回传。']
    case 'busy': return ['服务繁忙','warned']
    case 'failed': return row.outcome==='timeout'?['回复超时','bad']:['回复异常','bad']
    case 'done': {
      const result=requestResult({...row,status:'ok'})
      if(row.outcome==='ok'&&result[1]==='ok')return row.answer?.trim()?['回复已生成','ok']:['无文字回复','idle']
      return result
    }
    default: return ['未知','idle']
  }
}

export function mountHistory(data,ui){
  const {view,api,html,chip,btn,empty,fmt,ms,confirmAction,dialog,toast,routeLabel,requestResult}=ui
  const $=selector=>view.querySelector(selector)
  view.innerHTML=`<section class="card listcard historyPanel">
    <div class="historyConfig">
      <div class="inline"><span id="historyStatus"></span>
        <button class="textbtn" id="historyToggle" type="button"></button>
        ${btn('historyClear','清空记录','trash','textbtn red')}</div>
      <p class="info">${icon('shield',16)}<span>主机保留最近 ${html(data.days)} 天的对话文字，最多 ${html(data.limit)} 条，不存录音。已配对手机可查看。<br>只有支持播报回执的音箱才会回传状态。播放器正常返回也无法确认是否出声。没有记录时，无法判断提问是否送达。</span></p>
      <p id="historyError" class="warn" role="status" hidden></p>
    </div>
    <div class="filters"><h2>最近对话 <small id="historyCount"></small></h2>
      <label class="search">${icon('search',16)}<input id="historySearch" type="search" aria-label="搜索识别内容或回复" placeholder="搜索识别内容或回复" autocomplete="off" maxlength="160"></label>
    </div>
    <div id="playbackStats" hidden></div>
    <div id="historyRows"></div>
    <div class="center" id="moreTurns" hidden>${btn('historyMore','显示更早记录','down','secondary')}</div>
  </section>`
  const rows=$('#historyRows'),search=$('#historySearch'),warning=$('#historyError')
  const expanded=new Set(),detailed=new Set()
  let limit=batch,previous='',previousStats='',active=true,inFlight=false,revision=0
  function message(text,kind,id,placeholder){
    if(!text)return `<p class="muted ${kind}">${html(placeholder)}</p>`
    const long=text.length>150||text.split('\n').length>3
    const open=expanded.has(id)
    return `<p class="${kind}" dir="auto">${html(long&&!open?text.split('\n').slice(0,3).join('\n').slice(0,150)+'…':text)}</p>`
  }
  function detail(r){
    const t=r.timings||{}
    // Use one scale for every bar. Never add nested or overlapping durations.
    const stages=[
      ['语音识别',r.asr_ms,0,'recognition'],
      ['路由处理',r.router_ms],
      ['模型请求',t.llm_ms,1],['联网检索',t.web_ms,1],
      ['智能家居',t.ha_ms,1],['发送设备指令',t.write_ms,2],['状态核实',t.verify_ms,2],
      ['原生工具往返',t.native_ms],
      ['音箱播报',t.tts_ms,0,'speaker'],
      ['播放准备（含合成）',t.prepare_ms,1,'speaker'],['播放器运行',t.play_ms,1,'speaker']
    ].filter(([,n])=>measured(n))
    const max=Math.max(1,...stages.map(([,n])=>n))
    const bars=stages.map(([label,value,depth=0,kind=''])=>`<div class="level${depth} ${kind}">
      <dt>${label}</dt><dd><progress aria-hidden="true" max="${max}" value="${value}"></progress>${ms(value)} ms</dd>
    </div>`).join('')
    const code=Number.isInteger(r.playback_code)?`<span>播报返回码 ${r.playback_code}</span>`:''
    const note=measured(t.before_play_ms)?'从发送识别请求起，等待开播计至调用播放器，全程计至播报命令结束。':
      measured(t.total_ms)?'全程从发送识别请求计至播报命令结束。':''
    return `<div class="turnDetail" id="detail-${html(r.id)}">
      ${bars?`<dl>${bars}</dl>`:''}
      <p>${code}${note}${bars?'只显示实测值，缩进项已计入上一级。':''}</p>
    </div>`
  }
  function playback(r){
    const t=r.timings||{}
    const status=playbackOf(r)
    if(!status&&!Object.values(t).some(measured))return ''
    const [label,tone]=status||['未记录播报状态','idle']
    const times=[['等待开播',t.before_play_ms],['全程',t.total_ms]].filter(([,n])=>measured(n))
    const open=detailed.has(r.id)
    const summary=`<span class="playbackState ${tone}">${icon('asr',16)}${label}</span>
      ${times.length?`<span class="playbackTimes">${times.map(([name,n])=>`<span>${name} <b>${shortTime(n)}</b></span>`).join('')}</span>`:''}`
    if(![r.asr_ms,r.router_ms,...Object.values(t)].some(measured)&&!Number.isInteger(r.playback_code))
      return `<div class="playbackLine">${summary}</div>`
    return `<button type="button" class="playbackLine" data-details="${html(r.id)}" aria-expanded="${open}" ${open?`aria-controls="detail-${html(r.id)}"`:''}>
      ${summary}<span class="detailAction">${open?'收起耗时':'分段耗时'}${icon('down',15)}</span>
    </button>${open?detail(r):''}`
  }
  function article(r){
    const [label,tone,waiting]=stateOf(r,data.ts,requestResult)
    const long=[r.text,r.answer].some(s=>s&&(s.length>150||s.split('\n').length>3))
    const meta=(title,duration)=>[title,duration==null?null:ms(duration)+' ms'].filter(Boolean).map(html).join(' · ')
    const source=r.provider?engineName(r.provider)+(r.slow?' · 慢请求':r.fallback?' · 备用':''):''
    const open=expanded.has(r.id)
    return `<article data-turn="${html(r.id)}">
      <div class="turnMeta"><time>${html(fmt(r.ts,true))}</time>${chip(label,tone)}
        <button type="button" data-remove="${html(r.id)}" aria-label="删除这条对话" title="删除这条对话">${icon('trash',16)}</button>
      </div>
      <div class="turnPair">
        <div><div class="turnLabel">${icon('mic',16)}${r.provider||r.asr_ms!=null?'识别原文':'路由收到的文字'}<small>${meta(source,r.asr_ms)}</small></div>
          ${message(r.text,'turnText',r.id,r.state==='asr_error'?'语音识别失败':'未识别到有效内容')}</div>
        <div><div class="turnLabel">${icon('chat',16)}回复文本<small>${meta(r.route?routeLabel(r.route):'',r.router_ms)}</small></div>
          ${message(r.answer,'turnAnswer',r.id,waiting||'无文字回复')}
          ${long?`<button type="button" class="textbtn" data-expand="${html(r.id)}" aria-expanded="${open}">${open?'收起':'展开全文'}${icon('down',15)}</button>`:''}</div>
      </div>
      ${playback(r)}
    </article>`
  }
  function render(preserve=false){
    const query=search.value.trim().toLowerCase()
    const filtered=data.records.filter(r=>!query||[r.text,r.answer].some(s=>s&&s.toLowerCase().includes(query)))
    const list=filtered.slice(0,limit)
    const summary=playbackStats(filtered)
    $('#historyCount').textContent=(query?'匹配 ':'')+filtered.length+' 条'
    $('#historyStatus').innerHTML=data.enabled?chip('记录中'):chip('已暂停','idle')
    $('#historyToggle').textContent=data.enabled?'暂停记录':'恢复记录'
    $('#historyClear').disabled=!data.records.length
    $('#moreTurns').hidden=filtered.length<=limit
    const content=list.length?list.map(article).join(''):query?
      empty('没有匹配的对话','换个关键词，或清空搜索框查看全部记录。','search'):
      data.enabled?empty('还没有对话记录','对音箱说一句话，识别内容和回复会自动显示在这里。','chat'):
        empty('已暂停记录','恢复后会从下一轮对话开始记录。','chat')
    if(previous===content&&previousStats===summary)return
    // Polling must not move the user's place when a new turn arrives above it.
    const anchor=preserve&&window.scrollY>0?[...rows.children].find(el=>el.getBoundingClientRect().bottom>0):null
    const top=anchor?.getBoundingClientRect().top
    const focus=rows.contains(document.activeElement)?document.activeElement.dataset:null
    if(previousStats!==summary){
      const stats=$('#playbackStats')
      stats.innerHTML=summary
      stats.hidden=!summary
      previousStats=summary
    }
    previous=content
    rows.innerHTML=content
    if(focus){
      const key=focus.details?'details':focus.expand?'expand':'remove'
      rows.querySelector(`[data-${key}="${Number(focus[key])}"]`)?.focus({preventScroll:true})
    }
    if(anchor?.dataset.turn){
      const current=[...rows.children].find(el=>el.dataset.turn===anchor.dataset.turn)
      if(current)window.scrollBy(0,current.getBoundingClientRect().top-top)
    }
  }
  search.oninput=()=>{limit=batch;render()}
  $('#historyMore').onclick=()=>{limit+=batch;render()}
  function change(title,description,label,action,body){
    confirmAction(title,description,label,async()=>{
      await api('history/'+action,body)
      return {next(){
        dialog.close()
        if(!active)return
        // A response fetched before the write must not restore a removed record.
        revision++
        if(action==='toggle')data.enabled=body.enabled
        if(action==='remove'){
          data.records=data.records.filter(r=>r.id!==body.id)
          expanded.delete(body.id)
          detailed.delete(body.id)
        }
        if(action==='clear'){
          data.records=[];expanded.clear();detailed.clear()
          search.value='';limit=batch
        }
        render()
        toast(action==='toggle'?body.enabled?'已恢复记录':'已暂停记录':action==='clear'?'已清空对话记录':'已删除对话')
        refresh()
      }}
    },action!=='toggle')
  }
  $('#historyToggle').onclick=()=>{
    const enabled=!data.enabled
    const label=enabled?'恢复记录':'暂停记录'
    change(label,enabled?'恢复后会在主机上保存新的识别文字和回复，已配对的手机也能查看。':
      '暂停后不再保存新的对话。已有记录仍可查看和删除，音箱继续正常工作。',label,'toggle',{enabled})
  }
  $('#historyClear').onclick=()=>change('清空所有对话记录','将删除全部对话，包括未显示的记录。此操作无法撤销，不影响长期记忆。','全部清空','clear',{})
  rows.onclick=e=>{
    const b=e.target.closest('button')
    if(!b)return
    const id=Number(b.closest('article').dataset.turn)
    if(b.hasAttribute('data-expand')||b.hasAttribute('data-details')){
      const set=b.hasAttribute('data-details')?detailed:expanded
      if(set.has(id))set.delete(id)
      else set.add(id)
      render()
      return
    }
    if(!b.hasAttribute('data-remove'))return
    change('删除这条对话','将删除这一轮的识别文字和回复。此操作无法撤销。','删除','remove',{id})
  }
  function paused(){
    return !active||document.hidden||document.querySelector('dialog[open]')||
      window.getSelection()?.isCollapsed===false
  }
  async function refresh(force=false){
    if(inFlight||!active||(!force&&paused()))return
    const version=revision
    inFlight=true
    try{
      const fresh=await api('history')
      if(!active||version!==revision||(!force&&paused()))return
      Object.assign(data,fresh)
      warning.hidden=true
      document.querySelector('#sync').textContent='更新于 '+fmt(data.ts)
      render(true)
    }catch(err){
      if(active&&version===revision){
        warning.textContent='对话记录未更新。'+err.message
        warning.hidden=false
      }
    }finally{inFlight=false}
  }
  document.querySelector('#refresh').onclick=()=>refresh(true)
  render()
  const poll=setInterval(()=>refresh(),5000)
  return ()=>{active=false;clearInterval(poll)}
}
