const {test}=require('node:test');
const assert=require('node:assert/strict');
const fs=require('node:fs');
const vm=require('node:vm');
const path=require('node:path');

const source=fs.readFileSync(path.join(__dirname,'../src/stock_monitor/static/app.js'),'utf8');
const response=status=>({ok:true,json:async()=>status});
const turn=()=>new Promise(resolve=>setImmediate(resolve));

function poller(fetch){
  const calls=[],notices=[],timers=new Map(),events={},loads=[];
  let timerId=0;
  const context=vm.createContext({
    AbortController,
    document:{hidden:true,addEventListener:(name,callback)=>{events[name]=callback}},
    window:{addEventListener:(name,callback)=>{events[name]=callback}},
    navigator:{onLine:true},
    state:{period:1},
    $:()=>({hidden:true}),
    setTimeout:(callback,delay)=>{const id=++timerId;timers.set(id,{callback,delay});return id},
    clearTimeout:id=>timers.delete(id),
    setInterval:()=>assert.fail('refresh status polling must use adaptive timeouts'),
    fetch:(...args)=>{calls.push(args);return fetch(...args)},
    refreshNotices:{
      badge:()=>{},flush:async()=>{},mark:()=>{},
      capture:(source,error)=>notices.push({source,message:error.message})
    },
    load:async(...args)=>loads.push(args),
    loadWatch:async()=>{}
  });
  vm.runInContext(source.slice(source.indexOf('function refreshFailure('),source.indexOf('let loadVersion=')),context);
  vm.runInContext(source.slice(source.indexOf('const REFRESH_STATUS_IDLE_MS='),source.indexOf("$('#watch-sector').onclick")),context);
  context.document.hidden=false;
  return {context,calls,notices,timers,events,loads,poll:()=>context.pollRefreshStatus()};
}

test('status polling uses 30 seconds when idle and 2 seconds while refreshing',async()=>{
  let running=false;
  const fixture=poller(async()=>response({running}));
  await fixture.poll();
  assert.deepEqual([...fixture.timers.values()].map(x=>x.delay),[30000]);
  running=true;
  await fixture.poll();
  assert.deepEqual([...fixture.timers.values()].map(x=>x.delay),[2000]);
});

test('slow status requests do not overlap, time out, and retry after 2 seconds',async()=>{
  let stall=true;
  const fixture=poller((_url,{signal})=>{
    if(!stall)return Promise.resolve(response({last_finished_at:'first'}));
    return new Promise((_resolve,reject)=>{
      signal.addEventListener('abort',()=>reject(signal.reason),{once:true});
    });
  });
  const pending=fixture.poll();
  await fixture.poll();
  assert.equal(fixture.calls.length,1);
  assert.equal(fixture.calls[0][1].cache,'no-store');
  const timer=[...fixture.timers.values()].find(x=>x.delay===10000);
  assert.equal(timer.delay,10000);
  timer.callback();
  await pending;
  assert.equal(fixture.calls[0][1].signal.aborted,true);
  assert.deepEqual([...fixture.timers.values()].map(x=>x.delay),[2000]);
  assert.equal(fixture.notices.length,1);
  assert.match(fixture.notices[0].message,/\/api\/refresh-status.*超时（10 秒）/);
  stall=false;
  await fixture.poll();
  assert.equal(fixture.calls.length,2);
  assert.deepEqual([...fixture.timers.values()].map(x=>x.delay),[30000]);
});

test('hidden and offline pages cancel polling and resume immediately',async()=>{
  const fixture=poller(async()=>response({}));
  await fixture.poll();
  assert.deepEqual([...fixture.timers.values()].map(x=>x.delay),[30000]);
  fixture.context.document.hidden=true;
  fixture.events.visibilitychange();
  await turn();
  assert.equal(fixture.calls.length,1);
  assert.equal(fixture.timers.size,0);
  fixture.context.document.hidden=false;
  fixture.events.visibilitychange();
  await turn();
  assert.equal(fixture.calls.length,2);
  fixture.context.navigator.onLine=false;
  await fixture.poll();
  assert.equal(fixture.calls.length,2);
  fixture.context.navigator.onLine=true;
  fixture.events.online();
  await turn();
  assert.equal(fixture.calls.length,3);
  assert.equal(fixture.notices.length,0);
});

test('a continuous network failure is recorded once and a later outage is recorded again',async()=>{
  let connected=false;
  const fixture=poller(async()=>{
    if(!connected)throw new TypeError('Failed to fetch');
    return response({});
  });
  await fixture.poll();
  await fixture.poll();
  assert.equal(fixture.calls.length,2);
  assert.equal(fixture.notices.length,1);
  assert.match(fixture.notices[0].message,/\/api\/refresh-status.*Failed to fetch.*自动重试/);
  connected=true;
  await fixture.poll();
  connected=false;
  await fixture.poll();
  assert.equal(fixture.notices.length,2);
});

test('HTTP authentication errors retain the server explanation',async()=>{
  const fixture=poller(async()=>({ok:false,status:401,json:async()=>({detail:'请先登录'})}));
  await fixture.poll();
  assert.match(fixture.notices[0].message,/请先登录/);
  assert.doesNotMatch(fixture.notices[0].message,/连接未完成|超时/);
});

test('dashboard reload failures have their own source and are retried without another refresh',async()=>{
  let stamp='first';
  const fixture=poller(async()=>response({last_finished_at:stamp}));
  await fixture.poll();
  stamp='second';
  let retries=0;
  fixture.context.load=async(_period,options)=>{
    assert.ok(options.signal);
    retries++;
    if(retries===1)throw new TypeError('Failed to fetch');
  };
  await fixture.poll();
  assert.deepEqual(fixture.notices,[{source:'刷新后行情读取',message:'Failed to fetch'}]);
  await fixture.poll();
  assert.equal(retries,2);
  await fixture.poll();
  assert.equal(retries,2);
});

test('dashboard reads share the poll deadline instead of keeping the polling lock forever',async()=>{
  let stamp='first';
  const fixture=poller(async()=>response({last_finished_at:stamp}));
  await fixture.poll();
  stamp='second';
  fixture.context.load=async(_period,{signal})=>new Promise((_resolve,reject)=>{
    signal.addEventListener('abort',()=>reject(signal.reason),{once:true});
  });
  const pending=fixture.poll();
  await turn();
  [...fixture.timers.values()][0].callback();
  await pending;
  assert.equal(fixture.notices[0].source,'刷新后行情读取');
  fixture.context.load=async()=>{};
  await fixture.poll();
  assert.equal(fixture.calls.length,3);
});
