import {icon} from './icons.js'
import {startRecording, decodeFile, duration} from './recorder.js'

const names={local:'本地 Qwen3',deepseek:'DeepSeek',cloud:'阿里云百炼'}
const rate=0.39 // 元/小时，按官方限时价估算，计费时长按单次向上取整。
export const engineName=k=>Object.hasOwn(names,k)?names[k]:'未记录'
export const seconds=n=>n==null?'—':(n/1000).toLocaleString('zh-CN',{maximumFractionDigits:2})+' 秒'
const fee=seconds=>'¥'+(seconds*rate/3600).toFixed(4)
const day=ts=>new Date((ts+28800)*1000).toISOString().slice(0,10)
const available=(d,k)=>k==='local'||(k==='deepseek'?d.deepseek_ready:d.cloud_ready)
const note=(k,b,slow=false)=>{
  if(slow)return '本地识别出错或 1.5 秒后仍未完成时，会将同一段录音上传至 DeepSeek。只采用先成功返回的完整结果，指令只处理一次。'
  if(k==='local')return b?`本地识别异常时，录音会上传至 ${engineName(b)}。`:'录音只在主机上识别，不上传到云端。'
  return `每段录音都会上传至${engineName(k)}。${b?'在线识别失败后改用本地模型。':''}`
}

export function mountASR(data,ui){
  const {view,chip,head,btn}=ui
  const state=data.running
  const live=state?chip(engineName(state.provider)+(state.busy?' · 识别中':' · 运行中')):
    data.online===false?chip('已离线','bad'):chip('状态未知','idle')
  const mismatch=state&&(['provider','fallback','fallback_provider'].some(k=>data[k]!==state[k])||
    !!data.slow_fallback!==!!state.slow_fallback)
  const engines=['local','deepseek']
  if(data.cloud_ready||data.provider==='cloud')engines.push('cloud')
  const engine=(k,sym,label,caption)=>`<label class="engine">
    <input type="radio" name="provider" value="${k}" ${k===data.provider?'checked':''} ${available(data,k)?'':'disabled'}>
    <span>${icon(sym,19)}<strong>${label}</strong><small>${available(data,k)?caption:'未配置密钥'}</small></span>
  </label>`
  const configured=data.configured!==false
  view.innerHTML=(configured?`<div class="columns voice">
    <form class="card voiceConfig">
      ${head('识别引擎',live)}
      <fieldset class="voiceEngines" aria-label="主识别引擎">
        ${engine('local','local','本地识别','Qwen3-ASR')}
        ${engine('deepseek','globe','DeepSeek','在线识别')}
        ${engines.includes('cloud')?engine('cloud','globe','阿里云百炼','在线识别'):''}
      </fieldset>
      <label class="setting" id="backupRow"><span>故障回退<small id="backupLabel"></small></span>
        <input type="checkbox" id="fallback" role="switch"></label>
      <label id="backupPick" hidden>备用引擎 <select aria-label="备用引擎" id="backup"></select></label>
      <label class="setting" id="slowRow" hidden><span>慢请求回退<small>本地识别超过 1.5 秒时同时请求 DeepSeek</small></span>
        <input type="checkbox" id="slowFallback" role="switch"></label>
      <div class="voicePrivacy">${icon('shield',17)}<span id="privacyNote"></span></div>
      <p class="warn" id="healthWarning" hidden></p>
      <div class="end">${btn('resetVoice','还原修改',null,'secondary')}<button id="saveVoice" class="btn primary" disabled>${data.can_restart?'保存并重启 ASR':'保存设置'}</button></div>
    </form>
    <section class="card voiceLab">
      ${head('录音对比','<small>最长 15 秒</small>')}
      <div class="voiceStage">
        <div id="wave"></div><div id="clipStatus" role="status">录一句平时对音箱说的话</div>
        <div class="center">
          ${btn('record','开始录音','mic')}${btn('chooseAudio','选择音频',null,'secondary')}
          <input type="file" id="voiceFile" accept="audio/*,.wav,.m4a,.mp3" hidden>
          ${btn('clearAudio','清除','trash','secondary')}
        </div>
      </div>
      <div class="center voiceActions" hidden>${btn('testLocal','仅测本地',null,'secondary')}${btn('testBoth','对比两种引擎','globe')}</div>
      <p id="audioError" class="warn" role="alert" hidden></p>
      <div id="voiceResult" aria-live="polite"></div>
      <p class="voiceHint">${icon('info',16)}<span>测试不会执行指令或切换引擎。在线对比需单独确认，录音和结果不存入后台历史。</span></p>
    </section>
  </div>`:`<section class="card">
    ${head('识别引擎',chip('尚未配置','idle'))}
    <p class="detail">语音识别是可选组件。要在此管理引擎和对比录音，请按 <code>asr/README.md</code> 安装服务并创建 <code>asr/config.yaml</code>，然后刷新本页。</p>
  </section>`)+`
  <section class="card voiceStats">
    ${head('识别统计',`<div class="tabs"><button type="button" data-window="today">今天</button><button type="button" data-window="week">近 7 天</button></div>`)}
    <div id="usage"></div>
    <div class="voiceFoot"><small>来自音箱服务日志，最多 1,500 条，不含录音对比。DeepSeek 按 ¥0.39/小时、逐次向上取整至秒估算，以实际账单为准。</small>
      <div class="inline"><a class="link" href="#history">对话记录${icon('right',15)}</a>
        <button type="button" class="link" id="voiceLogs">识别日志${icon('right',15)}</button></div>
    </div>
  </section>`
  const $=sel=>view.querySelector(sel)
  usage(data,ui,$)
  if(!configured)return
  const warning=$('#healthWarning')
  if(!state||mismatch||([state.provider,state.fallback_provider].includes('local')&&!state.local_ready)){
    warning.hidden=false
    warning.textContent=!data.can_restart?'保存后请手动重启 ASR 才能应用新设置。':!state?'无法确认服务状态，请先检查 ASR 并刷新。':mismatch?
      '运行状态与已保存配置不一致，请先核对服务。':'本地模型尚未就绪，请检查模型缓存。'
  }
  setupForm(data,ui,$)
  return laboratory(data,ui,$)
}

function setupForm(d,ui,$){
  const canRestart=d.can_restart===true
  const form=$('.voiceConfig'), fallback=$('#fallback'), backup=$('#backup'), slow=$('#slowFallback')
  const provider=()=>form.elements.provider.value
  const selected=()=>fallback.checked?backup.value:null
  function update(){
    const k=provider(),b=selected(), allowed=k==='local'&&b==='deepseek'
    $('#slowRow').hidden=!allowed
    slow.disabled=!allowed
    if(!allowed)slow.checked=false
    const dirty=k!==d.provider||b!==d.fallback_provider||slow.checked!==!!d.slow_fallback
    ui.setDirty(dirty)
    $('#privacyNote').textContent=note(k,b,slow.checked)
    $('#backupPick').hidden=!(fallback.checked&&backup.options.length>1)
    $('#backupLabel').textContent=backup.options.length?`${fallback.checked?"":"开启后，"}识别异常时改用 ${engineName(backup.value)}`:'没有可用的备用引擎'
    $('#resetVoice').disabled=!dirty
    $('#saveVoice').disabled=!dirty||(canRestart&&!d.running)||!available(d,k)||Boolean(b&&!available(d,b))
  }
  function configure(restore=false){
    const k=provider(), same=k===d.provider
    const choices=k==='local'?['deepseek','cloud'].filter(b=>available(d,b)||(same&&b===d.fallback_provider)):k==='deepseek'?['local']:[]
    backup.replaceChildren(...choices.map(b=>new Option(engineName(b),b)))
    if(same&&d.fallback)backup.value=d.fallback_provider
    fallback.disabled=!choices.length
    fallback.checked=same&&d.fallback
    slow.checked=restore&&d.slow_fallback===true
    $('#backupRow').hidden=k==='cloud'
    update()
  }
  form.onchange=e=>e.target.name==='provider'?configure():update()
  $('#resetVoice').onclick=()=>{form.reset();configure(true)}
  form.onsubmit=e=>{
    e.preventDefault()
    const k=provider(), b=selected(), upload=k!=='local'||!!b
    const body={provider:k,fallback:!!b,fallback_provider:b,revision:d.revision,consent:upload}
    if(slow.checked)body.slow_fallback=true
    const action=canRestart?'保存时只重启语音识别服务，期间将短暂无法听取指令。':'保存后需要手动重启 ASR 才会生效。'
    ui.confirmAction('应用语音识别设置',`主引擎为${engineName(k)}。${note(k,b,slow.checked)}${upload?'在线服务可能收费。':''}${action}`,
      upload?'同意上传并保存':canRestart?'保存并重启':'保存设置',async()=>{
        await ui.api('asr',body)
        return canRestart?'语音识别设置已生效':'设置已保存，请手动重启 ASR'
      })
  }
  configure(true)
}

const sum=(rows,get)=>rows.reduce((a,r)=>a+get(r),0)
function summary(rows){
  const ok=rows.filter(r=>r.status==='200')
  const timed=ok.filter(r=>r.audio_ms!=null)
  // An online attempt may be billed even if local finished first. Count each clip once.
  const remote=timed.filter(r=>r.provider==='deepseek'||r.slow==='1')
  const unknown=ok.length-timed.length
  return {
    count:rows.length,
    avg:ok.length?Math.round(sum(ok,r=>r.ms)/ok.length)+' ms':'—',
    duration:timed.length?seconds(sum(timed,r=>r.audio_ms))+(unknown?' *':''):'—',
    cost:remote.length?fee(sum(remote,r=>Math.ceil(r.audio_ms/1000))):
      ok.some(r=>r.provider==='deepseek'||!r.provider)?'—':'¥0.00',
    fallback:ok.filter(r=>r.fallback).length,
    slow:ok.filter(r=>r.slow).length,
    errors:rows.length-ok.length,unknown
  }
}

function usage(data,ui,$){
  const today=day(data.ts)
  const dates=Array.from({length:7},(_,i)=>day(data.ts-86400*i))
  const buttons=ui.view.querySelectorAll('[data-window]')
  function render(range){
    buttons.forEach(b=>b.setAttribute('aria-pressed',String(b.dataset.window===range)))
    const days=range==='today'?[today]:dates
    const rows=data.records.filter(r=>days.includes(day(r.ts)))
    const total=summary(rows)
    function metric(label,value,extra){
      return `<div><small>${label}</small><strong>${value}</strong><small>${extra}</small></div>`
    }
    const groups=['local','deepseek','cloud','unknown'].map(k=>{
      const items=rows.filter(r=>(r.provider||'unknown')===k)
      if(!items.length&&k!=='local'&&k!=='deepseek')return ''
      const g=summary(items)
      const sym={local:'local',deepseek:'globe',cloud:'globe',unknown:'asr'}[k]
      return `<div class="usageRow">${ui.tile(sym,k==='local'?'aqua':k==='unknown'?'gray':'violet')}
        <div><strong>${engineName(k)}</strong><small>采用 ${g.count} 次 · ${g.duration}</small></div>
        <div><strong>${g.avg}</strong><small>平均耗时</small></div>
        <div><strong>${k==='local'?'¥0.00':k==='deepseek'?total.cost:'—'}</strong><small>预估费用</small></div></div>`
    }).join('')
    const daily=days.map(d=>{
      const g=summary(rows.filter(r=>day(r.ts)===d))
      return `<tr><td>${d.slice(5)}</td><td>${g.count}</td><td>${g.duration}</td><td>${g.avg}</td><td>${g.cost}</td></tr>`
    })
    $('#usage').innerHTML=`<div class="voiceNumbers">
      ${metric('识别请求',total.count+' 次',total.errors+' 次异常')}
      ${metric('音频时长',total.duration,'仅含已知时长')}
      ${metric('平均耗时',total.avg,'按成功请求计算')}
      ${metric('DeepSeek 预估',total.cost,'按已知时长估算')}</div>
      <div class="voiceBreakdown"><div>${groups}</div><div>
        ${ui.table(['日期','次数','音频时长','平均耗时','预估费用'],daily,'每日识别统计','voiceDaily')}
      </div></div>
      <small class="voiceCoverage">慢请求触发 DeepSeek ${total.slow} 次，采用备用引擎结果 ${total.fallback} 次。${total.slow?'本地先完成时，已发出的在线请求也计入估算，已知失败的除外。':''}${total.unknown?'* '+total.unknown+' 条成功记录缺少时长，不计入总时长与费用。':''}</small>`
  }
  buttons.forEach(b=>b.onclick=()=>render(b.dataset.window))
  $('#voiceLogs').onclick=ui.showLogs
  render('week')
}

// Never start a test from a microphone event. A separate user action selects the destination.
function laboratory(data,ui,$){
  const input=$('#voiceFile'), record=$('#record'), clear=$('#clearAudio'), choose=$('#chooseAudio')
  const wave=$('#wave'), message=$('#clipStatus'), error=$('#audioError'), result=$('#voiceResult')
  const both=$('#testBoth'), local=$('#testLocal'), actions=$('.voiceActions')
  let clip=null, mic=null, timer=null, epoch=0, disposed=false, phase='idle'
  const valid=n=>!disposed&&n===epoch
  function draw(values){
    const bars=Array.from({length:74},(_,i)=>{
      const h=values?values[i]:3+Math.pow(Math.sin(i*.22),2)*Math.abs(Math.cos(i*.63))*35
      return `<rect x="${i*5}" y="${24-h/2}" width="2.8" height="${h}" rx="1.4"/>`
    })
    wave.innerHTML=`<svg aria-hidden="true" viewBox="0 0 368 48">${bars.join('')}</svg>`
  }
  function state(next,label){
    phase=next
    const ready=next==='ready', on=next==='recording', testing=next==='testing'
    message.textContent=label
    wave.dataset.phase=next
    record.disabled=!['idle','ready','recording'].includes(next)
    record.classList.toggle('danger',on)
    record.classList.toggle('primary',!on)
    record.innerHTML=icon(on?'check':'mic',17)+(on?'停止录音':clip?'重新录音':'开始录音')
    choose.hidden=next!=='idle'
    clear.hidden=next==='idle'||testing
    clear.innerHTML=icon(clip?'trash':'close',16)+(clip?'清除':'取消')
    actions.hidden=!clip
    both.disabled=!ready||!data.deepseek_ready
    local.disabled=!ready
    if(!data.deepseek_ready)both.textContent='未配置 DeepSeek'
  }
  function reset(){
    ++epoch
    clearInterval(timer)
    mic?.cancel();mic=null;clip=null
    result.replaceChildren();error.hidden=true
    input.value=''
    draw()
    state('idle','录一句平时对音箱说的话')
  }
  function failed(e){
    error.textContent=e.message||'测试未完成，请重试。'
    error.hidden=false
  }
  const label=()=>`录音已就绪 · ${duration(clip).toFixed(1)} 秒`
  async function prepare(promise,n){
    clearInterval(timer)
    state('decoding','正在处理音频…')
    try{
      const blob=await promise
      const samples=new Int16Array(await blob.slice(44).arrayBuffer())
      if(!valid(n))return
      mic=null;clip=blob
      const step=Math.floor(samples.length/74)
      const levels=Array.from({length:74},(_,i)=>{
        let peak=0
        for(let j=i*step;j<(i+1)*step;j++)peak=Math.max(peak,Math.abs(samples[j]))
        return peak
      })
      const max=Math.max(...levels,1)
      draw(levels.map(v=>3+42*Math.sqrt(v/max)))
      state('ready',label())
    }catch(e){if(valid(n)){reset();failed(e)}}
  }
  function stop(){
    if(phase==='recording'&&mic)prepare(mic.stop(),epoch)
  }
  record.onclick=async()=>{
    if(phase==='recording')return stop()
    reset()
    const n=epoch
    state('asking','正在请求麦克风权限…')
    try{
      const handle=await startRecording(stop)
      if(!valid(n)){handle.cancel();return}
      mic=handle
      const started=performance.now()
      state('recording','正在录音 · 0.0 / 15 秒')
      timer=setInterval(()=>{message.textContent=`正在录音 · ${Math.min(15,(performance.now()-started)/1000).toFixed(1)} / 15 秒`},100)
    }catch(e){if(valid(n)){reset();failed(e)}}
  }
  clear.onclick=reset
  choose.onclick=()=>input.click()
  input.onchange=()=>{
    const file=input.files[0]
    if(file){reset();prepare(decodeFile(file),epoch)}
  }
  async function run(compare){
    if(phase!=='ready'||!clip||disposed)return
    const n=epoch
    error.hidden=true;result.replaceChildren()
    state('testing','正在加载独立测试模型并识别…')
    try{
      const data=await ui.api('asr/test',clip,compare?'deepseek-once':'local')
      if(!valid(n))return
      result.innerHTML=data.results.map(row=>`<div class="voiceAnswer">
        <div class="head"><strong>${engineName(row.provider)}</strong><small>${row.error?'未完成':ui.ms(row.ms)+' ms'}</small></div>
        <p>${ui.html(row.error||row.text||'未识别到语音')}</p></div>`).join('')+
        '<small>每次测试单独加载模型。耗时包含首句处理，不含模型加载。</small>'
    }catch(e){if(valid(n))failed(e)}
    finally{if(valid(n))state('ready',label())}
  }
  local.onclick=()=>run(false)
  both.onclick=()=>{
    if(!clip||phase!=='ready')return
    const cost=fee(Math.ceil(duration(clip)))
    ui.confirmAction('对比本地与 DeepSeek',`仅将本段 ${duration(clip).toFixed(1)} 秒录音提交给本地引擎和 DeepSeek，预估费用 ${cost}。本次授权不会改变音箱设置。`,
      '同意上传并对比',async()=>({next(){document.querySelector('#dialog').close();run(true)}}))
  }
  const hide=()=>{if(document.hidden&&['asking','recording'].includes(phase))reset()}
  document.addEventListener('visibilitychange',hide)
  window.addEventListener('pagehide',reset)
  reset()
  return ()=>{
    disposed=true
    document.removeEventListener('visibilitychange',hide)
    window.removeEventListener('pagehide',reset)
    reset()
  }
}
