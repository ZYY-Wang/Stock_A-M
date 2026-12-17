const {test}=require('node:test');
const assert=require('node:assert/strict');
const fs=require('node:fs');
const vm=require('node:vm');
const path=require('node:path');
const staticDir=path.join(__dirname,'../src/stock_monitor/static');

test('browser failures survive reload and are delivered with their original identity',async()=>{
  const stored=new Map(),sent=[];
  let online=false;
  const storage={
    get length(){return stored.size},key:i=>[...stored.keys()][i],
    getItem:key=>stored.get(key),setItem:(key,value)=>stored.set(key,value),removeItem:key=>stored.delete(key)
  };
  function load(){
    const context=vm.createContext({
      localStorage:storage,document:{getElementById:()=>null},
      AbortController,setTimeout,clearTimeout,
      fetch:async(url,options)=>{
        if(!online)throw new Error('offline');
        sent.push(JSON.parse(options.body));return {ok:true};
      }
    });
    vm.runInContext(fs.readFileSync(path.join(staticDir,'notice-client.js'),'utf8')+'\nthis.notices=refreshNotices;',context);
    return context.notices;
  }
  const first=load();
  first.capture('刷新请求','Failed to fetch');
  await new Promise(resolve=>setImmediate(resolve));
  assert.equal(stored.size,1);
  const original=first.pending()[0];
  first.capture('刷新请求','Failed to fetch');
  assert.equal(stored.size,1);
  const second=load();
  assert.equal(second.pending()[0].event_key,original.event_key);
  online=true;
  await second.flush();
  assert.equal(stored.size,0);
  assert.equal(sent[0].created_at,original.created_at);
  assert.equal(sent[0].event_key,original.event_key);
  second.capture('行情刷新','server already recorded',true);
  assert.equal(second.pending().length,0);
});

test('notice text is complete, safe to display, and available when clipboard permission fails',async()=>{
  const elements=new Map();
  const element=id=>{
    if(!elements.has(id))elements.set(id,{textContent:'',innerHTML:'',hidden:true,value:'',focus(){},select(){this.selected=true}});
    return elements.get(id);
  };
  const context=vm.createContext({
    document:{getElementById:element},navigator:{clipboard:{writeText:async()=>{throw new Error('denied')}}}
  });
  const source=fs.readFileSync(path.join(staticDir,'refresh-notices.js'),'utf8');
  vm.runInContext(source.slice(0,source.indexOf("noticeElement('reload-notices').onclick")),context);
  context.fixture={
    source:'个股刷新',created_at:'2026-09-26T10:00:00+08:00',message:'<img onerror=alert(1)>'+('完整错误\n'.repeat(60)),
    details:{results:[{module:'stocks',ok:false,error:'RemoteDisconnected'}]}
  };
  vm.runInContext('noticeItems=[fixture];renderNotices()',context);
  assert.ok(!element('notice-list').innerHTML.includes('<img'));
  assert.ok(element('notice-list').innerHTML.includes('&lt;img'));
  const text=context.noticeText(context.fixture);
  assert.ok(text.includes(context.fixture.message));
  assert.ok(text.includes('个股：失败 · RemoteDisconnected'));
  await context.copyNotices(text);
  assert.equal(element('notice-copy-text').value,text);
  assert.equal(element('notice-copy-text').hidden,false);
  assert.equal(element('notice-copy-text').selected,true);
});

test('main navigation switches directly between all five peer pages',()=>{
  const pages=Object.fromEntries(['radar','watch','candidate','machine','notices'].map(name=>[
    `#${name}-page`,{hidden:name!=='radar'}
  ]));
  const buttons=['radar','watch','candidate','machine','notices'].map(page=>{
    const button={dataset:{page},active:page==='radar'};
    button.classList={toggle:(name,value)=>{if(name==='active')button.active=value}};
    return button;
  });
  const loads=[];
  const context=vm.createContext({
    document:{querySelectorAll:selector=>{
      assert.equal(selector,'nav button[data-page]');
      return buttons;
    }},
    $:selector=>pages[selector],
    loadWatch:()=>loads.push('watch'),
    loadCandidate:()=>loads.push('candidate'),
    loadMachine:()=>loads.push('machine'),
    loadNotices:force=>loads.push(`notices:${force}`)
  });
  const source=fs.readFileSync(path.join(staticDir,'app.js'),'utf8');
  const start=source.indexOf("document.querySelectorAll('nav button[data-page]').forEach");
  const end=source.indexOf("document.querySelectorAll('.period')");
  vm.runInContext(source.slice(start,end),context);

  for(const page of ['notices','watch','candidate','machine','radar']){
    buttons.find(button=>button.dataset.page===page).onclick();
    assert.deepEqual(
      Object.entries(pages).filter(([,element])=>!element.hidden).map(([selector])=>selector),
      [`#${page}-page`]
    );
    assert.equal(buttons.find(button=>button.active).dataset.page,page);
  }
  assert.deepEqual(loads,['notices:true','watch','candidate','machine']);
});

test('duplicate sector clicks share one constituent request',async()=>{
  let resolveRequest;
  const pending=new Promise(resolve=>{resolveRequest=resolve});
  const calls=[],renders=[];
  const elements=new Map();
  const $=selector=>{
    if(!elements.has(selector))elements.set(selector,{textContent:'',innerHTML:'',disabled:false});
    return elements.get(selector);
  };
  const context=vm.createContext({
    state:{},sectorStockRequests:new Map(),sectorLoadVersion:0,$,
    json:url=>{calls.push(url);return pending},
    renderStocks:()=>renders.push('render'),
    refreshFailure:()=>assert.fail('no failure'),encodeURIComponent
  });
  const source=fs.readFileSync(path.join(staticDir,'app.js'),'utf8');
  const start=source.indexOf('async function selectSector(');
  const end=source.indexOf('async function addWatch(');
  vm.runInContext(source.slice(start,end)+'\nthis.selectSector=selectSector;',context);

  const first=context.selectSector('BK1015','测试板块');
  const second=context.selectSector('BK1015','测试板块');
  assert.deepEqual(calls,['/api/sectors/BK1015/stocks']);
  resolveRequest({items:[],cached:true,source:'本地行情缓存',message:'暂无缓存'});
  await Promise.all([first,second]);
  assert.deepEqual(renders,['render']);
});

test('machine watch header separates actions from three information columns',()=>{
  const html=fs.readFileSync(path.join(staticDir,'index.html'),'utf8');
  const pageStart=html.indexOf('<section id="machine-page"');
  const headerStart=html.indexOf('<div class="machine-header">',pageStart);
  const header=html.slice(headerStart,html.indexOf('<div class="watch-grid">',headerStart));
  assert.match(header,/machine-heading-row[\s\S]*机选关注[\s\S]*清除高亮[\s\S]*立即机选/);
  assert.match(header,/machine-info-grid[\s\S]*上次机选时间[\s\S]*筛选规则[\s\S]*通知规则/);
  assert.ok(header.indexOf('machine-heading-actions')<header.indexOf('machine-info-grid'));
  assert.match(header,/急涨≥3个百分点、急跌≥2个百分点/);
});

test('candidate pool follows watchlist in navigation and mirrors machine layout',()=>{
  const html=fs.readFileSync(path.join(staticDir,'index.html'),'utf8');
  assert.ok(html.indexOf('data-page="watch"')<html.indexOf('data-page="candidate"'));
  assert.ok(html.indexOf('data-page="candidate"')<html.indexOf('data-page="machine"'));
  const page=html.slice(html.indexOf('<section id="candidate-page"'),html.indexOf('<section id="machine-page"'));
  assert.match(page,/关注候选板块[\s\S]*最近 2 个完整交易日[\s\S]*10:30、14:00、15:30/);
  assert.match(page,/candidate-sector-count[\s\S]*candidate-stock-count/);
});

test('recorded refresh errors do not create a duplicate or a failure toast',async()=>{
  const captures=[];
  const context=vm.createContext({
    refreshNotices:{capture:(...args)=>captures.push(args),mark:()=>{}},
    fetch:async()=>({ok:false,status:503,json:async()=>({detail:'主备用节点断连'})}),
    toast:()=>assert.fail('no transient failure toast')
  });
  const source=fs.readFileSync(path.join(staticDir,'app.js'),'utf8');
  vm.runInContext(source.slice(source.indexOf('function refreshFailure('),source.indexOf('let loadVersion=')),context);
  await assert.rejects(context.json('/api/machine-watchlist/refresh',{method:'POST'}),error=>{
    context.refreshFailure('机选关注',error);
    return error.message==='主备用节点断连';
  });
  assert.equal(captures.length,1);
  assert.equal(captures[0][2],true);
});

test('manual refresh runs normally regardless of trading-day schedule',async()=>{
  const elements=new Map(),toasts=[],pollDelays=[];
  const $=selector=>{
    if(!elements.has(selector))elements.set(selector,{disabled:false,textContent:'',hidden:true});
    return elements.get(selector);
  };
  const context=vm.createContext({
    $,toast:text=>toasts.push(text),
    json:async()=>({ok:true,warnings:[]}),
    load:async()=>{},loadWatch:async()=>{},pollRefreshStatusNow:()=>{},
    REFRESH_STATUS_ACTIVE_MS:2000,
    scheduleRefreshStatusPoll:delay=>pollDelays.push(delay),
    refreshNotices:{mark:()=>{}},refreshFailure:()=>assert.fail('no refresh failure')
  });
  const source=fs.readFileSync(path.join(staticDir,'app.js'),'utf8');
  const start=source.indexOf("$('#refresh').onclick=async()=>");
  const end=source.indexOf('async function loadRefreshStatus');
  vm.runInContext(source.slice(start,end),context);
  await $('#refresh').onclick();
  assert.deepEqual(toasts,['基础行情刷新成功']);
  assert.deepEqual(pollDelays,[2000]);
});

test('manual machine selection displays its live result regardless of trading-day schedule',async()=>{
  const button={disabled:false,textContent:'立即机选'},toasts=[];
  const context=vm.createContext({
    $:selector=>{assert.equal(selector,'#refresh-machine');return button},
    json:async()=>({ok:true,warnings:[],cached:false,boards:2,stocks:16}),
    loadMachine:async()=>{},toast:text=>toasts.push(text),
    refreshFailure:()=>assert.fail('no refresh failure')
  });
  const source=fs.readFileSync(path.join(staticDir,'app.js'),'utf8');
  const start=source.indexOf("$('#refresh-machine').onclick=async()=>");
  const end=source.indexOf("$('#clear-machine-selection').onclick");
  vm.runInContext(source.slice(start,end),context);
  await button.onclick();
  assert.deepEqual(toasts,['机选完成：板块 2 · 个股 16']);
  assert.equal(button.disabled,false);
  assert.equal(button.textContent,'立即机选');
});

test('opening an uncached sector detail performs its user-triggered refresh',async()=>{
  const calls=[],toasts=[],rendered=[];
  const elements=new Map();
  const $=selector=>{
    if(!elements.has(selector))elements.set(selector,{
      open:false,hidden:false,textContent:'',
      showModal(){this.open=true},replaceChildren(){}
    });
    return elements.get(selector);
  };
  const response={
    kind:'sector',code:'BK0870',cached:false,refresh_allowed:true,
    rows:[],snapshot:{},warnings:[],comparisons:[],memberships:[],source:'东方财富 · 板块日线'
  };
  const context=vm.createContext({
    $,detailVersion:0,detailCode:null,detailKind:'stock',detailCharts:{},
    resetShortTrend:()=>{},renderDetail:data=>rendered.push(data),
    updateMachineSectorStreak:()=>{},refreshFailure:()=>assert.fail('no refresh failure'),
    toast:text=>toasts.push(text),
    json:async(url,options)=>{
      calls.push([url,options?.method||'GET']);
      return options?.method==='POST'
        ? {...response,cached:true,rows:[{date:'2026-09-30',close:11}]}
        : response;
    }
  });
  const source=fs.readFileSync(path.join(staticDir,'detail.js'),'utf8');
  const start=source.indexOf('async function openSectorDetail(');
  const end=source.indexOf("$('#close-stock-dialog').onclick");
  vm.runInContext(source.slice(start,end),context);

  await context.openSectorDetail('BK0870');
  assert.deepEqual(calls,[
    ['/api/sectors/BK0870/detail','GET'],
    ['/api/sectors/BK0870/detail/refresh','POST']
  ]);
  assert.equal(rendered.length,1);

  await context.openSectorDetail('BK0870',true);
  assert.deepEqual(calls.at(-1),['/api/sectors/BK0870/detail/refresh','POST']);
  assert.equal(rendered.length,2);
  assert.deepEqual(toasts,[]);
});
