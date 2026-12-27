const form=document.querySelector('#pairForm')
const input=document.querySelector('#code')
const error=document.querySelector('#error')
const submit=form.querySelector('button')

function reset(){
  input.value=''
  submit.disabled=true
}
input.oninput=()=>{
  input.value=input.value.normalize('NFKC').replace(/\D/g,'').slice(0,8)
  submit.disabled=input.value.length!==8
  error.hidden=true
}
form.onsubmit=async event=>{
  event.preventDefault()
  if(submit.disabled||!/^\d{8}$/.test(input.value))return
  submit.disabled=input.disabled=true
  submit.textContent='正在连接…'
  error.hidden=true
  try{
    const result=await fetch('/pair',{
      method:'POST',credentials:'same-origin',cache:'no-store',redirect:'error',
      headers:{'Content-Type':'application/json'},body:JSON.stringify({code:input.value}),
      signal:AbortSignal.timeout(15000)
    })
    const data=await result.json()
    if(result.ok&&data.ok){
      reset()
      location.reload()
      return
    }
    error.textContent=data.error||'配对失败，请重新生成配对码。'
  }catch{
    error.textContent='没有收到回应。请检查局域网连接，刷新页面后重试。'
  }
  reset()
  error.hidden=false
  input.disabled=false
  submit.textContent='配对并登录'
  input.focus()
}
window.addEventListener('pagehide',reset)
window.addEventListener('pageshow',event=>{if(event.persisted)location.reload()})
