// Run with: node --test tests/test_short_trend.cjs
const {test}=require('node:test');
const assert=require('node:assert/strict');
const fs=require('node:fs');
const vm=require('node:vm');
const path=require('node:path');

function loadDetail(){
  const elements=new Map();
  const $=selector=>{
    if(!elements.has(selector))elements.set(selector,{
      hidden:false,textContent:'',innerHTML:'',
      replaceChildren(){this.innerHTML='';this.textContent='';},addEventListener(){}
    });
    return elements.get(selector);
  };
  const context=vm.createContext({
    $,Intl,Date,
    watchItems:[],renderWatch:()=>{},
    document:{querySelectorAll:()=>[],getElementById:()=>({})},
    ResizeObserver:class{observe(){}},MutationObserver:class{observe(){}},
    escapeHTML:value=>String(value),cls:value=>value>0?'up':value<0?'down':'',
    pct:value=>`${value>0?'+':''}${Number(value).toFixed(2)}%`
  });
  vm.runInContext(fs.readFileSync(path.join(__dirname,'../src/stock_monitor/static/detail.js'),'utf8'),context);
  const appSource=fs.readFileSync(path.join(__dirname,'../src/stock_monitor/static/app.js'),'utf8');
  vm.runInContext(appSource.slice(appSource.indexOf('function evaluateWatchShortTrend('),appSource.indexOf('function renderWatch(')),context);
  return {context,$};
}
function bars(closes){
  return closes.map((close,i)=>({date:`2026-08-${String(i+1).padStart(2,'0')}`,close}));
}
function near(actual,expected){assert.ok(Math.abs(actual-expected)<1e-9,`${actual} != ${expected}`);}

test('a down day preserves gains and up/down counts across five trading days',()=>{
  const {context}=loadDetail();
  const result=context.calculateShortTrend(bars([100,102,101,104,103,106,108,110,112,114,113]));
  assert.equal(result.count,5);
  assert.equal(result.up,4);
  assert.equal(result.down,1);
  near(result.returnPct,(113/106-1)*100);
  near(result.drawdownPct,(113/114-1)*100);
  assert.equal(result.days.at(-1).date,'2026-08-11');
});

test('more rising days can still produce a net loss; flat days remain distinct',()=>{
  const {context}=loadDetail();
  const result=context.calculateShortTrend(bars([100,102,104,108,108,90]));
  assert.equal(result.up,3);
  assert.equal(result.down,1);
  assert.equal(result.flat,1);
  near(result.returnPct,-10);
  near(result.drawdownPct,(90/108-1)*100);
});

test('window excludes older prices, and the highest close is within displayed days',()=>{
  const {context}=loadDetail();
  const result=context.calculateShortTrend(bars([1000,100,101,102,103,104,105,106,107,108,109,110]));
  assert.equal(result.count,5);
  assert.equal(result.startDate,'2026-08-08');
  near(result.returnPct,(110/105-1)*100);
  near(result.drawdownPct,0);
});

test('short history uses actual days and invalid tail data is not bridged',()=>{
  const {context}=loadDetail();
  assert.equal(context.calculateShortTrend([]),null);
  assert.equal(context.calculateShortTrend(bars([100])),null);
  assert.equal(context.calculateShortTrend(bars([100,null])),null);
  assert.equal(context.calculateShortTrend(bars([100,Infinity])),null);
  const result=context.calculateShortTrend(bars([100,null,101,102]));
  assert.equal(result.count,1);
  near(result.returnPct,(102/101-1)*100);
});

test('render labels stale/short history and clears it for sectors and empty stocks',()=>{
  const {context,$}=loadDetail();
  context.renderShortTrend({rows:bars([100,102,101]),snapshot:{trade_date:'2026-08-10',close:999}});
  assert.equal($('#stock-short-trend').hidden,false);
  assert.match($('#stock-short-trend-metrics').innerHTML,/近2日累计涨跌/);
  assert.match($('#stock-short-trend-metrics').innerHTML,/\+1.00%/);
  assert.match($('#stock-short-trend-note').textContent,/数据不足5日/);
  assert.match($('#stock-short-trend-note').textContent,/行情日期晚于日线/);
  assert.equal(($('#stock-short-trend-days').innerHTML.match(/<li /g)||[]).length,2);
  context.renderShortTrend({kind:'sector',rows:bars([100,102,101])});
  assert.equal($('#stock-short-trend').hidden,true);
  assert.equal($('#stock-short-trend-days').innerHTML,'');
  context.renderShortTrend({rows:[]});
  assert.equal($('#stock-short-trend').hidden,false);
  assert.equal($('#stock-short-trend-metrics').innerHTML,'');
  assert.match($('#stock-short-trend-note').textContent,/暂无足够日线/);
  context.renderShortTrend({rows:bars([100,101,102,103,104,105,106])});
  assert.equal(($('#stock-short-trend-metrics').innerHTML.match(/近5日累计涨跌/g)||[]).length,1);
  assert.equal(($('#stock-short-trend-days').innerHTML.match(/<li /g)||[]).length,5);
  context.resetShortTrend();
  assert.equal($('#stock-short-trend').hidden,true);
});

test('watch verdict requires historical conditions and five full trading days',()=>{
  const {context}=loadDetail();
  const verdict=closes=>context.watchShortTrendCell(bars(closes),1).match(/>(ok|no)<\/span>/)[1];
  assert.equal(verdict([100,105,103,109,108,112]),'ok'); // exactly three up days
  assert.equal(verdict([100,105,103,112,110,112]),'ok'); // tied high
  assert.equal(verdict([100,101,102,103,104,110]),'no'); // exactly 10%, not >10%
  assert.equal(verdict([100,101,102,103,104,109.99]),'no');
  assert.equal(verdict([100,101,102,103,104,110.000001]),'ok');
  assert.equal(verdict([100,99,98,97,108,112]),'no'); // only two up days
  assert.equal(verdict([100,104,108,112,116,115.999]),'no'); // rounds to -0.00%
  assert.equal(verdict([100,104,108,112,116]),'no'); // fewer than five days
  assert.equal(verdict([]),'no');
});

test('detail refresh immediately updates the watched stock verdict',()=>{
  const {context}=loadDetail();
  context.watchItems.push({item_type:'stock',item_code:'000001',short_trend_rows:[],current_pct:1});
  let renders=0;
  context.renderWatch=()=>renders++;
  context.renderShortTrend({code:'000001',rows:bars([100,105,103,109,108,112])});
  assert.equal(renders,1);
  assert.match(context.watchShortTrendCell(context.watchItems[0].short_trend_rows,context.watchItems[0].current_pct),/>ok<\/span>/);
});

test('today must be positive even if the cached history qualifies',()=>{
  const {context}=loadDetail();
  const rows=bars([100,105,103,109,108,112]);
  for(const today of [-1,0,null,undefined,NaN,Infinity]){
    assert.equal(context.evaluateWatchShortTrend(rows,today).ok,false);
    assert.match(context.watchShortTrendCell(rows,today),/>no<\/span>/);
  }
  for(const today of [0.001,2,'1.5']){
    assert.equal(context.evaluateWatchShortTrend(rows,today).ok,true);
  }
  assert.match(context.watchShortTrendCell(rows,-1),/今日涨跌 -1.00%（需 >0：不满足）/);
});

test('trend sort toggles ok/no priority, retains pins and stable ties',()=>{
  const {context}=loadDetail();
  const rows=bars([100,105,103,109,108,112]);
  const entries=[
    {item:{current_pct:-1,short_trend_rows:rows},index:0},
    {item:{current_pct:1,short_trend_rows:rows},index:1},
    {item:{current_pct:5,short_trend_rows:[]},index:2},
    {item:{current_pct:1,short_trend_rows:rows,pinned:true},index:3},
    {item:{current_pct:0,short_trend_rows:rows,pinned:true},index:4}
  ];
  const order=direction=>entries.slice().sort((a,b)=>context.compareWatchRows(a,b,'trend',direction)).map(x=>x.index);
  assert.deepEqual(order('desc'),[3,4,1,0,2]);
  assert.deepEqual(order('asc'),[4,3,0,2,1]);
  const quotes=[{item:{current_pct:null},index:0},{item:{current_pct:-1},index:1},{item:{current_pct:3},index:2}];
  assert.deepEqual(quotes.slice().sort((a,b)=>context.compareWatchRows(a,b,'pct','desc')).map(x=>x.index),[2,1,0]);
  assert.deepEqual(quotes.slice().sort((a,b)=>context.compareWatchRows(a,b,'pct','asc')).map(x=>x.index),[1,2,0]);
});
