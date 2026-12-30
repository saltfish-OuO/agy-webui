import {apiGet,bus,state,sessKey} from "./api.js";
import {indexData,iso,day,weekday,group,stats,periods,cyclesFor,samples,names} from "./atlas_stats.js";

const colors=["#45c9ea","#a38bff","#37d4ae","#ffae53","#fa779e","#73a0ff","#f4d752"];
const num=x=>Number.isFinite(x)?x.toLocaleString("en-US",{maximumFractionDigits:1}):"—";
const fmt=x=>!Number.isFinite(x)?"—":x>=1e9?(x/1e9).toFixed(2)+"B":x>=1e6?(x/1e6).toFixed(2)+"M":x>=1e3?(x/1e3).toFixed(1)+"K":num(x);
const rate=x=>Number.isFinite(x)?num(x)+"%":"—";
const speed=x=>x?num(x)+" t/s":"—";
const total=a=>a.measured||a.outputs?fmt(a.total):"—";
const labelPool=x=>names[x]||x;
const tone=(n,color)=>{n.style.setProperty("--accent",color);return n;};
function el(tag,cls,...children){
  const n=document.createElement(tag);
  if(cls)n.className=cls;
  n.append(...children);return n;
}
const div=(cls,...xs)=>el("div",cls,...xs), sm=(...xs)=>el("small","",...xs), bold=t=>el("b","",t);
function btn(text,fn,active=false){
  const b=el("button","at-btn",text);
  b.onclick=fn;b.type="button";b.setAttribute("aria-pressed",String(active));return b;
}
function select(title,options,value,change){
  const s=el("select");s.setAttribute("aria-label",title);
  for(const [k,text] of options)s.add(new Option(text,k));
  s.value=value;s.onchange=()=>change(s.value);return s;
}
const box=(title,aside="",...children)=>div("at-box",div("at-line",el("h3","",title),aside),...children);
function bar(p,color){
  const i=el("i");i.style.width=Math.max(0,Math.min(100,p||0))+"%";return tone(div("at-track",i),color);
}
function table(head,rows){
  const body=el("tbody");
  for(const [cells,fn,active] of rows){
    const tr=el("tr",active?"at-on":"",...cells.map(v=>el("td","",v)));
    if(fn){
      tr.tabIndex=0;tr.onclick=fn;tr.onkeydown=e=>{if(e.key==="Enter")fn();};
    }
    body.append(tr);
  }
  return div("at-table",el("table","",el("thead","",el("tr","",...head.map(h=>el("th","",h)))),body));
}
const metric=(title,value,note,color)=>tone(div("at-metric",sm(title),el("strong","",value),sm(note)),color);
const inRange=(r,start,end)=>r.t>=start && r.t<end;
const engines=[["","全部引擎"],["agy","AGY"],["codex","Codex"],["claude","Claude Code"],["strata","本地 Strata"]];
const modes=[["reset","重置週期"],["week","每週（週一至日）"],["day","每日"]];
const compare=(a,b)=>b.total-a.total;

export function openAtlas(provider,ledger){
  const dialog=el("dialog","insights atlas");
  const head=el("header"),controls=div("ins-controls"),body=el("section");
  const status=sm("正在讀取本機紀錄…"),title=el("h2","","📊 數據星象");
  const refresh=btn("↻ 重新統計",load);
  head.append(title,status,btn("新版帳本",()=>{dialog.close();ledger(engine==='agy'?'ledger-agy':engine);}),btn("關閉 ×",()=>dialog.close()));
  dialog.append(head,controls,body);
  document.body.append(dialog);dialog.onclose=()=>dialog.remove();dialog.showModal();
  let data,now,engine=provider||"",model="",range="7",mode="reset",pool=engine==="codex"?"codex":"gemini";
  let selection=null,short=false,sort="total",page=12;
  const linked=new Map(state.workspaces.flatMap(w=>(w.sessions||[]).map(s=>[sessKey(s),s])));
  const titleOf=s=>linked.get(s.key)?.title||s.title||s.key.slice(0,21);
  const limit=(s,n)=>s.length>n?s.slice(0,n)+"…":s;
  function drill(title,records){
    const pop=el("dialog","insights atlas at-pop");
    const search=el("input");search.placeholder="搜尋對話、模型或工具";
    const pane=el("section"),count=sm();
    pop.append(el("header","",el("h2","",title),btn("關閉 ×",()=>pop.close())),div("at-line",search,count),pane);
    dialog.append(pop);pop.onclose=()=>pop.remove();pop.showModal();
    const rows=records.slice().sort((a,b)=>b.t-a.t);
    function update(){
      const filter=search.value.trim().toLowerCase();
      const list=rows.filter(r=>!filter || [titleOf(r.s),r.model,r.name].join(" ").toLowerCase().includes(filter));
      count.textContent=num(list.length)+" 筆";
      pane.replaceChildren();
      let pos=0;
      const more=btn("顯示更多",next);
      function next(){
        more.remove();
        for(const r of list.slice(pos,pos+60)){
          const jump=linked.get(r.s.key);
          const desc=r.name?r.name+" · "+(r.ok==null?"結果未知":r.ok?"成功":"失敗"):r.kind?
            ({compact:"壓縮",turn:"使用者回合",error:"系統錯誤"}[r.kind]||r.kind):
            "輸入 "+num(r.i)+" · 快取 "+num(r.c)+" · 輸出 "+num(r.o)+" · "+speed(r.speed);
          const item=div("at-record",sm(iso(r.t)+" · "+r.model),bold(titleOf(r.s)),div("",desc));
          if(jump)item.append(btn("開啟對話 ↗",()=>{pop.close();dialog.close();bus.emit("session:select",jump);}));
          if(r.s.parent)item.append(sm("子代理 · 主對話 "+titleOf({key:"agy:"+r.s.parent})));
          pane.append(item);
        }
        pos+=60;
        if(pos<list.length)pane.append(more);
      }
      next();
    }
    search.oninput=update;update();
  }
  async function load(){
    refresh.disabled=true;
    status.textContent="本機統計中…";
    try{
      const raw=await apiGet("/api/analytics/atlas");
      if(!dialog.open)return;
      data=indexData(raw);now=Date.now()/1000;
      status.textContent="台北時間 · "+raw.files+" 個檔案 · "+raw.elapsed+" ms"+(raw.skipped?" · 略過 "+raw.skipped+" 筆大檔行或異常紀錄":"");
      render();
    }catch(e){
      body.replaceChildren(div("at-box","無法載入原生統計，請確認已重啟新版服務。",refresh));
      status.textContent=e.message;
    }finally{refresh.disabled=false;}
  }
  function choose(x){
    range=x;selection=null;page=12;render();body.scrollTop=0;
  }
  function selectPeriod(p){
    selection={t:p.t,end:p.end===now+1?Infinity:p.end,title:p.title};range="slice";render();body.scrollTop=0;
  }
  function render(){
    const cycles=cyclesFor(data,pool);
    const recent=cycles.slice(-3);
    const opts=[["7","近 7 天"],["1","近 24 小時"],["30","近 30 天"],["90","近 90 天"],["0","全部期間"]];
    const windows=cycles.map((c,i)=>({...c,end:cycles[i+1]?.t||Infinity}));
    const cycleIndex=windows.findIndex(c=>selection?.t===c.t && selection?.title===c.title);
    windows.forEach((c,i)=>opts.push(["cycle"+i,"🏆 "+c.title]));
    if(selection && cycleIndex<0)opts.push(["slice",selection.title]);
    const candidates=[...data.models].filter(([id,rs])=>!engine||rs[0].engine===engine);
    if(!candidates.some(([id])=>id===model))model="";
    const visible=r=>(!engine||r.engine===engine)&&(!model||r.id===model);
    const all=data.steps.filter(visible);
    const start=selection?.t??(Number(range)?now-Number(range)*86400:0);
    const end=Math.min(now+1,selection?.end??now+1);
    const within=r=>inRange(r,start,end);
    const steps=all.filter(within),tools=data.tools.filter(r=>visible(r)&&within(r)),flags=data.flags.filter(r=>visible(r)&&within(r));
    const cloud=stats(steps.filter(r=>r.engine!=="strata")),local=stats(steps.filter(r=>r.engine==="strata")),a=stats(steps);
    const details=[...group(steps,r=>r.id)].map(([id,rs])=>({id,...stats(rs),rows:rs,model:rs[0].model,pool:rs[0].pool})).sort(compare);
    const tablePeriods=periods(all,mode,cycles,now+1);
    const quick=div("at-choices",btn("🌟 全部期間",()=>choose("0"),range==="0"));
    for(const c of recent){
      const p={...c,end:cycles.find(x=>x.t>c.t)?.t||Infinity};
      quick.append(btn("🏆 "+c.title,()=>selectPeriod(p),selection?.t===c.t));
    }
    controls.replaceChildren(select("期間",opts,cycleIndex<0?range:"cycle"+cycleIndex,x=>x.startsWith("cycle")?selectPeriod(windows[Number(x.slice(5))]):x!=="slice"&&choose(x)),
      select("引擎",engines,engine,x=>{engine=x;model="";pool=x==="codex"?"codex":"gemini";choose(range==="slice"?"7":range);}),
      select("模型",[["","全部模型"],...candidates.map(([id,rs])=>[id,rs[0].model])],model,x=>{model=x;render();body.scrollTop=0;}),
      refresh,quick);
    const schedules=data.schedule,memory=data.memory;
    const ribbon=div("at-ribbon",bold((start?iso(start):"最早紀錄")+" 至 "+iso(end)),
      sm("原生紀錄 · "+num(steps.length)+" 步 · 本地獨立計算"));
    if(memory.active!=null)ribbon.append(sm("🌀 舊版記憶 "+memory.active+" 活躍 / "+(memory.superseded||0)+" 歷史 / "+(memory.stale||0)+" 過時"));
    if(schedules.jobs!=null)ribbon.append(sm("⏰ 新版排程 "+schedules.active+"/"+schedules.jobs+" 啟用 · 今日 "+schedules.today+" 次 · "+schedules.reports+" 份報告"));
    const nOK=tools.filter(t=>t.ok===true).length,nBad=tools.filter(t=>t.ok===false).length;
    const cold=steps.filter(r=>r.engine!=="strata" && r.i>=50000 && r.c!=null && r.c/r.i<.2);
    const errors=flags.filter(r=>r.kind==="error"),turns=flags.filter(r=>r.kind==="turn"),compacts=flags.filter(r=>r.kind==="compact");
    const sessions=group(steps,r=>r.s);
    const cards=div("ins-cards at-cards",
      metric("🌐 雲端 Token 吞吐量",total(cloud),"輸入 "+num(cloud.measured?cloud.input:null)+" · 輸出 "+fmt(cloud.outputs?cloud.output:null),"#a786ff"),
      metric("⚡ 快取命中率",rate(cloud.hit),"已讀 "+fmt(cloud.known?cloud.cached:null)+" · 未命中 "+fmt(cloud.known?cloud.fresh:null)+" · 有快取紀錄 "+cloud.known+" 步","#45dfad"),
      metric("⚒ 工具執行成功率",nOK+nBad?rate(100*nOK/(nOK+nBad)):"—",tools.length+" 次呼叫 · "+nOK+" 成功 / "+nBad+" 失敗 / "+(tools.length-nOK-nBad)+" 未知","#52b8fa"),
      metric("⚡ 輸出速度 P75",speed(a.p75),"P90 "+speed(a.p90)+" · 首響中位 "+(a.first?num(a.first)+" 秒":"—")+" · "+a.samples+" 筆速度樣本","#ffbd46"),
      metric("📂 活躍對話與子代理",num(sessions.size)+" 串","含 "+[...sessions.keys()].filter(s=>s.parent).length+" 個子代理 · "+compacts.length+" 次壓縮 · "+turns.length+" 回合","#5bdef5"),
      metric("🚨 疑似冷啟動與系統錯誤",cold.length+" 次",errors.length+" 次錯誤 · 點下方雷達查看紀錄","#fc809a"));
    cards.firstChild.append(div("at-local","🏠 本地 "+total(local)+" · "+local.n+" 步，另計"));
    if(engine==="agy")cards.firstChild.firstChild.textContent="🌐 AGY 模型回覆 · 雲端 Token";
    const sections=[["額度","pools"],["帳本","ledger"],["模型","models"],["趨勢","trend"],["工具","tools"],["對話","sessions"]];
    const links=div("at-choices",...sections.map(([t,k])=>btn(t,()=>body.querySelector("#at-"+k)?.scrollIntoView({block:"start"}))));
    ribbon.append(links);
    const help=el("details","at-guide",el("summary","","怎麼看這些數字？"),
      div("","1 步是一次模型回覆，一回合可能有多步。子代理是主對話委派的工作。K、M、B 分別代表千、百萬、十億。"),
      div("","快取命中率看有回報的輸入裡多少可以重用。雲端總量包含快取、其餘輸入與輸出，本機另計。"),
      div("","t/s 是每秒輸出的 Token 數。把速度由慢到快排列，P75 和 P90 是排到 75% 和 90% 的速度。"),
      div("","AGY 用回覆至第一筆工具結果的時間估算，可能含工具耗時。Codex 用最後一段回覆計時，本機用引擎回報。首響含 AGY 首次回覆間隔估值。"),
      div("","工具成功率只計已知結果。舊版 Strata 若缺單筆時間，沿用對話最後更新時間。破折號代表缺少資料。"));
    body.replaceChildren(ribbon,cards,help);
    function add(key,node){node.id="at-"+key;body.append(node);}
    const samplesNow=samples(data,short);
    add("pools",quotaPanel(data,now));
    const changeMode=x=>{mode=x;page=12;restore("ledger");};
    const ledger=box("📚 歷史對照帳本",div("at-choices",select("週期基準",[["gemini","Gemini 週期"],["claude","Claude & GPT 週期"],["codex","Codex 週期"]],pool,x=>{pool=x;selection=null;range="7";changeMode("reset");}),
      ...modes.map(([key,text])=>btn(text,()=>changeMode(key),mode===key))));
    const whole=stats(all.filter(r=>r.engine!=="strata"));
    ledger.append(div("at-note",bold("全期雲端 "+total(whole)+" · 快取 "+rate(whole.hit)+" · "+num(whole.n)+" 步"),sm("本地 "+total(stats(all.filter(r=>r.engine==="strata")))+" · 點選時段查看整頁統計")));
    const rows=tablePeriods.slice(0,page).map(p=>{
      const a=stats(p.rows.filter(r=>r.engine!=="strata")),l=stats(p.rows.filter(r=>r.engine==="strata"));
      const leading=[...group(p.rows,r=>r.model)].sort((a,b)=>b[1].length-a[1].length)[0]?.[0];
      const caption=p.c?.kind==="estimated"?"回推週期":p.c?.kind==="normal_weekly"?"滿週":p.c?"提前重置":"";
      return [[div("",bold(p.title+"  "+caption+(p.end>=now?" · 進行中":"")+(p.c?.spent!=null?" · 記錄耗用 "+rate(p.c.spent):"")),sm((p.t?iso(p.t):"最早")+" 至 "+iso(Math.min(now,p.end)))),
        div("",bold(total(a)),sm("未命中 "+fmt(a.known?a.fresh:null)+" · 輸出 "+fmt(a.outputs?a.output:null))),
        div("at-green",rate(a.hit),sm(num(a.n)+" 步")),div("",total(l),sm(l.n+" 步")),leading||"—"],()=>selectPeriod(p),selection?.t===p.t&&selection?.title===p.title];
    });
    if(mode==="reset"&&!cycles.length)ledger.append(sm("沒有足夠的重置樣本，可切換每週或每日。"));
    ledger.append(table(["時段 · 台北時間","雲端 Token","快取命中","本地 Token","最常用模型"],rows));
    if(page<tablePeriods.length)ledger.append(btn("更早紀錄",()=>{page+=20;restore("ledger");}));
    add("ledger",ledger);
    function restore(k){render();body.querySelector("#at-"+k)?.scrollIntoView({block:"start"});}
    add("models",matrix(details,samplesNow,short,sort,(v,s)=>{short=v;sort=s;restore("models");},r=>drill(r.model,r.rows)));
    const charts=div("at-pair",trend(steps,drill),distribution(details,drill));
    add("trend",charts);
    add("tools",div("at-pair",toolBox(tools,drill),heat(steps,drill)));
    const alertList=div("at-scroll");
    for(const r of [...cold,...errors].sort((a,b)=>b.t-a.t).slice(0,120)){
      const b=btn("",()=>drill(titleOf(r.s),[r]));
      b.append(div("at-line",bold(limit(titleOf(r.s),32)),bold(r.kind?"系統錯誤":"+"+fmt(r.i-r.c))),sm(iso(r.t)+" · "+r.model+(r.kind?"":" · 快取 "+rate(100*r.c/r.i))));
      alertList.append(b);
    }
    if(!alertList.childElementCount)alertList.append(sm("這段期間沒有符合條件的紀錄。"));
    const leaders=[...sessions].map(([s,rs])=>[s,rs,stats(rs)]).sort((a,b)=>b[2].fresh-a[2].fresh||b[2].total-a[2].total);
    const top=table(["對話或子代理","步數","未命中","快取","最後活動"],leaders.slice(0,150).map(([s,rs,m])=>[
      [div("",limit(titleOf(s),32),sm((s.parent?"↳ 子代理 · ":"")+rs.at(-1).model)),m.n,fmt(m.known?m.fresh:null),rate(m.hit),iso(rs.at(-1).t).slice(5)],
      ()=>drill(titleOf(s),[...rs,...tools.filter(r=>r.s===s),...flags.filter(r=>r.s===s)])]));
    add("sessions",div("at-pair",box("🚨 冷啟動雷達與錯誤",sm("輸入 ≥ 50K 且命中 < 20% · 最近 120 筆"),alertList),box("🏆 對話用量排行",sm("按未命中排序 · 點列查看明細"),top)));
    body.append(div("at-foot","資料取自本機原生紀錄，未與新版帳本相加。速度依可用樣本計算，AGY 使用回覆至首筆工具結果的間隔估算，Codex 使用最後回覆計時，本機使用引擎回報。首響包含 AGY 首次回覆間隔估值。工具缺結果時不計成功率。"));
  }
  load();
}
function quotaPanel(data,now){
  const cards=div("at-trio");
  for(const [i,key] of ["gemini","claude","codex"].entries()){
    const snaps=data.snapshots.get(key)||[],last=snaps.at(-1),color=["#39bafa","#ffa74f","#9d92ff"][i];
    const card=tone(div("at-quota",bold(labelPool(key))),color);
    for(const k of [2,3]){
      const reset=last?.[k+2],expired=reset && reset<=now;
      const value=expired?null:last?.[k];
      card.append(div("at-line",sm(k===2?"每週":"5 小時"),bold(expired?"待更新":value==null?"待取樣":"剩 "+rate(value))),bar(value,color));
      if(reset&&!expired)card.append(sm(iso(reset)+" 重置"));
    }
    const reset=last?.[4],start=reset-604800,spent=100-last?.[2];
    if(last?.[2]!=null && reset>now && spent>0){
      const weekly=(data.pools.get(key)||[]).filter(r=>r.t>=start && r.t<=last[0]);
      const used=stats(weekly),base=data.baselines?.[key];
      if(used.measured && used.measured===used.n && used.outputs===used.n){
        const per=used.total/spent;
        card.append(div("at-cost","本週每 1% 約 "+fmt(per)+" tok · "+num(used.n/spent)+" 步"));
        if(base?.[0] && spent>=1){
          const change=100*(per/base[0]-1);
          card.append(sm("較歷史中位數 "+(change>0?"+":"")+rate(change)+"（"+base[1]+" 期）"));
        }
        const models=[...group(weekly,r=>r.model)].map(([name,rs])=>[name,stats(rs).total]).sort((a,b)=>b[1]-a[1]);
        if(used.total>0){
          card.append(div("at-share","本週 Token 占比 · 前三名"));
          for(const [name,tokens] of models.slice(0,3)){
            card.append(div("at-line",sm(name),bold(rate(100*tokens/used.total))),bar(100*tokens/used.total,color));
          }
        }
      }
    }
    card.append(sm(last?"樣本 "+iso(last[0])+" · "+num(snaps.length)+" 筆":"等待此引擎回報額度"));
    cards.append(card);
  }
  return box("🔋 額度池與容量觀測",sm("最新可用樣本 · 與上方期間分開 · 週起點依重置時間回推 7 天"),cards);
}
function matrix(details,samplesNow,short,sort,change,open){
  const {out,trace}=samplesNow;
  const switcher=div("at-choices",btn("週額度",()=>change(false,sort),!short),btn("5h 池",()=>change(true,sort),short),
    select("模型排序",[["total","吞吐量"],["n","步數"],["p75","速度"],["value","每 1% 吞吐量"]],sort,x=>change(short,x)));
  const boxEl=box("💎 各模型效率與額度對照",switcher);
  const rows=details.map(r=>({...r,value:out.get(r.id)?.value}));
  const rank=(by)=>rows.filter(r=>r[by]>0).sort((a,b)=>b[by]-a[by]);
  const fast=rank("p75")[0],freq=rank("n")[0],local=rank("n").find(r=>r.pool==="strata");
  const comparable=group(rank("value"),r=>r.pool);
  const frequentPool=rank("n").find(r=>(comparable.get(r.pool)?.length||0)>1)?.pool;
  const value=rank("value").find(r=>r.pool===frequentPool);
  const picks=div("at-picks");
  for(const [title,r,why,color] of [
    ["🏠 本地分流",local,local?total(local)+" tok · 不扣雲端額度":"本期無本地樣本","#41d7bf"],
    ["💎 "+(frequentPool?labelPool(frequentPool)+" 池":"")+"每 1% 吞吐量最高",value,value?"約 "+fmt(value.value)+" tok · "+labelPool(value.pool):"等待同池兩款模型的樣本","#6baffe"],
    ["⚡ P75 輸出最快",fast,fast?speed(fast.p75)+" · "+fast.samples+" 筆樣本":"尚無速度樣本","#ffbc4e"],
    ["🏆 使用最頻繁",freq,freq?freq.n+" 步 · "+total(freq)+" tok":"本期無紀錄","#b299ff"]]){
    picks.append(tone(div("at-pick",sm(title),bold(r?.model||"—"),sm(why)),color));
  }
  boxEl.append(picks,sm("用量與速度依所選期間。每 1% 依全部額度快照的單模型區間估算，僅適合同池比較。樣本不足保留空白。"));
  const cells=[];
  for(const pool of ["strata","gemini","claude","codex","other"]){
    const set=rows.filter(r=>r.pool===pool).sort((a,b)=>(b[sort]||0)-(a[sort]||0));
    if(!set.length)continue;
    const best=Math.max(...set.map(r=>r.value||0));
    for(const m of set){
      const known=m.known?m.fresh:null,p=out.get(m.id);
      const ratio=m.value && comparable.get(pool)?.length>1?best/m.value:null;
      const context=pool==="strata"?"長文整理 · 本地":!m.samples?"速度待測":m.id===fast?.id?"短回合 · 重速度":m.hit>=90?"快取穩定 · 長對話":ratio===1?"同池吞吐量高":"依任務選用";
      const color=pool==="strata"?"#30d7b7":pool==="claude"?"#fda953":pool==="codex"?"#b093fc":"#53c4fd";
      cells.push([[tone(div("at-model",bold(m.model),sm(labelPool(pool)+" · "+m.n+" 步")),color),
        div("",bold(total(m)),sm("未命中 "+fmt(known)+" · 快取 "+rate(m.hit))),
        div("",fmt(m.outputs?m.output:null),sm(m.reason?"含已回報推理 "+fmt(m.reason):"")),
        div("",pool==="strata"?"本地免扣":p?fmt(p.value)+" tok":"待取樣",sm(p?num(p.n/p.cost)+" 步 · "+p.windows+" 段":"")),
        div("",ratio?ratio.toFixed(2)+"×":"—",bar(ratio?100/ratio:0,color)),
        div("",speed(m.p75),sm(m.p90?"P90 "+speed(m.p90)+" · "+m.samples+" 筆":"")),
        sm(context)],()=>open(m)]);
    }
  }
  boxEl.append(table(["模型與額度池","Token 總量","輸出","每 1% 估值","同池相對耗量","輸出 P75","使用觀察"],cells));
  const variants=rows.filter(r=>/[-_](low|medium|high|xhigh|ultra|max)$/i.test(r.model));
  if(variants.length){
    const band=div("at-bands");
    const levels=["low","medium","high","xhigh","ultra","max"];
    for(const m of variants.sort((a,b)=>a.model.replace(/[-_][^-_]+$/,"").localeCompare(b.model.replace(/[-_][^-_]+$/,"")) ||
        levels.indexOf(a.model.split(/[-_]/).at(-1))-levels.indexOf(b.model.split(/[-_]/).at(-1)))){
      const p=out.get(m.id);
      const b=btn("",()=>open(m));
      b.append(bold(m.model),div("at-line",sm(m.n+" 步 · 首響中位 "+(m.first?num(m.first)+" 秒":"—")),bold(speed(m.p75))),
        sm("每步輸出 "+fmt(m.outputs?m.output/m.outputs:null)+" tok · "+(p?"每 1% 約 "+num(p.n/p.cost)+" 步":"額度待取樣")));
      band.append(b);
    }
    boxEl.append(el("h3","at-bandtitle","推理檔位比較 · 依本機紀錄"),sm("只列模型名稱有標示檔位的回覆。工作內容不同，速度與用量不能代表答題品質。"),band);
  }
  const raw=el("details","",el("summary","","額度差分觀測 · "+trace.length+" 段 · 查看最近 100 段"));
  raw.ontoggle=()=>{
    if(raw.open&&!raw.querySelector("table"))raw.append(sm("同池週餘額下降至少 1 個百分點或 5h 下降至少 3 點。重置、回升及長時間空缺會重新取樣。多個模型混用時只列區間，不分攤。其他裝置或帳號可能影響結果。"),
      table(["時段","額度池","模型","額度下降","Token","步數"],trace.slice(0,100).map(r=>[[iso(r.start)+" 至 "+iso(r.end),labelPool(r.pool),r.model,num(r.cost)+" 點",fmt(r.total),r.n]])));
  };
  boxEl.append(raw);return boxEl;
}

function trend(rows,drill){
  const cloud=rows.filter(r=>r.engine!=="strata"),source=cloud.length?cloud:rows;
  const title=(cloud.length?"雲端":"本地")+" Token 趨勢與命中率";
  const outer=box("📈 "+title);
  if(!source.length){outer.append(sm("沒有符合的用量紀錄"));return outer;}
  const start=source[0].t,end=source.at(-1).t;
  const step=end-start<2*86400?3600:end-start<60*86400?86400:7*86400;
  const floor=t=>step===604800?day(t)-weekday(t)*86400:Math.floor((t+28800)/step)*step-28800;
  const buckets=group(source,r=>floor(r.t));
  const points=[];
  for(let t=floor(start);t<=floor(end);t+=step)points.push({t,...stats(buckets.get(t)||[])});
  const peak=Math.max(1,...points.map(x=>x.total)),W=700,H=222;
  const ns="http://www.w3.org/2000/svg",svg=document.createElementNS(ns,"svg");
  svg.setAttribute("viewBox","0 0 700 222");
  function draw(tag,attrs,text){
    const e=document.createElementNS(ns,tag);
    for(const [k,v] of Object.entries(attrs))e.setAttribute(k,v);
    if(text!=null)e.textContent=text;
    svg.append(e);return e;
  }
  const lines=["#238cbc","#a57ef4","#fbb946","#3cdc99"];
  for(let i=0;i<=4;i++){
    const y=185-i*42;
    draw("line",{x1:56,y1:y,x2:650,y2:y,stroke:"#2c374b"});
    for(const [x,text] of [[2,fmt(peak*i/4)],[656,i*25+"%"]])draw("text",{x,y:y+4,fill:"#b7c4db","font-size":12},text);
  }
  const note=sm("滑入查看數值，點選時段查看明細");
  let prev=null;
  const w=594/points.length;
  points.forEach((p,i)=>{
    const x=56+(i+.5)*w;
    let bottom=185;
    [p.cached,p.input-p.cached,p.output].forEach((v,j)=>{
      const h=168*v/peak;
      draw("rect",{x:x-w*.34,y:bottom-h,width:w*.68,height:h,fill:lines[j]});
      bottom-=h;
    });
    if(p.hit!=null){
      const y=185-p.hit*1.68;
      if(prev)draw("line",{x1:prev.x,y1:prev.y,x2:x,y2:y,stroke:lines[3],"stroke-width":2});
      draw("circle",{cx:x,cy:y,r:3,fill:lines[3]});prev={x,y};
    }else prev=null;
    if(i%Math.ceil(points.length/7)===0)draw("text",{x,y:207,"text-anchor":"middle",fill:"#b9cadd","font-size":12},iso(p.t).slice(5,step===3600?13:10));
    const area=draw("rect",{x:x-w*.5,y:10,width:w,height:180,fill:"transparent"});
    area.onmouseenter=()=>{note.textContent=iso(p.t)+" · 輸入 "+num(p.input)+" · 已讀 "+num(p.known?p.cached:null)+" · 輸出 "+num(p.outputs?p.output:null)+" · 命中 "+rate(p.hit);};
    area.onclick=()=>drill(iso(p.t),buckets.get(p.t)||[]);
  });
  outer.append(div("at-choices",...["快取讀取","其餘輸入","輸出","命中率"].map((v,i)=>tone(el("span","at-dot",v),lines[i]))),svg,note);
  return outer;
}
function distribution(rows,drill){
  const section=box("◉ 模型出勤與速度排行",sm("按步數分布"));
  const n=rows.reduce((v,m)=>v+m.n,0)||1;
  let p=0;
  const ring=div("at-ring",div("",bold(String(rows.length)),sm("模型")));
  if(rows.length)ring.style.background="conic-gradient("+rows.map((m,i)=>{
    const a=p;p+=m.n/n*100;return colors[i%colors.length]+" "+a+"% "+p+"%";
  }).join(",")+")";
  const list=div("at-scroll");
  rows.forEach((m,i)=>{
    const b=btn("",()=>drill(m.model,m.rows));
    b.append(div("at-line",tone(el("span","at-dot",m.model),colors[i%colors.length]),bold(m.n+" 步")),bar(100*m.n/n,colors[i%colors.length]));list.append(b);
  });
  section.append(div("at-split",ring,list));
  const ranked=rows.filter(m=>m.p75).sort((a,b)=>b.p75-a.p75);
  const rank=div("at-scroll");
  for(const m of ranked)rank.append(div("at-line",sm(m.model),bold(speed(m.p75)+" / "+speed(m.p90))),bar(100*m.p75/ranked[0].p75,"#48cdc3"));
  section.append(el("h3","","⚡ 輸出速度 P75 / P90"),ranked.length?rank:sm("所選區間沒有速度樣本"));
  return section;
}
function toolBox(tools,drill){
  const list=div("at-scroll"),groups=[...group(tools,t=>t.name)].sort((a,b)=>b[1].length-a[1].length);
  for(const [name,rs] of groups){
    const ok=rs.filter(x=>x.ok===true).length,bad=rs.filter(x=>x.ok===false).length;
    const b=btn("",()=>drill(name,rs));
    b.append(div("at-line",bold(name),sm(rs.length+" 次 · "+(ok+bad?rate(100*ok/(ok+bad))+" 成功":"待判定")+" · "+bad+" 失敗 · "+(rs.length-ok-bad)+" 未知")),bar(100*rs.length/groups[0][1].length,bad?"#edac52":"#34cc89"));
    list.append(b);
  }
  if(!groups.length)list.append(sm("這段期間沒有工具紀錄。"));
  return box("⚒ 工具呼叫與成功率",sm("點選工具看明細"),list);
}
function heat(steps,drill){
  const map=div("ins-heat"),slots=group(steps,r=>weekday(r.t)*24+Number(iso(r.t).slice(11,13)));
  const max=Math.max(1,...[...slots.values()].map(a=>a.length));
  map.append(sm(""));
  for(let h=0;h<24;h++)map.append(sm(h%3===0?h:""));
  for(let i=0;i<168;i++){
    const day="一二三四五六日"[Math.floor(i/24)],hour=i%24;
    if(!hour)map.append(sm(day));
    const rs=slots.get(i)||[],cell=el("i");
    cell.style.background="rgba(157,96,255,"+(.09+.89*Math.sqrt(rs.length/max))+")";
    cell.title="週"+day+" "+hour+" 時 · "+rs.length+" 步";
    if(rs.length)cell.onclick=()=>drill(cell.title,rs);
    map.append(cell);
  }
  return box("🗓 每週作息熱力圖",sm("台北時間 · 顏色越亮步數越多"),map);
}
