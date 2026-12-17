// Browser-only failures remain available locally until the server can store them.
const refreshNotices=(()=>{
  const prefix='stock-refresh-notice:',memory=new Map();
  let sending=false;
  function pending(){
    const items=new Map(memory);
    try{
      for(let i=0;i<localStorage.length;i++){
        const key=localStorage.key(i);
        if(key?.startsWith(prefix)){
          try{const item=JSON.parse(localStorage.getItem(key));items.set(item.event_key,item)}catch{}
        }
      }
    }catch{}
    return [...items.values()].sort((a,b)=>b.created_at.localeCompare(a.created_at));
  }
  function mark(){
    const link=document.getElementById('refresh-notices-link');
    if(link){link.textContent='刷新通知 · 有新通知';link.classList.add('has-notices')}
  }
  function badge(count){
    const link=document.getElementById('refresh-notices-link');
    if(!link)return;
    const total=count+pending().length;
    link.textContent=`刷新通知${total?` (${total})`:''}`;
    link.classList.toggle('has-notices',total>0);
  }
  async function flush(){
    if(sending)return;
    sending=true;
    try{
      for(const item of pending().reverse()){
        const controller=new AbortController(),timer=setTimeout(()=>controller.abort(),5000);
        try{
          const response=await fetch('/api/refresh-notices',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(item),signal:controller.signal});
          if(!response.ok)break;
          memory.delete(item.event_key);
          try{localStorage.removeItem(prefix+item.event_key)}catch{}
        }catch{break}finally{clearTimeout(timer)}
      }
    }finally{sending=false}
  }
  function capture(source,error,serverRecorded=false){
    mark();
    if(serverRecorded)return;
    const message=String(error?.message??error).slice(0,20000);
    if(pending().some(x=>x.source===source&&x.message===message&&Date.now()-Date.parse(x.created_at)<60000))return;
    const item={source:source.slice(0,100),message,event_key:globalThis.crypto?.randomUUID?.()||`${Date.now()}-${Math.random().toString(36).slice(2)}`,created_at:new Date().toISOString()};
    try{localStorage.setItem(prefix+item.event_key,JSON.stringify(item))}catch{memory.set(item.event_key,item)}
    for(const old of pending().slice(100)){
      memory.delete(old.event_key);
      try{localStorage.removeItem(prefix+old.event_key)}catch{}
    }
    void flush();
  }
  return {capture,mark,badge,flush,pending};
})();
