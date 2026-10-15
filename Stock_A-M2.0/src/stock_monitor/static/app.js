const state={sectors:[],concepts:[],selected:null,chart:null,stocks:[],stockContext:null,market:'all',heatKind:'industry',period:1};
const sectorStockRequests=new Map();
let sectorLoadVersion=0;
const $=s=>document.querySelector(s);
const money=v=>v==null?'—':v>=1e8?`${(v/1e8).toFixed(1)}亿`:`${(v/1e4).toFixed(0)}万`;
const pct=v=>v==null?'—':`${v>0?'+':''}${Number(v).toFixed(2)}%`;
const cls=v=>v>0?'up':v<0?'down':'';
const signed=v=>v==null?'—':`${v>0?'+':''}${Number(v).toFixed(2)}`;
const marketMoney=v=>v==null?'—':Math.abs(v)>=1e12?`${(Math.abs(v)/1e12).toFixed(3)}万亿`:`${(Math.abs(v)/1e8).toFixed(0)}亿`;
const flowMoney=v=>{if(v==null)return '—';const a=Math.abs(Number(v)),s=v>0?'+':v<0?'-':'';return s+(a>=1e8?(a/1e8).toFixed(2)+'亿':a>=1e4?(a/1e4).toFixed(0)+'万':a.toFixed(0))};
const flowPage=(kind,period)=>`https://data.eastmoney.com/bkzj/${kind==='industry'?'hy':'gn'}.html?stat=${period}`;
function toast(text){const el=$('#toast');el.textContent=text;el.style.display='block';setTimeout(()=>el.style.display='none',4000)}
function refreshFailure(source,error){
  if(error?.refreshFailure)refreshNotices.mark();
  else refreshNotices.capture(source,error);
}
async function json(url,options){
  const refreshing=options?.method==='POST'&&url.includes('/refresh');
  let serverRecorded=false;
  try{
    const res=await fetch(url,options);
    if(!res.ok){
      const x=await res.json().catch(()=>({}));
      serverRecorded=refreshing&&(res.status>=500||(res.status===422&&url==='/api/machine-watchlist/refresh'));
      throw new Error(x.detail||`请求失败 ${res.status}`);
    }
    const data=await res.json();
    if(refreshing&&data.warnings?.length)refreshNotices.mark();
    return data;
  }catch(error){
    if(refreshing){
      refreshNotices.capture(`刷新请求 ${url}`,error,serverRecorded);
      error.refreshFailure=true;
    }
    throw error;
  }
}
let loadVersion=0;
async function load(period=state.period,options){
  const version=++loadVersion;
  state.period=period;
  const [overview,sectors,concepts]=await Promise.all([json('/api/overview',options),json(`/api/sectors?period=${period}&sector_type=industry`,options),json(`/api/sectors?period=${period}&sector_type=concept`,options)]);
  if(version!==loadVersion)return;
  state.sectors=sectors.items;
  state.concepts=concepts.items;
  const src=overview.sources||{};
  state.sources=src;
  const stamp=v=>v?new Date(v).toLocaleString():'暂无数据';
  const latest=overview.sector_time||sectors.collected_at||concepts.collected_at;
  $('#stamp').textContent=`上次更新时间：${stamp(latest)}`;
  drawHeatmap();
  loadShanghaiIndex();
}
async function loadShanghaiIndex(){
  try{
    const x=await json('/api/market-summary');
    $('#sh-index-close').textContent=x&&x.close!=null?Number(x.close).toFixed(2):'—';
    $('#sh-index-change').textContent=x?`${signed(x.change_points)}  ${pct(x.pct_change)}`:'—';
    $('#sh-index').className=x?cls(x.pct_change):'';
    for(const key of ['up','flat','down'])$(`#breadth-${key}`).textContent=x?x[key]:'—';
    $('#market-amount').textContent=marketMoney(x?.amount_yuan);
    $('#yesterday-amount').textContent=`昨日成交额 ${marketMoney(x?.yesterday_amount_yuan)}`;
    const delta=x?.amount_change_yuan;
    $('#amount-change-label').textContent=delta==null?'比昨日':delta>0?'比昨日放量':delta<0?'比昨日缩量':'比昨日持平';
    $('#amount-change').textContent=marketMoney(delta);
    $('#amount-change-wrap').className=cls(delta);
    const referenceTime=x?.reference_time?new Date(String(x.reference_time).replace(' ','T')).toLocaleString('zh-CN',{month:'numeric',day:'numeric',hour:'2-digit',minute:'2-digit',hour12:false}):null;
    $('#sh-index-stamp').textContent=x?`行情 ${referenceTime||x.reference_time}`:'暂无缓存，请刷新';
  }catch(e){refreshFailure('市场概况读取',e);$('#sh-index-stamp').textContent='读取未完成，详情见“刷新通知”'}
}
function drawHeatmap(){
  const kindText=state.heatKind==='concept'?'概念':'行业',periodText=state.period===1?'今日':state.period+'日';
  $('#heat-title').textContent=`${kindText}资金`;
  $('#heat-legend').innerHTML=`面积＝主力净额｜红入绿出｜<a class="source-link" href="${flowPage(state.heatKind,state.period)}" target="_blank" rel="noopener noreferrer">${periodText} · 东方财富</a>`;
  const items=(state.heatKind==='concept'?state.concepts:state.sectors).slice(0,20);
  const container=$('#heatmap');
  if(!state.chart)state.chart=echarts.init(container);
  state.chart.clear();
  state.chart.off('click');
  if(!items.length){state.chart.setOption({title:{text:'当前周期暂无板块数据',textStyle:{color:'#8fa0b8'}}});return}
  const weights=items.map(x=>Math.sqrt(Math.abs(Number(x.net_flow)||0)));
  const floor=Math.max(...weights,1)/6;
  const data=items.map((x,i)=>({name:x.name,code:x.code,flow:x.net_flow,direction:x.flow_direction,rank:x.flow_rank,pct:x.pct_change,value:Math.max(weights[i],floor),itemStyle:{color:x.net_flow>0?'#a8323d':x.net_flow<0?'#116b62':'#39465c'}}));
  state.chart.setOption({tooltip:{formatter:p=>`${escapeHTML(p.name)}<br>涨跌幅 ${pct(p.data.pct)}<br>主力净额 ${flowMoney(p.data.flow)}<br>${p.data.direction==='in'?'净流入':'净流出'}第 ${p.data.rank} 名<br>面积按净额绝对值压缩`},series:[{type:'treemap',left:0,right:0,top:0,bottom:0,roam:false,nodeClick:false,breadcrumb:{show:false},visibleMin:0,squareRatio:1,label:{show:true,fontSize:13,lineHeight:18,color:'#fff',overflow:'break',formatter:p=>`${p.name.match(/.{1,6}/gu).join('\n')}\n${pct(p.data.pct)}\n${flowMoney(p.data.flow)}`},itemStyle:{borderColor:'#09101c',borderWidth:2,gapWidth:3},data}]});
  state.chart.on('click',p=>selectSector(p.data.code,p.name,state.heatKind));
}
function stockMarket(code){
  const digits=String(code||'').replace(/\D/g,'').slice(-6);
  if(/^(688|689)/.test(digits)) return 'star';
  if(/^(300|301)/.test(digits)) return 'gem';
  if(/^(4|8|92)/.test(digits)) return 'bse';
  return 'main';
}
function renderStocks(){
  const excludeST=$('#exclude-st').checked;
  const items=state.stocks.filter(x=>(state.market==='all'||stockMarket(x.code)===state.market)&&(!excludeST||!String(x.name).toUpperCase().includes('ST')));
  const labels={all:'全部市场',main:'主板（普通）',gem:'创业板',star:'科创板',bse:'北交所'};
  const code=state.selected?.code||'';
  const context=state.stockContext||{};
  const provider=context.source||(/^(881|308|309|301)/.test(code)?'同花顺旧板块缓存':code.startsWith('BK')?'东方财富':'未知来源');
  const sourceDate=context.trade_date?` · ${context.trade_date}`:'';
  const cacheNote=context.message?`${context.message} · `:'';
  $('#detail-meta').textContent=`${cacheNote}${provider}${sourceDate} · ${items.length}/${state.stocks.length}只 · ${labels[state.market]} · 涨幅排序`;
  const emptyMessage=context.message||'当前筛选条件下没有股票';
  $('#stocks').innerHTML=items.map(x=>`<tr><td>${x.code}</td><td>${x.name}</td><td class="num ${cls(x.pct_change)}">${pct(x.pct_change)}</td><td class="num">${x.close??'—'}</td><td class="num">${money(x.amount)}</td><td class="num">${pct(x.turnover)}</td><td class="num">${x.pe?.toFixed?.(1)??'—'}</td><td><button data-stock="${x.code}" data-name="${x.name}">关注</button></td></tr>`).join('')||`<tr><td colspan="8" class="empty">${escapeHTML(emptyMessage)}</td></tr>`;
  document.querySelectorAll('[data-stock]').forEach(b=>b.onclick=()=>addWatch('stock',b.dataset.stock,b.dataset.name));
}
async function selectSector(code,name,type='industry'){
  const version=++sectorLoadVersion;
  state.selected={code,name,type};state.stockContext=null;$('#detail-name').textContent=`${name} · ${type==='concept'?'概念':'行业'}`;$('#detail-meta').textContent='正在读取板块成分股…';$('#watch-sector').disabled=false;
  let request=sectorStockRequests.get(code);
  if(!request){
    request=json(`/api/sectors/${encodeURIComponent(code)}/stocks`).finally(()=>sectorStockRequests.delete(code));
    sectorStockRequests.set(code,request);
  }
  try{
    const data=await request;
    if(version!==sectorLoadVersion)return;
    data.items.sort((a,b)=>(b.pct_change||0)-(a.pct_change||0));state.stocks=data.items;state.stockContext={source:data.source,trade_date:data.trade_date,message:data.message};renderStocks();
  }catch(e){if(version!==sectorLoadVersion)return;refreshFailure(`成分股读取 · ${code}`,e);$('#detail-meta').textContent='成分股读取失败';$('#stocks').innerHTML='<tr><td colspan="8" class="empty">详情见“刷新通知”</td></tr>'}
}
async function addWatch(type,code,name){await json('/api/watchlist',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({item_type:type,item_code:code,item_name:name})});toast(`已将“${name}”加入3个月关注池`)}
let watchItems=[], watchLinks=[], watchSelection=null;
const watchSort={sector:{field:'pct',direction:'desc'},stock:{field:'pct',direction:'desc'}};
const watchGroup=item=>item.item_type==='stock'?'stock':'sector';
const escapeHTML=value=>String(value??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
function evaluateWatchShortTrend(rows,currentPct){
  const trend=calculateShortTrend(rows||[]);
  const todayOK=currentPct!=null&&Number.isFinite(Number(currentPct))&&Number(currentPct)>0;
  if(!trend||trend.count!==5){
    return {ok:false,title:'no：不足完整5个交易日数据，请在个股展开页更新日线'};
  }
  // Ignore only floating-point roundoff at exactly 10%, not display rounding.
  const gainOK=trend.returnPct-10>Number.EPSILON*Math.max(10,Math.abs(trend.returnPct))*8;
  const riseOK=trend.up>=3,highOK=trend.drawdownPct>=0;
  const ok=gainOK&&riseOK&&highOK&&todayOK;
  const title=[
    `截至 ${trend.endDate} · 前复权日线`,
    `5日涨幅 ${pct(trend.returnPct)}（需 >10%：${gainOK?'满足':'不满足'}）`,
    `${trend.up}涨 ${trend.down}跌 ${trend.flat}平（需 ≥3涨：${riseOK?'满足':'不满足'}）`,
    `距5日最高收盘 ${pct(trend.drawdownPct)}（需 ≥0：${highOK?'满足':'不满足'}）`,
    `今日涨跌 ${pct(currentPct)}（需 >0：${todayOK?'满足':'不满足'}）`
  ].join('；');
  return {ok,title};
}
function watchShortTrendCell(rows,currentPct){
  const {ok,title}=evaluateWatchShortTrend(rows,currentPct);
  return `<td class="num"><span class="trend-verdict${ok?' trend-verdict-ok':''}" title="${escapeHTML(title)}">${ok?'ok':'no'}</span></td>`;
}
function compareWatchRows(a,b,field,direction){
  const pinDifference=Number(Boolean(b.item.pinned))-Number(Boolean(a.item.pinned));
  if(pinDifference)return pinDifference;
  if(field==='trend'){
    const av=Number(evaluateWatchShortTrend(a.item.short_trend_rows,a.item.current_pct).ok);
    const bv=Number(evaluateWatchShortTrend(b.item.short_trend_rows,b.item.current_pct).ok);
    return (direction==='desc'?bv-av:av-bv)||a.index-b.index;
  }
  const source=field==='streak'?'streak':'current_pct';
  const av=Number(a.item[source]),bv=Number(b.item[source]);
  const aMissing=a.item[source]==null||!Number.isFinite(av),bMissing=b.item[source]==null||!Number.isFinite(bv);
  if(aMissing!==bMissing)return aMissing?1:-1;
  if(aMissing)return a.index-b.index;
  return (direction==='desc'?bv-av:av-bv)||a.index-b.index;
}
function updateWatchShortTrend(code,rows){
  const item=watchItems.find(x=>x.item_type==='stock'&&x.item_code===code);
  if(item){item.short_trend_rows=rows.slice(-6);renderWatch()}
}
function renderWatch(){
  const selected=watchItems.find(x=>watchSelection===x.item_type+'|'+x.item_code);
  let relatedCount=0;
  for(const kind of ['sector','stock']){
    const items=watchItems.map((item,index)=>({item,index})).filter(x=>watchGroup(x.item)===kind);
    const {field,direction}=watchSort[kind];
    items.sort((a,b)=>compareWatchRows(a,b,field,direction));
    document.querySelectorAll(`[data-watch-sort="${kind}"]`).forEach(button=>{
      const active=button.dataset.sortField===field;
      const isTrend=button.dataset.sortField==='trend';
      button.textContent=`${isTrend?'短期走势':button.dataset.sortField==='streak'?'连续表现':'今日涨跌'}${active?` ${direction==='desc'?'▼':'▲'}`:''}`;
      button.title=isTrend
        ? `同时满足：5日涨幅 >10%、≥3涨、距最高收盘 ≥0、今日涨幅 >0。${active&&direction==='desc'?'当前ok优先；点击改为no优先':'点击按ok优先排序'}；置顶优先`
        : active?(direction==='desc'?'当前从高到低；点击改为从低到高':'当前从低到高；点击改为从高到低'):'点击按此列从高到低排序';
      $(`#watch-${kind}-${button.dataset.sortField}-sort-head`).setAttribute('aria-sort',active?(direction==='desc'?'descending':'ascending'):'none');
    });
    $(`#watch-${kind}-count`).textContent=`${kind==='stock'?'个股':'板块'}（${items.length}）`;
    $(`#watch-${kind}s`).innerHTML=items.map(({item:x,index:i})=>{
      const isSelected=selected===x;
      const linked=selected&&watchGroup(selected)!==kind&&watchLinks.some(l=>kind==='stock'?(l.sector_code===selected.item_code&&l.stock_code===x.item_code):(l.stock_code===selected.item_code&&l.sector_code===x.item_code));
      if(linked)relatedCount++;
      const price=x.current_price==null?'—':Number(x.current_price).toFixed(2);
      const streak=Number(x.streak)||0;
      const performance=streak>1?`连涨 ${streak} 天`:streak===1?'上涨':streak<-1?`连跌 ${Math.abs(streak)} 天`:streak===-1?'下跌':'平盘';
      const performanceCell=`<td class="num ${cls(streak)}">${performance}</td>`;
      const trendCell=kind==='stock'?watchShortTrendCell(x.short_trend_rows,x.current_pct):'';
      const rowClass=[x.pinned?'watch-pinned':'',isSelected?'watch-selected':linked?'watch-linked':''].filter(Boolean).join(' ');
      const nameAction=kind==='stock'
        ? `data-stock-quick="${i}" title="打开个股速览"`
        : `data-sector-quick="${i}" title="打开板块分析"`;
      return `<tr class="${rowClass}" data-watch-row="${i}"><td><button ${nameAction}>${escapeHTML(x.item_name)}<small>${escapeHTML(x.item_code)}${isSelected?' · 已选':linked?' · 关联':''}</small></button></td><td class="num watch-price ${cls(x.current_pct)}">${price}</td><td class="num watch-change ${cls(x.current_pct)}">${pct(x.current_pct)}</td>${performanceCell}${trendCell}<td>${x.expires_at?new Date(x.expires_at).toLocaleDateString():'—'}</td><td><details class="watch-more"><summary>更多</summary><div class="watch-menu"><button data-pin="${i}" data-pinned="${x.pinned?'false':'true'}">${x.pinned?'取消置顶':'置顶'}</button><button data-extend="${i}" data-period="15d">延长15天</button><button data-extend="${i}" data-period="1m">延长1个月</button><button class="remove" data-remove="${i}">移除</button></div></details></td></tr>`;
    }).join('')||`<tr><td colspan="${kind==='stock'?7:6}" class="empty">暂无关注记录</td></tr>`;
  }
  $('#watch-link-status').textContent=selected?`${selected.item_name}：关联 ${relatedCount} 项（绿色）`:'';
  $('#watch-link-status').hidden=!selected;
  const toggleWatchSelection=i=>{const x=watchItems[Number(i)];const key=x.item_type+'|'+x.item_code;watchSelection=watchSelection===key?null:key;renderWatch()};
  document.querySelectorAll('[data-sector-quick]').forEach(b=>b.onclick=()=>{const x=watchItems[Number(b.dataset.sectorQuick)];openSectorDetail(x.item_code)});
  document.querySelectorAll('[data-stock-quick]').forEach(b=>b.onclick=()=>{const x=watchItems[Number(b.dataset.stockQuick)];openStockDetail(x.item_code)});
  document.querySelectorAll('[data-watch-row]').forEach(row=>row.onclick=event=>{if(!event.target.closest('button,summary,details,a'))toggleWatchSelection(row.dataset.watchRow)});
  document.querySelectorAll('[data-pin]').forEach(b=>b.onclick=async()=>{
    const item=watchItems[Number(b.dataset.pin)],pinned=b.dataset.pinned==='true';b.disabled=true;
    try{await json(`/api/watchlist/${encodeURIComponent(item.item_type)}/${encodeURIComponent(item.item_code)}/pin?pinned=${pinned}`,{method:'POST'});await loadWatch();toast(pinned?'已置顶':'已取消置顶')}
    catch(e){toast(e.message);b.disabled=false}
  });
  document.querySelectorAll('[data-extend]').forEach(b=>b.onclick=async()=>{
    const item=watchItems[Number(b.dataset.extend)],label=b.dataset.period==='15d'?'15天':'1个月';
    b.disabled=true;
    try{await json(`/api/watchlist/${encodeURIComponent(item.item_type)}/${encodeURIComponent(item.item_code)}/extend?period=${b.dataset.period}`,{method:'POST'});await loadWatch();toast(`已延长${label}`)}
    catch(e){toast(e.message);b.disabled=false}
  });
  document.querySelectorAll('[data-remove]').forEach(b=>b.onclick=async()=>{
    const item=watchItems[Number(b.dataset.remove)];
    b.disabled=true;
    try{await json(`/api/watchlist/${encodeURIComponent(item.item_type)}/${encodeURIComponent(item.item_code)}`,{method:'DELETE'});await loadWatch()}
    catch(e){toast(e.message);b.disabled=false}
  });
}
async function loadWatch(options){
  try{const data=await json('/api/watchlist?quotes=true',options);watchItems=data.items;watchLinks=data.links||[];renderWatch()}
  catch(e){refreshFailure('关注池读取',e)}
}
let machineItems=[],machineLinks=[],machineSelection=null;
let candidateItems=[],candidateLinks=[],candidateSelection=null;
const machineSort={sector:{field:'pct',direction:'desc'},stock:{field:'pct',direction:'desc'}};
const candidateSort={sector:{field:'pct',direction:'desc'},stock:{field:'pct',direction:'desc'}};
function renderDerivedPool(prefix){
  const isMachine=prefix==='machine';
  const items=isMachine?machineItems:candidateItems;
  const links=isMachine?machineLinks:candidateLinks;
  const selection=isMachine?machineSelection:candidateSelection;
  const sort=isMachine?machineSort:candidateSort;
  const selected=items.find(x=>selection===x.item_type+'|'+x.item_code);
  let relatedCount=0;
  for(const kind of ['sector','stock']){
    const {field,direction}=sort[kind];
    const rows=items.map((item,index)=>({item,index})).filter(x=>watchGroup(x.item)===kind).sort((a,b)=>{
      const pin=Number(Boolean(b.item.pinned))-Number(Boolean(a.item.pinned));if(pin)return pin;
      const source=field==='streak'?'streak':'current_pct';
      const av=Number(a.item[source]),bv=Number(b.item[source]);
      const aMissing=a.item[source]==null||!Number.isFinite(av),bMissing=b.item[source]==null||!Number.isFinite(bv);
      if(aMissing!==bMissing)return aMissing?1:-1;
      if(aMissing)return a.index-b.index;
      return direction==='desc'?bv-av:av-bv;
    });
    document.querySelectorAll(`[data-${prefix}-sort="${kind}"]`).forEach(button=>{
      const active=button.dataset.sortField===field;
      button.textContent=`${button.dataset.sortField==='streak'?'连续表现':'今日涨跌'}${active?` ${direction==='desc'?'▼':'▲'}`:''}`;
      button.title=active?(direction==='desc'?'当前从高到低；点击改为从低到高':'当前从低到高；点击改为从高到低'):'点击按此列从高到低排序';
      $(`#${prefix}-${kind}-${button.dataset.sortField}-sort-head`).setAttribute('aria-sort',active?(direction==='desc'?'descending':'ascending'):'none');
    });
    $(`#${prefix}-${kind}-count`).textContent=`${kind==='stock'?'个股':'板块'}（${rows.length}）`;
    $(`#${prefix}-${kind}s`).innerHTML=rows.map(({item:x,index:i})=>{
      const isSelected=selected===x;
      const linked=selected&&watchGroup(selected)!==kind&&links.some(l=>kind==='stock'?(l.sector_code===selected.item_code&&l.stock_code===x.item_code):(l.stock_code===selected.item_code&&l.sector_code===x.item_code));
      if(linked)relatedCount++;
      const price=x.current_price==null?'—':Number(x.current_price).toFixed(2),streakValue=x.streak==null?null:Number(x.streak),streak=Number.isFinite(streakValue)?streakValue:null;
      const performance=streak==null?'—':streak>1?`连涨 ${streak} 天`:streak===1?'上涨':streak<-1?`连跌 ${Math.abs(streak)} 天`:streak===-1?'下跌':'平盘';
      const performanceTitle=kind==='sector'?(streak==null?'本轮板块日线更新失败，连续表现未知':`${x.streak_source||'日线缓存'} · 截至 ${x.streak_date||'未知日期'}`):'';
      const action=kind==='stock'?`data-${prefix}-stock="${i}"`:`data-${prefix}-sector="${i}"`;
      const rowClass=[x.pinned?'watch-pinned':'',isSelected?'watch-selected':linked?'watch-linked':''].filter(Boolean).join(' ');
      const itemMeta=kind==='stock'
        ? escapeHTML(x.item_code)
        : `${escapeHTML(x.item_code)} · ${x.item_type==='concept'?'概念':'行业'}`;
      return `<tr class="${rowClass}" data-${prefix}-row="${i}"><td><button ${action}>${escapeHTML(x.item_name)}<small>${itemMeta}</small></button></td><td class="num watch-price ${cls(x.current_pct)}">${price}</td><td class="num watch-change ${cls(x.current_pct)}">${pct(x.current_pct)}</td><td class="num ${cls(streak)}" title="${escapeHTML(performanceTitle)}">${performance}</td><td>${x.selected_at?new Date(x.selected_at).toLocaleString():'—'}</td><td><details class="watch-more"><summary>更多</summary><div class="watch-menu"><button data-${prefix}-pin="${i}" data-pinned="${x.pinned?'false':'true'}">${x.pinned?'取消置顶':'置顶'}</button><button ${action}>查看分析</button></div></details></td></tr>`;
    }).join('')||`<tr><td colspan="6" class="empty">${isMachine?'本次机选暂无符合条件的记录':'暂无满足六个时段均入池的候选'}</td></tr>`;
    document.querySelectorAll(`[data-${prefix}-${kind}]`).forEach(b=>b.onclick=()=>{
      const key=prefix+(kind==='stock'?'Stock':'Sector');
      const x=items[Number(b.dataset[key])];
      if(x)(kind==='stock'?openStockDetail:openSectorDetail)(x.item_code);
    });
  }
  $(`#${prefix}-link-status`).textContent=selected?`${selected.item_name}：关联 ${relatedCount} 项（绿色）`:'';
  $(`#${prefix}-link-status`).hidden=!selected;
  document.querySelectorAll(`[data-${prefix}-row]`).forEach(row=>row.onclick=event=>{
    if(event.target.closest('button,summary,details,a'))return;
    const x=items[Number(row.dataset[prefix+'Row'])],key=x.item_type+'|'+x.item_code;
    if(isMachine)machineSelection=machineSelection===key?null:key;
    else candidateSelection=candidateSelection===key?null:key;
    renderDerivedPool(prefix);
  });
  document.querySelectorAll(`[data-${prefix}-pin]`).forEach(b=>b.onclick=async()=>{
    const x=items[Number(b.dataset[prefix+'Pin'])],pinned=b.dataset.pinned==='true';b.disabled=true;
    try{
      await json(`/api/machine-watchlist/${encodeURIComponent(x.item_type)}/${encodeURIComponent(x.item_code)}/pin?pinned=${pinned}`,{method:'POST'});
      await (isMachine?loadMachine():loadCandidate());
      toast(pinned?'已置顶':'已取消置顶');
    }catch(e){toast(e.message);b.disabled=false}
  });
}
function renderMachine(){renderDerivedPool('machine')}
async function loadMachine(){
  try{const data=await json('/api/machine-watchlist');machineItems=data.items||[];machineLinks=data.links||[];renderMachine();const s=data.summary||{};$('#machine-status').textContent=data.updated_at?`${new Date(data.updated_at).toLocaleString()} · 板块 ${s.boards??0} · 个股 ${s.stocks??0}`:'尚未执行'}
  catch(e){refreshFailure('机选关注读取',e)}
}
function renderCandidate(){renderDerivedPool('candidate')}
async function loadCandidate(){
  try{
    const data=await json('/api/candidate-watchlist');
    candidateItems=data.items||[];candidateLinks=data.links||[];renderCandidate();
    const q=data.qualification||{},s=data.summary||{},dates=q.complete_trade_dates||[];
    $('#candidate-status').textContent=q.ready
      ? `${dates.join(' 至 ')} · 板块 ${s.boards??0} · 个股 ${s.stocks??0}`
      : q.message||'历史数据不足';
    const observed=q.observed_dates||[],recorded=observed.reduce((sum,x)=>sum+(x.slots||[]).length,0);
    const coverage=observed.map(x=>`${x.trade_date}：${(x.slots||[]).join(' / ')||'无记录'}`).join('；');
    $('#candidate-coverage').textContent=`已记录 ${recorded} / ${q.required_snapshots||6}：${coverage||'尚无时段记录'}`;
  }catch(e){refreshFailure('关注候选板块读取',e)}
}
$('#refresh-machine').onclick=async()=>{const b=$('#refresh-machine');b.disabled=true;b.textContent='机选中…';try{const d=await json('/api/machine-watchlist/refresh',{method:'POST'});await loadMachine();if(d.message)toast(d.message);else if(!d.warnings.length)toast(`机选完成：板块 ${d.boards} · 个股 ${d.stocks}`)}catch(e){refreshFailure('机选关注',e)}finally{b.disabled=false;b.textContent='立即机选'}};
$('#clear-machine-selection').onclick=()=>{machineSelection=null;renderMachine()};
document.querySelectorAll('[data-machine-sort]').forEach(b=>b.onclick=()=>{const kind=b.dataset.machineSort,field=b.dataset.sortField,current=machineSort[kind];machineSort[kind]={field,direction:current.field===field&&current.direction==='desc'?'asc':'desc'};renderMachine()});
$('#refresh-candidate').onclick=async()=>{const b=$('#refresh-candidate');b.disabled=true;try{await loadCandidate()}finally{b.disabled=false}};
$('#clear-candidate-selection').onclick=()=>{candidateSelection=null;renderCandidate()};
document.querySelectorAll('[data-candidate-sort]').forEach(b=>b.onclick=()=>{const kind=b.dataset.candidateSort,field=b.dataset.sortField,current=candidateSort[kind];candidateSort[kind]={field,direction:current.field===field&&current.direction==='desc'?'asc':'desc'};renderCandidate()});
let watchSyncRunning=false;
async function syncWatchAcrossDevices(){
  if(watchSyncRunning||document.hidden||$('#watch-page').hidden)return;
  watchSyncRunning=true;
  try{await loadWatch()}finally{watchSyncRunning=false}
}
setInterval(()=>syncWatchAcrossDevices().catch(()=>{}),5000);
document.addEventListener('visibilitychange',()=>syncWatchAcrossDevices().catch(()=>{}));
$('#clear-watch-selection').onclick=()=>{watchSelection=null;renderWatch()};
document.querySelectorAll('[data-watch-sort]').forEach(b=>b.onclick=()=>{const kind=b.dataset.watchSort,field=b.dataset.sortField,current=watchSort[kind];watchSort[kind]={field,direction:current.field===field&&current.direction==='desc'?'asc':'desc'};renderWatch()});
$('#refresh-watch-links').onclick=async()=>{const b=$('#refresh-watch-links');b.disabled=true;b.textContent='读取关联中…';try{const data=await json('/api/watchlist/refresh-links',{method:'POST'});await loadWatch();if(!data.warnings.length)toast('关联已更新')}catch(e){refreshFailure('更新关注关联',e)}finally{b.disabled=false;b.textContent='更新关联'}};
const REFRESH_STATUS_IDLE_MS=30000,REFRESH_STATUS_ACTIVE_MS=2000;
let observedRefresh=null,refreshStatusLoaded=false;
let refreshStatusRunning=false,refreshStatusLastFailure='',refreshStatusTimer=null;
$('#refresh').onclick=async()=>{
  const button=$('#refresh');button.disabled=true;button.textContent='刷新中…';
  scheduleRefreshStatusPoll(REFRESH_STATUS_ACTIVE_MS);
  try{
    const result=await json('/api/refresh',{method:'POST'});
    await load();
    if(!$('#watch-page').hidden)await loadWatch();
    if(result.skipped)toast(result.message||'刷新正在进行，请稍候');
    else if(!result.ok||result.warnings?.length)refreshNotices.mark();
    else toast('基础行情刷新成功');
  }catch(error){refreshFailure('行情刷新',error)}
  finally{button.disabled=false;button.textContent='立即刷新';pollRefreshStatusNow()}
};
async function loadRefreshStatus(options){
  const status=await json('/api/refresh-status',options);
  refreshStatusLastFailure='';
  refreshNotices.badge(status.notice_count||0);
  void refreshNotices.flush();
  const changed=refreshStatusLoaded&&status.last_finished_at&&status.last_finished_at!==observedRefresh;
  let retrySoon=false;
  if(changed){
    try{
      await load(state.period,options);
      if(!$('#watch-page').hidden)await loadWatch(options);
      if(!$('#candidate-page').hidden)await loadCandidate();
      if(!$('#machine-page').hidden)await loadMachine();
    }catch(error){
      // The status read succeeded; retry the dashboard update on the next poll.
      refreshFailure('刷新后行情读取',error);
      retrySoon=true;
    }
  }
  if(!retrySoon)observedRefresh=status.last_finished_at;
  refreshStatusLoaded=true;
  return {status,retrySoon};
}
function clearRefreshStatusPoll(){
  if(refreshStatusTimer===null)return;
  clearTimeout(refreshStatusTimer);
  refreshStatusTimer=null;
}
function scheduleRefreshStatusPoll(delay){
  clearRefreshStatusPoll();
  if(document.hidden||navigator.onLine===false)return;
  refreshStatusTimer=setTimeout(()=>{
    refreshStatusTimer=null;
    void pollRefreshStatus();
  },delay);
}
function pollRefreshStatusNow(){
  clearRefreshStatusPoll();
  void pollRefreshStatus();
}
async function pollRefreshStatus(){
  if(refreshStatusRunning||document.hidden||navigator.onLine===false)return;
  clearRefreshStatusPoll();
  refreshStatusRunning=true;
  let nextDelay=REFRESH_STATUS_IDLE_MS;
  const controller=new AbortController(),timer=setTimeout(()=>controller.abort(),10000);
  try{
    const result=await loadRefreshStatus({cache:'no-store',signal:controller.signal});
    if(result.status?.running||result.retrySoon)nextDelay=REFRESH_STATUS_ACTIVE_MS;
  }catch(error){
    nextDelay=REFRESH_STATUS_ACTIVE_MS;
    const reason=controller.signal.aborted?'请求超时（10 秒）'
      :error?.name==='TypeError'?`连接未完成（${error.message}）`:String(error?.message??error);
    const message=`读取 /api/refresh-status 失败：${reason}。请检查网络或页面访问地址；页面可见时会自动重试。`;
    // Keep one notice for a continuous failure, even after it has been synced.
    if(message!==refreshStatusLastFailure){
      refreshStatusLastFailure=message;
      refreshFailure('刷新状态读取',new Error(message));
    }
  }finally{
    clearTimeout(timer);
    refreshStatusRunning=false;
    scheduleRefreshStatusPoll(nextDelay);
  }
}
pollRefreshStatusNow();
document.addEventListener('visibilitychange',pollRefreshStatusNow);
window.addEventListener('online',pollRefreshStatusNow);
$('#watch-sector').onclick=()=>state.selected&&addWatch('sector',state.selected.code,state.selected.name);
document.querySelectorAll('.market').forEach(b=>b.onclick=()=>{state.market=b.dataset.market;document.querySelectorAll('.market').forEach(x=>x.classList.toggle('active',x===b));renderStocks()});
$('#exclude-st').onchange=renderStocks;
document.querySelectorAll('nav button[data-page]').forEach(b=>b.onclick=()=>{
  document.querySelectorAll('nav button[data-page]').forEach(x=>x.classList.toggle('active',x===b));
  const page=b.dataset.page;
  for(const name of ['radar','watch','candidate','machine','notices'])$(`#${name}-page`).hidden=page!==name;
  if(page==='watch')loadWatch();
  if(page==='candidate')loadCandidate();
  if(page==='machine')loadMachine();
  if(page==='notices')loadNotices(true);
});
document.querySelectorAll('.period').forEach(b=>b.onclick=async()=>{document.querySelectorAll('.period').forEach(x=>x.classList.toggle('active',x===b));try{await load(Number(b.dataset.period))}catch(e){refreshFailure('板块行情读取',e)}});
document.querySelectorAll('.heat-kind').forEach(b=>b.onclick=()=>{state.heatKind=b.dataset.kind;document.querySelectorAll('.heat-kind').forEach(x=>x.classList.toggle('active',x===b));drawHeatmap()});
let searchVersion=0, searchTimer;
async function searchStocks(){
  const version=++searchVersion, q=$('#stock-search').value.trim();
  $('#stock-search-results').hidden=!q;
  $('#stock-search-rows').replaceChildren();
  if(!q)return;
  $('#stock-search-status').textContent='搜索中…';
  try{
    const data=await json(`/api/stocks/search?q=${encodeURIComponent(q)}`);
    if(version!==searchVersion)return;
    $('#stock-search-status').textContent=!data.trade_date?'暂无数据，请刷新':`${state.sources?.stocks||'未知来源'} · ${data.trade_date} · ${data.total}只${data.total>50?'（显示前50）':''}`;
    $('#stock-search-rows').innerHTML=data.items.map((x,i)=>`<tr><td>${escapeHTML(x.code)}</td><td>${escapeHTML(x.name)}</td><td>${x.close??'—'}</td><td class="${cls(x.pct_change)}">${pct(x.pct_change)}</td><td><button data-search-add="${i}">关注</button></td></tr>`).join('');
    document.querySelectorAll('[data-search-add]').forEach(b=>b.onclick=async()=>{
      const x=data.items[Number(b.dataset.searchAdd)];b.disabled=true;
      try{await addWatch('stock',x.code,x.name);b.textContent='已关注';if(!$('#watch-page').hidden)await loadWatch()}
      catch(e){toast(e.message);b.disabled=false}
    });
  }catch(e){if(version===searchVersion)$('#stock-search-status').textContent=`搜索失败：${e.message}`}
}
$('#stock-search').oninput=()=>{++searchVersion;clearTimeout(searchTimer);searchTimer=setTimeout(searchStocks,250)};
$('#stock-search-form').onsubmit=e=>{e.preventDefault();clearTimeout(searchTimer);searchStocks()};
load().catch(e=>refreshFailure('行情页面读取',e));
async function loadBoardActivity(update=false){
  const button=$('#refresh-board-activity');button.disabled=true;
  if(update)$('#board-activity-status').textContent='正在联网更新，旧榜单暂时保留…';
  try{
    const [d,watch]=await Promise.all([json('/api/board-activity'+(update?'/refresh':''),update?{method:'POST'}:undefined),json('/api/watchlist')]);
    const watched=new Set(watch.items.filter(x=>watchGroup(x)==='sector').map(x=>x.item_code));
    $('#board-activity-status').textContent=d.source_time?`${d.source||'东方财富'} · ${d.source_time} · ${d.items.length}/${d.total}个板块`:'暂无缓存，请更新';
    $('#board-activity-rows').innerHTML=d.items.slice(0,30).map((x,i)=>`<tr><td><a href="https://quote.eastmoney.com/bk/90.${encodeURIComponent(x.code)}.html" target="_blank" rel="noopener noreferrer">${escapeHTML(x.name)} ↗</a></td><td class="${cls(x.pct_change)}">${pct(x.pct_change)}</td><td class="${cls(x.main_net_inflow)}">${money(x.main_net_inflow)}</td><td>${x.count}</td><td>${x.stock_code?`<button data-activity-stock="${escapeHTML(x.stock_code)}">${escapeHTML(x.stock_name)} · ${escapeHTML(x.stock_change_type||'')} ${escapeHTML(x.stock_code)}</button>`:'—'}</td><td>${(x.types||[]).slice(0,3).map(t=>`${escapeHTML(t.name)} ${t.count}次`).join('；')||'—'}</td><td><button data-activity-watch="${i}" ${watched.has(x.code)?'disabled':''}>${watched.has(x.code)?'已关注':'关注板块'}</button></td></tr>`).join('')||'<tr><td colspan="7" class="empty">尚无异动记录</td></tr>';
    document.querySelectorAll('[data-activity-watch]').forEach(b=>b.onclick=async()=>{
      const x=d.items[Number(b.dataset.activityWatch)];b.disabled=true;
      try{await addWatch('sector',x.code,x.name);b.textContent='已关注';if(!$('#watch-page').hidden)await loadWatch()}
      catch(e){b.disabled=false;toast(e.message)}
    });
    document.querySelectorAll('[data-activity-stock]').forEach(b=>b.onclick=()=>openStockDetail(b.dataset.activityStock));
  }catch(e){refreshFailure('大盘异动',e);$('#board-activity-status').textContent='未更新，详情见“刷新通知”；当前表格若有内容为旧缓存。'}
  finally{button.disabled=false}
}
$('#refresh-board-activity').onclick=()=>loadBoardActivity(true);
loadBoardActivity();
new ResizeObserver(()=>state.chart&&state.chart.resize()).observe($('#heatmap'));
