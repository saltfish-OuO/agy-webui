import {apiPost,apiGet} from "./api.js";

function node(tag,text,cls){
  const n=document.createElement(tag);
  if(text!=null)n.textContent=text;
  if(cls)n.className=cls;
  return n;
}
const date=sec=>new Date(sec*1000).toLocaleString("zh-TW",{timeZone:"Asia/Taipei",month:"numeric",day:"numeric",hour:"2-digit",minute:"2-digit",hour12:false});
const labels={digest:"早報",radar:"社群雷達",note:"提醒"};
const call=body=>apiPost("/api/briefings",body);

export async function openBriefings(){
  const dialog=node("dialog",null,"insights briefings");
  const header=node("header"),nav=node("div",null,"ins-controls"),body=node("section"),msg=node("small");
  const tabs=["排程","報告","📡 Discord","工作黑板","系統檢查","社群雷達"];
  let state,tab=0,job=null,reportId="",busy=false;
  function button(text,fn,primary=false){
    const b=node("button",text,"btn sm"+(primary?" primary":""));
    b.type="button";
    b.onclick=async()=>{
      if(busy)return;
      busy=true;b.disabled=true;msg.textContent="處理中…";
      try{
        await fn();
        if(msg.textContent==="處理中…")msg.textContent="";
      }catch(err){msg.textContent=err.message;}
      finally{busy=false;b.disabled=false;}
    };
    return b;
  }
  function row(...items){
    const r=node("div",null,"br-row");r.append(...items);return r;
  }
  const close=node("button","關閉 ×","btn sm");
  close.onclick=()=>dialog.close();
  const zone=node("small","");
  header.append(node("h2","排程與早報"),zone,close);
  for(const i of [0,5,1,2,3,4])nav.append(button(tabs[i],()=>show(i)));
  msg.setAttribute("role","status");
  dialog.append(header,nav,body,msg);
  document.body.append(dialog);
  dialog.onclose=()=>dialog.remove();
  dialog.showModal();

  async function show(i,data){
    state=data||await call({action:"list"});
    if(!dialog.open)return;
    zone.textContent=state.clockLabel || "台北時間";
    if(i!==tab && (i===5 || tab===5))job=null;
    tab=i;
    [...nav.children].forEach(b=>b.setAttribute("aria-pressed",String(b.textContent===tabs[i])));
    body.replaceChildren();body.scrollTop=0;
    if(i===0 || i===5)editor();
    if(i===1 || i===2)await reports();
    if(i===3)board();
    if(i===4)await audit();
  }
  function split(){
    const grid=node("div",null,"br-grid"),items=node("div",null,"br-items"),pane=node("div",null,"ins-block br-pane");
    grid.append(items,pane);body.append(grid);
    return [items,pane];
  }
  function editor(){
    const [list,pane]=split();
    const radar=tab===5;
    const jobs=state.jobs.filter(j=>!radar || j.kind==="radar");
    const sel=jobs.find(j=>j.id===job);
    const add=button(radar?"＋ 新增雷達":"＋ 新增排程",()=>{job=null;show(tab,state);});
    list.append(add);
    if(!jobs.length)list.append(node("small",radar?"輸入公開的 HTTPS RSS 或 Atom 網址。可先試跑，再設定每天追蹤的時間。":"還沒有排程。可先試跑，查看報告後再儲存。"));
    for(const j of jobs){
      const b=button("",()=>{job=j.id;show(tab,state);});
      b.className="br-item";
      b.append(node("small",(j.enabled?j.clock:"已暫停")+" · "+labels[j.kind]),node("b",j.title));
      if(j.needsConfirmation)b.append(node("small","通知暫停 · 請重新確認網址"));
      b.setAttribute("aria-current",String(j.id===job));list.append(b);
    }
    pane.innerHTML=`
      <h3></h3>
      <div class="br-fields">
        <label>類型<select id="brType"><option value="digest">早報</option><option value="radar">社群雷達</option><option value="note">提醒</option></select></label>
        <label>時間<input type="time" id="brTime" value="08:00"></label>
      </div>
      <label>標題<input id="brTitle" maxlength="80" placeholder="例如：AI 開發日報"></label>
      <small>執行日 · 勾選「啟用排程」並儲存後生效</small>
      <div class="br-row br-days"></div>
      <label id="brSourcesLabel">訂閱來源 · 每行一個，最多 8 個<textarea rows="2" id="brSources" placeholder="https://news.ycombinator.com/rss&#10;也可貼上 GitHub Releases 的 Atom 網址"></textarea></label>
      <small id="brHelp"></small>
      <label><span id="brKeyLabel"></span><input maxlength="500" id="brKeywords"></label>
      <div class="br-row"><label><input type="checkbox" id="brEnabled"> 啟用排程</label><label><input type="checkbox" id="brNotify"> 自動推送 Discord</label></div>
      <small id="brHint"></small>`;
    const get=id=>pane.querySelector("#br"+id);
    pane.querySelector("h3").textContent=sel?"編輯排程":"新增排程";
    const weekday=[..."一二三四五六日"].map((s,n)=>{
      const box=node("input");box.type="checkbox";box.checked=!sel||sel.days.includes(n);
      const label=node("label");label.append(box,s);pane.querySelector(".br-days").append(label);return box;
    });
    function explain(){
      const kind=get("Type").value;
      get("SourcesLabel").hidden=kind==="note";
      get("KeyLabel").textContent=kind==="note"?"提醒內容":"標題關鍵字 · 逗號分隔，留空收錄全部";
      get("Help").textContent={digest:"通常收錄近 24 小時，排程間隔較長時最多回顧 7 天。最多 30 則。",radar:"排程只收錄新連結。手動試跑不改變已讀紀錄。",note:"提醒會留在報告中。可另行選擇推送 Discord。"}[kind];
    }
    if(sel){
      get("Type").value=sel.kind;get("Time").value=sel.clock;get("Title").value=sel.title;
      get("Sources").value=sel.sources;get("Keywords").value=sel.keywords;
      get("Enabled").checked=sel.enabled;get("Notify").checked=sel.notify&&state.discord;
    }
    if(radar){get("Type").value="radar";get("Type").disabled=true;}
    get("Type").onchange=explain;explain();
    get("Notify").disabled=!state.discord;
    get("Hint").textContent="關機或停服時不補跑。"+(!state.discord?" Discord 通知網址尚未設定。":"");
    const task=()=>({title:get("Title").value,kind:get("Type").value,clock:get("Time").value,
      days:weekday.flatMap((box,i)=>box.checked?[i]:[]),sources:get("Type").value==="note"?"":get("Sources").value,
      keywords:get("Keywords").value,enabled:get("Enabled").checked,notify:get("Notify").checked});
    const actions=row(button("試跑並看報告",async()=>{
      const input=task();
      if(!input.title.trim())input.title=labels[input.kind]+"試跑";
      msg.textContent="正在收集資料，這次只保留本機報告…";
      try{
        const r=await call({action:"run",task:input});
        reportId=r.id;
        const data=await call({action:"report",id:r.id});
        let preview=pane.querySelector("pre");
        if(!preview){preview=node("pre");actions.before(preview);}
        preview.textContent=data.text;preview.scrollIntoView({block:"nearest"});
        msg.textContent="試跑完成，尚未儲存排程。";
      }catch(err){msg.textContent=err.message;}
    }),button("儲存排程",async()=>{
      const t=task();
      if(t.notify && !confirm("允許這筆排程將報告推送至已設定的 Discord 頻道？"))return;
      const res=await call({action:"save",id:sel?.id,revision:sel?.revision,task:t,confirm:t.notify});
      job=res.id;await show(tab,res);msg.textContent=t.enabled?"已儲存並啟用":"已儲存，排程暫停中";
    },true));
    if(sel)actions.append(button("刪除",async()=>{
      if(!confirm("刪除此排程並清除去重紀錄？既有報告會保留。"))return;
      const res=await call({action:"delete",id:job,revision:sel.revision});job=null;await show(tab,res);
    }));
    actions.classList.add("br-actions");
    pane.append(actions);
  }
  async function reports(){
    const discord=tab===2;
    if(discord){
      if(state.discord)body.append(node("p","Discord 通知網址已設定 · 請先確認下方推送預覽。"));
      else{
        const guide=node("div",null,"ins-block br-pane");
        guide.append(node("strong","設定 Discord 通知"),
          node("span","1. 到 Discord 頻道設定的「整合」複製通知網址（Webhook）。"),
          node("span","2. 關閉工作台服務後，在專案資料夾執行下方指令。"),
          node("code",".\\start_webui.bat --ask-discord"),
          node("span","3. 在終端機貼上網址，按 Enter。輸入時會隱藏，請勿貼進對話。"));
        body.append(guide);
      }
      body.append(node("small","每份報告只能嘗試推送一次。長報告只推送節錄，停用全體提及與連結預覽。"));
    }
    const [list,pane]=split();
    list.append(button("重新整理",()=>show(tab)));
    let current=state.reports.find(r=>r.id===reportId)||state.reports[0];
    for(const r of state.reports){
      const b=button("",()=>{reportId=r.id;return show(tab,state);});
      b.className="br-item";b.setAttribute("aria-current",String(current===r));
      b.append(node("small",(r.displayTime||date(r.created))+(r.pending?" · 未完成":"")),node("b",r.title));
      list.append(b);
    }
    if(!current){pane.textContent="還沒有報告。到排程頁試跑即可預覽。";return;}
    reportId=current.id;
    if(current.pending){pane.textContent="尚未完成。稍後請重新整理，若服務曾中斷，請手動試跑。";return;}
    const r=await call({action:"report",id:current.id});
    const actions=row(node("small",r.delivery || "僅存本機"));
    if(discord && state.discord && !r.delivery)actions.append(button("推送此預覽",async()=>{
      if(!confirm("確認將下方預覽發到 Discord 頻道？"))return;
      const resp=await call({action:"send",id:current.id,confirm:true});await show(tab);msg.textContent=resp.status;
    },true));
    if(!discord)actions.append(button("複製全文",()=>navigator.clipboard.writeText(r.text)),button("移除報告",async()=>{
      if(!confirm("從本機移除報告？"))return;
      await show(tab,await call({action:"forget",id:current.id}));
    }));
    pane.append(actions);
    if(discord||!r.items.length)pane.append(node("pre",discord?r.preview:r.text));
    else {
      pane.append(node("h3",current.title+" · "+r.items.length+" 則"));
      for(const item of r.items){
        const a=node("a",item.title);a.href=item.url;a.target="_blank";a.rel="noreferrer noopener";
        pane.append(a,node("small",item.site+" · "+(item.at?item.displayTime||date(item.at):"時間未知")));
      }
      for(const err of r.errors)pane.append(node("small",err));
    }
  }
  function board(){
    const input=node("input");input.placeholder="寫下跨工作區的待辦事項";input.maxLength=240;
    input.style.flex="1";
    body.append(node("p","所有桌面工作區共用這份清單。只做記錄，不會自動派工。"),
      row(input,button("加入",async()=>show(3,await call({action:"board",title:input.value})),true)));
    for(const card of state.board){
      const t=node(card.done?"del":"span",card.title);t.style.flex="1";
      body.append(row(t,button(card.done?"重新開啟":"完成",async()=>show(3,await call({action:"board",id:card.id,done:!card.done}))),
        button("移除",async()=>show(3,await call({action:"board",id:card.id,remove:true})))));
    }
  }
  async function audit(){
    const c=await apiGet("/api/system/capabilities");
    const names={agyCli:"AGY CLI",codexCli:"Codex CLI",claudeCli:"Claude Code CLI",localLlm:"本地模型連線",rg:"檔案搜尋 rg",ffmpeg:"FFmpeg"};
    const lines=Object.entries(c.tools).map(([k,ok])=>(names[k]||k)+" · "+(ok?"可用":"未偵測到"));
    lines.push("受管 CLI · "+c.processes.filter(p=>p.alive).length+" 個在線","目前工作 · "+c.activity.jobs.length+" 組","排程 · "+state.jobs.filter(j=>j.enabled).length+" 筆啟用");
    const text="工作台檢查 · "+date(Date.now()/1000)+"\n\n"+lines.join("\n");
    body.append(node("pre",text),row(button("重新檢查",()=>show(4)),button("複製摘要",()=>navigator.clipboard.writeText(text))));
  }
  try{await show(0);}catch(e){msg.textContent=e.message;}
}
