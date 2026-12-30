// 录制、解码和转换都在当前页面内完成。调用方单独决定何时提交生成的 WAV。
const RATE=16000, MAX_SECONDS=15, MAX_BYTES=8*1024*1024
const BAD_AUDIO='无法解码音频，请选择完整的 WAV 或本机支持的音频文件。'

export function duration(blob){
  return Math.max(0,blob.size-44)/(RATE*2)
}

function encode(buffer,recorded){
  if(buffer.sampleRate!==RATE||!buffer.numberOfChannels)throw Error(BAD_AUDIO)
  if(buffer.length<RATE/4)throw Error('语音太短，请至少录制 0.25 秒。')
  if(!recorded&&buffer.length>MAX_SECONDS*RATE)throw Error('请选择不超过 15 秒的音频。')
  // 手机录音编码器可能在末尾补齐一帧。录音裁至上限，导入文件超长则拒绝。
  const samples=Math.min(buffer.length,MAX_SECONDS*RATE)
  const bytes=new ArrayBuffer(44+samples*2), view=new DataView(bytes)
  function tag(at,text){
    for(let i=0;i<text.length;i++)view.setUint8(at+i,text.charCodeAt(i))
  }
  tag(0,'RIFF')
  view.setUint32(4,bytes.byteLength-8,true)
  tag(8,'WAVEfmt ')
  view.setUint32(16,16,true)
  view.setUint16(20,1,true)
  view.setUint16(22,1,true)
  view.setUint32(24,RATE,true)
  view.setUint32(28,RATE*2,true)
  view.setUint16(32,2,true)
  view.setUint16(34,16,true)
  tag(36,'data')
  view.setUint32(40,samples*2,true)
  const channels=Array.from({length:buffer.numberOfChannels},(_,i)=>buffer.getChannelData(i))
  let lo=32767, hi=-32768
  for(let i=0;i<samples;i++){
    let sum=0
    for(const channel of channels)sum+=channel[i]
    if(!Number.isFinite(sum))throw Error(BAD_AUDIO)
    const value=Math.max(-32768,Math.min(32767,Math.round(sum*32768/channels.length)))
    view.setInt16(44+2*i,value,true)
    lo=Math.min(lo,value)
    hi=Math.max(hi,value)
  }
  if(hi-lo<16)throw Error('没有听到声音，请检查麦克风或重新选择音频。')
  return new Blob([bytes],{type:'audio/wav'})
}

async function decode(file,recorded){
  if(!file?.size)throw Error('音频为空，请重新录制或选择文件。')
  if(file.size>MAX_BYTES)throw Error('音频文件不能超过 8 MiB。')
  const Offline=window.OfflineAudioContext||window.webkitOfflineAudioContext
  if(!Offline)throw Error('当前浏览器无法转换音频，请改用新版 Safari 或 Chrome。')
  let audio
  try{
    const bytes=await file.arrayBuffer()
    const view=new DataView(bytes)
    // 部分解码器会直接截去残缺的 WAV 尾部，不能把残句当作完整指令。
    if(view.getUint32(0)===0x52494646&&view.getUint32(4,true)+8!==bytes.byteLength)throw Error()
    // 离线上下文自动重采样，不占用输出设备，也不会播放原声。
    audio=await new Offline(1,1,RATE).decodeAudioData(bytes)
  }catch{throw Error(BAD_AUDIO)}
  return encode(audio,recorded)
}

export function decodeFile(file){
  return decode(file,false)
}

export async function startRecording(onLimit){
  if(!window.isSecureContext||!navigator.mediaDevices?.getUserMedia||!window.MediaRecorder){
    throw Error('当前页面无法使用麦克风，请改用本机或 HTTPS 入口，或选择音频文件。')
  }
  let stream
  try{
    stream=await navigator.mediaDevices.getUserMedia({audio:{channelCount:1},video:false})
  }catch(error){
    if(error.name==='NotAllowedError')throw Error('麦克风未获授权，请允许访问或选择音频文件。')
    throw Error('无法使用麦克风，请检查设备或选择音频文件。')
  }

  const release=()=>stream.getTracks().forEach(track=>track.stop())
  const chunks=[]
  let recorder,timer,watchdog,finish,result,closed=false,cancelled=false,failed=false
  const stopped=new Promise(resolve=>{finish=resolve})
  function end(auto){
    if(closed)return
    closed=true
    clearTimeout(timer)
    // stop 后最后一个 dataavailable 异步到达，先关麦克风，再等待完整的音频。
    try{
      if(recorder.state!=='inactive')recorder.stop()
    }catch{failed=true;finish()}
    release()
    if(auto)onLimit()
  }
  try{
    // 由浏览器选择可录制的格式，兼容 Safari 的 MP4 和 Chrome 的 WebM。
    recorder=new MediaRecorder(stream)
    recorder.ondataavailable=event=>{
      if(!cancelled&&event.data.size)chunks.push(event.data)
    }
    recorder.onerror=()=>{
      failed=true
      finish()
      end(true)
    }
    recorder.onstop=()=>{
      finish()
      if(!closed){failed=true;end(true)}
    }
    recorder.start()
    timer=setTimeout(()=>end(true),MAX_SECONDS*1000)
  }catch{
    release()
    throw Error('无法开始录音，请改用音频文件。')
  }
  async function read(){
    watchdog=setTimeout(()=>{failed=true;finish()},3000)
    await stopped
    clearTimeout(watchdog)
    if(cancelled)throw Error('录音已取消。')
    if(failed)throw Error('录音中断，请重新录制。')
    const blob=new Blob(chunks,{type:recorder.mimeType})
    chunks.length=0
    const wav=await decode(blob,true)
    if(cancelled)throw Error('录音已取消。')
    return wav
  }
  return {
    stop(){
      end(false)
      return result??=read()
    },
    cancel(){
      cancelled=true
      chunks.length=0
      end(false)
      finish()
    },
  }
}
