const noticeElement=id=>document.getElementById(id);
const noticeEscape=value=>String(value??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const moduleNames={summary:'市场概况',stocks:'个股',indices:'指数',industry:'行业',concept:'概念'};
let noticeItems=[],noticeLimit=50,noticeLoading=false,noticeSignature='';
function noticeTime(value){
  const date=new Date(value);
  return Number.isNaN(date.getTime())?String(value||'未知时间'):date.toLocaleString('zh-CN',{hour12:false});
}
function noticeDetails(item){
  const d=item.details||{},lines=[];
  for(const row of d.results||[]){
    lines.push(`${moduleNames[row.module]||row.module}：${row.ok?'成功':'失败'}${row.error?` · ${row.error}`:''}${row.date?` · ${row.date}`:''}`);
  }
  if(d.code)lines.push(`代码：${d.code}`);
  if(d.last_started_at)lines.push(`开始时间：${noticeTime(d.last_started_at)}`);
  if(d.last_finished_at)lines.push(`结束时间：${noticeTime(d.last_finished_at)}`);
  return lines.join('\n');
}
function noticeText(item){
  return [`时间：${noticeTime(item.created_at)}`,`来源：${item.source}${item.pending?'（浏览器暂存，待同步）':''}`,item.message,noticeDetails(item)].filter(Boolean).join('\n');
}
function renderNotices(){
  const visible=noticeItems.slice(0,noticeLimit);
  noticeElement('notice-list').innerHTML=visible.map((item,i)=>`
    <article class="notice-card">
      <div class="notice-heading"><h2>${noticeEscape(item.source)}${item.pending?' · 待同步':''}</h2><time>${noticeEscape(noticeTime(item.created_at))}</time><button data-copy-notice="${i}">复制本条</button></div>
      <p class="notice-message">${noticeEscape(item.message)}</p>
      ${noticeDetails(item)?`<p class="notice-detail">${noticeEscape(noticeDetails(item))}</p>`:''}
    </article>`).join('')||'<p class="notice-empty">暂无失败或警告记录</p>';
  noticeElement('more-notices').hidden=noticeLimit>=noticeItems.length;
}
async function copyNotices(text){
  if(!text){noticeElement('notice-copy-status').textContent='暂无可复制的通知';return}
  try{
    await navigator.clipboard.writeText(text);
    noticeElement('notice-copy-text').hidden=true;
    noticeElement('notice-copy-status').textContent='已复制，可直接粘贴发送';
  }catch{
    const area=noticeElement('notice-copy-text');area.hidden=false;area.value=text;area.focus();area.select();
    noticeElement('notice-copy-status').textContent='浏览器未允许自动复制，已选中文本，可按 Ctrl/Cmd+C 或长按复制';
  }
}
async function loadNotices(force=false){
  if(noticeLoading||(!force&&(!noticeElement('auto-notices').checked||document.hidden)))return;
  // Preserve text selection while the user is copying a long error.
  if(!force&&window.getSelection()?.toString())return;
  noticeLoading=true;
  noticeElement('reload-notices').disabled=true;
  const controller=new AbortController(),timer=setTimeout(()=>controller.abort(),10000);
  try{
    await refreshNotices.flush();
    const response=await fetch('/api/refresh-notices',{cache:'no-store',signal:controller.signal});
    if(!response.ok)throw new Error(response.status===401?'请先返回行情页登录':`读取失败 ${response.status}`);
    const data=await response.json();
    noticeItems=[...refreshNotices.pending().map(x=>({...x,pending:true})),...data.items];
    const signature=JSON.stringify(noticeItems);
    if(signature!==noticeSignature||force){noticeSignature=signature;renderNotices()}
    noticeElement('notice-status').textContent=`共 ${noticeItems.length} 条通知 · 已显示 ${Math.min(noticeLimit,noticeItems.length)} 条 · 读取于 ${new Date().toLocaleTimeString('zh-CN',{hour12:false})}`;
    try{
      const statusResponse=await fetch('/api/refresh-status',{cache:'no-store',signal:controller.signal});
      if(statusResponse.ok){
        const status=await statusResponse.json();
        noticeElement('notice-current').textContent=status.running?'当前：正在刷新行情':status.last_finished_at
          ? `最近行情刷新：${noticeTime(status.last_finished_at)} · ${status.last_ok===false?'未全部成功，详情见下方通知':status.last_warnings?.length?'已完成，包含警告':'成功'}`
          : '当前暂无行情刷新记录';
      }
    }catch{}
  }catch(error){
    const pending=refreshNotices.pending();
    if(pending.length){noticeItems=[...pending.map(x=>({...x,pending:true})),...noticeItems.filter(x=>!x.pending)];renderNotices()}
    noticeElement('notice-status').textContent=`通知读取失败：${error.message}。已显示的记录继续保留。`;
  }finally{
    clearTimeout(timer);noticeLoading=false;noticeElement('reload-notices').disabled=false;
  }
}
noticeElement('reload-notices').onclick=()=>loadNotices(true);
noticeElement('auto-notices').onchange=()=>loadNotices();
noticeElement('copy-notices').onclick=()=>copyNotices(noticeItems.map(noticeText).join('\n\n──────────\n\n'));
noticeElement('notice-list').onclick=event=>{
  const button=event.target.closest('[data-copy-notice]');
  if(button)void copyNotices(noticeText(noticeItems[Number(button.dataset.copyNotice)]));
};
noticeElement('more-notices').onclick=()=>{
  noticeLimit+=50;renderNotices();
  noticeElement('notice-status').textContent=`共 ${noticeItems.length} 条通知 · 已显示 ${Math.min(noticeLimit,noticeItems.length)} 条`;
};
void loadNotices(true);
setInterval(()=>loadNotices(),10000);
