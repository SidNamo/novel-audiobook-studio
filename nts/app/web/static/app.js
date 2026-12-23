/* AI Novel Audiobook – single page UI (vanilla JS, no build step). All text is inserted with textContent. */
"use strict";
const $app = document.getElementById("app");
const STAGES = {S0:"작품 가져오기",S1:"전처리",S2:"원문 화자 분석",S3:"원문 화자 검토",S4:"번역·주석 전이",S5:"번역·화자 전이 검토",S6:"캐릭터 목소리 설계",S7:"음성 승인",S8:"본편 TTS",S9:"MP3 패키징"};
const KINDS=["narration","dialogue","unquoted_dialogue","inner_monologue","thought","flashback_dialogue","title","system","sound_effect","document","metadata","other"];
const EMOTIONS=["neutral","happy","sad","angry","fearful","surprised","disgusted","tender","excited","calm","tense","sarcastic","playful","serious","worried","embarrassed"];
const DELIVERIES=["normal","whisper","shout","murmur","sing","cry","laugh","tremble","fast","slow","cold","mocking"];
// Display labels (Korean) live in labels.js (LABELS, L(), Lopts(), Lspeaker(), Lreason(), Ldesc()); codes stay English.
const STATE_KO=LABELS.run_state, REASON_KO=LABELS.waiting_reason;

// ------------------------------------------------------------------ utils
/* replaceChildren() would print null/false children as text ("null"); skip them like h() does. */
{const _rc=Element.prototype.replaceChildren;Element.prototype.replaceChildren=function(...k){return _rc.apply(this,k.flat(Infinity).filter(x=>x!==null&&x!==undefined&&x!==false));};}
function h(tag, attrs, ...kids){const e=document.createElement(tag);for(const [k,v] of Object.entries(attrs||{})){if(v===undefined||v===null||v===false)continue;if(k==="class")e.className=v;else if(k.startsWith("on"))e.addEventListener(k.slice(2),v);else if(k==="style")e.setAttribute("style",v);else if(k==="html")e.innerHTML=v;else e.setAttribute(k,v===true?"":v);}for(const c of kids.flat(Infinity)){if(c===null||c===undefined||c===false)continue;e.append(c instanceof Node?c:document.createTextNode(String(c)));}return e;}

/* 순서·우선순위 칸(작업 현황, S0 권 순서): 숫자 옆에 같은 크기의 ▲/▼를 세로로 묶어 칸이 좁아도 어긋나지 않게. */
function prioCtl(n,up,down,label){return h("span",{class:"prio"},h("span",{class:"prio-n"},String(n)),
  h("span",{class:"prio-btns"},h("button",{class:"secondary prio-btn",title:`${label||"순서"} 올리기`,"aria-label":`${label||"순서"} 올리기`,onclick:up},"▲"),
    h("button",{class:"secondary prio-btn",title:`${label||"순서"} 내리기`,"aria-label":`${label||"순서"} 내리기`,onclick:down},"▼")));}

/* 음량 동기화: 어느 <audio>의 음량·음소거를 바꾸면 화면의 다른 모든 <audio>(나중에 그려지는 것 포함)에 같은 값을 적용하고,
   마지막 값을 이 브라우저에 기억(localStorage – 쓸 수 없으면 이 페이지 안에서만). 프로그램이 바꾼 값의 volumechange는
   다시 퍼뜨리지 않음(값이 이미 같으면 무시). */
const VolSync=(()=>{const KEY="nts.audioVolume";let st=null;
  try{const v=JSON.parse(localStorage.getItem(KEY)||"null");if(v&&typeof v.volume==="number"&&v.volume>=0&&v.volume<=1)st={volume:v.volume,muted:!!v.muted};}catch(e){}
  const same=a=>st&&Math.abs(a.volume-st.volume)<0.001&&a.muted===st.muted;
  const apply=a=>{if(!st||same(a))return;try{a.volume=st.volume;a.muted=st.muted;}catch(e){}};
  const applyIn=n=>{if(!st||!n||n.nodeType!==1)return;if(n.tagName==="AUDIO")apply(n);else for(const a of n.querySelectorAll("audio"))apply(a);};
  document.addEventListener("volumechange",e=>{const a=e.target;if(!(a instanceof HTMLAudioElement)||same(a))return;
    st={volume:a.volume,muted:a.muted};try{localStorage.setItem(KEY,JSON.stringify(st));}catch(err){}
    for(const o of document.querySelectorAll("audio"))if(o!==a)apply(o);},true);
  new MutationObserver(ms=>{for(const m of ms)for(const n of m.addedNodes)applyIn(n);}).observe(document.documentElement,{childList:true,subtree:true});
  return {get:()=>st,applyIn};})();
async function api(method,url,body,{raw,quiet}={}){const opt={method,headers:{"X-NTS-Client":"1"}};if(body instanceof FormData)opt.body=body;else if(body!==undefined){opt.headers["Content-Type"]="application/json";opt.body=JSON.stringify(body);}const r=await fetch(url,opt);if(raw)return r;let data=null;try{data=await r.json();}catch(e){}if(!r.ok){const msg=(data&&(data.error||data.detail))||r.statusText;if(!quiet)toast(`${r.status}: ${typeof msg==="string"?msg:JSON.stringify(msg)}${data&&data.error_id?" ("+data.error_id+")":""}`,true);throw new Error(msg);}return data;}
const GET=u=>api("GET",u), GETq=u=>api("GET",u,undefined,{quiet:true}) /* background refresh: no error toasts */, POST=(u,b)=>api("POST",u,b===undefined?{}:b), PATCH=(u,b)=>api("PATCH",u,b), PUT=(u,b)=>api("PUT",u,b), DEL=u=>api("DELETE",u);
function toast(msg,bad){const t=document.getElementById("toast");t.textContent=msg;t.style.background=bad?"#8e1d12":"#222";t.classList.remove("hidden");clearTimeout(t._t);t._t=setTimeout(()=>t.classList.add("hidden"),bad?8000:3000);}
function modal(node){const m=document.getElementById("modal");const b=document.getElementById("modal-body");b.replaceChildren(node);m.classList.remove("hidden");}
function hideModal(){document.getElementById("modal").classList.add("hidden");}
document.getElementById("modal-close").onclick=()=>document.getElementById("modal").classList.add("hidden");
const q=o=>Object.entries(o).filter(([,v])=>v!==undefined&&v!==null&&v!=="").map(([k,v])=>`${k}=${encodeURIComponent(v)}`).join("&");
function badge(text,cls){return h("span",{class:"badge "+(cls||"")},text);}
function stateBadge(state,reason){if(!state)return badge("-");const cls=state==="completed"?"ok":(state==="failed"||state.startsWith("waiting_cred")||state==="waiting_storage")?"bad":(state.startsWith("waiting")||state==="paused")?"warn":"";return h("span",{},badge(STATE_KO[state]||state,cls),reason&&reason!==state?badge(REASON_KO[reason]||reason,"warn"):null);}
/* Quota waits (TASK-062): per-minute pacing (job keeps running) vs daily limit, with a live countdown to the
   real resume time sent by the server (`wait.until`, epoch seconds). One 1-second ticker updates every shown line. */
function durKo(s){s=Math.max(0,Math.round(s));if(s<90)return `약 ${Math.max(1,s)}초`;if(s<3600)return `약 ${Math.round(s/60)}분`;const m=Math.round(s/60),hh=Math.floor(m/60),mm=m%60;return mm?`약 ${hh}시간 ${mm}분`:`약 ${hh}시간`;}
function waitText(w){const left=w.until?w.until-Date.now()/1000:null;const lab=(w.scope==="overloaded"||w.scope==="transient")?w.label:(L("wait_scope",w.scope)||w.label);
  if(w.daily)return left!=null&&left>0?`${lab} – 재설정까지 ${durKo(left)}, 이후 자동으로 이어서 진행`:`${lab} – 재설정되면 자동으로 이어서 진행`;
  return left!=null&&left>0?`${lab} – ${durKo(left)} 후 자동 진행`:`${lab} – 곧 자동 진행`;}
const _waitEls=new Set();
function waitLine(w){if(!w)return null;const at=w.until?new Date(w.until*1000):null;
  const el=h("div",{class:"waitline "+(w.daily?"daily":"minute"),title:w.daily?"하루 한도가 다 찼습니다 – 재설정 시각에 자동으로 이어서 진행합니다":"분 단위 한도 조절 – 따로 할 일 없이 자동으로 이어서 진행합니다 (멈춘 것이 아닙니다)"},
    h("span",{class:"wt"},waitText(w)),at?h("span",{class:"small muted"},` · 재개 예정 ${w.daily?at.toLocaleString():at.toLocaleTimeString()}`):null);
  el._wait=w;_waitEls.add(el);return el;}
setInterval(()=>{for(const el of _waitEls){if(!el.isConnected){_waitEls.delete(el);continue;}const t=el.querySelector(".wt");if(t)t.textContent=waitText(el._wait);}},1000);
function waitSig(w){return w?[w.mode,w.scope,w.until]:null;}

/* TTS progress (TASK-065): what the TTS worker is doing now – ① 모델 로딩 (경과) ② 음성 복제 준비 인물 k/N (이름)
   ③ 본편 합성 완료/전체·%·완성된 음성 길이·지금 문장 앞부분과 화자·이 세그먼트 경과·최근 실측 속도(RTF)·ETA
   (최근 실측 기반, 부족하면 '계산 중'). Ages are the server's (`*_age_s`) + seconds since the fetch, so a wrong
   browser clock does not matter; one 1-second ticker refreshes every shown line. When the worker's alive signal
   (refreshed every ~30 s even inside one long sentence) is older than `stale_after_s`, the line says '응답 없음'. */
const _ttsEls=new Set();
function durShort(s){s=Math.max(0,Math.round(s||0));const m=Math.floor(s/60),hh=Math.floor(m/60);return hh?`${hh}시간 ${m%60}분`:m?`${m}분 ${s%60}초`:`${s}초`;}
function ttsSig(a){return a?[a.phase,a.unit,a.done,a.total,a.synth_done,a.updated_at,a.alive_at,a.eta_at,a.remote&&a.remote.state,a.remote&&a.remote.phase,a.remote&&a.remote.worker]:null;}
/* TTS_BACKEND=remote (TASK-066): which nts-worker has the sentence S8/S6 is waiting for, and what it is doing. */
const REMOTE_PHASE=LABELS.worker_phase;
function remoteLine(r){if(!r)return null;if(r.state==="running"&&r.cloud)return `클라우드(Alibaba)에서 합성 중${r.phase==="voice_design"?" – 목소리 샘플(시스템 목소리 + 설계 지시문)":""}${r.attempt>1?` · ${r.attempt}번째 시도`:""}`;
  if(r.state==="running")return `원격 워커 ${r.worker||""}${r.device?` (${r.device})`:""}: ${REMOTE_PHASE[r.phase]||r.phase||"작업 중"}${r.attempt>1?` · ${r.attempt}번째 시도(앞선 워커 연결 끊김 → 이어받음)`:""}`;
  if(r.workers)return `원격 워커 대기열에서 차례 기다리는 중 (연결된 워커 ${r.workers}대${r.queued_ahead>1?` · 대기 ${r.queued_ahead}건`:""})`;
  return r.stuck?`원격 워커 ${r.stuck}대가 작업을 받을 수 없음: ${r.stuck_reason||"자원 대기"}`:"연결된 원격 TTS 워커(nts-worker)가 없습니다 – 워커가 붙으면 자동으로 이어갑니다";}
function workerInfo(info){if(info.cloud){const ci=info.cloud_info||{},t=ci.today||{};return [info.name,L("worker_phase",info.phase)||info.phase,`오늘 ${(t.chars||0).toLocaleString()}자 · 목소리 등록 ${t.clones||0}개 · 약 $${(t.cost_usd||0).toFixed(2)}`,info.waiting_reason&&info.phase==="waiting_resource"?info.waiting_reason:null].filter(Boolean).join(" · ");}
  if(info.remote){const m=(info.model||"").split("/").pop();return [info.name,info.device||"장치 미정",info.gpu&&info.device&&info.device.startsWith("cuda")?`${info.gpu}${info.gpu_free_mb!=null?` 여유 ${info.gpu_free_mb}MB`:""}`:null,m||null,REMOTE_PHASE[info.phase]||info.phase,info.rtf!=null?`RTF ${info.rtf}`:null,info.waiting_reason&&info.phase==="waiting_resource"?info.waiting_reason:null].filter(Boolean).join(" · ");}
  if(info.dispatch==="remote")return "S6/S8 작업을 nts-worker에게 나눠 주는 중(이 서버에는 모델 없음)";
  return info.gpu?`${info.gpu} (${info.gpu_mem_allocated_mb}MB)`:"";}
function _ttsAge(el,k){const b=k.split(".").reduce((o,x)=>o&&o[x],el._a);return b==null?null:b+(Date.now()-el._t)/1000;}
function ttsLine(a,{compact,state}={}){if(!a||!a.phase)return null;const el=h("div",{class:"ttsline"+(compact?" compact":""),role:"status"});
  el._a=a;el._t=Date.now();el._state=state;el._c=compact;_ttsEls.add(el);ttsFill(el);return el;}
function ttsFill(el){const a=el._a,c=el._c;const out=[];const age=k=>_ttsAge(el,k);
  const line=(cls,...x)=>h("div",{class:"tl "+cls},...x);
  if(a.phase==="model_loading")out.push(line("main",`① 모델 로딩 중 – ${a.model||a.unit||""}${a.device?` (${a.device}${a.dtype?", "+a.dtype:""})`:""} · 경과 ${durShort(age("since_age_s"))}`));
  else if(a.phase==="model_loaded")out.push(line("main",`모델 로딩 완료${a.load_s!=null?` (${durShort(a.load_s)})`:""} – 합성 준비 중`));
  else if(a.phase==="voice_prompt")out.push(line("main",`② 음성 복제 준비: 인물 ${a.voice_k}/${a.voice_n} – ${a.voice_name||a.unit} · 경과 ${durShort(age("since_age_s"))}`));
  else if(a.phase==="finalize")out.push(line("main","합성 결과 검사 중(누락·길이 이상 확인)"));
  if(a.remote&&a.phase!=="finalize")out.push(line("remote",remoteLine(a.remote)));
  if(a.total!=null&&(a.phase==="synth"||a.phase==="finalize"||a.done)){const pct=a.total?Math.min(100,Math.floor(1000*(a.done||0)/a.total)/10):0;
    out.push(line(a.phase==="synth"?"main":"sub",`③ 본편 합성: ${a.done||0}/${a.total} 세그먼트 (${pct}%) · 완성된 음성 ${mmss(a.audio_ms||0)}`,
      a.synth_total!=null?h("span",{class:"muted"},` · 새로 합성 ${a.synth_done||0}/${a.synth_total}${a.reused?` (재사용 ${a.reused})`:""}`):null,
      a.failed?h("span",{class:"bad"},` · 건너뜀 ${a.failed}`):null));
    if(!c)out.push(h("div",{class:"progress tts"},h("div",{style:`width:${pct}%`})));}
  if(a.phase==="synth"&&a.seg){const sg=a.seg;out.push(line("now",`지금: [${sg.speaker_name||Lspeaker(sg.speaker_id)}] “${sg.head||""}”`,h("span",{class:"muted"},` · ${sg.chars}자${sg.pieces>1?` ${sg.pieces}조각`:""}${sg.segments>1?` · ${sg.segments}구간 묶음`:""} · 이 세그먼트 경과 ${durShort(age("seg.age_s"))}`)));}
  if(a.phase==="synth"||a.samples){const eta=a.eta_in_s!=null?Math.max(0,a.eta_in_s-(Date.now()-el._t)/1000):null;
    out.push(line("speed",a.rtf!=null?`속도: 실제 시간의 ${a.rtf}배 걸림 (최근 ${a.samples}개 실측, RTF)`:"속도: 측정 중",` · 남은 시간 `,eta!=null&&a.samples>=3?`${durKo(eta)} (예상 ${new Date(Date.now()+eta*1000).toLocaleTimeString()})`:"계산 중"+(a.samples!=null&&a.samples<3?` (실측 ${a.samples||0}/3)`:"")));}
  const alive=age("alive_age_s");const stale=alive!=null&&alive>(a.stale_after_s||150)&&(!el._state||el._state==="running");
  if(stale)out.push(line("stale bad",`⚠ 응답 없음 – ${durShort(alive)} 동안 TTS 워커 신호가 없습니다. 워커가 메모리 부족으로 종료되었을 수 있습니다: docker compose ps · docker inspect -f '{{.State.OOMKilled}} {{.RestartCount}}' <TTS 컨테이너> (false여도 dmesg의 Out of memory 확인)`));
  else if(alive!=null)out.push(line("alive muted",`마지막 신호 ${durShort(alive)} 전`,!c&&a.rss_mb!=null?` · 메모리 RSS ${a.rss_mb}MB${a.avail_mb!=null?` · 가용 ${a.avail_mb}MB`:""}`:""));
  el.classList.toggle("stale",stale);el.replaceChildren(...out);}
setInterval(()=>{for(const el of _ttsEls){if(!el.isConnected){_ttsEls.delete(el);continue;}ttsFill(el);}},1000);
function progress(c,t){if(t===null||t===undefined||!t)return h("span",{class:"muted small"},c!=null?`${c} 완료 / 전체 미정`:"-");const p=Math.min(100,Math.round(100*c/t));return h("div",{class:"row"},h("div",{class:"progress"},h("div",{style:`width:${p}%`})),h("span",{class:"small"},`${c}/${t} (${p}%)`));}
function mmss(ms){ms=Math.max(0,ms|0);const s=Math.floor(ms/1000),m=Math.floor(s/60),hh=Math.floor(m/60);return hh?`${hh}:${String(m%60).padStart(2,"0")}:${String(s%60).padStart(2,"0")}`:`${String(m).padStart(2,"0")}:${String(s%60).padStart(2,"0")}`;}
function sel(options,value,attrs){const s=h("select",attrs||{});for(const o of options){const [v,l]=Array.isArray(o)?o:[o,o];s.append(h("option",{value:v,selected:v===value},l));}return s;}
function fmtTime(t){return t?String(t).replace("T"," ").slice(0,19):"-";}

/* Common page navigation (TASK-082, TASK-085) – every paged list: 50 rows a page. Page number buttons in groups of 10
   (1~10, 11~20 …, the current one marked aria-current) between « (first page) ‹ (previous group: its first page, e.g.
   23 → 11) and › (next group: its first page, 23 → 31) » (last page); a page number box with [이동] (Enter too) and
   '전체 N개 중 a~b (p / P 페이지)'. Buttons that lead nowhere are disabled. Narrow screens (≤600px) hide the numbers away
   from the current page and the group's ends and show '…' instead (CSS, .pg-far / .pg-ell). It is a slot: a live
   refresh with the same numbers does not redraw it, and a typed page number is kept while the box has focus.
   pageClamp(): after a live refresh the current page stays; if the list shrank below it, the last page. */
const PAGE=50,PAGE_GROUP=10;
const lastPageOff=total=>total>0?Math.floor((total-1)/PAGE)*PAGE:0;
function pageClamp(off,total){if(total==null)return off;if(!total)return 0;return off>lastPageOff(total)?lastPageOff(total):off;}
/* page numbers of the group holding page p of P: [{n, far}] – far = hidden on narrow screens (not the group's first/last
   page and more than one away from p) */
function pageGroup(p,P){const g0=Math.floor((p-1)/PAGE_GROUP)*PAGE_GROUP+1,g1=Math.min(g0+PAGE_GROUP-1,P),out=[];
  for(let n=g0;n<=g1;n++)out.push({n,far:n!==g0&&n!==g1&&Math.abs(n-p)>1});return {g0,g1,nums:out};}
function pager(go,opt){opt=opt||{};const el=slot("div",{class:"pager",...(opt.id?{id:opt.id}:{})});
  el.show=(off,total,emptyText)=>el.set([off,total,emptyText],()=>{
    if(total==null)return [];
    const P=Math.max(1,Math.ceil(total/PAGE)),p=Math.floor(off/PAGE)+1,last=lastPageOff(total),to=n=>(n-1)*PAGE;
    const inp=h("input",{type:"number",min:1,max:P,value:p,class:"pg-in","aria-label":"이동할 페이지 번호",inputmode:"numeric"});
    const jump=()=>{const n=Math.round(+inp.value);delete el.dataset.dirty;if(!n||n<1||n>P){inp.value=p;toast(`1~${P} 사이의 페이지 번호를 입력하세요`,true);return;}inp.blur();if(to(n)!==off)go(to(n));};
    inp.addEventListener("keydown",e=>{if(e.key==="Enter"){e.preventDefault();jump();}});
    const b=(sym,label,cls,dest,dis)=>h("button",{type:"button",class:"secondary pg-"+cls,disabled:dis,"aria-label":label,title:label,onclick:()=>go(dest)},sym);
    const {g0,g1,nums}=pageGroup(p,P),row=[];let gap=false;
    for(const x of nums){
      if(x.far){if(!gap){row.push(h("span",{class:"pg-ell","aria-hidden":"true"},"…"));gap=true;}}else gap=false;
      row.push(h("button",{type:"button",class:"pg-num"+(x.n===p?" on":" secondary")+(x.far?" pg-far":""),"aria-label":`${x.n} 페이지`,
        ...(x.n===p?{"aria-current":"page"}:{}),onclick:()=>{if(x.n!==p)go(to(x.n));}},String(x.n)));}
    return [h("span",{class:"pg-nav"},b("«","맨 앞 페이지","first",0,off<=0),b("‹","이전 10페이지","prev",to(Math.max(1,g0-PAGE_GROUP)),g0<=1),
        ...row,b("›","다음 10페이지","next",to(g1+1),g1>=P),b("»","맨 뒤 페이지","last",last,off>=last)),
      h("span",{class:"pg-go"},inp,h("button",{type:"button",class:"secondary pg-jump",onclick:jump},"이동")),
      h("span",{class:"small muted pg-info"},total?`전체 ${total.toLocaleString()}개 중 ${off+1}~${Math.min(off+PAGE,total)} (${p} / ${P} 페이지)`:(emptyText||"전체 0개"))];});
  return el;}

// ------------------------------------------------------------------ router
window.addEventListener("hashchange",route);route();
async function route(){Live.reset();NewPill.clear();LiveLogView.stop();const parts=(location.hash.slice(2)||"").split("/");document.querySelectorAll("#nav a").forEach(a=>a.classList.toggle("active",a.getAttribute("href")==="#/"+(parts[0]||"")));
  try{if(!parts[0])return renderDashboard();if(parts[0]==="books")return renderBooks();if(parts[0]==="jobs")return renderJobs();if(parts[0]==="workers")return renderWorkers();if(parts[0]==="logs")return renderLogs({});if(parts[0]==="settings")return renderSettings();if(parts[0]==="book")return renderBook(parts[1],parts[2]||"overview",parts[3],parts[4]);$app.replaceChildren(h("p",{},"페이지를 찾을 수 없습니다"));}catch(e){console.error(e);}}
async function healthWarn(){try{const d=await GET("/api/health");const w=document.getElementById("warn");const msgs=[];if(d.log&&d.log.write_failed)msgs.push("로그 파일 기록 실패: "+(d.log.last_failure||{}).message);if(d.disk_free_mb<1024)msgs.push(`디스크 여유 ${d.disk_free_mb}MB`);w.textContent=msgs.join(" · ");w.classList.toggle("hidden",!msgs.length);}catch(e){}}
healthWarn();Live.on(["tick"],healthWarn,{persistent:true});


// ------------------------------------------------------------- progress UI
const STATUS_KO_STEP=LABELS.step_status;
const ICON={done:"✓",running:"●",action:"!",waiting:"⏳",blocked:"⛔",paused:"⏸",cancelled:"■",failed:"✕",todo:"○",stale:"↻"};
/* One stepper for the overview and every review screen. `viewing` marks the stage on screen with an indigo
   outline + bar + "보는 중" tag, independent of the status colours (green done / orange action / red failed). */
/* Stage view of a step: where the book is in the pipeline (완료 / 현재 단계 / 확인 필요 / 오류 / 아직). Whether the job
   is running, waiting, paused or cancelled is the job control's business (작업 실행), so all of those show the same
   neutral "현재 단계" here – stage progress and run state never look alike. */
const _CURRENT=["running","waiting","paused","cancelled"];
function stepView(s){return _CURRENT.includes(s.status)?{cls:"current",icon:"◆",label:"현재 단계"}:{cls:s.status,icon:ICON[s.status],label:s.label};}
function stepper(pr,viewing,linkFn){return h("div",{class:"stepper"+(viewing?" with-viewing":"")},...pr.stages.map(s=>{const v=stepView(s);return h("a",{class:"step "+v.cls+(s.stage===viewing?" viewing":""),href:linkFn?linkFn(s):s.link,title:`${s.stage} ${s.name} · ${v.label} – ${s.user_step}`,"aria-current":s.stage===viewing?"step":null},
  h("div",{class:"no"},s.stage,s.stage===viewing?h("span",{class:"vtag"},"보는 중"):null),h("div",{class:"nm"},s.name),
  h("div",{class:"st"},`${v.icon} ${v.label}`,s.status==="action"&&s.count?` (${s.count})`:"",v.cls==="current"&&s.total_units?` · ${Math.min(100,Math.round(100*(s.completed_units||0)/s.total_units))}%`:""));}));}
function dots(pr){return h("span",{class:"dots",title:pr.stages.map(s=>`${s.stage} ${s.label}`).join(" · ")},...pr.stages.map(s=>h("span",{class:"dot "+s.status})));}
function nowBanner(pr){const n=pr.now;const btn={action:"지금 확인하기",failed:"오류 보기",blocked:"언어판 보기",waiting:"작업 현황",paused:"작업 현황",running:"진행 보기",done:"오디오 듣기",idle:"작업 현황"}[n.type];
  return h("div",{class:"now "+n.type},h("div",{class:"grow"},h("div",{class:"t"},n.title),n.wait?waitLine(n.wait):h("div",{class:"m"},Lreason(n.message))),n.link?h("a",{class:"btn",href:n.link},btn):null,
    h("span",{class:"small muted"},`완료 ${pr.done_count}/${pr.total} 단계`));}

// ------------------------------------------------------------- stage re-run
/* S2 only (TASK-078): "인물·임시 엔티티 목록 초기화" option with a preview of what is hidden / kept.
   TASK-089 (product decision): the reset always clears the old speaker saves too (bulk and direct, archived in the
   batch first – restoring the batch brings them back). TASK-090 (product decision "초기화잖아"): every entry but the
   narrator/system is hidden, user-edited ones included; the box counts the user-edited / user-made / voiced ones. */
function registryResetBox(rr){if(!rr)return {box:null,checked:()=>false};
  const cb=h("input",{type:"checkbox",id:"reset-registry"});
  const ov=rr.overrides||{count:0,bulk:0,direct:0};
  const n=rr.counts||{user_edited:0,user_created:0,voice:0,user_any:0};
  const ovBox=h("div",{class:"reset-sub",id:"clear-overrides-box"},
   h("div",{class:"small"},h("b",{},"내레이터·시스템을 뺀 모든 인물을 숨깁니다(직접 고친 인물 포함, 되돌리기 가능). 예전 화자 저장(일괄 저장 포함)도 함께 지웁니다.")),
   h("div",{class:"small muted",id:"reset-user-summary"},`숨길 인물 ${rr.archive.length}명 – 직접 고친 인물 ${n.user_edited}명 · 직접 만든 인물 ${n.user_created}명 · 목소리 있는 인물 ${n.voice}명`),
   h("div",{class:"small muted",id:"clear-overrides-summary"},`지울 화자 저장 ${ov.count}개 (일괄 저장 ${ov.bulk}개 · 직접 지정 ${ov.direct}개)`),
   h("div",{class:"small muted"},ov.note||""));
  const box=h("div",{class:"card reset-box"},h("label",{class:"row"},cb,h("b",{},"인물·임시 엔티티 목록 초기화"),h("span",{class:"small muted"},"(기본 꺼짐)")),
   h("div",{class:"small muted"},"새 S2가 인물 목록을 처음부터 다시 만듭니다. ",rr.note),
   ovBox,
   h("details",{class:"reset-preview"},h("summary",{},`미리 보기: 숨길 항목 ${rr.archive.length}개 · 남길 항목 ${rr.keep.length}개`),
    h("div",{class:"small"},h("b",{},"숨길 항목"),rr.archive.length?h("ul",{},...rr.archive.map(a=>h("li",{},h("span",{class:"mono"},a.id)," ",a.name,a.provisional?badge("임시(묘사)","warn"):null,(a.labels||[]).length?h("span",{class:"muted"},` – ${a.labels.join(", ")}`):null,a.lines?h("span",{class:"muted"},` · 현재 S2 대사 ${a.lines}개`):null))):h("div",{class:"muted"},"없음")),
    h("div",{class:"small"},h("b",{},"남길 항목"),rr.keep.length?h("ul",{},...rr.keep.map(k=>h("li",{},h("span",{class:"mono"},k.id)," ",k.name," – ",(k.labels||[]).join(", ")))):h("div",{class:"muted"},"없음"))));
  return {box,checked:()=>cb.checked};}
async function rerunDialog(bookId,stage,after){let p;try{p=await GET(`/api/books/${bookId}/stages/${stage}/rerun-plan`);}catch(e){return;}
  const rb=registryResetBox(p.registry_reset);
  const go=h("button",{class:"danger",onclick:async()=>{go.disabled=true;try{const reset=rb.checked();const r=await POST(`/api/books/${bookId}/stages/${stage}/rerun`,reset?{reset_registry:true}:{});hideModal();toast((r.applied?`${stage} 새 버전으로 다시 진행을 시작했습니다`:`${stage} 다시 진행 예약됨 – 지금 처리 중인 단위가 끝나면 시작합니다`)+(reset?" (인물 목록 초기화 · 예전 화자 저장 지움 포함)":""));if(after)after();}finally{go.disabled=false;}}},`${stage} 다시 진행`);
  modal(h("div",{},h("h3",{},`${stage} ${p.name} – 새 버전으로 다시 진행`),
    h("p",{},"이 단계를 다시 실행하고, 아래 단계들을 순서대로 다시 진행합니다. 그 전까지 뒤 단계는 '↻ 다시 진행 예정'으로 표시됩니다."),
    h("table",{},h("tr",{},h("th",{},"단계"),h("th",{},"무엇을 하나"),h("th",{},"Groq"),h("th",{},"GPU")),
      ...p.affected.map(a=>h("tr",{},h("td",{},`${a.stage} ${a.name}`),h("td",{class:"small"},a.note),h("td",{},a.groq?badge("재호출","warn"):"-"),h("td",{},a.gpu?badge("사용","warn"):"-")))),
    h("p",{},p.groq_calls?badge("Groq API를 다시 호출합니다 (토큰 사용)","warn"):badge("Groq 재호출 없음","ok")," ",p.gpu?badge("GPU(TTS) 작업 포함","warn"):null),
    ...p.warnings.map(w=>h("div",{class:"small warnc"},"• "+w)),rb.box,h("p",{class:"small muted"},p.preserved),
    h("div",{class:"row"},go,h("button",{class:"secondary",onclick:hideModal},"취소"))));}
function rerunNotice(pr){const r=pr.rerun_pending;return r?h("div",{class:"now waiting"},h("div",{class:"grow"},h("div",{class:"t"},`${r.stage} 다시 진행 대기 중`),h("div",{class:"m"},"지금 처리 중인 단위가 끝나는 대로 시작합니다"))):null;}

// ------------------------------------------------------------ job controls
/* Job control = a segmented toggle [▶ 진행][⏸ 일시정지][■ 취소] whose CURRENT mode looks pressed (filled colour, bold
   border, aria-pressed=true), plus one large status line (icon + Korean) that says what is happening now. A click
   shows the segment as "요청 중" (dashed border + spinner) until the server reflects it; a pause/cancel the worker
   applies only after its current unit stays "요청됨" (server `control.pending`) until the worker lets go.
   Automatic waits (quota/GPU/disk/key) are part of "진행" – no separate resume button. Same component on the book
   overview and every stage review screen; jobStatus() (the status line alone) is used per row in 작업 현황 and the
   dashboard. Built once; update(cur) patches classes/text only, so a focused button is never replaced. */
const _AUTO_WAITS=["waiting_quota","waiting_resource","waiting_storage","waiting_credential"];
function _unitWord(c){return {chunk:"청크",segment:"구간",unit:"단위",part:"파트",voice:"목소리",volume:"권"}[c.unit_type]||"단위";}
function jobStatus(c,bookId,{compact}={}){c=c||{};const ctl=c.control||{mode:"none"};const st=c.state;const sname=c.stage?`${c.stage} ${STAGES[c.stage]||""}`:"";
  const pct=c.total_units?Math.min(100,Math.round(100*(c.completed_units||0)/c.total_units)):null;
  const prog=c.total_units?` · ${c.completed_units||0}/${c.total_units} ${_unitWord(c)} · ${pct}%`:"";
  const box=(cls,icon,text,...extra)=>h("div",{class:"jobstatus "+cls+(compact?" compact":""),role:"status"},h("span",{class:"ji","aria-hidden":"true"},icon),h("span",{class:"jt"},text),...extra);
  if(ctl.pending==="pause")return box("pending","⏳","일시정지 요청됨 – 지금 처리 중인 단위가 끝나면 멈춥니다");
  if(ctl.pending==="cancel")return box("pending","⏳","취소 요청됨 – 지금 처리 중인 단위가 끝나면 멈춥니다");
  if(!st)return box("none","○","작업 없음");
  if(st==="completed")return box("done","✓","완료");
  if(c.wait)return box(c.wait.daily?"daily":"run","⏱",`${sname}${prog} – `,waitLine(c.wait));
  if(c.crash_stop)return box("failed","⚠",`멈춤 – ${sname} · TTS 워커가 같은 지점에서 반복 비정상 종료(메모리 부족 의심)`+(compact?"":" · 설정을 바꾸거나 [▶ 진행]으로 다시 시도"),
    !compact&&c.detail?h("div",{class:"small",style:"flex-basis:100%;font-weight:500"},Lreason(c.detail)):null);
  if(st==="running")return box("run","▶",`진행 중 – ${sname}${prog}`,c.activity?ttsLine(c.activity,{compact,state:st}):null);
  if(st==="queued")return box("run","⏳",`대기 중 – ${sname}`+(ctl.queue_pos?` · 순서 ${ctl.queue_pos}번째`:"")+" (워커가 곧 시작)");
  if(st==="waiting_review"){const why=c.waiting_reason==="waiting_upstream"?"앞 단계 확정이 필요합니다":(L("waiting_reason",c.waiting_reason)||"사용자 확인");
    const hint=REVIEW_HINT[c.waiting_reason];
    return box("action","✋",`내 확인 필요 – ${sname} · ${why}`+(c.detail&&c.detail!==why?` (${Lreason(c.detail).slice(0,120)})`:""),c.link?h("a",{class:"btn small",href:c.link},"지금 확인하기"):null,
      c.link&&/\/review\/S[23458]$/.test(c.link)?h("a",{class:"btn small secondary rc-link",href:c.link+"/check",title:"그 단계 화면의 '확인 필요' 칸(확인할 항목만 모은 목록)으로 갑니다"},"확인 필요 목록"):null,
      reviewQuick(c,bookId),hint?h("div",{class:"small jhint",style:"flex-basis:100%"},"할 일: "+hint):null);}
  if(st==="paused"){const cp=c.last_completed_unit_id?` · 마지막 체크포인트 ${c.last_completed_unit_id}`+(c.total_units?` (${c.completed_units||0}/${c.total_units})`:""):"";
    return box("pause","⏸",`일시정지됨 – ${sname}${cp}`+(compact?"":" · [▶ 진행]으로 이어서 진행"));}
  if(st==="cancelled")return box("cancel","■",`취소됨 – ${sname} · 파일은 보존됩니다`+(compact?"":" · [▶ 진행]으로 마지막 체크포인트부터 이어감"));
  if(st==="failed")return box("failed","⚠",`오류 – ${sname}`+(c.detail?` · ${Lreason(c.detail).slice(0,160)}`:""),
    c.last_error_id?h("a",{href:"#/logs",onclick:()=>setTimeout(()=>renderLogs({kind:"errors",error_id:c.last_error_id}),50)},"로그 보기"):null,
    c.transient_failed?h("div",{class:"small jhint",style:"flex-basis:100%"},"일시 오류로 멈춤 – [▶ 진행]을 누르면 이어서 합니다(끝난 청크는 그대로)"):null);
  if(_AUTO_WAITS.includes(st)||st==="waiting_tts_language")return box("run","⏳",`자동 대기 – ${sname} · ${L("run_state",st)}`+(c.detail?` (${Lreason(c.detail).slice(0,120)})`:""));
  return box("none","•",`${L("run_state",st)} – ${sname}`);}
/* What to do, and where, for every waiting_review reason the server can stop on (TASK-083). */
const REVIEW_HINT={
  waiting_import_review:"책 화면 → 단계별 검토 S0에서 권 순서·인코딩·원문 언어를 확인하고 [권 순서·인코딩·원문 언어 확정]",
  waiting_preprocess_review:"단계별 검토 S1에서 '대기' 항목을 승인·거절하거나 [안전 항목 일괄 승인] 후 [S1 전권 확정]",
  waiting_analysis_review:"단계별 검토 S2 '확인 필요' 칸의 빨간 상자에서 [실패한 청크 다시 시도] 또는 [미상으로 두고 S3에서 지정] (이 줄의 버튼도 같음)",
  waiting_speaker_review:"단계별 검토 S3 '확인 필요' 칸(또는 아래 목록)에서 '대기' 항목의 화자를 저장하거나 [모델값 확정]한 뒤 [원문 화자 검토 전권 확정]",
  waiting_translation_review:"단계별 검토 S4 '확인 필요' 칸의 빨간 상자에서 [실패한 청크 다시 시도] 또는 [S5에서 직접 번역] (이 줄의 버튼도 같음)",
  waiting_localization_review:"단계별 검토 S5에서 '검토 항목'을 저장·[그대로 승인]하거나 [저위험 항목 일괄 승인] 후 [번역·전이 전권 확정]",
  waiting_gender_confirmation:"캐릭터/목소리 화면(또는 S3 인물 표)에서 '확인 필요' 인물의 성별을 고르면 목소리 설계가 이어집니다",
  waiting_voice_approval:"캐릭터/목소리 화면에서 샘플을 듣고 [저장 / 일괄 승인]",
  waiting_audio_review:"단계별 검토 S8 '자동 검사에서 표시된 구간'에서 [문제 없음]·[재생성] 또는 [표시된 구간 모두 승인]",
  waiting_mp3_review:"단계별 검토 S9에서 검수 결과의 문제를 확인하세요",
  waiting_upstream:"앞 단계를 먼저 확정하세요 – [지금 확인하기]가 그 화면으로 갑니다"};
function reviewQuick(c,bookId){const r=c.waiting_reason;if(r!=="waiting_analysis_review"&&!(r==="waiting_translation_review"&&c.edition_id))return null;
  const u=r==="waiting_analysis_review"?{retry:`/api/books/${bookId}/s2/retry-failed`,other:`/api/books/${bookId}/s2/mark-unknown`,label:"미상으로 두고 S3에서 지정"}
    :{retry:`/api/editions/${c.edition_id}/s4/retry-failed`,other:`/api/editions/${c.edition_id}/s4/keep-manual`,label:"S5에서 직접 번역"};
  const go=(url,msg)=>async e=>{e.target.disabled=true;try{await POST(url);toast(msg);}catch(err){e.target.disabled=false;}};
  return h("span",{class:"jquick"},h("button",{class:"small quick-retry",onclick:go(u.retry,"실패한 청크를 다시 시도합니다")},"실패한 청크 다시 시도"),
    h("button",{class:"secondary small quick-other",onclick:go(u.other,"처리했습니다 – 작업이 이어집니다")},u.label));}
function jobControls(bookId,cur,onAction){let c={},sig=null,want=null,wantAt=0;
  const seg=(cls,label)=>h("button",{class:"seg "+cls,type:"button","aria-pressed":"false"},h("span",{class:"spin","aria-hidden":"true"}),label);
  const bRun=seg("run","▶ 진행"),bPause=seg("pause","⏸ 일시정지"),bCancel=seg("cancel","■ 취소");
  const group=h("div",{class:"segs",role:"group","aria-label":"작업 제어"},bRun,bPause,bCancel);
  const done=h("span",{class:"jobdone"},"✓ 완료");const statusS=h("div",{class:"jobstatus-wrap"});
  const box=h("div",{class:"jobctl"},h("div",{class:"jobctl-head"},h("span",{class:"lbl"},"작업 실행"),group,done),statusS);
  const act=a=>async()=>{const mode=(c.control||{}).mode||"none";
    if(a==="cancel"&&!confirm("이 책의 작업을 취소할까요? 파일은 지워지지 않으며 나중에 '▶ 진행'으로 마지막 체크포인트부터 이어갈 수 있습니다."))return;
    const api=a==="run"?(["pause","cancel","failed"].includes(mode)?"resume":"start"):a;
    want=a;wantAt=Date.now();sig=null;box.update(c);
    try{await POST("/api/books/actions",{ids:[bookId],action:api});toast({run:"진행을 요청했습니다",pause:"일시정지를 요청했습니다 – 지금 처리 중인 단위가 끝나면 멈춥니다",cancel:"취소를 요청했습니다 (파일 보존)"}[a]);}
    catch(e){want=null;}
    if(onAction)onAction();else{try{box.update((await GETq(`/api/books/${bookId}`)).current);}catch(e){box.update(c);}}};
  bRun.onclick=act("run");bPause.onclick=act("pause");bCancel.onclick=act("cancel");
  box.update=c2=>{c=c2||{};const ctl=c.control||{mode:c.state?"run":"none"};const mode=ctl.mode;
    if(want&&((want===mode&&!ctl.pending)||Date.now()-wantAt>30000))want=null;     // the server reflects the click
    const pend=ctl.pending||(want&&want!==mode?want:null);
    const sg=JSON.stringify([mode,pend,c.stage,c.state,c.waiting_reason,c.completed_units,c.total_units,waitSig(c.wait),c.last_error_id,ctl.queue_pos,ttsSig(c.activity),c.crash_stop]);
    if(sg===sig)return;sig=sg;
    box.dataset.mode=mode;box.classList.toggle("is-done",mode==="done");
    const pressed=pend?null:mode;
    for(const [b,m] of [[bRun,"run"],[bPause,"pause"],[bCancel,"cancel"]]){
      b.classList.toggle("on",pressed===m);b.classList.toggle("pending",pend===m);
      b.setAttribute("aria-pressed",pressed===m||pend===m?"true":"false");if(pend===m)b.setAttribute("aria-busy","true");else b.removeAttribute("aria-busy");}
    const why={run:mode==="run"?"이미 진행 중입니다 (자동 대기·확인 대기도 진행에 포함)":pend?"요청을 처리하는 중입니다":"",
               pause:mode==="none"?"일시정지할 작업이 없습니다":mode==="pause"?"이미 일시정지됨":mode==="cancel"?"취소된 작업 – ▶ 진행으로 이어갈 수 있습니다":mode==="failed"?"오류로 멈춘 작업 – ▶ 진행으로 다시 시도":pend?"요청을 처리하는 중입니다":"",
               cancel:mode==="none"?"취소할 작업이 없습니다":mode==="cancel"?"이미 취소됨":pend==="cancel"?"요청을 처리하는 중입니다":""};
    bRun.disabled=!!why.run;bPause.disabled=!!why.pause;bCancel.disabled=!!why.cancel;
    bRun.title=why.run||(mode==="none"?"작업을 시작합니다":"마지막 체크포인트부터 이어서 진행합니다");
    bPause.title=why.pause||"지금 처리 중인 단위가 끝나면 멈춥니다";bCancel.title=why.cancel||"작업 취소 (파일은 보존)";
    let shown=c;if(want&&!ctl.pending&&want!==mode)shown={...c,control:{...ctl,pending:want==="run"?null:want}};
    statusS.replaceChildren(want==="run"&&mode!=="run"?h("div",{class:"jobstatus pending",role:"status"},h("span",{class:"ji"},"⏳"),h("span",{class:"jt"},"진행 요청됨 – 곧 이어서 진행합니다")):jobStatus(shown,bookId));};
  box.update(cur);return box;}

// ---------------------------------------------------------- notifications
const NKIND={action:["확인 필요","warn"],error:["오류","bad"],warning:["주의","warn"],info:["안내",""],done:["완료","ok"]};
const nstate={last:Number(localStorage.getItem("notif_last")||0),items:[],unread:0,first:true};
function nprefs(){try{return JSON.parse(localStorage.getItem("notif_prefs")||'{"sound":true,"browser":false}');}catch(e){return {sound:true,browser:false};}}
function beep(){try{const a=new (window.AudioContext||window.webkitAudioContext)();const o=a.createOscillator(),g=a.createGain();o.frequency.value=880;g.gain.value=0.08;o.connect(g);g.connect(a.destination);o.start();setTimeout(()=>{o.frequency.value=660;},150);setTimeout(()=>{o.stop();a.close();},320);}catch(e){}}
async function pollNotifications(){let r;try{r=await (await fetch("/api/notifications?limit=50")).json();}catch(e){return;}
  nstate.items=r.items;nstate.unread=r.unread;const c=document.getElementById("bellcnt");c.textContent=r.unread;c.classList.toggle("hidden",!r.unread);
  document.title=(r.unread?`(${r.unread}) `:"")+"AI 소설 오디오북";
  const fresh=r.items.filter(n=>n.id>nstate.last&&!n.read_at).reverse();
  if(fresh.length&&!nstate.first){const p=nprefs();toast(fresh.map(n=>`🔔 ${n.title}`).join("\n"),fresh.some(n=>n.kind==="error"));if(p.sound)beep();
    if(p.browser&&"Notification" in window&&Notification.permission==="granted"){for(const n of fresh.slice(0,3)){const bn=new Notification(n.title,{body:n.message||"",tag:"nts-"+n.id});bn.onclick=()=>{window.focus();if(n.link)location.hash=n.link.slice(1);};}}}
  if(r.last_id>nstate.last){nstate.last=r.last_id;try{localStorage.setItem("notif_last",String(r.last_id));}catch(e){}}
  nstate.first=false;if(!document.getElementById("npanel").classList.contains("hidden"))renderNPanel();}
function renderNPanel(){const p=document.getElementById("npanel");const pr=nprefs();
  const snd=h("input",{type:"checkbox",checked:pr.sound,onchange:e=>{pr.sound=e.target.checked;localStorage.setItem("notif_prefs",JSON.stringify(pr));}});
  const secure=window.isSecureContext&&("Notification" in window);
  const brw=h("input",{type:"checkbox",checked:pr.browser&&secure,disabled:!secure,onchange:async e=>{pr.browser=e.target.checked;if(pr.browser&&Notification.permission!=="granted"){const res=await Notification.requestPermission();if(res!=="granted"){pr.browser=false;e.target.checked=false;toast("브라우저 알림 권한이 거부되었습니다",true);}}localStorage.setItem("notif_prefs",JSON.stringify(pr));}});
  p.replaceChildren(h("div",{class:"row"},h("b",{},"알림"),h("span",{class:"grow"}),h("button",{class:"secondary",onclick:async()=>{await POST("/api/notifications/read",{});pollNotifications();}},"모두 읽음")),
    h("div",{class:"small row"},h("label",{},snd," 소리"),h("label",{},brw," 브라우저 알림"),secure?null:h("span",{class:"muted"},"(브라우저 알림은 https 또는 localhost 접속에서만 가능 – 화면 알림·소리는 동작)")),
    ...(nstate.items.length?nstate.items.map(n=>h("div",{class:"nitem"+(n.read_at?"":" unread")},h("div",{},h("span",{class:"k badge "+(NKIND[n.kind]||["",""])[1]},(NKIND[n.kind]||[n.kind])[0]),h("b",{},n.title)),
      n.message?h("div",{class:"muted"},n.message):null,h("div",{class:"row small"},h("span",{class:"muted"},fmtTime(n.created_at)),n.link?h("a",{href:n.link,onclick:async()=>{await POST("/api/notifications/read",{ids:[n.id]});document.getElementById("npanel").classList.add("hidden");pollNotifications();}},"열기"):null))):[h("p",{class:"muted"},"알림이 없습니다")]));}
document.getElementById("bell").onclick=()=>{const p=document.getElementById("npanel");p.classList.toggle("hidden");if(!p.classList.contains("hidden"))renderNPanel();};
pollNotifications();Live.on(["notif"],pollNotifications,{persistent:true,debounce:200});Live.start();

// --------------------------------------------------------------- dashboard
/* Scopes that move a book's progress (jobs, snapshots, review queues, voices, TTS, MP3). */
const PROGRESS_SCOPES=["jobs:*","book:*","snap:*","s1:*","s3:*","s5:*","voices:*","s8:*","s9:*"];
async function renderDashboard(){const todoS=slot(),cardsS=slot();
  const tbl=liveTable(["책","원문→결과","S0 ··· S9","지금","상태","진행","ETA","결과"],{key:b=>b.id,render:b=>h("tr",{},h("td",{},h("a",{href:`#/book/${b.id}`},b.title)),h("td",{},`${b.source_language||"?"} → ${b.target_language}`),
       h("td",{},dots(b.progress)),h("td",{},h("a",{href:b.progress.now.link||`#/book/${b.id}`},b.progress.now.title)),h("td",{},jobStatus(b.current,b.id,{compact:true})),
       h("td",{},progress(b.current.completed_units,b.current.total_units)),h("td",{class:"small"},b.current.eta_at?fmtTime(b.current.eta_at):"미정"),
       h("td",{},b.audiobook_completed?badge("MP3 완료","ok"):b.translation_completed?badge("번역 완료","ok"):"-"))});
  $app.replaceChildren(h("h1",{},"대시보드"),todoS,cardsS,h("h2",{},"책별 진행"),h("div",{class:"card"},tbl.table));
  let first=true;
  const draw=async()=>{const d=await (first?GET:GETq)("/api/dashboard");const g=d.groq;const workers=d.workers||[];const todo=d.todo||[];
   todoS.set(todo,todo=>h("div",{class:"card"},h("h3",{},todo.length?`내가 할 일 ${todo.length}건`:"내가 할 일 없음 – 확인이 필요하면 여기와 🔔 알림에 표시됩니다"),
     ...todo.map(t=>h("div",{class:"now "+t.type},h("div",{class:"grow"},h("div",{class:"t"},`${t.book_title} – ${t.title}`),h("div",{class:"m"},t.message)),h("a",{class:"btn",href:t.link},t.type==="action"?"지금 확인하기":"보기")))));
   cardsS.set({g,workers,stale:d.stale_workers,qwen:d.qwen,counts:d.job_counts,disk:d.disk_free_mb,t:d.text_ai,cf:d.cloudflare&&[d.cloudflare.key_configured,d.cloudflare.neurons_today&&d.cloudflare.neurons_today.neurons]},()=>h("div",{class:"cols"},
    h("div",{class:"card"},h("h3",{},"텍스트 AI (단계별 연결)"),
      h("table",{class:"small"},...(d.text_ai||[]).map(t=>h("tr",{},h("td",{},t.stage),t.no_connection?h("td",{colspan:3},badge("연결 없음","bad")," ",h("a",{href:"#/settings"},"설정 '공급자 연결'에서 추가")):[h("td",{},t.conn_name||L("text_provider",t.provider)),h("td",{class:"mono"},t.model||"(미설정)"),h("td",{},t.key_configured?badge("키 있음","ok"):badge("키 없음","bad"))]))),
      d.cloudflare&&d.cloudflare.used&&d.cloudflare.neurons_today?h("div",{},"Cloudflare: ",
        h("span",{class:"small muted"},` 오늘 neurons(추정) ${d.cloudflare.neurons_today.neurons}`+(d.cloudflare.daily_neuron_budget?` / 예산 ${d.cloudflare.daily_neuron_budget}`:` / 무료 ${d.cloudflare.free_neurons_per_day}`))):null,
      ...(g.rate_limits||[]).map(r=>h("div",{class:"small muted"},`${r.model}: 요청 ${r.remaining_requests??"?"}/${r.limit_requests??"?"}, 토큰 ${r.remaining_tokens??"?"}/${r.limit_tokens??"?"}`+(r.reset_requests_at?`, 요청 한도 회복 ${new Date(r.reset_requests_at*1000).toLocaleString()}`:"")+(r.retry_after_until&&r.retry_after_until*1000>Date.now()?`, 재시도 가능 ${new Date(r.retry_after_until*1000).toLocaleTimeString()}`:"")))),
    h("div",{class:"card"},h("h3",{},"워커 / GPU"),workers.length?h("table",{},h("tr",{},h("th",{},"워커"),h("th",{},"역할"),h("th",{},"하트비트"),h("th",{},"정보")),...workers.map(w=>{const info=JSON.parse(w.info||"{}");const age=w.age_s;return h("tr",{},h("td",{class:"mono"},w.worker_id),h("td",{},L("worker_role",w.role)),h("td",{},age<60?badge("활성","ok"):badge(`${Math.round(age)}초 전`,"warn")),h("td",{class:"small"},workerInfo(info)))})):h("p",{class:"bad"},"동작 중인 워커가 없습니다 (docker compose ps 확인)"),d.stale_workers?h("div",{class:"small muted"},`응답 없는 이전 워커 기록 ${d.stale_workers}개 숨김(컨테이너 재생성 시 생김, 10분 뒤 자동 정리)`):null,
      h("div",{class:"small"},h("a",{href:"#/workers",id:"to-workers"},"워커 화면에서 자세히 보기 (작업 중·대기·접속 IP·연결 시간) →")),
      h("div",{class:"small"},"Qwen 확인: ",Object.entries(d.qwen||{}).map(([k,v])=>`${k}=${v.available?"사용 가능":"불가("+(v.reason||"?")+")"}`).join(", ")||"아직 확인 안 됨")),
    h("div",{class:"card"},h("h3",{},"작업 상태"),...Object.entries(d.job_counts).map(([k,v])=>h("div",{},stateBadge(k)," ",v)),h("div",{class:"small muted"},`디스크 여유 ${d.disk_free_mb} MB`))));
   tbl.update(d.books,{initial:first});first=false;};
  await draw();Live.on([...PROGRESS_SCOPES,"groq","tick"],draw,{debounce:700});}

// ------------------------------------------------------------------- books
async function renderBooks(){const books=await GET("/api/books");const fileIn=h("input",{type:"file",multiple:true,accept:".txt,.zip,.pdf"});
  const langIn=h("input",{list:"langs",placeholder:"목표 언어 (예: 한국어, ko, ja, zh-Hans, de)",value:"ko",style:"min-width:260px"});const dl=h("datalist",{id:"langs"});const styleSel=sel([["faithful","충실 번역(기본)"],["localized","현지화"]],"faithful");const langInfo=h("span",{class:"small muted"});
  langIn.addEventListener("input",async()=>{const r=await GET("/api/languages?"+q({q:langIn.value}));dl.replaceChildren(...r.map(x=>h("option",{value:x.code},`${x.name_ko} / ${x.name_en}`)));const m=r.find(x=>x.code===langIn.value)||r[0];if(m)langInfo.textContent=`TTS: ${m.tts.supported===true?"지원 확인됨":m.tts.supported===false?"미지원(번역까지만 진행)":m.listed_in_qwen_docs||m.qwen_tts_listed?"Qwen 공식 목록(설치 모델로 재확인 예정)":"미지원 가능성 높음 – 번역 TXT까지만"}`;});
  const tbl=liveTable(["우선순위","제목","권","원문","결과 언어","상태",""],{key:b=>b.id,render:b=>h("tr",{},h("td",{},b.priority),h("td",{},h("a",{href:`#/book/${b.id}`},b.title)),h("td",{},b.volumes),h("td",{},`${b.source_language_name} (${b.source_language_confidence!=null?Math.round(b.source_language_confidence*100)+"%":"-"})`),h("td",{},b.target_language_name),h("td",{},stateBadge(b.current.state,b.current.waiting_reason)),
      h("td",{},h("button",{class:"secondary",onclick:async()=>{const t=prompt(`삭제하려면 책 제목을 정확히 입력하세요: ${b.title}`);if(t===null)return;await DEL(`/api/books/${b.id}?`+q({confirm:t}));Live.now(sub);}},"삭제")))});
  const sub=Live.on(["jobs:*","book:*"],async()=>tbl.update(await GETq("/api/books")),{debounce:600});
  const up=h("button",{onclick:async()=>{if(!fileIn.files.length)return toast("파일을 선택하세요",true);const fd=new FormData();for(const f of fileIn.files)fd.append("files",f);fd.append("target_language",langIn.value);fd.append("style",styleSel.value);up.disabled=true;try{const r=await api("POST","/api/books",fd);toast(`${r.created.length}개 작품 등록${r.errors.length?`, 오류 ${r.errors.length}건: `+r.errors.map(e=>e.file+": "+e.error).join("; "):""}`,r.errors.length>0);fileIn.value="";Live.now(sub);}finally{up.disabled=false;}}},"업로드");
  $app.replaceChildren(h("h1",{},"책 목록 / 업로드"),
   h("div",{class:"card"},h("h3",{},"새 작품 등록 (TXT 1개 = 작품 1개, ZIP 1개 = 여러 권으로 된 작품 1개)"),h("div",{class:"row"},fileIn,langIn,dl,styleSel,up),langInfo,
    h("p",{class:"small muted"},"원문 언어는 자동 감지됩니다. 업로드 때는 목표 언어만 지정합니다. 원문과 같은 언어를 고르면 번역 없이 원문을 사용합니다.")),
   h("div",{class:"card"},tbl.table));
  tbl.update(books,{initial:true});}

// -------------------------------------------------------------------- jobs
// ----------------------------------------------------------------- workers (TASK-067)
/* 워커 화면: 연결된 워커 카드(상태·장치·모델·접속 IP·연결 방식·연결 경과·재연결·마지막 끊김·하트비트·지금 하는 작업)
   + 원격 TTS 대기열. Read-only; refreshed from the live feed (scope "workers": worker_status / tts_tasks changes,
   TASK-068) and every 30 s for the elapsed times (hidden tab → skipped). Elapsed times are the server's
   `*_s` numbers (no browser-clock dependency) shown as "12분째" / "30초 전". Gone workers stay greyed out 24 h. */
function elapsedKo(s){if(s===null||s===undefined)return "-";s=Math.max(0,Math.round(s));if(s<60)return `${s}초`;const m=Math.floor(s/60);if(m<60)return `${m}분`;const hh=Math.floor(m/60),mm=m%60;if(hh<24)return mm?`${hh}시간 ${mm}분`:`${hh}시간`;const d=Math.floor(hh/24),rh=hh%24;return rh?`${d}일 ${rh}시간`:`${d}일`;}
function mbKo(n){return n===null||n===undefined?null:n>=1024?`${(n/1024).toFixed(1)}GB`:`${n}MB`;}
function wkv(k,...v){v=v.flat().filter(x=>x!==null&&x!==undefined&&x!==false&&x!=="");return v.length?h("div",{class:"kv"},h("span",{class:"k"},k),h("span",{class:"v"},...v)):null;}
function wStateBadge(w,th){if(w.state==="online")return badge(L("worker_state","online"),"ok");
  if(w.state==="late")return badge(`${L("worker_state","late")} (${elapsedKo(w.heartbeat_s)} 전 신호)`,"warn");
  return badge(`${L("worker_state","gone")} – ${L("worker_gone",w.gone_reason)}`,"gone");}
function wLink(x){return x.book_id?h("a",{href:`#/book/${x.book_id}`},x.book_title||x.book_id):"-";}
function wTaskRows(tasks){return h("div",{class:"wtasks"},...tasks.map(t=>h("div",{class:"wtask"},
  h("div",{},wLink(t),h("span",{class:"muted"},` · ${t.target_language||t.language||"-"}`)),
  h("div",{},`${t.stage||""} ${L("tts_task_kind",t.kind)} · ${t.tasks}건`,t.urgent?badge(`급함 ${t.urgent}`,"warn"):null),
  h("div",{class:"small muted"},`받은 지 ${elapsedKo(t.claimed_s)}째 · lease `,t.lease_left_s===null?"-":t.lease_left_s>0?`${elapsedKo(t.lease_left_s)} 남음`:badge("만료 – 곧 다른 워커로","warn"),
    " · ",t.attempts_max>1?badge(`${t.attempts_max}번째 시도`,"warn"):`${t.attempts_max||1}번째 시도`))));}
function wJobRows(jobs){return h("div",{class:"wtasks"},...jobs.map(j=>h("div",{class:"wtask"},
  h("div",{},wLink(j),h("span",{class:"muted"},` · ${j.target_language||"-"}`)),
  h("div",{},`${j.stage} ${STAGES[j.stage]||""} `,stateBadge(j.state),j.total_units?` ${j.completed_units||0}/${j.total_units}`:""),
  j.stage_s===null?null:h("div",{class:"small muted"},`단계 ${elapsedKo(j.stage_s)}째`))));}
/* 하드웨어·성능 (TASK-070): hw = 고정 정보(hello), hw_live = 변하는 값(heartbeat), speed = 서버가 tts_tasks 로 잰 속도.
   메모리 라벨은 줄이지 않음. 컨테이너 안에서 보이는 '전체'는 Docker VM 크기일 수 있어 표시. 알 수 없는 항목은 줄째 숨김. */
function mhzKo(n){return n?(n>=1000?`${(n/1000).toFixed(2).replace(/\.?0+$/,"")}GHz`:`${n}MHz`):null;}
function secKo(ms){return ms==null?null:ms<60000?`${(ms/1000).toFixed(1)}초`:elapsedKo(ms/1000);}
function hwSection(w){const hw=w.hw||{},lv=w.hw_live||{},sp=w.speed,remote=w.kind==="remote";
  if(!w.hw&&!w.hw_live&&!sp&&w.rtf==null)return null;
  const cpu=hw.cpu||{},os=hw.os||{},ram=hw.ram||{},g=hw.gpu||{},vm=!!os.vm_memory;
  const inCt=!!os.container;
  const cpuLine=[cpu.cores!=null?`물리 코어 ${cpu.cores}개`:null,cpu.threads!=null?`논리 스레드 ${cpu.threads}개`:null,
    cpu.base_mhz?`기본 ${mhzKo(cpu.base_mhz)}`:null,cpu.max_mhz&&cpu.max_mhz!==cpu.base_mhz?`최대 ${mhzKo(cpu.max_mhz)}`:null,lv.cpu_mhz?`지금 ${mhzKo(lv.cpu_mhz)}`:null].filter(Boolean).join(" · ");
  const thr=remote&&cpu.use_threads!=null?`${cpu.use_threads}개 (CPU_THREADS=${cpu.use_threads_set?cpu.use_threads_set:"0 → 쓸 수 있는 코어 전부"})`:null;
  const use=lv.cpu_pct!=null?[`${lv.cpu_pct}%`,h("span",{class:"muted"},` (${lv.cpu_scope==="system"?"시스템 전체":"이 컨테이너"}${lv.cpu_avail!=null&&lv.cpu_busy!=null?` · CPU ${lv.cpu_avail}개 중 ${lv.cpu_busy}개 분량 사용`:""})`)]:null;
  const load=lv.load?`${lv.load.join(" / ")}${vm?" (Docker VM 전체)":inCt?" (호스트 전체)":""}`:null;
  const env=[os.kind?L("hw_env",os.kind):null,os.distro,os.arch].filter(Boolean).join(" · ");
  const avail=lv.avail_mb??w.avail_mb,total=lv.total_mb??hw.mem?.total_mb??w.total_mb,limit=lv.limit_mb??hw.mem?.limit_mb;
  const ramParts=ram.source?[ram.type,ram.speed_mts?`${ram.speed_mts} MT/s`:null,ram.configured_mts&&ram.configured_mts!==ram.speed_mts?`실제 동작 ${ram.configured_mts} MT/s`:null,ram.modules?`모듈 ${ram.modules}개`:null,ram.total_mb?`PC 실제 전체 ${mbKo(ram.total_mb)}`:null].filter(Boolean).join(" · "):null;
  const ramV=ramParts?[ramParts," ",badge(L("hw_ram_source",ram.source))]:null;
  const live=lv.gpu||[];
  const nv=(g.nvidia||[]).map(x=>{const l=live.find(y=>y.index===x.index)||{};const free=remote&&w.gpu_free_mb!=null&&w.gpu===x.name?w.gpu_free_mb:(l.total_mb!=null&&l.used_mb!=null?l.total_mb-l.used_mb:null);
    return h("div",{},h("b",{},x.name||`GPU ${x.index}`),` · VRAM 전체 ${mbKo(x.total_mb)??"?"}`,free!=null?` · 여유 ${mbKo(free)}`:"",x.capability?` · compute ${x.capability}`:"",x.bf16!=null?` · bf16 ${x.bf16?"지원":"미지원"}`:"",l.util_pct!=null?` · 사용률 ${l.util_pct}%`:"",l.temp_c!=null?` · ${l.temp_c}°C`:"");});
  const gpuV=w.hw?[...(nv.length?nv:[h("div",{},"NVIDIA GPU 없음",h("span",{class:"muted"},remote?" – CPU로 합성":""))]),
    (g.cuda||g.driver)?h("div",{class:"small muted"},[g.cuda?`CUDA ${g.cuda} (torch)`:null,g.driver?`드라이버 ${g.driver}`:null].filter(Boolean).join(" · ")):null]
    :w.gpu?[w.gpu,w.gpu_total_mb!=null?` · 전체 ${mbKo(w.gpu_total_mb)}`:"",w.gpu_free_mb!=null?` · 여유 ${mbKo(w.gpu_free_mb)}`:"",w.gpu_used_mb!=null?` · 사용 ${mbKo(w.gpu_used_mb)}`:""]:null;
  const rtfV=w.rtf!=null||sp?.rtf_recent!=null?[w.rtf!=null?`${w.rtf} (지금 모델·장치 실측)`:null,sp?.rtf_recent!=null?h("span",{class:"muted"},`${w.rtf!=null?" · ":""}최근 ${sp.recent_tasks}작업 ${sp.rtf_recent}`):null,
    h("div",{class:"small muted"},"RTF = 음성 1초를 만드는 데 걸린 초 (낮을수록 빠름, 1보다 작으면 실시간보다 빠름)")]:null;
  const perS=sp&&sp.ms_per_sentence!=null?[`${secKo(sp.ms_per_sentence)}`,h("span",{class:"muted"},` (최근 ${sp.recent_sentences}문장 평균${sp.audio_s_per_sentence!=null?`, 문장당 음성 약 ${sp.audio_s_per_sentence}초`:""})`)]:null;
  const perH=sp?[`지난 1시간 실제 ${sp.last_hour_sentences}문장 · 음성 ${elapsedKo(sp.last_hour_audio_s)}`,sp.sentences_per_h!=null?h("div",{class:"small muted"},`쉬지 않고 돌리면 시간당 약 ${sp.sentences_per_h}문장 · 음성 ${sp.audio_min_per_h}분 (최근 평균 기준)`):null]:null;
  return h("div",{class:"whw"},h("div",{class:"small muted whw-t"},"하드웨어·성능"),h("div",{class:"kvs"},
    wkv("CPU",cpu.model?h("div",{},cpu.model):null,cpuLine?h("div",{class:"small"},cpuLine):null),
    wkv("워커 CPU 스레드",thr),
    wkv("CPU 사용률",use),
    wkv("부하 평균 (1·5·15분)",load),
    wkv("실행 환경",env||null,os.kernel?h("div",{class:"small muted mono"},`커널 ${os.kernel}`):null),
    wkv("가용 메모리",avail!=null?[mbKo(avail),h("div",{class:"small muted"},"지금 더 쓸 수 있는 메모리 (컨테이너 상한과 남은 메모리 중 작은 값)")]:null),
    wkv("전체 메모리",total!=null?[mbKo(total),vm?h("div",{class:"small warnc"},"Docker/WSL2 가상 머신 크기 – PC 전체 아님"):inCt?h("div",{class:"small muted"},"컨테이너가 보는 호스트 전체"):null]:null),
    wkv("컨테이너 메모리 상한",limit!=null?[mbKo(limit),lv.used_mb!=null?h("span",{class:"muted"},` (지금 사용 ${mbKo(lv.used_mb)})`):null]:inCt?`제한 없음${remote?" (WORKER_MEM_LIMIT=0)":""}`:null),
    wkv("워커 사용 메모리 (RSS)",w.rss_mb!=null?mbKo(w.rss_mb):null),
    wkv("메모리 종류·속도",ramV),
    wkv("GPU",gpuV),
    remote?wkv("속도 (RTF)",rtfV):null,
    remote?wkv("문장당 처리 시간",perS):null,
    remote?wkv("시간당 처리",perH):null));}
/* 클라우드 TTS (Alibaba, TASK-072): 오늘 쓴 글자·목소리·추정 비용, 한도까지 남은 양, 최근 오류 코드. */
function cloudSection(w){const c=w.cloud;if(!c)return null;const t=c.today||{},m=c.month||{},r=c.remaining||{},l=c.limits||{},e=c.last_error;
  const lim=(v,cap,unit)=>cap?`${v.toLocaleString()} / ${cap.toLocaleString()}${unit}`:`${v.toLocaleString()}${unit} (한도 없음)`;
  return h("div",{class:"whw"},h("div",{class:"small muted"},"클라우드 사용량 (UTC 기준 · 비용은 .env 단가로 계산한 추정치)"),h("div",{class:"kvs"},
    wkv("모드",L("alibaba_mode",c.mode),c.concurrency?h("span",{class:"muted"},` · 동시 요청 ${c.concurrency}`):null,c.s6?h("span",{class:"muted"},` · S6 ${L("alibaba_s6",c.s6)}`):null),
    wkv("모델",h("span",{class:"mono"},`합성 ${c.tts_model||"-"} · 등록 ${c.clone_model||"-"}`)),
    wkv("오늘 합성 글자",lim(t.chars||0,l.daily_chars,"자"),r.chars!=null?h("span",{class:"muted"},` · 남은 ${r.chars.toLocaleString()}자`):null),
    wkv("오늘 목소리 등록",lim(t.clones||0,l.daily_voices,"개"),r.voices!=null?h("span",{class:"muted"},` · 남은 ${r.voices}개`):null),
    wkv("등록 응답 usage",w.cloud.enroll_usage?h("span",{class:"mono warnc"},JSON.stringify(w.cloud.enroll_usage)+" (과금 흔적일 수 있음 – 콘솔 확인)"):null),
    wkv("추정 비용",`오늘 $${(t.cost_usd||0).toFixed(2)} · 이번 달 $${(m.cost_usd||0).toFixed(2)}`,l.monthly_cost_usd?h("span",{class:"muted"},` / 월 한도 $${l.monthly_cost_usd.toFixed(2)} (남은 $${(r.cost_usd||0).toFixed(2)})`):null),
    wkv("API 키",c.key_configured?"설정됨":h("span",{class:"bad"},"없음 (ALIBABA_API_KEY)")),
    wkv("쉬는 이유",c.pause_code?h("span",{class:"warnc"},`${c.pause_code}${w.waiting_reason?` – ${w.waiting_reason}`:""}`):null),
    wkv("최근 오류",e?[h("span",{class:"mono"},`${e.code}${e.status?` (HTTP ${e.status})`:""}`),` ${fmtTime(e.at)}`,e.message?h("div",{class:"small muted"},e.message):null]:null)));}
function llmSection(w){const l=w.llm;if(!l)return null;const c=l.current,dy=l.day||{};
  return h("div",{class:"whw"},h("div",{class:"small muted"},"텍스트 AI 워커 (진행률은 HTTP 요청 하나라 계산할 수 없어 상태로 표시)"),h("div",{class:"kvs"},
    wkv("업체",L("text_provider",l.provider)),wkv("모델",l.models.length?h("span",{class:"mono"},l.models.join(", ")):null),
    wkv("처리하는 작업",l.purposes.map(p=>L("purpose",p)).join(", ")),wkv("API 키",l.key_configured?"설정됨":h("span",{class:"bad"},"없음")),
    wkv("지금",c?`${c.stage||""} ${L("purpose",c.purpose)} · 요청 보냄 · 응답 대기 ${elapsedKo(c.since_s||0)}째`:"대기 중(다음 호출 기다림)",c&&c.unit_id?h("div",{class:"small mono"},c.unit_id):null),
    wkv("이 프로세스",`완료 ${l.counts.done||0} · 실패 ${l.counts.failed||0}${l.counts.discarded?` · 늦어서 버린 결과 ${l.counts.discarded}`:""}`),
    wkv("최근 24시간",`요청 ${dy.requests} · 성공 ${dy.ok} · 실패 ${dy.failed} · 토큰(실측) ${dy.tokens.toLocaleString()}${dy.unknown_usage?` · 사용량 확인 불가 ${dy.unknown_usage}건`:""}${dy.avg_latency_ms!=null?` · 평균 ${(dy.avg_latency_ms/1000).toFixed(1)}초`:""}`),
    wkv("혼잡(503)",(l.overload||[]).length?h("div",{class:"ovl"},...l.overload.map(o=>h("div",{class:"small warnc","data-overload":o.model},overloadText(o)))):h("span",{class:"muted"},"없음 – 정상 속도")),
    wkv("최근 오류",l.recent_errors.length?l.recent_errors.map(e=>h("div",{class:"small"},`${fmtTime(e.at)} ${L("purpose",e.purpose)} `,h("span",{class:"mono"},`${e.status}${e.code?` ${e.code}`:""}`))):null)));}
/* TASK-080: congestion of one model – consecutive overloads, time to the next try, the allowed rate now */
function overloadText(o){return `${o.model} · 연속 과부하 ${o.streak}번`+(o.since_s>=60?` · ${durKo(o.since_s)}째`:"")+(o.streak?(o.next_in_s>0?` · 다음 시도까지 ${durKo(o.next_in_s)}`:" · 다시 보내는 중")+` · ${o.retry_s||5}초 간격으로 계속 재시도(횟수 제한 없음)`:"")+(o.cool_left_s>0?` · 예비 모델 사용 중(${durKo(o.cool_left_s)} 남음)`:"")+(o.total?` · 누적 ${o.total}번`:"");}
async function usagePanel(){const box=h("div",{class:"card",id:"usage-panel"});let period="today",group="provider";
  const num=v=>v==null?"-":Number(v).toLocaleString();
  const draw=async()=>{let d;try{d=await GETq("/api/usage?"+q({period,group}));}catch(e){return;}
   const tx=d.text,tt=d.tts;
   box.replaceChildren(h("h2",{},"사용량"),h("div",{class:"row"},sel(Object.entries(LABELS.usage_period),period,{onchange:e=>{period=e.target.value;draw();}}),sel(Object.entries(LABELS.usage_group),group,{onchange:e=>{group=e.target.value;draw();}})),
    h("h3",{},"텍스트 AI"),tx.length?h("div",{class:"tscroll"},h("table",{class:"small"},h("tr",{},...["구분","요청","성공","실패","과부하(503)","형식 오류","같은 단위 재요청","입력 토큰","출력 토큰","전체 토큰","캐시 토큰","실측/추정/확인 불가","추정 토큰","평균 응답","추정 비용"].map(x=>h("th",{},x))),
     ...tx.map(r=>h("tr",{},h("td",{class:"mono"},r.key),h("td",{},num(r.requests)),h("td",{},num(r.ok)),h("td",{},num(r.failed)),h("td",{},num(r.overloaded)),h("td",{},num(r.format_errors)),h("td",{},num(r.resends)),h("td",{},num(r.prompt_tokens)),h("td",{},num(r.completion_tokens)),h("td",{},num(r.total_tokens)),h("td",{},num(r.cached_tokens)),
      h("td",{},`${r.usage_actual}/${r.usage_estimated}/${r.usage_unknown}`),h("td",{},num(r.estimated_tokens)),h("td",{},r.avg_latency_ms!=null?`${(r.avg_latency_ms/1000).toFixed(1)}초`:"-"),
      h("td",{},r.providers.includes("cloudflare")?`neurons ${num(r.neurons_est)} · 무료 초과 시 $${r.usd_est.toFixed(4)}`:r.providers.includes("groq")?"무료 등급 기준 – 계정 확인":r.providers.includes("nvidia")?"무료(체험) 등급 – 앱 기준 추정":"-"))))):h("p",{class:"small muted"},"이 기간에 텍스트 AI 호출이 없습니다"),
    h("h3",{},"과부하(503) – 모델별"),(d.overloads||[]).length?h("div",{id:"usage-overloads"},...d.overloads.map(o=>h("div",{class:"small limrow"},h("b",{},`${L("text_provider",o.provider)} · `),h("span",{class:"mono",style:"overflow-wrap:anywhere"},o.model),` ${num(o.count)}번 · 마지막 ${fmtTime(o.last_at)}`,o.now?h("div",{class:"warnc"},overloadText(o.now)):null))):h("p",{class:"small muted"},"이 기간에 과부하 응답이 없습니다"),
    h("h3",{},"음성(TTS)"),tt.length?h("div",{class:"tscroll"},h("table",{class:"small"},h("tr",{},...["구분","작업","문장","글자","오디오","생성 시간","처리량(오디오/시간)","재시도된 작업","연기 지시 포함"].map(x=>h("th",{},x))),
     ...tt.map(r=>h("tr",{},h("td",{class:"mono"},r.key),h("td",{},num(r.tasks)),h("td",{},num(r.texts)),h("td",{},num(r.chars)),h("td",{},`${num(Math.round(r.audio_s))}초`),h("td",{},`${num(Math.round(r.wall_s))}초`),h("td",{},r.throughput!=null?`${r.throughput}배`:"-"),h("td",{},num(r.attempts_over_1)),h("td",{},num(r.with_instruction)))))):h("p",{class:"small muted"},"이 기간에 끝난 원격·클라우드 TTS 작업이 없습니다 (이 서버 안에서 직접 합성한 것은 S8 화면에 표시)"),
    h("h3",{},"무료 한도·남은 양"),d.limits.length?h("div",{},...d.limits.map(x=>h("div",{class:"small limrow"},h("b",{},`${L("text_provider",x.provider)} · ${x.model} `),badge(L("usage_source",x.source)),
      x.source==="provider_headers"?` 남은 요청 ${num(x.remaining_requests)}/${num(x.limit_requests)} · 남은 토큰 ${num(x.remaining_tokens)}/${num(x.limit_tokens)}${x.blocked_until?" · 대기 중":""}`:
      x.source==="app_estimate"?` 오늘 약 ${num(x.used_neurons_est_today)} neurons / 무료 ${num(x.free_neurons_per_day)}${x.calls_without_estimate?` (추정 불가 ${x.calls_without_estimate}건)`:""}${x.app_budget?` · 앱 예산 ${num(x.app_budget)}`:""}`:
      x.provider==="nvidia"?h("span",{class:"nvlim"},` 최근 24시간 요청 ${num(x.requests_24h)}${x.daily_request_limit?` / 앱 한도 ${num(x.daily_request_limit)}`:""} (무료 약 ${num(x.free_rpd)}/일)${x.overload_rejected_24h?` · 과부하 거절 ${num(x.overload_rejected_24h)}(앱 한도에서 뺌, NVIDIA가 세는지는 모름)`:""} · 최근 1분 ${num(x.requests_last_minute)}${x.rpm_limit?` / RPM ${x.rpm_limit}`:""} (무료 약 ${x.free_rpm}/분) · 토큰 실측 ${num(x.tokens_actual_24h)} · 추정 ${num(x.tokens_estimated_24h)}${x.calls_without_usage_24h?` (usage 없는 호출 ${x.calls_without_usage_24h}건)`:""}`):
      ` 오늘 ${num((x.today||{}).chars)}자 · 이번 달 약 $${((x.month||{}).cost_usd||0).toFixed(2)}`,h("div",{class:"muted"},x.note)))):h("p",{class:"small muted"},"아직 한도 정보가 없습니다(확인 불가)"),
    h("ul",{class:"small muted"},...d.notes.map(n=>h("li",{},n))));};
  draw();Live.on(["workers"],()=>box.isConnected?draw():null,{debounce:3000});return box;}
/* TASK-079: logical on/off per worker – stored in the DB, applies at once (no container restart). Off = stays
   connected, finishes what it holds, takes nothing new; the queue goes to the workers that are on. */
let WREDRAW=null;
function switchBtn(sw){if(!sw)return null;const on=sw.enabled;sw={...sw,name:sw.kind==="llm"&&sw.provider?(sw.name&&!["groq","cloudflare","nvidia"].includes(sw.provider)?sw.name:L("text_provider",sw.provider)):sw.name};
  return h("button",{class:"wswitch "+(on?"on":"off"),"data-switch":sw.key,role:"switch","aria-checked":on?"true":"false",title:on?"누르면 쉬게 합니다(하던 작업은 끝냄)":"누르면 다시 작업을 받습니다",
    onclick:async e=>{e.stopPropagation();const b=e.currentTarget;b.disabled=true;
      try{await POST("/api/workers/toggle",{key:sw.key,enabled:!on});toast(on?`${sw.name||sw.key}: 쉬는 중 – 지금 하던 작업은 끝내고 새 작업은 받지 않습니다`:`${sw.name||sw.key}: 사용 중 – 바로 작업을 받습니다`);}
      catch(err){b.disabled=false;return;}if(WREDRAW)WREDRAW();}},on?"● 사용 중":"○ 쉬는 중");}
function switchesCard(d){const sws=d.switches||[];if(!sws.length)return null;
  const llm=sws.filter(x=>x.kind==="llm"),tts=sws.filter(x=>x.kind!=="llm");
  const row=x=>h("div",{class:"swrow"+(x.enabled?"":" off")},h("span",{class:"grow"},h("b",{},x.kind==="llm"?L("text_provider",x.provider):x.name),
      x.kind==="llm"?h("span",{class:"small muted"},` · ${x.used_for&&x.used_for.length?x.used_for.map(p=>L("purpose",p)).join(", "):"어느 단계 목록에도 없음"}${x.key_configured===false?" · API 키 없음":""}`):
      x.kind==="remote"?h("span",{class:"small muted mono"},` ${x.worker_id}${x.absent?" (지금 연결 안 됨)":""}`):h("span",{class:"small muted"}," · S6/S8"),
      x.enabled?null:h("span",{class:"small warnc"},` · 사용자가 끔`+(x.kind==="llm"?"":` (${L("switch_source",x.source)})`))),switchBtn(x));
  return h("div",{class:"card",id:"worker-switches"},h("h3",{},"워커 사용 켜기/끄기"),
    h("p",{class:"small muted"},"즉시 적용되고 재시작 후에도 유지됩니다(컨테이너 재시작 불필요). 끈 워커는 연결은 유지하고 지금 하던 작업만 끝낸 뒤 새 작업을 받지 않습니다. 대기열은 켜진 다른 워커로 가고, 모두 꺼지면 작업은 '켜진 워커 없음'으로 기다립니다. TTS 워커의 처음 값은 .env WORKERS_DISABLED(화면에서 바꾼 값이 우선), 텍스트 AI 연결은 화면 스위치만 씁니다(처음엔 켜짐)."),
    h("div",{class:"small muted"},"텍스트 AI (업체 단위 – 단계별 업체 목록 순서대로 켜진 첫 업체로 보냄)"),...llm.map(row),
    tts.length?[h("div",{class:"small muted",style:"margin-top:8px"},"음성(TTS)"),...tts.map(row)]:null);}
function workerCard(w){const remote=w.kind==="remote",cloud=w.kind==="cloud";
  const dev=remote?[w.device||"장치 미정",w.device_mode&&w.device_mode!==w.device?`(설정 ${w.device_mode})`:null,w.dtype].filter(Boolean).join(" "):w.device;
  const gpu=w.gpu?[w.gpu,w.gpu_total_mb!=null?`전체 ${mbKo(w.gpu_total_mb)}`:null,w.gpu_free_mb!=null?`여유 ${mbKo(w.gpu_free_mb)}`:null,w.gpu_used_mb!=null?`사용 ${mbKo(w.gpu_used_mb)}`:null].filter(Boolean).join(" · "):null;
  const mem=[w.rss_mb!=null?`RSS ${mbKo(w.rss_mb)}`:null,w.avail_mb!=null?`가용 ${mbKo(w.avail_mb)}`:null,w.total_mb!=null?`전체 ${mbKo(w.total_mb)}`:null,w.cpu_threads?`CPU 스레드 ${w.cpu_threads}`:null].filter(Boolean).join(" · ");
  const conn=w.state==="gone"?`${elapsedKo(w.gone_reason==="disconnected"&&w.disconnected_s!=null?w.disconnected_s:w.heartbeat_s)} 전 끊김`:w.connected_s!=null?`${elapsedKo(w.connected_s)}째`:null;
  const lastCut=remote&&w.disconnected_at?[`${elapsedKo(w.disconnected_s)} 전 · ${L("ws_close",w.disconnect_reason)}`,h("span",{class:"muted"},` (${fmtTime(w.disconnected_at)})`)]:remote&&w.worker_disconnect_at?[`${fmtTime(w.worker_disconnect_at)} · 워커 쪽: ${w.worker_disconnect_reason||"-"}`]:null;
  const ip=w.ip?[h("span",{class:"mono"},w.ip),w.ip_first&&w.ip_first!==w.ip?` (이번 연결 처음 ${w.ip_first})`:null,w.ip_prev&&w.ip_changed_at?h("span",{class:"warnc"},` · ${w.ip_prev}에서 바뀜 ${fmtTime(w.ip_changed_at)}`):null]:remote?"기록 없음 (이 서버 버전 이전 연결)":"이 서버 안 (로컬 워커)";
  const work=[];
  if(w.tasks&&w.tasks.length)work.push(wTaskRows(w.tasks));
  if(w.jobs&&w.jobs.length)work.push(wJobRows(w.jobs));
  if(!work.length)work.push(h("div",{class:"small muted"},w.state==="gone"?(w.tasks_held?`끊기기 전 받은 작업 ${w.tasks_held}건 – ${w.gone_reason==="disconnected"?"다시 연결되면 이어서 진행, ":""}lease가 끝나면 다른 워커가 이어받음`:"–"):w.dispatch?"S6/S8 문장을 원격 워커에게 나눠 주는 중 – 아래 대기열 참고":"지금 하는 작업 없음"));
  return h("div",{class:"card wcard "+w.state,"data-worker":w.id},
    h("div",{class:"row"},h("b",{class:"wname"},w.name),wStateBadge(w),w.user_disabled?badge("사용자가 끔","warn"):null,h("span",{class:"grow"}),h("span",{class:"small muted"},L("worker_kind",w.kind)),w.state!=="gone"?switchBtn(w.switch&&{...w.switch,name:w.name}):null),
    h("div",{class:"kvs"},
      wkv("마지막 신호",w.heartbeat_s===null?"-":`${elapsedKo(w.heartbeat_s)} 전`),
      wkv(remote?"연결":"시작",conn,w.connected_at?h("span",{class:"muted"},` (${fmtTime(w.connected_at)})`):null),
      wkv("연결 방식",remote&&w.transport?L("worker_transport",w.transport):null),
      wkv("재연결",remote&&w.reconnects!=null?`${w.reconnects}회 (이 워커 프로세스 시작 뒤)`:null),
      wkv("마지막 끊김",lastCut),
      wkv("접속 IP",ip),
      wkv("호스트",w.host?h("span",{class:"mono"},w.host):null,w.pid?h("span",{class:"muted"},` pid ${w.pid}`):null),
      wkv("워커 ID",h("span",{class:"mono"},w.worker_id)),
      wkv("장치",dev,w.device_reason?h("div",{class:"small muted"},w.device_reason):null),
      w.hw?null:wkv("GPU",gpu),
      wkv("모델",w.model?h("span",{class:"mono"},w.model):null,w.max_batch>1?` · 한 번에 최대 ${w.max_batch}문장`:null),
      wkv("버전",w.version),
      w.hw?null:wkv("메모리",mem),
      wkv("처리",[w.done_total!=null?`완료 ${w.done_total}건`:null,w.rtf!=null&&!w.hw?`RTF ${w.rtf}`:null,w.restarts?`재시작 ${w.restarts}회`:null].filter(Boolean).join(" · ")),
      wkv("하는 일",w.phase?`${L("worker_phase",w.phase)}${w.phase_s!=null?` · ${elapsedKo(w.phase_s)}째`:""}`:null,w.waiting_reason&&w.phase==="waiting_resource"?h("div",{class:"small warnc"},w.waiting_reason):null)),
    cloud?cloudSection(w):w.kind==="llm"?llmSection(w):hwSection(w),
    h("div",{class:"wwork"},h("div",{class:"small muted"},"지금 하는 작업"),...work));}
function workersView(d){const th=d.thresholds,q=d.queue.tts,sm=d.summary;
  const on=d.workers.filter(w=>w.state!=="gone"),gone=d.workers.filter(w=>w.state==="gone");
  const remoteOn=on.filter(w=>w.kind==="remote"||(w.kind==="cloud"&&w.phase!=="waiting_resource")).length;
  return [
    h("div",{class:"card"},h("div",{class:"row"},badge(`연결됨 ${sm.online}`,"ok"),sm.late?badge(`응답 늦음 ${sm.late}`,"warn"):null,sm.gone?badge(`끊김 ${sm.gone} (24시간)`,"gone"):null,
        badge(`TTS 대기 ${q.queued}${q.urgent?` (급함 ${q.urgent})`:""}`,q.queued&&!remoteOn&&d.tts_backend==="remote"?"bad":""),badge(`작업 중 ${q.running}`),q.failed?badge(`실패 ${q.failed}`,"bad"):null,badge(`24시간 완료 ${q.done_24h}`),
        h("span",{class:"grow"}),h("span",{class:"small muted"},`TTS 방식: ${d.tts_backend==="remote"?"원격 워커(nts-worker)":"이 서버(local)"}${d.alibaba_enabled?` + 클라우드 Alibaba (${d.alibaba_mode})`:""} · 실시간 갱신`)),
      d.tts_backend==="remote"&&!remoteOn?h("p",{class:"bad"},"연결된 원격 TTS 워커가 없습니다 – S6/S8은 워커가 붙을 때까지 기다립니다 (nts-worker/.env 의 서버 주소·WORKER_TOKEN 확인)"):null),
    switchesCard(d),
    TextAI.workerCards(d.text_connections),
    h("h2",{},`워커 ${on.length}대`),
    on.length?h("div",{class:"wgrid"},...on.map(workerCard)):h("p",{class:"bad"},"동작 중인 워커가 없습니다 (docker compose ps 확인)"),
    Object.keys(d.queue.llm||{}).length||d.llm_workers==="on"?h("div",{class:"card"},h("h3",{},"텍스트 AI 호출 대기열"+(d.llm_workers==="on"?"":" (LLM_WORKERS=off)")),
      Object.keys(d.queue.llm||{}).length?h("div",{class:"row"},...Object.entries(d.queue.llm).map(([p,x])=>h("span",{},h("b",{},L("text_provider",p))," ",`대기 ${x.queued} · 처리 중 ${x.running}${x.failed?` · 실패 ${x.failed}`:""}${x.oldest_queued_s!=null?` · 가장 오래 기다린 호출 ${elapsedKo(x.oldest_queued_s)}째`:""}`))):h("p",{class:"small muted"},"대기 중인 호출 없음"),
      d.llm_workers==="on"&&!d.workers.some(w=>w.kind==="llm"&&w.state!=="gone")?h("p",{class:"bad"},"동작 중인 텍스트 AI 워커가 없습니다 – COMPOSE_PROFILES=llm 으로 worker-llm 을 시작하세요(연결마다 스레드 하나)"):null):null,
    h("h2",{},"원격 TTS 대기열"),
    h("div",{class:"card"},
      h("div",{class:"row small"},`대기 ${q.queued}건`,q.urgent?` · 급함 ${q.urgent}건`:"",q.oldest_queued_s!=null?` · 가장 오래 기다린 작업 ${elapsedKo(q.oldest_queued_s)}째`:"",
        ...Object.entries(q.by_kind||{}).map(([k,v])=>h("span",{class:"muted"},` · ${L("tts_task_kind",k)} ${v}`))),
      q.by_book.length?h("div",{class:"wtasks"},...q.by_book.map(r=>h("div",{class:"wtask"},h("div",{},wLink(r),h("span",{class:"muted"},` · ${r.target_language||"-"}`)),
        h("div",{},`${r.stage||""} ${L("tts_task_kind",r.kind)} · 대기 ${r.queued}건`,r.urgent?badge(`급함 ${r.urgent}`,"warn"):null),h("div",{class:"small muted"},`가장 오래 기다린 작업 ${elapsedKo(r.oldest_s)}째`)))):h("p",{class:"small muted"},"대기 중인 TTS 작업이 없습니다"),
      d.orphan_tasks.length?[h("h3",{},"끊긴 워커가 들고 있던 작업 (lease가 끝나면 대기열로 돌아감)"),wTaskRows(d.orphan_tasks)]:null),
    h("h3",{},"최근 완료·실패"),
    h("div",{class:"card"},q.recent.length?h("table",{class:"small wq"},h("tr",{},h("th",{},"언제"),h("th",{},"결과"),h("th",{},"책"),h("th",{},"단계·종류"),h("th",{},"워커"),h("th",{},"시도"),h("th",{},"오류 코드")),
      ...q.recent.map(r=>h("tr",{},h("td",{},`${elapsedKo(r.at_s)} 전`),h("td",{},badge(L("tts_task_state",r.state),r.state==="done"?"ok":"bad")),h("td",{},wLink(r)),h("td",{},`${r.stage||""} ${L("tts_task_kind",r.kind)}`),
        h("td",{class:"mono"},r.worker_id||"-"),h("td",{},String(r.attempts||0)),h("td",{class:"mono"},r.error_code||"")))):h("p",{class:"small muted"},"아직 완료된 원격 TTS 작업이 없습니다")),
    Object.keys(d.queue.jobs||{}).length?h("div",{class:"card"},h("h3",{},"책 작업 (이 서버의 텍스트·TTS 워커가 처리)"),h("div",{class:"row"},...Object.entries(d.queue.jobs).map(([k,v])=>h("span",{},stateBadge(k)," ",v))),h("div",{class:"small"},h("a",{href:"#/jobs"},"작업 현황에서 자세히 →"))):null,
    gone.length?[h("h2",{},`끊긴 워커 ${gone.length}대 (최근 ${th.keep_gone_h}시간)`),h("div",{class:"wgrid"},...gone.map(workerCard))]:null,
    h("details",{class:"card small"},h("summary",{},"도움말 – 상태 기준과 접속 IP"),
      h("p",{},`원격 워커: 신호(heartbeat)를 약 ${th.remote_heartbeat_s}초마다 보냅니다. ${th.remote_late_s}초 넘게 없으면 '응답 늦음', ${th.remote_gone_s}초(REMOTE_WORKER_TIMEOUT_S) 넘게 없거나 정상 종료하면 '끊김'. 이 서버의 워커: ${th.local_late_s}초 넘으면 '응답 늦음', ${th.local_gone_s}초 넘으면 '끊김'.`),
      h("p",{},"접속 IP는 워커가 이 서버에 접속한 주소(TCP)입니다. docker 포트 매핑(userland-proxy)을 거치면 실제 워커 주소 대신 docker 게이트웨이 주소(예: 172.17.0.1)가 보일 수 있습니다.",
        d.trust_forwarded_for?" 지금은 WORKER_TRUST_X_FORWARDED_FOR=true – 프록시가 붙인 X-Forwarded-For 마지막 주소를 씁니다.":" 앞단 리버스 프록시가 있으면 .env 의 WORKER_TRUST_X_FORWARDED_FOR=true 로 X-Forwarded-For 를 쓸 수 있습니다(기본 꺼짐)."),
      h("p",{},"연결 방식: WebSocket(기본)은 연결이 끊기는 즉시 '끊김 – 연결 끊김'으로 바뀌고, 워커가 들고 있던 작업은 lease(REMOTE_TASK_LEASE_S) 동안 그 워커 몫으로 남아 다시 연결되면 이어서 진행합니다. 워커는 끊기면 2초부터 최대 30초 간격(nts-worker/.env RECONNECT_MIN_S·RECONNECT_MAX_S)으로 계속 다시 연결합니다. HTTP 폴링(WORKER_TRANSPORT=http)은 신호가 끊긴 뒤 위 시간 기준으로 '끊김'이 됩니다."),
      h("p",{},"하드웨어·성능: '가용 메모리'는 지금 더 쓸 수 있는 메모리(컨테이너 상한과 남은 메모리 중 작은 값), '전체 메모리'는 이 프로그램이 보는 메모리입니다 – Windows/Mac 의 Docker Desktop 에서는 PC 전체가 아니라 Docker 가상 머신 크기입니다. DDR4/DDR5·속도는 Linux(관리자 권한)나 Windows(Docker 없이 실행)에서만 자동으로 알 수 있어, Docker Desktop 컨테이너처럼 알 수 없으면 그 줄을 표시하지 않습니다(다른 항목도 알 수 없으면 숨김). RTF = 음성 1초를 만드는 데 걸린 초(낮을수록 빠름). 문장당 처리 시간·시간당 처리는 서버가 받은 결과(최근 20작업, 지난 1시간)로 계산합니다."),
      h("p",{},"'연결'은 원격 워커가 마지막으로 접속(hello)한 뒤 지난 시간, 이 서버의 워커는 프로세스가 시작한 뒤 지난 시간입니다. 소설 본문·토큰은 이 화면에 표시되지 않습니다."))];}
async function renderWorkers(){const root=h("div",{class:"workers"});$app.replaceChildren(h("h1",{},"워커"),root,await usagePanel());let busy=false;
  const draw=async first=>{if(busy)return;busy=true;try{WREDRAW=()=>draw(false);const d=await (first?GET:GETq)("/api/workers");if(root.isConnected){const open=root.querySelector("details")?.open;root.replaceChildren(...workersView(d));if(open)root.querySelector("details").open=true;}}catch(e){if(first)root.replaceChildren(h("p",{class:"bad"},"워커 정보를 불러오지 못했습니다"));}finally{busy=false;}};
  await draw(true);Live.on(["workers","jobs:*"],()=>root.isConnected?draw(false):null,{debounce:500});
  const t=setInterval(()=>{if(!root.isConnected){clearInterval(t);return;}if(!document.hidden)draw(false);},30000);}

async function renderJobs(){const chosen=new Set();let sub;
  const act=a=>async()=>{if(!chosen.size)return toast("책을 선택하세요",true);await POST("/api/books/actions",{ids:[...chosen],action:a});Live.now(sub);};
  const tbl=liveTable(["","우선순위","책","범위","단계","상태","진행","마지막 체크포인트","ETA","갱신",""],{key:r=>r.k,render:({b,j,i})=>h("tr",{},h("td",{},i===0?h("input",{type:"checkbox",checked:chosen.has(b.id),onchange:e=>e.target.checked?chosen.add(b.id):chosen.delete(b.id)}):null),
      h("td",{},i===0?prioCtl(b.priority,async()=>{await POST(`/api/books/${b.id}/priority`,{direction:"up"});Live.now(sub);},async()=>{await POST(`/api/books/${b.id}/priority`,{direction:"down"});Live.now(sub);},"우선순위"):null),
      h("td",{},i===0?h("a",{href:`#/book/${b.id}`},b.title):""),h("td",{},j.scope_type==="edition"?`결과 언어 ${j.target_language}`:j.scope_type?"원문 공통(S0~S3)":"-"),
      h("td",{},j.stage?`${j.stage} ${STAGES[j.stage]}`:"-"),h("td",{},jobStatus(j,b.id,{compact:true})),
      h("td",{},progress(j.completed_units,j.total_units)),h("td",{class:"mono"},j.last_completed_unit_id||"-"),h("td",{class:"small"},j.eta_at?fmtTime(j.eta_at):"미정"),h("td",{class:"small"},fmtTime(j.updated_at)),
      h("td",{},j.state==="waiting_tts_language"?h("button",{class:"secondary",onclick:async()=>{await POST(`/api/editions/${j.edition_id}/tts-language/recheck`);Live.now(sub);}},"재확인"):null))});
  $app.replaceChildren(h("h1",{},"작업 현황"),h("div",{class:"card"},h("div",{class:"row"},h("button",{onclick:act("start")},"시작"),h("button",{onclick:act("pause")},"일시정지"),h("button",{onclick:act("resume")},"재개"),h("button",{class:"danger",onclick:act("cancel")},"취소"),h("span",{class:"small muted"},"일시정지/취소는 현재 처리 단위가 끝난 뒤 적용됩니다. 취소는 파일을 지우지 않습니다.")),tbl.table));
  let first=true;
  const draw=async()=>{const [jobs,books]=await Promise.all([(first?GET:GETq)("/api/jobs"),(first?GET:GETq)("/api/books")]);
    // Row data includes the checkbox state so (un)checking never needs a redraw and a redraw keeps it.
    tbl.update(books.flatMap(b=>{const js=jobs.filter(j=>j.book_id===b.id);if(!js.length)js.push({});return js.map((j,i)=>({k:`${b.id}|${j.id||"-"}`,b,j,i}));}),{initial:first});first=false;};
  await draw();sub=Live.on(["jobs:*","book:*"],draw,{debounce:500});}

// -------------------------------------------------------------------- logs
/* Paged log table (TASK-082): newest first, 10 per page through every matching event (/api/logs offset/limit/total).
   New events (change feed "logs:<kind>") reload the current page; the page number stays (last page if it shrank). */
const _logKey=e=>e.event_id||[e.timestamp,e.service,e.event_type,e.error_id,e.job_id,e.stage_id,e.completed_units,e.message].join("|");
function pagedLog(kind,filters,render,headers,id){let off=0;const tbl=liveTable(headers,{key:e=>e._k,render});const pg=pager(o=>{off=o;load(true);},{id});
  const tag=evs=>{const seen=new Map();for(const e of evs){const k=_logKey(e);const n=seen.get(k)||0;seen.set(k,n+1);e._k=n?`${k}#${n}`:k;}return evs;};
  let total=null;
  const load=async(initial)=>{let d=await (initial?GET:GETq)("/api/logs?"+q({...filters,kind,offset:off,limit:PAGE}));
    const c=pageClamp(off,d.total);if(c!==off){off=c;d=await GETq("/api/logs?"+q({...filters,kind,offset:off,limit:PAGE}));}
    total=d.total;tbl.update(tag(d.events),{initial:!!initial});pg.show(off,d.total,"조건에 맞는 기록이 없습니다");return d;};
  return {tbl,pg,load,get total(){return total;},sub:()=>Live.on(["logs:"+kind],()=>load(false),{debounce:1500})};}
async function renderLogs(f){const kinds=[["errors","오류"],["progress","진행"],["app","운영"],["live","실시간"]];f.kind=f.kind||"errors";Live.reset();LiveLogView.stop();
  if(f.kind==="live"){const box=h("div",{class:"card"});$app.replaceChildren(h("h1",{},"로그"),h("div",{class:"tabs"},...kinds.map(([k,l])=>h("a",{href:"javascript:void 0",class:f.kind===k?"active":"",onclick:()=>renderLogs({kind:k})},l))),box);LiveLogView.mount(box);return;}
  const inputs={book_id:h("input",{placeholder:"book_id",value:f.book_id||""}),stage_id:sel(["",...Object.keys(STAGES)],f.stage_id||""),job_id:h("input",{placeholder:"job_id",value:f.job_id||""}),error_id:h("input",{placeholder:"error_id",value:f.error_id||""}),date_from:h("input",{type:"date",value:f.date_from||""}),date_to:h("input",{type:"date",value:f.date_to||""}),q:h("input",{placeholder:"검색어",value:f.q||""})};
  const read=()=>Object.fromEntries(Object.entries(inputs).map(([k,v])=>[k,v.value]));
  const filt=Object.fromEntries(Object.entries(f).filter(([k])=>k!=="kind"));
  const lg=pagedLog(f.kind,filt,e=>h("tr",{},h("td",{class:"small"},fmtTime(e.timestamp)),h("td",{class:"small"},e.service),h("td",{},badge(e.event_type,e.level==="ERROR"?"bad":e.level==="WARNING"?"warn":"")),h("td",{class:"small mono"},[e.book_id,e.edition_id,e.stage_id,e.job_id].filter(Boolean).join(" ")),
      h("td",{class:"small"},e.message||"",e.error_id?h("div",{class:"mono"},e.error_id+(e.error_code?" / "+e.error_code:"")):null,e.traceback?h("details",{},h("summary",{},"traceback"),h("pre",{},e.traceback)):null,
        e.percent!=null||e.completed_units!=null?h("div",{class:"muted"},`${e.completed_units??""}/${e.total_units??""} ${e.unit_type||""} ${e.percent!=null?e.percent+"%":""}`):null)),["시각","서비스","이벤트","책/단계","내용"],"logs-pager");
  const cnt=h("div",{class:"small muted"});
  $app.replaceChildren(h("h1",{},"로그"),h("div",{class:"tabs"},...kinds.map(([k,l])=>h("a",{href:"javascript:void 0",class:f.kind===k?"active":"",onclick:()=>renderLogs({...read(),kind:k})},l))),
   h("div",{class:"card row"},...Object.values(inputs),h("button",{onclick:()=>renderLogs({...read(),kind:f.kind})},"조회"),h("a",{class:"btn secondary",href:"/api/logs/download?"+q({kind:f.kind,book_id:f.book_id,stage_id:f.stage_id,error_id:f.error_id,job_id:f.job_id})},"JSONL 다운로드")),
   h("div",{class:"card"},cnt,lg.tbl.table,lg.pg));
  await lg.load(true);cnt.textContent="최근 순 (새 기록이 생기면 지금 페이지를 자동으로 다시 읽습니다)";lg.sub();}

// ---------------------------------------------------------------- settings
async function renderSettings(){const d=await GET("/api/settings");const p=d.public;
  const checkBtn=(url,label)=>h("button",{onclick:async()=>{const r=await POST(url);modal(h("div",{},h("p",{},r.ok?badge("연결 성공","ok"):badge(L("cred_state",r.state)||r.state,"bad")," ",r.error||""),h("pre",{},JSON.stringify(r,null,2))));renderSettings();}},label);
  const warnBox=h("div",{id:"settings-warnings"});const warns=list=>warnBox.replaceChildren(...(list||[]).map(w=>h("div",{class:"now failed"},h("div",{class:"grow"},h("div",{class:"t"},"설정 확인 필요"),h("div",{class:"m"},w)))));warns(d.warnings);
  // TASK-092: a saved connection / model / route change refreshes the warnings and the workers screen right away
  TextAI.onChange("settings",async()=>{if(!warnBox.isConnected)return;const x=await GETq("/api/settings");warns(x.warnings);if(WREDRAW)WREDRAW();});
  $app.replaceChildren(h("h1",{},"설정"),warnBox,
   TextAI.mount(h("div",{id:"text-ai-conn"})),
   h("div",{class:"card"},h("p",{},d.note),h("p",{class:"small"},"설정 파일: ",p.env_file)),
   ttsSettingsCard(d),
   alibabaCard(d,checkBtn),
   h("div",{class:"card"},h("h3",{},"Qwen3-TTS 호환성 (GPU 워커가 실제 체크포인트를 로드해 확인)"),h("pre",{},JSON.stringify(d.qwen,null,2)||"아직 확인되지 않음"),h("p",{},"FFmpeg: ",d.ffmpeg.available?badge(d.ffmpeg.version||"ok","ok"):badge("없음","bad"))),
   h("div",{class:"card"},h("h3",{},"운영"),h("pre",{},JSON.stringify({web:p.web,web_port:p.web_port,limits:p.limits,log_rotation:p.log_rotation},null,2)),
    h("button",{onclick:async()=>{const r=await POST("/api/admin/backup");toast("백업 생성: "+r.backup);}},"SQLite 온라인 백업 생성")));}

function alibabaCard(d,checkBtn){const a=d.alibaba||{},t=a.today||{},m=a.month||{},l=a.limits||{},pr=a.prices||{},ck=a.check;
  return h("div",{class:"card",id:"alibaba-card"},h("h3",{},"클라우드 TTS – Alibaba Cloud Model Studio (싱가포르)"),
    h("p",{},"ALIBABA_TTS_ENABLED: ",a.enabled?badge("켜짐","ok"):badge("꺼짐 (기존 동작)")," ALIBABA_API_KEY: ",a.key_configured?badge("설정됨 · 지문 "+a.key_fingerprint,"ok"):badge("없음",a.enabled?"bad":"")),
    a.key_missing_notice?h("div",{class:"now failed"},h("div",{class:"grow"},h("div",{class:"t"},"Alibaba API 키가 비어 있음"),h("div",{class:"m"},a.key_missing_notice))):null,
    a.enabled?h("div",{class:"small"},`모드 ${L("alibaba_mode",a.mode)} · S6 ${L("alibaba_s6",a.s6)} · 동시 요청 ${a.concurrency} · 상태 ${L("worker_phase",a.phase)||a.phase||"아직 시작 전"}`,a.waiting_reason?h("div",{class:"warnc"},a.waiting_reason):null):null,
    h("div",{class:"small mono",style:"overflow-wrap:anywhere"},`${a.base_url||""} · ${a.ws_url||""} · 합성 ${a.tts_model||""} · 등록 ${a.clone_model||""} · S6 시스템 목소리 여 ${(a.s6_voices||{}).female||"-"} / 남 ${(a.s6_voices||{}).male||"-"}`),
    h("div",{class:"small"},`오늘(UTC) ${(t.chars||0).toLocaleString()}자${l.daily_chars?` / ${l.daily_chars.toLocaleString()}`:""} · 목소리 등록 ${t.clones||0}개${l.daily_voices?` / ${l.daily_voices}`:""} · 추정 $${(t.cost_usd||0).toFixed(2)} · 이번 달 $${(m.cost_usd||0).toFixed(2)}${l.monthly_cost_usd?` / $${l.monthly_cost_usd.toFixed(2)}`:""}`),
    h("div",{class:"small muted"},`단가(.env, 추정용): 1만 자 $${pr.per_10k_chars_usd} · 목소리 등록 $${pr.voice_clone_usd} · 계정 목소리 ${(a.voices||{}).active||0}개 사용 중`),
    a.enroll_usage?h("div",{class:"small warnc"},`등록 응답 usage: ${JSON.stringify(a.enroll_usage)} – 과금 흔적일 수 있으니 콘솔에서 확인하세요`):null,
    a.last_error?h("div",{class:"small bad"},`최근 오류 ${a.last_error.code} (${fmtTime(a.last_error.at)}) – ${a.last_error.message||""}`):null,
    ck?h("div",{class:"small muted"},`마지막 연결 확인: ${ck.ok?"성공":ck.state} ${fmtTime(ck.checked_at)}`):null,
    checkBtn("/api/settings/check-alibaba","Alibaba 연결·키 확인 (과금 없는 목록 조회)"));}
function ttsSettingsCard(d){const p=d.public,t=p.tts||{},sp=d.tts_speed||[];
  return h("div",{class:"card"},h("h3",{},"본편 TTS(S8) – 메모리·속도"),
    h("div",{class:"small mono",style:"overflow-wrap:anywhere"},`QWEN_TTS_MODEL=${p.models.QWEN_TTS_MODEL||"(미설정)"} · QWEN_DEVICE=${p.qwen_device} · `+Object.entries(t).map(([k,v])=>`${k}=${v}`).join(" · ")),
    h("p",{class:"small"},"CPU(GPU 없음)에서는 ",h("b",{},"Qwen/Qwen3-TTS-12Hz-0.6B-Base")," 권장 – float32 기준 1.7B는 약 7.5GB, 0.6B는 약 3.3GB 메모리가 필요합니다(가중치 크기+1GB 추정). ",
      "S8은 S6 캐릭터 목소리 설계(1.7B 모델)가 만든 기준 음성 WAV와 그 대본으로 목소리를 복제하므로 0.6B Base로 바꿔도 목소리 재승인은 필요 없고, 이미 만든 S8 음성만 새 모델로 다시 합성됩니다. ",
      "TTS_BATCH_SIZE=0(자동)은 CPU에서 한 번에 한 문장(배치 1)입니다."),
    h("h4",{},"실측 속도 (RTF = 합성에 걸린 시간 ÷ 만들어진 음성 길이, 1보다 크면 실시간보다 느림)"),
    sp.length?h("table",{class:"small"},h("tr",{},h("th",{},"모델"),h("th",{},"장치"),h("th",{},"RTF"),h("th",{},"구간 수"),h("th",{},"마지막")),...sp.map(g=>h("tr",{},h("td",{class:"mono"},g.model),h("td",{},g.device),h("td",{},g.rtf!=null?`${g.rtf}배`:"-"),h("td",{},g.segments),h("td",{},fmtTime(g.last_at))))):
      h("p",{class:"small muted"},"아직 실측 값이 없습니다 – S8이 구간을 합성하면 이 서버에서 잰 속도가 표시됩니다(추정치는 표시하지 않음)."));}

// ---------------------------------------------------------- downloads panel
async function downloadsPanel(bookId,stage,editionId){const box=slot("div",{class:"card"});let snap="";
  const draw=async(quiet)=>{let d;try{d=await (quiet?GETq:GET)(`/api/books/${bookId}/stages/${stage}/files?`+q({edition_id:editionId,snapshot_id:snap}));}catch(e){return;}
   box.set({d,snap},()=>{const vsel=sel([["","현재 작업/최신"],...d.versions.map(v=>[v.id,`v${v.version} ${L("snapshot_status",v.status)}${v.model?" · "+v.model:""}`])],snap,{onchange:e=>{snap=e.target.value;draw();}});
   const base=`/api/books/${bookId}/stages/${stage}`;const qp=x=>q({edition_id:editionId,snapshot_id:snap,...x});
   return [h("h3",{},`${stage} ${STAGES[stage]} – 결과/검토 자료 다운로드`),h("div",{class:"row"},"버전: ",vsel,badge(d.label==="draft"?"초안(미확정)":L("snapshot_status",d.label),d.label==="committed"?"ok":"warn"),d.model?h("span",{class:"small mono"},"model: "+d.model):null,
     h("a",{class:"btn",href:`${base}/zip?`+qp({})},"이 단계 전체 ZIP 다운로드")),
    h("details",{},h("summary",{},`파일 ${d.files.length}개 (결과 파일 / 검토 자료 / 사용량 / 로그)`),h("table",{},...d.files.map(f=>h("tr",{},h("td",{},badge(L("file_kind",f.kind))),h("td",{class:"mono"},f.bulk_count!=null?`${f.name} (${f.bulk_count}개 파일 – 전체 ZIP에 포함)`:h("a",{href:`${base}/file?`+qp({name:f.name})},f.name)),h("td",{class:"small"},f.size!=null?`${Math.ceil(f.size/1024)} KB`:""),h("td",{},f.draft?badge("초안","warn"):"")))))];});};
  // File list changes when a snapshot is created/committed (not on every result row).
  draw();Live.on([`snap:${bookId}`],()=>draw(true),{debounce:1500});return box;}

// ---------------------------------------------------------- source viewer
async function openSource(bookId,volumeId,start,end){const d=await GET(`/api/books/${bookId}/text?`+q({volume_id:volumeId,start,end,context:1200}));
  const t=d.text;const a=Math.max(0,start-d.window_start),b=Math.max(a,end-d.window_start);
  const pre=h("pre",{},t.slice(0,a),h("span",{class:"hl"},t.slice(a,b)),t.slice(b));
  const segs=d.segments.filter(s=>s.source_end>start&&s.source_start<end);
  modal(h("div",{},h("h3",{},`원본 본문 확인 – volume ${volumeId} [${start}, ${end})`),h("div",{class:"cols"},h("div",{},h("h3",{},"원본(디코딩)"),pre),h("div",{},h("h3",{},"전처리본"),...segs.map(s=>h("div",{class:"seg"},h("span",{class:"mono small"},s.segment_id)," ",s.preprocessed_text))))));
  setTimeout(()=>{const x=pre.querySelector(".hl");if(x)x.scrollIntoView({block:"center"});},50);}

// ===================================================================== book
/* One live handler per book page: re-reads /api/books/{id} (progress, stepper, job state) when this book's jobs,
   snapshots, review queues or active edition change, and hands it to the tab's hooks (d.onBook). */
async function renderBook(id,tab,sub,extra){const d=await GET(`/api/books/${id}`);const ed=d.editions_detail.find(e=>e.id===d.active_edition_id);
  const tabs=[["overview","개요/진행"],["text","권·화·본문"],["search","본문 검색"],["review","단계별 검토"],["voices","캐릭터/목소리"],["editions","언어판 전환/추가"],["settings","처리 설정"],["usage","토큰·사용량"],["audio","오디오"],["logs","로그"]];
  const body=h("div",{});const banner=slot();banner.set(d.progress,nowBanner);
  $app.replaceChildren(h("h1",{},d.title," ",h("span",{class:"small muted"},`${d.source_language_name} → ${d.target_language_name} · ${L("style",d.style)}`)),
    banner,h("div",{class:"tabs"},...tabs.map(([k,l])=>h("a",{href:`#/book/${id}/${k}`,class:tab===k?"active":""},l))),body);
  const hooks=[];d.onBook=fn=>hooks.push(fn);
  const eds=d.active_edition_id?["s4:","s5:","voices:","s8:","s9:"].map(p=>p+d.active_edition_id):[];
  const bsub=Live.on([`jobs:${id}`,`book:${id}`,`snap:${id}`,`s1:${id}`,`s3:${id}`,...eds],async()=>{const dd=await GETq(`/api/books/${id}`);
    if(dd.active_edition_id!==d.active_edition_id&&location.hash.startsWith(`#/book/${id}`))return route();  // edition switched elsewhere
    banner.set(dd.progress,nowBanner);for(const f of hooks)f(dd);},{debounce:500});
  d.refresh=()=>Live.now(bsub);
  const fn={overview:bookOverview,text:bookText,search:bookSearch,review:bookReview,voices:bookVoices,editions:bookEditions,settings:bookSettings,usage:bookUsage,audio:bookAudio,logs:bookLogs}[tab]||bookOverview;
  await fn(body,d,ed,sub,extra);}


// ------------------------------------------------------------------ reading options (TASK-074)
const RD_TARGET={chapter_title:"각 화 시작의 제목",book_title:"반복되는 책 제목 줄",metadata:"글 정보(작품 정보·작가의 말·게시 정보)"};
function rdMode(t,m){return {all:"모두 읽기",none:"읽지 않기",keep:"지금처럼(블록별 설정 – 기본은 읽지 않음)",first:t==="chapter_title"?"첫 번째만 읽기(각 권의 첫 화 제목만)":"첫 번째만 읽기(책 전체에서 처음 한 번)"}[m]||m;}
function readingCard(d,{compact}={}){const box=h("div",{class:"card reading",id:"reading-card"});let saved=null,cur=null,ov=null,view=null,seq=0;
  const load=async()=>{let r;try{r=await GETq(`/api/books/${d.id}/reading`);}catch(e){return;}saved=r;cur={...r.options};ov=JSON.parse(JSON.stringify(r.overrides));view=r;draw();};
  const dirty=()=>saved&&(JSON.stringify(cur)!==JSON.stringify(saved.options)||JSON.stringify(ov)!==JSON.stringify(saved.overrides));
  const preview=async()=>{const my=++seq;let r;try{r=await POST(`/api/books/${d.id}/reading/preview`,{...cur,overrides:ov});}catch(e){return;}if(my===seq){view=r;draw();}};
  const grpRow=(g,isCand)=>{const on=ov.texts[g.key]!==undefined?ov.texts[g.key]:g.auto;
    const segs=g.segments.slice(0,30);
    return h("div",{class:"rdgrp"},h("label",{class:"row"},h("input",{type:"checkbox",checked:on,"data-key":g.key,onchange:e=>{ov.texts[g.key]=e.target.checked;for(const sg of g.segments)delete ov.segments[sg.segment_id];preview();}}),
       h("span",{class:"rdtext"},`“${g.text}”`),badge(`${g.count}구간 · ${g.chapters}개 화`),h("span",{class:"small muted"},(isCand?"후보 – ":"감지 근거: ")+g.reason)),
      g.count>1?h("details",{class:"small"},h("summary",{},"구간별로 빼기/넣기"),...segs.map(sg=>{const v=ov.segments[sg.segment_id]!==undefined?ov.segments[sg.segment_id]:on;
        return h("label",{class:"row"},h("input",{type:"checkbox",checked:v,onchange:e=>{ov.segments[sg.segment_id]=e.target.checked;preview();}}),h("span",{class:"mono"},sg.segment_id));}),g.count>30?h("div",{class:"muted"},`… 외 ${g.count-30}구간(줄 전체 선택으로 조정)`):null):null);};
  const draw=()=>{if(!view)return;const e=view.edition,det=view.detection;
    const target=t=>{const g=e&&e.groups?e.groups[t]:null;
      return h("fieldset",{class:"rdtarget","data-target":t},h("legend",{},RD_TARGET[t]),
        h("div",{class:"rdmodes"},...view.modes[t].map(m=>h("label",{},h("input",{type:"radio",name:`rd-${t}`,value:m,checked:cur[t]===m,onchange:()=>{cur[t]=m;preview();}})," ",rdMode(t,m),m===view.defaults[t]?h("span",{class:"small muted"}," (기본)"):null))),
        g?h("div",{class:"small"},`해당 구간 ${g.segments}개`+(g.items!==g.segments?` (원문 ${g.items}개)`:"")+` · 읽기 ${g.read} · 제외 ${g.skipped}`+(g.added?` · 새로 읽기 ${g.added}`:""),
          g.need_translation?h("span",{class:"warnc"},` · 번역 필요 ${g.need_translation}(번역 언어판이라 원문 그대로 읽을 수 없어 건너뜀)`):null):h("div",{class:"small muted"},"아직 확정 번역문(S5)이 없어 구간 수를 셀 수 없습니다 – 설정은 S8에서 적용됩니다"),
        g&&g.examples.length?h("div",{class:"small muted rdex"},"예: ",...g.examples.map(x=>h("span",{class:"chip"+(x.read?"":" off")},x.text,x.read?"":" (제외)"))):null,
        t==="book_title"?h("div",{class:"rddet"},det.groups.length?det.groups.map(g=>grpRow(g,false)):h("div",{class:"small muted"},`감지된 반복 책 제목 줄 없음 (책 제목 “${det.title||""}” 기준, 각 화 첫 줄들에서 같은 짧은 줄이 ${det.repeat_need||3}개 화 이상 반복되면 감지)`),
          det.candidates.length?h("details",{class:"small"},h("summary",{},`비슷한 후보 ${det.candidates.length}개 (체크하면 책 제목 줄로 처리)`),...det.candidates.map(g=>grpRow(g,true))):null):null,
        t==="metadata"?h("div",{class:"small muted"},"S3 화면의 블록별 '낭독하기'는 S1 새 버전을 만들어 S2부터 다시 진행합니다. 이 옵션은 S8/S9만 다시 진행합니다(권장)."):null);};
    const imp=e?(e.changes_s8||dirty()?`${dirty()?"저장하면":"반영 대기"}: S8/S9만 다시 진행(S1~S5 그대로, 만든 음성 재사용) · 제외 ${e.skip}구간 · 새로 읽기 ${e.add}구간 · 새로 합성 ${e.synth_new}구간`+(e.need_translation?` · 번역 필요로 건너뜀 ${e.need_translation}`:""):"현재 설정이 S8/S9에 반영되어 있습니다"):"언어판이 아직 없습니다";
    box.replaceChildren(h("h3",{},"제목·글 정보 읽기"),h("p",{class:"small muted"},"다시 처리(S1~S5) 없이 무엇을 읽을지 고릅니다. 기본값은 지금 동작 그대로입니다."),
      ...(compact?[]:["chapter_title","book_title","metadata"].map(target)),
      compact?h("div",{class:"small"},["chapter_title","book_title","metadata"].map(t=>`${RD_TARGET[t].split("(")[0]}: ${rdMode(t,cur[t])}`).join(" · ")," ",h("a",{href:`#/book/${d.id}/overview`},"바꾸기")):null,
      h("div",{class:"row"},h("span",{class:"small rdimpact"+(dirty()?" warnc":"")},imp),compact?null:h("button",{id:"reading-save",disabled:!dirty(),onclick:async()=>{const r=await PUT(`/api/books/${d.id}/reading`,{...cur,overrides:ov});toast(r.requeued?"저장 – S8/S9만 다시 진행합니다":"저장했습니다");saved=r;cur={...r.options};ov=JSON.parse(JSON.stringify(r.overrides));view=r;draw();if(d.refresh)d.refresh();}},"저장"),
        compact||!dirty()?null:h("button",{class:"secondary",onclick:()=>{cur={...saved.options};ov=JSON.parse(JSON.stringify(saved.overrides));view=saved;draw();}},"되돌리기")));};
  box.reload=()=>{if(!dirty())load();};load();return box;}
async function bookOverview(body,d){const rdCard=readingCard(d);const stepS=slot(),ctl=jobControls(d.id,d.current,d.refresh),shaS=slot("div",{class:"small muted"}),edS=slot();
  const tbl=liveTable(["단계","상태","내가 할 일","확정본","작업 중","작업 상태","진행","ETA",""],{key:r=>r.s.stage,render:({s,ps})=>h("tr",{},h("td",{},`${s.stage} ${s.name}`,s.stage==="S4"?h("div",{class:"small muted"},"── 결과 언어 작업 ──"):null),
     h("td",{},(v=>h("span",{class:"step "+v.cls,style:"display:inline-block;padding:1px 6px;min-width:0"},`${v.icon} ${v.label}`))(stepView(ps))),h("td",{class:"small"},ps.user_step),h("td",{},s.committed?badge(`v${s.committed.version} ${L("snapshot_status",s.committed.status)}`,s.committed.status==="committed"?"ok":""):"-"),h("td",{},s.draft?badge(`v${s.draft.version} 초안`,"warn"):"-"),
     h("td",{},s.job_state?stateBadge(s.job_state,s.waiting_reason):"",s.wait?waitLine(s.wait):s.activity&&s.job_state==="running"?ttsLine(s.activity,{compact:true,state:s.job_state}):s.detail?h("div",{class:"small muted"},Lreason(s.detail)):null),h("td",{},s.job_state?progress(s.completed_units,s.total_units):""),h("td",{class:"small"},s.eta_at?fmtTime(s.eta_at):""),
     h("td",{},h("a",{href:ps.link},ps.status==="action"?"지금 확인":"검토 열기"),h("button",{class:"secondary small",title:`${s.stage}를 새 버전으로 다시 실행하고 이후 단계를 순서대로 다시 진행`,onclick:()=>rerunDialog(d.id,s.stage,d.refresh)},"↻ 다시 진행")))});
  body.replaceChildren(h("div",{class:"card"},h("h3",{},"단계 진행 (왼쪽부터 차례로 · ◆ 현재 단계 · 주황 = 내가 확인할 단계 · 실행·일시정지 상태는 아래 '작업 실행')"),stepS),h("div",{class:"card"},ctl,shaS),h("div",{class:"card"},tbl.table),h("div",{class:"card"},h("h3",{},"언어판"),edS),rdCard);
  const apply=(dd,initial)=>{stepS.set([dd.progress.stages,dd.progress.rerun_pending],()=>[stepper(dd.progress),rerunNotice(dd.progress)]);ctl.update(dd.current);
    shaS.set([dd.original_sha256,dd.volumes.length],()=>`원본 SHA-256 ${dd.original_sha256.slice(0,16)}… · 권 ${dd.volumes.length}개`);
    tbl.update(dd.stages.map((s,i)=>({s,ps:dd.progress.stages[i]})),{initial});
    edS.set(dd.editions_detail.map(e=>[e.status,e.language_name,e.style,e.translation_completed,e.audiobook_completed,e.job&&e.job.state]),()=>dd.editions_detail.map(e=>h("div",{},badge(e.status==="active"?"활성":"비활성",e.status==="active"?"ok":""),`${e.language_name} · ${L("style",e.style)} · `,e.translation_completed?badge("번역 완료","ok"):"",e.audiobook_completed?badge("MP3 완료","ok"):"",e.job&&e.job.state==="waiting_tts_language"?badge(L("run_state","waiting_tts_language"),"warn"):"")));};
  apply(d,true);d.onBook(dd=>{apply(dd,false);rdCard.reload();});}

async function bookText(body,d){const chs=await GET(`/api/books/${d.id}/chapters`);let off=0,chap=null;const list=h("div",{id:"text-segs"}),pg=pager(o=>{off=o;load(chap);},{id:"text-pager"});
  const load=async(chapter)=>{chap=chapter;let r=await GET(`/api/books/${d.id}/segments?`+q({offset:off,limit:PAGE,chapter_id:chapter}));
    const c=pageClamp(off,r.total);if(c!==off){off=c;r=await GET(`/api/books/${d.id}/segments?`+q({offset:off,limit:PAGE,chapter_id:chapter}));}
    list.replaceChildren(...r.rows.map(s=>h("div",{class:"seg"},h("span",{class:"mono small muted"},s.segment_id+" "),s.annotation?badge(`${Lspeaker(s.annotation.speaker_id)}·${L("kind",s.annotation.kind)}`):null,s.spoken?"":badge("읽지 않음: "+L("non_spoken",s.non_spoken_reason),"warn"),s.preprocessed_text," ",h("a",{href:"javascript:void 0",onclick:()=>openSource(d.id,s.volume_id,s.source_start,s.source_end)},"[본문 확인]"))),pg);
    pg.show(off,r.total,"이 화에는 구간이 없습니다");};
  body.replaceChildren(h("div",{class:"cols"},h("div",{class:"card"},h("h3",{},"권 → 화"),h("ul",{class:"tree"},...chs.map(c=>h("li",{},h("a",{href:"javascript:void 0",onclick:()=>{off=0;load(c.id);}},`${c.volume_ordinal}권 · ${c.ordinal+1}화 ${c.title||(c.virtual?"(가상 화)":"")}`))))),h("div",{class:"card",style:"grid-column:span 2"},list)));
  if(chs.length)load(chs[0].id);else list.textContent="S1 전처리 후 표시됩니다.";}

async function bookSearch(body,d,ed){const inp=h("input",{placeholder:"원문 또는 번역문 검색",style:"min-width:300px"});const layer=sel([["both","원문+번역문"],["source","원문(S1)"],["localized","확정 번역문(S5)"]],"both");const out=h("div",{});
  const edSel=sel(d.editions_detail.map(e=>[e.id,`${e.language_name}${e.status==="active"?" (활성)":""}`]),d.active_edition_id);
  const go=async()=>{const r=await GET(`/api/books/${d.id}/search?`+q({q:inp.value,layer:layer.value,edition_id:edSel.value}));
   out.replaceChildren(h("div",{class:"small muted"},`${r.total}개 위치`),h("table",{},h("tr",{},h("th",{},"층"),h("th",{},"권·화"),h("th",{},"문맥"),h("th",{},"MP3 위치")),
    ...r.results.map(x=>h("tr",{},h("td",{},badge(x.layer==="source"?"원문":"번역")),h("td",{class:"small"},`${x.volume_ordinal}권 · ${x.chapter_ordinal||"?"}화`),
     h("td",{class:"small"},h("div",{class:"muted"},x.context_before||""),h("div",{},x.text.slice(0,x.match_offset),h("span",{class:"hl"},x.match),x.text.slice(x.match_offset+x.match.length)),h("div",{class:"muted"},x.context_after||"")),
     h("td",{},...x.positions.map(p=>p.mapped?h("div",{},`${p.file} · ${p.mmss} `,h("button",{onclick:()=>{location.hash=`#/book/${d.id}/audio/${p.part_id}/${p.start_ms}`;}},"재생 위치로 이동"),h("div",{class:"small muted"},"문장 시작 기준")):h("div",{class:"small muted"},p.reason)))))));};
  inp.addEventListener("keydown",e=>{if(e.key==="Enter")go();});
  body.replaceChildren(h("div",{class:"card row"},inp,layer,edSel,h("button",{onclick:go},"검색")),h("p",{class:"small muted"},"한국어·일본어·중국어 부분 문자열도 검색됩니다. 문장 내부 단어의 정확한 발음 시각은 보장하지 않으며 문장 시작 시각으로 이동합니다."),out);}

// ------------------------------------------------------------- stage review
const anyScope=(sc,...pre)=>sc.includes("*")||sc.some(x=>pre.some(p=>x.startsWith(p)));
async function bookReview(body,d,ed,stage,extra){stage=stage||"S0";const stepS=slot();const ctl=jobControls(d.id,d.current,d.refresh);
  const head=h("div",{class:"card"},h("div",{class:"row"},h("b",{},"진행 단계"),h("span",{class:"small muted legend"},h("i",{class:"lg viewing"}),"보는 중 ",h("i",{class:"lg done"}),"완료 ",h("i",{class:"lg action"}),"내 확인 필요 ",h("i",{class:"lg todo"}),"아직"),h("span",{class:"grow"}),
      h("button",{class:"secondary",onclick:()=>rerunDialog(d.id,stage,()=>route())},`↻ ${stage} 다시 진행`)),
    ctl,stepS);
  const drawStep=dd=>stepS.set([dd.progress.stages,dd.progress.rerun_pending],()=>[stepper(dd.progress,stage,s=>`#/book/${d.id}/review/${s.stage}`),rerunNotice(dd.progress)]);
  drawStep(d);d.onBook(dd=>{drawStep(dd);ctl.update(dd.current);});
  const area=h("div",{});body.replaceChildren(head,area);
  const edId=d.active_edition_id;const isEd=["S4","S5","S6","S7","S8","S9"].includes(stage);
  if(isEd&&!edId){area.append(h("p",{},"활성 언어판이 아직 없습니다 (S3 확정 후 생성)."));return;}
  const fn={S0:revS0,S1:revS1,S2:revS2,S3:revS3,S4:revS4,S5:revS5,S6:revVoices,S7:revVoices,S8:revS8,S9:revS9}[stage];
  if(REVIEW_CARD_STAGES.includes(stage)&&(stage!=="S0"||["pdf","images"].includes(d.upload_kind))){const rc=reviewCard(d,stage,edId);area.append(rc);  // TASK-086: right under the stepper
    if(extra==="check")rc.ready.then(()=>rc.scrollIntoView({block:"start"}));}
  await fn(area,d,edId,stage,extra);area.append(await downloadsPanel(d.id,stage,isEd?edId:undefined));}

/* TASK-088: S0 of a PDF / image-ZIP book – '읽을 순서' card: folders in/out, a folder per volume, sort (name with
   numbers / reverse / modification time / manual ↑↓ or drag), thumbnails, single pages left out, [순서 확정·읽기 시작];
   afterwards the reading progress per page and [순서 다시 정하기] until S0 is confirmed. */
/* The sticky top bar covers whatever is scrolled to the top: --hdr = its height, used as scroll-margin-top. */
(()=>{const set=()=>{const t=document.querySelector("header.top");if(t)document.documentElement.style.setProperty("--hdr",t.offsetHeight+"px");};
  addEventListener("resize",set);addEventListener("load",set);set();})();
const OCR_SORTS=[["natural","이름순(숫자 인식 1, 2, 10)"],["reverse","이름 역순"],["mtime","파일 수정 시각"],["manual","직접 정하기"]];
const OCR_STATUS={listed:["읽기 전",""],low:["인식 신뢰도 낮음","warn"],done:["읽음","ok"],needs_ocr:["OCR 필요","warn"],failed:["읽지 못함","bad"],running:["읽는 중",""]};
function ocrOrderCard(d,onDone){const box=h("div",{class:"card ocr-card",id:"ocr-order"});let s=null,sub,off=0;const refresh=()=>Live.now(sub);
  const post=async(body,msg)=>{s=await POST(`/api/books/${d.id}/ocr/order`,body);if(msg)toast(msg);draw0();};
  const langS=slot("div",{class:"ocr-lang",id:"ocr-lang"}),headS=slot("div"),ctlS=slot("div",{class:"ocr-ctl"}),foldS=slot("div",{class:"ocr-folders"}),gridS=slot("div",{class:"ocr-grid",id:"ocr-grid"}),footS=slot("div",{class:"ocr-foot"});
  const pg=pager(o=>{off=o;draw0();},{id:"ocr-pager"});
  /* TASK-088 step 4: one page under review – picture (low-confidence lines outlined) | recognised lines + text to edit */
  const revS=h("div",{class:"ocr-review",id:"ocr-review",hidden:true});let revPid=null;
  const openReview=async pid=>{revPid=pid;let r;try{r=await GET(`/api/books/${d.id}/ocr/pages/${pid}`);}catch(e){return;}drawReview(r);revS.hidden=false;revS.scrollIntoView({block:"start"});};
  window.ocrReview=openReview;
  const drawReview=r=>{const p=r.page,ed=r.editable,[rw,rh]=r.result_size||[];const low=r.low_conf;
    const boxes=rw&&rh?r.lines.map(l=>h("div",{class:"ocr-box"+(l.conf!=null&&l.conf<low?" low":""),title:l.conf!=null?`신뢰도 ${l.conf}`:"",style:`left:${100*l.left/rw}%;top:${100*l.top/rh}%;width:${100*l.width/rw}%;height:${100*l.height/rh}%`})):[];
    const ta=h("textarea",{id:"ocr-edit",rows:14,disabled:!ed},r.user_text!=null?r.user_text:r.text);
    const lsel=sel((s&&s.languages||[]).map(x=>[x.language,`${x.name} (${x.tess})`]),(s&&s.ocr_lang&&s.ocr_lang.language)||"ko",{id:"ocr-relang","aria-label":"다시 인식할 언어",disabled:!ed});
    const busy=async(btn,fn)=>{btn.disabled=true;const t=btn.textContent;btn.textContent="처리 중…";try{const x=await fn();if(x)drawReview(x);}catch(e){btn.disabled=false;btn.textContent=t;}};
    revS.replaceChildren(
      h("div",{class:"ocr-rev-head"},h("b",{},`쪽 검토 – ${p.ordinal}. ${p.folder?p.folder+"/":""}${p.name}`),
        h("span",{class:"small muted"},` ${p.method==="text_layer"?"글자 층":p.method==="ocr"?`OCR ${p.lang||""}`:""}${p.confidence!=null?` · 신뢰도 ${p.confidence}`:""}`),
        r.user_text!=null?badge("직접 고친 글자","ok"):null,p.error?h("span",{class:"bad small"},` ${p.error}`):null,
        h("span",{class:"ocr-rev-nav"},h("button",{class:"secondary small",disabled:!r.prev,onclick:()=>openReview(r.prev)},"◀ 이전 쪽"),h("button",{class:"secondary small",disabled:!r.next,onclick:()=>openReview(r.next)},"다음 쪽 ▶"),
          h("button",{class:"secondary small",id:"ocr-rev-close",onclick:()=>{revS.hidden=true;revPid=null;}},"닫기"))),
      h("div",{class:"ocr-rev-body"},
        h("div",{class:"ocr-rev-img"},h("img",{src:`/api/books/${d.id}/ocr/pages/${p.page_id}/image?w=1000`,alt:p.name}),...boxes),
        h("div",{class:"ocr-rev-text"},
          r.lines.length?h("details",{open:r.lines.some(l=>l.conf!=null&&l.conf<low)},h("summary",{class:"small"},`인식한 줄 ${r.lines.length}개 (신뢰도 ${low} 미만 강조)`),
            h("div",{class:"ocr-lines"},...r.lines.map(l=>h("div",{class:"ocr-line"+(l.conf!=null&&l.conf<low?" low":"")},h("span",{class:"mono muted"},l.conf!=null?String(Math.round(l.conf)).padStart(3," ")+" ":"  - "),l.text)))):null,
          ta,
          ed?h("div",{class:"row"},h("button",{class:"small",id:"ocr-save",onclick:e=>busy(e.currentTarget,async()=>{const x=await PUT(`/api/books/${d.id}/ocr/pages/${p.page_id}/text`,{text:ta.value});toast("고친 글자를 저장했습니다 – 다시 인식해도 이 글자를 씁니다");return x;})},"글자 저장"),
            r.user_text!=null?h("button",{class:"secondary small",onclick:e=>busy(e.currentTarget,()=>PUT(`/api/books/${d.id}/ocr/pages/${p.page_id}/text`,{text:null}))},"고친 글자 버리기"):null):h("div",{class:"small muted"},"S0가 확정돼 여기서는 고칠 수 없습니다 – S1 전처리 화면에서 고치세요"),
          (r.removed&&r.removed.length)||(r.kept&&r.kept.length)?h("details",{class:"small ocr-removed",open:false},h("summary",{},`이 쪽에서 뺀 줄 ${r.removed.length}개 (머리말·쪽 번호·인식 잡음)`+(r.kept.length?` · 되살린 줄 ${r.kept.length}개`:"")),
            ...r.removed.map(x=>h("div",{class:"ocr-rm-line"},h("span",{class:"muted"},x.why==="noise"?"잡음 ":"머리말·쪽 번호 "),h("span",{class:"mono"},x.text||"(빈 줄)"),
              ed?h("button",{class:"secondary small ocr-keep",onclick:e=>busy(e.currentTarget,()=>POST(`/api/books/${d.id}/ocr/layout/keep`,{page_id:p.page_id,line:x.line,keep:true}))},"되살리기"):null)),
            ...r.kept.map(n=>{const ln=(r.lines||[])[n];return h("div",{class:"ocr-rm-line"},h("span",{class:"muted"},"되살린 줄 "),h("span",{class:"mono"},ln?ln.text:`#${n}`),
              ed?h("button",{class:"secondary small",onclick:e=>busy(e.currentTarget,()=>POST(`/api/books/${d.id}/ocr/layout/keep`,{page_id:p.page_id,line:n,keep:false}))},"다시 빼기"):null);})):null,
          ed&&p.method!=="text_layer"?h("div",{class:"row ocr-reocr"},h("label",{class:"small"},"다시 인식 ",lsel),
            h("button",{class:"secondary small",id:"ocr-reocr",onclick:e=>busy(e.currentTarget,async()=>{const x=await POST(`/api/books/${d.id}/ocr/pages/${p.page_id}/reocr`,{language:lsel.value});toast(`다시 인식했습니다 (신뢰도 ${x.page.confidence})`);return x;})},"이 언어로 다시 인식"),
            h("button",{class:"secondary small",id:"ocr-redetect",onclick:e=>busy(e.currentTarget,async()=>{const x=await POST(`/api/books/${d.id}/ocr/pages/${p.page_id}/reocr`,{redetect:true});toast(x.detected&&x.detected.name?`이 쪽의 언어: ${x.detected.name} – 그 언어로 다시 인식했습니다`:"이 쪽의 언어를 정하지 못했습니다");return x;})},"이 쪽만 언어 다시 판별")):null)));};
  const move=(i,dlt)=>{const ids=s.pages.map(p=>p.page_id);const j=i+dlt;if(j<0||j>=ids.length)return;[ids[i],ids[j]]=[ids[j],ids[i]];post({sort:"manual",order:ids});};
  const moveTo=(from,to)=>{const ids=s.pages.map(p=>p.page_id);const [x]=ids.splice(from,1);ids.splice(to,0,x);post({sort:"manual",order:ids});};
  const draw0=()=>{if(!s)return;const ed=!s.confirmed_at&&s.editable,c=s.counts;
    headS.set([c,s.confirmed_at,s.kind],()=>[h("h3",{},"읽을 순서 정하기 ",h("span",{class:"small muted"},s.kind==="pdf"?"(PDF)":"(이미지 ZIP)")),
      h("div",{class:"small",id:"ocr-counts"},`전체 ${c.pages.toLocaleString()}쪽 · 포함 ${c.included.toLocaleString()}쪽`+(c.text_layer?` · 글자 층이 있는 쪽 ${c.text_layer.toLocaleString()}(OCR 없이 읽음)`:"")+(s.confirmed_at?` · 읽음 ${c.done.toLocaleString()}/${c.included.toLocaleString()}`:"")+(c.failed?` · 읽지 못함 ${c.failed}`:"")+(c.low_conf?` · 인식 신뢰도 낮음 ${c.low_conf}`:"")),
      (s.report.errors||[]).length?h("details",{class:"small"},h("summary",{},`넣지 않은 파일 ${s.report.errors.length}개`),...s.report.errors.map(e=>h("div",{class:"muted"},`${e.name}: ${e.reason}`))):null]);
    langS.set([s.confirmed_at,c.need_ocr,s.lang,s.lang_confirmed_at,s.ocr_lang,s.engine],()=>{if(!s.confirmed_at||!c.need_ocr)return [];
      if(!s.engine)return [h("div",{class:"bad small"},`그림으로 된 ${c.need_ocr}쪽을 읽을 OCR 엔진(Tesseract)이 이 서버에 없습니다 – 이미지를 다시 빌드하세요`)];
      if(s.lang_confirmed_at&&s.ocr_lang)return [h("div",{class:"small",id:"ocr-lang-ok"},"OCR 언어: ",h("b",{},s.ocr_lang.name),` (${s.ocr_lang.bundle})`,s.ocr_lang.manual?badge("직접 고름"):null)];
      if(!s.lang)return [h("div",{class:"small muted",id:"ocr-lang-wait"},"⏳ 본문으로 보이는 쪽 1~3장을 먼저 읽어 언어를 판별하는 중입니다…")];
      const L0=s.lang,pick=sel(s.languages.map(x=>[x.language,`${x.name} (${x.tess})`]),L0.language&&s.languages.some(x=>x.language===L0.language)?L0.language:"ko",{id:"ocr-lang-sel","aria-label":"OCR 언어"});
      return [h("h4",{},"원문 언어 확인"),
        h("div",{id:"ocr-lang-detected"},L0.language?["감지된 언어: ",h("b",{},L0.name),` (표본 ${L0.samples.length}쪽 · 신뢰도 ${L0.confidence}${L0.bundle?` · OCR 묶음 ${L0.bundle}`:""})`]:h("span",{class:"warn"},L0.note||"언어를 정하지 못했습니다 – 직접 고르세요")),
        L0.note&&L0.language?h("div",{class:"small warn"},L0.note):null,
        L0.secondary&&L0.secondary.length?h("div",{class:"small muted"},"다른 표본의 언어: "+L0.secondary.join(", ")):null,
        ...L0.samples.map(x=>h("div",{class:"small ocr-sample"},h("span",{class:"muted"},`${x.folder?x.folder+"/":""}${x.name} → ${x.language} · `),x.excerpt)),
        L0.skipped&&L0.skipped.length?h("div",{class:"small muted"},"건너뛴 쪽: "+L0.skipped.map(x=>`${x.name}(${x.reason})`).join(", ")):null,
        (L0.missing_langs||[]).length?h("div",{class:"small bad"},"받지 못한 언어 데이터: "+L0.missing_langs.join(", ")):null,
        h("div",{class:"row"},h("label",{class:"small"},"읽을 언어 ",pick),
          h("button",{id:"ocr-lang-go",onclick:async e=>{e.currentTarget.disabled=true;try{s=await POST(`/api/books/${d.id}/ocr/language`,{language:pick.value});toast("이 언어로 쪽을 읽기 시작합니다");}catch(err){e.currentTarget.disabled=false;}draw0();}},"이 언어로 읽기 시작"),
          h("button",{class:"secondary small",onclick:async()=>{s=await POST(`/api/books/${d.id}/ocr/language`,{redetect:true});draw0();}},"다시 판별"))];});
    ctlS.set([ed,s.sort,s.folders_as_volumes,s.folders.length],()=>!ed?[]:[h("label",{class:"small"},"정렬 ",sel(OCR_SORTS,s.sort,{id:"ocr-sort",onchange:e=>post({sort:e.target.value})})),
      s.folders.length>1?h("label",{class:"small"},h("input",{type:"checkbox",id:"ocr-fav",checked:s.folders_as_volumes,onchange:e=>post({folders_as_volumes:e.target.checked})})," 폴더마다 권 하나로"):null,
      h("span",{class:"small muted"},s.sort==="manual"?"↑↓ 버튼(또는 넓은 화면에서 끌어 놓기)으로 순서를 바꿉니다":"폴더 안에서 정렬합니다 · ↑↓로 바꾸면 '직접 정하기'가 됩니다")]);
    foldS.set([ed,s.folders],()=>s.folders.length<2?[]:[h("div",{class:"small muted"},"폴더(체크를 끄면 그 폴더의 쪽을 모두 뺍니다)"),...s.folders.map(f=>h("label",{class:"ocr-folder","data-folder":f.folder},h("input",{type:"checkbox",disabled:!ed,checked:f.included>0,onchange:e=>post({folders:{[f.folder]:e.target.checked}})}),` ${f.folder||"(맨 위)"} `,h("span",{class:"muted small"},`${f.included}/${f.pages}쪽`)))]);
    const view=s.pages.slice(off,off+PAGE);
    gridS.set([ed,view,off],()=>view.map((p,k)=>{const i=off+k;const st=OCR_STATUS[p.status==="done"&&p.method==="ocr"&&p.confidence!=null&&p.confidence<60?"low":p.status]||[p.status,""];
      const card=h("div",{class:"ocr-page"+(p.include?"":" off"),"data-page":p.page_id,draggable:ed?"true":"false"},
        h("img",{src:`/api/books/${d.id}/ocr/pages/${p.page_id}/thumb`,loading:"lazy",alt:`${p.folder?p.folder+"/":""}${p.name}`,
          ...(s.confirmed_at&&(p.status==="done"||p.status==="failed")?{class:"ocr-open",title:"눌러서 이 쪽 검토",onclick:()=>openReview(p.page_id)}:{})}),
        s.confirmed_at&&(p.status==="done"||p.status==="failed")?h("button",{type:"button",class:"secondary small ocr-rev-btn",onclick:()=>openReview(p.page_id)},p.user_edited?"검토 (고침)":"검토"):null,
        h("div",{class:"small ocr-name"},h("b",{},`${i+1}. `),p.folder?h("span",{class:"muted"},p.folder+"/"):null,p.name),
        h("div",{class:"small"},p.include?null:badge("뺌","warn"),s.confirmed_at&&p.include?badge(st[0],st[1]):null,p.text_chars>=20&&!s.confirmed_at?badge("글자 층"):null,p.error?h("div",{class:"bad"},p.error):null),
        ed?h("div",{class:"ocr-btns"},h("button",{type:"button",class:"secondary small","aria-label":"앞으로",onclick:()=>move(i,-1)},"↑"),h("button",{type:"button",class:"secondary small","aria-label":"뒤로",onclick:()=>move(i,1)},"↓"),
          h("button",{type:"button",class:"secondary small ocr-ex",onclick:()=>post({include:{[p.page_id]:!p.include}})},p.include?"빼기":"넣기")):null);
      if(ed){card.addEventListener("dragstart",e=>{e.dataTransfer.setData("text/plain",String(i));});card.addEventListener("dragover",e=>e.preventDefault());
        card.addEventListener("drop",e=>{e.preventDefault();const from=parseInt(e.dataTransfer.getData("text/plain"),10);if(!isNaN(from)&&from!==i)moveTo(from,i);});}
      return card;}));
    pg.show(off,s.pages.length,"쪽이 없습니다");
    footS.set([ed,s.confirmed_at,s.editable,c.failed],()=>ed?[h("button",{id:"ocr-confirm",onclick:async e=>{e.currentTarget.disabled=true;try{s=await POST(`/api/books/${d.id}/ocr/confirm`);toast("읽을 순서를 확정했습니다 – 쪽을 읽기 시작합니다");}catch(err){e.currentTarget.disabled=false;}draw0();}},`순서 확정·읽기 시작 (${s.counts.included.toLocaleString()}쪽)`)]:
      [s.confirmed_at?h("span",{class:"small ok"},`✓ 순서 확정 (${new Date(s.confirmed_at).toLocaleString()})`):null,
       c.failed?h("button",{class:"small",id:"ocr-retry",onclick:async()=>{s=await POST(`/api/books/${d.id}/ocr/retry`,{});toast("읽지 못한 쪽을 다시 읽습니다");draw0();}},`읽지 못한 ${c.failed}쪽 다시 읽기`):null,
       s.confirmed_at&&s.editable?h("button",{class:"secondary small",id:"ocr-reopen",onclick:async()=>{if(!confirm("읽을 순서를 다시 정합니다. 이미 읽은 쪽의 결과는 그대로 두고, 권만 다시 만듭니다."))return;s=await POST(`/api/books/${d.id}/ocr/reopen`);draw0();}},"순서 다시 정하기"):null]);
    if(onDone)onDone(s);};
  const draw=async()=>{s=await GETq(`/api/books/${d.id}/ocr`).catch(()=>s);draw0();};
  box.append(headS,langS,revS,ctlS,foldS,gridS,pg,footS);
  box.ready=(async()=>{s=await GET(`/api/books/${d.id}/ocr`);draw0();sub=Live.on([`ocr:${d.id}`,`book:${d.id}`,`jobs:${d.id}`],draw,{debounce:400});})();
  return box;}
async function revS0(area,d){const s=await GET(`/api/books/${d.id}/s0`);
  if(s.ocr){const oc=ocrOrderCard(d);area.append(oc);await oc.ready;if(!s.volumes.length){area.append(h("div",{class:"card small muted",id:"s0-wait-ocr"},"쪽을 모두 읽으면 여기에 권 목록·인코딩·원문 언어 확인이 나옵니다(실시간 갱신 – 새로고침하면 바로 보입니다)."));return;}}let order=s.volumes.map(v=>v.id);const encs={};const lang=h("input",{value:s.source_language||"",placeholder:"원문 언어 (BCP 47)"});
  const tbl=h("table",{});const draw=()=>{tbl.replaceChildren(h("tr",{},h("th",{},"순서"),h("th",{},"파일"),h("th",{},"크기"),h("th",{},"SHA-256"),h("th",{},"인코딩(신뢰도)"),h("th",{},"감지 언어"),h("th",{},"경고")),
   ...order.map((vid,i)=>{const v=s.volumes.find(x=>x.id===vid);const cands=(v.encoding_candidates||[]).filter(c=>c.valid!==false).map(c=>c.encoding);const encSel=sel([...new Set([v.encoding,...cands,"utf-8","cp949","cp932","gb18030","big5","utf-16","cp1252","latin-1"])],encs[vid]||v.encoding,{onchange:e=>encs[vid]=e.target.value});
    return h("tr",{},h("td",{},prioCtl(i+1,()=>{if(i>0){[order[i-1],order[i]]=[order[i],order[i-1]];draw();}},()=>{if(i<order.length-1){[order[i+1],order[i]]=[order[i],order[i+1]];draw();}},"권 순서")),
     h("td",{},v.original_name),h("td",{},`${Math.ceil(v.size/1024)} KB`),h("td",{class:"mono"},v.sha256.slice(0,12)+"…"),h("td",{},encSel,` ${v.encoding_confidence!=null?Math.round(v.encoding_confidence*100)+"%":""}`),
     h("td",{},`${v.detected_language||"?"} (${v.language_confidence!=null?Math.round(v.language_confidence*100)+"%":"-"})`),h("td",{class:"small bad"},(v.decode_warnings||[]).map(w=>Lreason(w.message)).join("; ")));}));};draw();
  const ld=s.language_detail||{};
  area.append(h("div",{class:"card"},h("h3",{},"권 목록·순서 확인 (자연 정렬 결과를 확인/수정한 뒤 확정)"),tbl,
   h("div",{class:"row"},"원문 언어(자동 감지): ",badge(`${s.source_language||"?"} ${s.source_language_confidence!=null?Math.round(s.source_language_confidence*100)+"%":""}`,ld.needs_review?"warn":"ok"),s.source_language_manual?badge("수동 정정됨"):null," 정정: ",lang),
   ld.distribution?h("div",{class:"small muted"},"분포: "+JSON.stringify(ld.distribution)+(ld.mixed_spans&&ld.mixed_spans.length?` · 혼합 언어 구간 ${ld.mixed_spans.length}개`:"")):null,
   s.zip_report?h("details",{},h("summary",{},"ZIP 검사 보고"),h("pre",{},JSON.stringify(s.zip_report,null,2))):null,
   h("p",{},`목표 언어: ${s.target_language}`),
   h("button",{onclick:async()=>{const body={volume_order:order,encodings:encs};if(lang.value&&lang.value!==s.source_language)body.source_language=lang.value;await POST(`/api/books/${d.id}/s0/confirm`,body);toast("S0 확정 – S1 전처리가 시작됩니다");location.hash=`#/book/${d.id}/review/S1`;}},"권 순서·인코딩·원문 언어 확정")));}

/* Incremental loader: first call (or after reset) fetches the full window; later calls pass since=<cursor> and get
   only changed rows + the window's keys. */
function incr(){let cur=null;return {get full(){return cur===null;},get since(){return cur===null?undefined:cur;},set(c){cur=c;},reset(){cur=null;}};}

async function revS1(area,d){let filt={status:"pending"},ed=null,snapId=null,sub,off=0;const inc=incr();const refresh=()=>Live.now(sub);
  const statS=slot("div",{class:"row"}),ctlS=slot("div",{class:"row"}),editS=slot(),pg=pager(o=>{off=o;inc.reset();refresh();},{id:"s1-pager"});
  const post=(u,b,msg)=>async()=>{const x=await POST(u,b);if(msg)toast(typeof msg==="function"?msg(x):msg);refresh();};
  const items=liveTable(["유형","위험","원문 / 제안","사유","상태",""],{key:it=>it.id,render:it=>{const txt=h("input",{value:it.proposed||it.original||"",style:"width:100%"});const u=`/api/books/${d.id}/s1/items/${it.id}`;
   return h("tr",{},h("td",{},L("s1_item_type",it.item_type)),h("td",{},badge(L("risk",it.risk),it.risk==="risky"?"bad":it.risk==="low"?"warn":"")),
    h("td",{},h("div",{class:"mono small"},it.segment_id),h("div",{},"원: ",h("span",{class:"hl"},it.original||"")),it.proposed?h("div",{},"제안: ",it.proposed):null,h("div",{class:"small muted"},it.preprocessed_text||""),ed&&it.item_type!=="protect"?txt:null),
    h("td",{class:"small"},Lreason(it.reason),it.provider?h("div",{class:"muted"},`${L("origin",it.provider)}${it.model?" / "+it.model:""} ${it.confidence!=null?"신뢰도 "+it.confidence:""}`):null),h("td",{},badge(L("item_status",it.status))),
    h("td",{},it.volume_id?h("button",{class:"secondary",onclick:()=>openSource(d.id,it.volume_id,it.source_start,it.source_end)},"본문 확인"):null,
     ed&&["line_join","metadata"].includes(it.item_type)?[h("button",{onclick:post(u,{action:"approve"})},it.item_type==="metadata"?"낭독함":(it.proposed===""?"붙이기로 변경":"띄우기로 변경")),h("button",{class:"secondary",onclick:post(u,{action:"reject"})},it.item_type==="metadata"?"읽지 않음":"지금대로")]:
     ed&&it.status==="pending"?[h("button",{onclick:post(u,{action:"approve"})},it.item_type==="protect"?"보호":"승인"),h("button",{class:"secondary",onclick:post(u,{action:"reject"})},it.item_type==="protect"?"보호 안 함":"거절"),it.item_type!=="protect"&&it.item_type!=="ambiguity"?h("button",{class:"secondary",onclick:async()=>{await POST(u,{action:"edit",final_text:txt.value});refresh();}},"직접수정"):null]:null));}});
  const prot=liveTable([],{key:p=>p.id,render:p=>h("tr",{},h("td",{class:"mono"},p.segment_id),h("td",{},h("span",{class:"hl"},p.text)),h("td",{},badge(L("item_status",p.status),p.status==="protected"?"ok":"")),h("td",{class:"small"},L("origin",p.origin)+" · "+Lreason(p.reason||"")),
     h("td",{},ed?[h("button",{class:"secondary",onclick:post(`/api/books/${d.id}/s1/protected/${p.id}`,{protect:true})},"보호"),h("button",{class:"secondary",onclick:post(`/api/books/${d.id}/s1/protected/${p.id}`,{protect:false})},"해제")]:null))});
  const refilter=()=>{off=0;inc.reset();refresh();};
  const draw=async()=>{const full=inc.full;const r=await (full?GET:GETq)(`/api/books/${d.id}/s1?`+q({...filt,offset:off,limit:PAGE,since:inc.since}));
   if(!full&&(r.editable!==ed||r.snapshot_id!==snapId)){inc.reset();return draw();}  // new version / committed: rows' buttons differ
   const c=pageClamp(off,r.total);if(c!==off){off=c;inc.reset();return draw();}
   ed=r.editable;snapId=r.snapshot_id;inc.set(r.cursor);
   statS.set([r.snapshot&&[r.snapshot.version,r.snapshot.status],r.pending_blocking,r.stats.segments,r.stats.coverage&&r.stats.coverage.ok],()=>[badge(r.snapshot?`v${r.snapshot.version} ${L("snapshot_status",r.snapshot.status)}`:"없음"),`필수 검토 남음: ${r.pending_blocking}`,`구간 ${r.stats.segments??"-"}`,r.stats.coverage?badge(r.stats.coverage.ok?"커버리지 OK":"커버리지 실패",r.stats.coverage.ok?"ok":"bad"):null]);
   ctlS.set([ed,filt],()=>["필터: ",sel([["pending","대기"],["","전체"],["approved","승인"],["rejected","거절"],["edited","수정"],["info","정보"]],filt.status,{onchange:e=>{filt.status=e.target.value;refilter();}}),sel([["","전체 유형"],...Lopts("s1_item_type",Object.keys(LABELS.s1_item_type))],filt.item_type||"",{onchange:e=>{filt.item_type=e.target.value;refilter();}}),
     ed?h("button",{onclick:post(`/api/books/${d.id}/s1/bulk-approve`,undefined,x=>`${x.approved}건 일괄 승인(안전 항목·보호 제안만)`)},"안전 항목 일괄 승인"):null,
     ed?h("button",{onclick:post(`/api/books/${d.id}/s1/commit`,undefined,"S1 확정 – S2 원문 분석 시작")},"S1 전권 확정"):h("button",{class:"secondary",onclick:post(`/api/books/${d.id}/s1/reopen`)},"새 버전으로 수정 시작"),
     h("button",{class:"secondary",onclick:async()=>{if(confirm("현재 초안을 버리고 전처리를 다시 실행할까요? (확정본은 유지)")){await POST(`/api/books/${d.id}/s1/rerun`);refresh();}}},"전처리 재실행")]);
   editS.set(ed,()=>{if(!ed)return [];const segId=h("input",{placeholder:"segment_id"}),protTxt=h("input",{placeholder:"보호할 문자열"}),editTxt=h("input",{placeholder:"구간 전체 새 텍스트",style:"min-width:300px"});
     return h("div",{class:"card"},h("h3",{},"직접 수정 / 보호 범위 지정"),h("div",{class:"row"},segId,editTxt,h("button",{onclick:async()=>{await POST(`/api/books/${d.id}/s1/segments/${segId.value}/edit`,{text:editTxt.value});toast("수정 기록됨");refresh();}},"구간 수정")),
      h("div",{class:"row"},protTxt,h("button",{onclick:async()=>{await POST(`/api/books/${d.id}/s1/protect`,{segment_id:segId.value,text:protTxt.value});toast("보호 지정");refresh();}},"보호 문자열 지정")));});
   if(full){items.clear();prot.clear();items.update(r.items,{initial:true});}else items.update(r.items,{keys:r.keys});
   pg.show(off,r.total,"조건에 맞는 항목이 없습니다");
   prot.update(r.protected_spans,{initial:full});};
  area.append(h("div",{class:"card"},statS,h("div",{class:"small muted"},"줄바꿈 이음·글 정보 항목은 확정을 막지 않는 '정보' 항목입니다 – 상태 필터 '정보'에서 확인·변경하세요."),ctlS,items.table,pg),
    editS,h("div",{class:"card"},h("h3",{},"보호 문자열 (protected_span)"),prot.table));
  await draw();sub=Live.on([`s1:${d.id}`,`snap:${d.id}`],draw,{debounce:400});}

/* Speaker names shown in rows come from the registry: when names/merges change, rows are re-rendered (force). */
const charSig=cs=>JSON.stringify((cs||[]).map(c=>[c.id,c.name,c.merged_into,c.role,c.provisional,c.archived_at]));
/* hidden (archived) registry entries (TASK-078): never deleted – listed here and restorable */
const REASON_HIDDEN={reset:"S2 다시 진행 – 목록 초기화",no_lines:"S2 확정 – 대사 없음"};
function hiddenLink(d,chars,refresh){const hs=(chars||[]).filter(c=>c.archived_at&&!c.merged_into);if(!hs.length)return h("span",{class:"small muted"},"숨긴 항목 없음 · ",h("a",{href:"javascript:void 0",id:"show-archives",title:"초기화 묶음에 보관한 화자 저장 등 숨김 기록",onclick:()=>hiddenDialog(d,refresh)},"보관 기록"));
  return h("a",{href:"javascript:void 0",class:"badge",id:"show-hidden",onclick:()=>hiddenDialog(d,refresh)},`숨긴 항목 ${hs.length}개 보기`);}
/* TASK-089: a reset batch may also hold the speaker saves it cleared – restoring the batch (or one of its entries)
   brings them back (never over a newer save); a batch is listed while it still has hidden entries or saves to bring back. */
async function hiddenDialog(d,refresh){const r=await GET(`/api/books/${d.id}/characters/hidden`);
  const restore=async b=>{const x=await POST(`/api/books/${d.id}/characters/restore`,b);
    toast(`${x.restored}개 복원`+(x.overrides_restored?` · 화자 저장 ${x.overrides_restored}개 되살림`:"")+(x.overrides_skipped?` · 새 저장이 있는 ${x.overrides_skipped}개는 그대로 둠`:""));hideModal();if(refresh)refresh();};
  const byBatch={};r.hidden.forEach(c=>{(byBatch[c.archive_batch||"-"]=byBatch[c.archive_batch||"-"]||[]).push(c);});
  r.batches.forEach(bt=>{if(bt.overrides&&bt.overrides.pending&&!byBatch[bt.id])byBatch[bt.id]=[];});
  const ovLine=bt=>{const o=bt&&bt.overrides;if(!o||!o.count)return null;
    return h("div",{class:"small muted ov-line"},`이 묶음에서 지운 화자 저장 ${o.count}개 (일괄 저장 ${o.bulk}개)`+(o.pending?` · 복원하면 ${o.pending}개를 되살립니다 (같은 대사에 새 저장이 있으면 덮지 않음)`:"")+(o.restored?` · 되살림 ${o.restored}개`:"")+(o.skipped?` · 새 저장이 있어 그대로 둠 ${o.skipped}개`:""));};
  modal(h("div",{},h("h3",{},`숨긴 인물·임시 엔티티 ${r.hidden.length}개`),h("p",{class:"small muted"},"지운 것이 아니라 목록에서 숨긴 것입니다. 이전 S2/S3 버전은 같은 ID를 그대로 보여 줍니다. 새 S2에서 다시 나오면 같은 ID로 자동 복원됩니다."),
   ...Object.entries(byBatch).map(([b,cs])=>{const bt=r.batches.find(x=>x.id===b);const pend=(bt&&bt.overrides&&bt.overrides.pending)||0;
     return h("div",{class:"card"},h("div",{class:"row"},h("b",{},bt?`${REASON_HIDDEN[bt.kind]||bt.kind} · ${(bt.created_at||"").slice(0,16).replace("T"," ")}`:"숨김"),b!=="-"?h("button",{class:"secondary small batch-restore",onclick:()=>restore({batch:b})},`이 묶음 모두 복원 (${cs.length}`+(pend?` · 화자 저장 ${pend}`:"")+")"):null),
     ovLine(bt),
     cs.length?h("table",{class:"hidden-table"},...cs.map(c=>h("tr",{},h("td",{class:"mono"},c.id),h("td",{},c.name,c.provisional?badge("임시(묘사)","warn"):null),h("td",{class:"small muted"},REASON_HIDDEN[c.archive_reason]||c.archive_reason||""),h("td",{},h("button",{class:"secondary small",onclick:()=>restore({ids:[c.id]})},"복원"))))):null,
     bt&&bt.kept&&bt.kept.length?h("details",{class:"small"},h("summary",{},`그때 남긴 항목 ${bt.kept.length}개와 이유`),h("ul",{},...bt.kept.map(k=>h("li",{},`${k.id} ${k.name} – ${(k.labels||[]).join(", ")||"-"}`)))):null);}),
   h("div",{class:"row"},h("button",{class:"secondary",onclick:hideModal},"닫기"))));}

/* Failed analysis/translation chunks (TASK-083): the job waits on chunk_plans.status='failed', and the API now sends
   exactly that (`failed_chunks`). Old responses without it fall back to the snapshot's `chunks_failed` stats. */
const FAILED_TEXT={S2:{what:"분석",retry:"실패한 청크 다시 시도",other:"미상으로 두고 S3에서 지정",
   otherTip:"이 청크의 대사는 화자 '미상'으로 두고 S3 원문 화자 검토에서 직접 고릅니다(추측해서 채우지 않음)",done:x=>`${x.segments}개 구간을 미상으로 두었습니다 – S3에서 화자를 지정하세요`},
  S4:{what:"번역",retry:"실패한 청크 다시 시도",other:"S5에서 직접 번역",otherTip:"이 청크는 원문을 자리표시로 두고 S5 검토에서 직접 번역합니다",done:x=>`${x.chunks}개 청크를 S5 직접 번역으로 넘겼습니다`}};
function failedChunksBlock(stage,fc,refresh,urls){if(!fc||!fc.count)return null;const t=FAILED_TEXT[stage];const id=stage.toLowerCase();
  const run=(url,msg)=>async e=>{e.target.disabled=true;try{const x=await POST(url);toast(msg(x));}finally{refresh();}};
  return h("div",{class:"failbox",id:`${id}-failed`,role:"alert"},
   h("div",{class:"bad"},h("b",{},`⚠ ${t.what} 청크 ${fc.count}개가 검증에 실패해 ${stage}가 멈춰 있습니다.`)," 아래 둘 중 하나를 누르면 이어서 진행합니다."),
   h("div",{class:"row"},h("button",{id:`${id}-retry-failed`,title:"실패한 청크만 텍스트 AI에 다시 요청합니다(끝난 청크는 다시 요청하지 않음)",onclick:run(urls.retry,x=>`${x.retried}개 청크를 다시 시도합니다 – 진행은 작업 줄에서 볼 수 있습니다`)},t.retry),
    h("button",{class:"secondary",id:`${id}-mark-other`,title:t.otherTip,onclick:run(urls.other,t.done)},t.other)),
   fc.items&&fc.items.length?h("details",{class:"small"},h("summary",{},`실패한 청크 ${fc.count}개 보기`+(fc.count>fc.items.length?` (앞 ${fc.items.length}개)`:"")),
    h("ul",{},...fc.items.map(x=>h("li",{},h("span",{class:"mono"},x.unit_id),x.first_seq!=null?` · 구간 ${x.first_seq}~${x.last_seq} (${x.n_segments}개)`:"",x.attempts?` · 시도 ${x.attempts}번`:"",x.error?h("div",{class:"muted"},x.error):null)))):null);}

/* '확인 필요' card (TASK-086): only what still needs the user on this stage screen – counts per kind (press one to
   filter), one paged list (50 a page) with the actions that already exist for each item, live: a handled item leaves
   the list and its count drops. Failed chunks are shown with the TASK-083 box (moved here from the stats card). */
const REVIEW_CARD_STAGES=["S0","S2","S3","S4","S5","S8"];
const RC_UNIT={person:"명",chunk:"개",segment:"개",item:"개",page:"쪽"};
function rcKindLabel(stage,k){return stage==="S5"?(L("s5_item_type",k)||k):(L("review_kind",k)||k);}
function rcClip(t){return h("div",{class:"rc-text"},t||"");}
/* TASK-087: S2/S3 card – sort (confidence high→low default / low→high / book order) and '신뢰도 [0.90] 이상 [N개 저장]':
   preview (count, per speaker, per 0.05 band, first examples, what is left out) → [저장] one batch → '최근 일괄 저장 N개
   [되돌리기]'. The threshold is remembered in this browser (localStorage; without it, only on this page). */
const BULK_KEY="nts.bulk_threshold";
function bulkThr(){try{const v=parseFloat(localStorage.getItem(BULK_KEY));if(isFinite(v)&&v>=0&&v<=1)return v;}catch(e){}return 0.9;}
function bandLabel(b){return b.from>=1?"1.00":`${b.from.toFixed(2)}~${(b.to-0.01).toFixed(2)}`;}
function reviewCard(d,stage,edId){const box=h("div",{class:"card review-card",id:"review-card"});let kind="",off=0,sub,chars=[],csig=null,first=true,reinit=false;
  const bulkOn=stage==="S2"||stage==="S3";let sort="confidence_desc",pv=null,pvMsg="",pvOpen=false,pvSeq=0;
  const refresh=()=>Live.now(sub);
  const headS=slot("div",{class:"rc-head"}),failS=slot(),pg=pager(o=>{off=o;list.clear();reinit=true;refresh();},{id:"rc-pager"});
  const S3url=extra=>`#/book/${d.id}/review/S3/${extra}`;
  const act=(fn,msg)=>async e=>{const b=e.currentTarget;b.disabled=true;try{await fn();if(msg)toast(msg);}catch(err){b.disabled=false;return;}refresh();};
  const srcBtn=it=>it.volume_id&&it.source_start!=null?h("button",{class:"secondary small",onclick:()=>openSource(d.id,it.volume_id,it.source_start,it.source_end)},"본문 확인"):null;
  const nowVal=it=>h("div",{class:"small rc-now"},h("span",{class:"muted"},"지금: "),`${Lspeaker(it.speaker_id,chars)} · ${L("kind",it.seg_kind)}`+(it.emotion?` · ${L("emotion",it.emotion)}${it.delivery?" / "+L("delivery",it.delivery):""}`:""));
  const why=it=>[it.reason?h("div",{class:"small rc-why"},h("span",{class:"muted"},"이유: "),Lreason(it.reason)):null,
    it.candidates&&it.candidates.length?h("div",{class:"small muted"},"후보: "+it.candidates.map(x=>Lspeaker(x,chars)).join(", ")):null,
    it.confidence!=null?h("div",{class:"small muted"},"신뢰도 "+it.confidence):null];
  const head=it=>h("div",{class:"rc-id small"},badge(rcKindLabel(stage,it.kind),"warn"),it.segment_id||it.localized_segment_id?h("span",{class:"mono"},it.segment_id||it.localized_segment_id):null,it.sequence!=null?h("span",{class:"muted"},` #${it.sequence}`):null);
  const segActions=it=>{const sp=speakerSelect(chars,it.speaker_id&&it.speaker_id!=="unknown"?it.speaker_id:"");sp.setAttribute("aria-label","화자");
    const save=h("button",{class:"small rc-save",onclick:act(async()=>{if(!sp.value){toast("화자를 고르세요",true);throw new Error("no speaker");}await POST(`/api/books/${d.id}/s3/annotations/${it.segment_id}`,{speaker_id:sp.value});},"화자를 지정했습니다")},"화자 저장");
    const model=it.speaker_id&&it.speaker_id!=="unknown"?h("button",{class:"secondary small rc-accept",title:"모델이 고른 화자·유형·감정을 그대로 확정합니다",onclick:act(()=>it.item_id?POST(`/api/books/${d.id}/s3/items/${it.item_id}/accept-model`):POST(`/api/books/${d.id}/s3/annotations/${it.segment_id}`,{speaker_id:it.speaker_id,kind:it.seg_kind,emotion:it.emotion,delivery:it.delivery}),"모델값을 확정했습니다")},"모델값 확정"):null;
    return [sp,save,model,srcBtn(it),h("a",{class:"small rc-s3",href:S3url(`seg=${it.segment_id}`),title:"S3 원문 화자 검토에서 이 구간을 문맥과 함께 엽니다(유형·감정까지 고칠 때)"},stage==="S3"?"목록에서 보기 →":"S3에서 처리 →")];};
  const charRow=it=>{const c=it.character;const link=h("a",{class:"small rc-s3",href:S3url(`char=${c.id}`)},"S3 인물 표에서 보기 →");
    if(it.kind==="gender"){const g=c.gender_view||{};const cur=g.gender||c.gender;
      return [h("div",{class:"rc-main"},head(it),h("div",{},h("b",{},c.name),h("span",{class:"mono small muted"},` ${c.id}`)),c.description_ko||c.description?h("div",{class:"small muted"},c.description_ko||c.description):null),
        h("div",{class:"rc-act"},genderCell(d,c,g,refresh),cur&&cur!=="unknown"?h("button",{class:"secondary small rc-gconfirm",title:"추정한 성별을 그대로 확정합니다",onclick:act(()=>PATCH(`/api/books/${d.id}/characters/${c.id}`,{gender:cur}),`${c.name}: 성별 ${L("gender",cur)} 확정`)},`${L("gender",cur)}(으)로 확정`):null,link)];}
    const nm=h("input",{value:c.name,"aria-label":"이름",class:"rc-name"});
    return [h("div",{class:"rc-main"},head(it),h("div",{},h("b",{},c.name),h("span",{class:"mono small muted"},` ${c.id}`),c.entity_type?badge(L("entity_type",c.entity_type)):null),c.description_ko||c.description?h("div",{class:"small muted"},c.description_ko||c.description):null,
        h("div",{class:"small muted"},"이름 없이 등장한 인물(임시 엔티티)입니다. 이름을 고치거나 그대로 확정하면 이후 자동 병합·이름 변경은 제안으로만 바뀝니다.")),
      h("div",{class:"rc-act"},nm,h("button",{class:"small rc-pconfirm",onclick:act(()=>PATCH(`/api/books/${d.id}/characters/${c.id}`,{name:nm.value.trim()||c.name,aliases:c.aliases||[]}),"인물을 확정했습니다")},"이 이름으로 확정"),link)];};
  const render=it=>{let kids;
    if(it.kind==="ocr_failed"||it.kind==="ocr_low_conf")kids=[h("div",{class:"rc-main"},h("div",{class:"rc-id small"},badge(rcKindLabel(stage,it.kind),"warn"),h("span",{},`${it.ordinal}. ${it.folder?it.folder+"/":""}${it.name}`)),
      h("div",{class:"small"},it.kind==="ocr_failed"?h("span",{class:"bad"},it.reason||"읽지 못함"):`인식 신뢰도 ${it.confidence} – 글자를 확인하세요`)),
      h("div",{class:"rc-act"},h("button",{class:"small rc-ocr-open",onclick:()=>{if(window.ocrReview)window.ocrReview(it.page_id);}},"쪽 검토"))];
    else if(it.character)kids=charRow(it);
    else if(it.kind==="character_merge")kids=[h("div",{class:"rc-main"},head(it),h("div",{class:"small"},Lreason(it.reason||""))),
      h("div",{class:"rc-act"},h("button",{class:"small",onclick:act(()=>POST(`/api/books/${d.id}/s3/items/${it.item_id}/merge`,{action:"merge"}),"통합했습니다")},"통합"),h("button",{class:"secondary small",onclick:act(()=>POST(`/api/books/${d.id}/s3/items/${it.item_id}/merge`,{action:"dismiss"}),"별개 인물로 두었습니다")},"별개 인물"))];
    else if(stage==="S5")kids=[h("div",{class:"rc-main"},head(it),rcClip(it.text),nowVal(it),why(it)),
      h("div",{class:"rc-act"},it.acceptable&&rcExtra.editable?h("button",{class:"small rc-accept",onclick:act(()=>POST(`/api/editions/${edId}/s5/items/${it.item_id}/accept`),"승인했습니다")},"그대로 승인"):null,srcBtn(it),
        h("a",{class:"small",href:"javascript:void 0",onclick:()=>{const t=document.getElementById("s5-pager");if(t)t.closest(".card").scrollIntoView({behavior:"smooth"});}},"아래 검토 목록에서 수정 ↓"))];
    else if(stage==="S8")kids=[h("div",{class:"rc-main"},head(it),rcClip(it.text),h("div",{class:"small rc-now"},h("span",{class:"muted"},"화자: "),Lspeaker(it.speaker_id,chars)),why(it),it.audio?audioEl(it.audio.id):null),
      h("div",{class:"rc-act"},it.audio?h("button",{class:"small rc-accept",onclick:act(()=>POST(`/api/editions/${edId}/s8/items/${it.item_id}/accept`),"승인했습니다")},"문제 없음"):null,
        h("button",{class:"secondary small",onclick:act(()=>POST(`/api/editions/${edId}/s8/segments/${it.localized_segment_id}/regenerate`),"재생성을 예약했습니다")},"재생성"))];
    else kids=[h("div",{class:"rc-main"},head(it),rcClip(it.text),nowVal(it),why(it)),h("div",{class:"rc-act"},...segActions(it))];
    return h("div",{class:"rc-row","data-kind":it.kind,...(it.segment_id?{"data-seg":it.segment_id}:{})},...kids);};
  const list=liveList(h("div",{class:"rc-list"}),{key:it=>it.key,render});let rcExtra={};
  const draw=async(sc)=>{sc=sc||["*"];
   if(stage!=="S4"&&(first||anyScope(sc,"chars:"))){const cs=await GETq(`/api/books/${d.id}/characters`).catch(()=>null);if(cs){const sg=charSig(cs);if(sg!==csig&&!first){list.clear();reinit=true;}chars=cs;csig=sg;}}
   const srt=bulkOn?sort:undefined;
   let r=await (first?GET:GETq)(`/api/books/${d.id}/review-items?`+q({stage,kind,offset:off,limit:PAGE,edition_id:edId,sort:srt}));
   if(kind&&!(r.kinds||[]).some(k=>k.kind===kind)){kind="";off=0;r=await GETq(`/api/books/${d.id}/review-items?`+q({stage,offset:0,limit:PAGE,edition_id:edId,sort:srt}));}  // that kind is all handled
   {const c=pageClamp(off,r.total);if(c!==off){off=c;return draw(["*"]);}}
   rcExtra=r;const fc=r.failed_chunks||{count:0};
   box.classList.toggle("empty",!r.total_all);
   headS.set([r.kinds,r.total_all,kind],()=>{if(!r.total_all)return [h("span",{class:"ok rc-none"},"✓ 확인할 항목이 없습니다")];
     const kb=(k,label,n,unit)=>h("button",{type:"button",class:"rc-kind"+(kind===k?" on":" secondary"),"aria-pressed":String(kind===k),"data-kind":k||"all",
       onclick:()=>{kind=kind===k?"":k;off=0;list.clear();reinit=true;refresh();}},label,h("b",{},` ${n.toLocaleString()}${unit||""}`));
     return [h("h3",{},"확인 필요"),h("div",{class:"rc-kinds",role:"group","aria-label":"종류별 개수 – 누르면 그 종류만 봅니다"},kb("","전체",r.total_all,"개"),...r.kinds.map(k=>kb(k.kind,rcKindLabel(stage,k.kind),k.count,RC_UNIT[k.unit])))];});
   failS.set([fc,kind],()=>fc.count&&(!kind||kind==="failed_chunk")?[failedChunksBlock(stage,fc,refresh,stage==="S2"?{retry:`/api/books/${d.id}/s2/retry-failed`,other:`/api/books/${d.id}/s2/mark-unknown`}:{retry:`/api/editions/${edId}/s4/retry-failed`,other:`/api/editions/${edId}/s4/keep-manual`})]:[]);
   if(bulkOn){tools.hidden=!r.total_all;drawRecent();loadPv();}
   list.update(r.items,{initial:first||reinit});first=reinit=false;
   const listed=(r.kinds||[]).some(k=>k.listed&&(!kind||k.kind===kind));
   list.container.hidden=!r.items.length;pg.hidden=!r.total_all||!listed;
   pg.show(off,r.total,"확인할 항목이 없습니다");};
  /* TASK-087 sort + bulk save */
  const sortSel=sel([["confidence_desc","신뢰도 높은 순"],["confidence_asc","신뢰도 낮은 순"],["sequence","구간 순"]],sort,{id:"rc-sort","aria-label":"정렬"});
  sortSel.onchange=()=>{sort=sortSel.value;off=0;list.clear();reinit=true;refresh();};
  const thr=h("input",{type:"number",min:"0",max:"1",step:"0.05",value:bulkThr().toFixed(2),id:"rc-thr",class:"rc-thr","aria-label":"신뢰도 기준값(0~1)"});
  const thrVal=()=>{const v=parseFloat(thr.value);return isFinite(v)&&v>=0&&v<=1?Math.round(v*100)/100:null;};
  const bulkBtn=h("button",{type:"button",class:"small",id:"rc-bulk",disabled:true,onclick:()=>{pvOpen=true;drawBulk();const p=document.getElementById("rc-bulk-preview");if(p)p.scrollIntoView({block:"nearest"});}},"…");
  const pvS=slot("div"),recentS=slot("div");
  const tools=h("div",{class:"rc-tools"},h("label",{class:"small rc-sortlab"},"정렬 ",sortSel),
    h("span",{class:"rc-bulkbar",title:"모델이 제안한 화자가 있는 구간만 저장합니다 – 누르면 먼저 미리 보기를 보여 줍니다"},h("label",{class:"small"},"신뢰도 ",thr," 이상"),bulkBtn));
  const loadPv=async()=>{if(!bulkOn)return;const v=thrVal(),my=++pvSeq;
    const ok=!kind||((rcExtra.bulk&&rcExtra.bulk.kinds)||[]).includes(kind);
    if(v==null||!ok){pv=null;pvMsg=ok?"기준값은 0~1":"이 종류는 일괄 저장 대상이 아닙니다";drawBulk();return;}
    const r=await GETq(`/api/books/${d.id}/review-items/bulk-preview?`+q({stage,kind,threshold:v})).catch(()=>null);
    if(my!==pvSeq)return;pv=r;pvMsg=r?"":"미리 보기를 불러오지 못했습니다";drawBulk();};
  let thrT;thr.addEventListener("input",()=>{clearTimeout(thrT);thrT=setTimeout(()=>{const v=thrVal();if(v!=null){try{localStorage.setItem(BULK_KEY,String(v));}catch(e){}}loadPv();},300);});
  const drawBulk=()=>{const n=pv?pv.count:0;bulkBtn.disabled=!n;bulkBtn.textContent=pv?(n?`${n.toLocaleString()}개 저장`:"저장할 구간 없음"):(pvMsg||"…");
    pvS.set([pvOpen,pv,pvMsg],()=>{if(!pvOpen)return [];
      const close=h("button",{type:"button",class:"secondary small",id:"rc-bulk-cancel",onclick:()=>{pvOpen=false;drawBulk();}},"취소");
      if(!pv||!pv.count)return [h("div",{class:"rc-bulk-preview",id:"rc-bulk-preview"},h("div",{},pvMsg||"저장할 구간이 없습니다"),close)];
      const ex=pv.excluded||{};
      const save=h("button",{type:"button",class:"small",id:"rc-bulk-save",onclick:async e=>{const b=e.currentTarget;b.disabled=true;
        try{const r=await POST(`/api/books/${d.id}/review-items/bulk-save`,{stage,kind,threshold:pv.threshold,token:pv.token});pvOpen=false;toast(`${r.count.toLocaleString()}개를 저장했습니다 – '최근 일괄 저장'에서 묶음째 되돌릴 수 있습니다`);}
        catch(err){b.disabled=false;}loadPv();refresh();}},`${pv.count.toLocaleString()}개 저장`);
      return [h("div",{class:"rc-bulk-preview",id:"rc-bulk-preview",role:"region","aria-label":"일괄 저장 미리 보기"},
        h("div",{class:"rc-pv-title"},h("b",{},`신뢰도 ${pv.threshold.toFixed(2)} 이상 ${pv.count.toLocaleString()}개를 저장합니다`),pv.kind?h("span",{class:"muted"},` (${rcKindLabel(stage,pv.kind)}만)`):null),
        h("div",{class:"small rc-pv-spk"},h("span",{class:"muted"},"화자별: "),pv.by_speaker.map(s=>`${s.name||Lspeaker(s.speaker_id,chars)} ${s.n.toLocaleString()}`).join(" · ")),
        h("div",{class:"small rc-pv-band"},h("span",{class:"muted"},"신뢰도: "),pv.by_band.map(b=>`${bandLabel(b)} ${b.n.toLocaleString()}`).join(" · ")),
        h("div",{class:"small muted"},"저장하는 값: '화자 확인 필요'는 지금 화자, '미상 화자'는 첫 후보(없으면 연기 분석이 제안한 화자) – 유형·감정·발화는 모델 값 그대로. [화자 저장]과 같은 사용자 결정으로 남습니다."),
        h("div",{class:"small muted rc-pv-excl"},`기준 미만 ${(ex.below_threshold||0).toLocaleString()}개 · 제안할 화자가 없는 ${(ex.no_proposal||0).toLocaleString()}개는 그대로 둡니다. 성별·임시 인물·검증 실패 청크는 대상이 아닙니다.`),
        h("div",{class:"small rc-pv-warn"},"⚠ 신뢰도가 높아도 모델 추정이 틀릴 수 있습니다(예: 0.9인데 다른 인물). 아래 예시를 확인하세요 – 저장한 뒤에도 '최근 일괄 저장'의 [되돌리기]로 묶음째 취소할 수 있습니다."),
        h("ol",{class:"rc-pv-ex small"},...pv.examples.map(x=>h("li",{},h("span",{class:"mono muted"},x.sequence!=null?`#${x.sequence} `:""),h("span",{class:"rc-pv-text"},x.text),h("span",{class:"rc-pv-to"}," → ",h("b",{},x.speaker_name||Lspeaker(x.speaker_id,chars)),` (${x.confidence})`)))),
        pv.count>pv.examples.length?h("div",{class:"small muted"},`… 외 ${(pv.count-pv.examples.length).toLocaleString()}개`):null,
        h("div",{class:"rc-pv-btns"},save,close))];});};
  const drawRecent=()=>recentS.set((rcExtra.bulk&&rcExtra.bulk.recent)||[],rs=>rs.map(b=>h("div",{class:"rc-bulk-recent small","data-batch":b.id},
    h("span",{},"최근 일괄 저장 ",h("b",{},`${b.still.toLocaleString()}개`),` (신뢰도 ${Number(b.threshold).toFixed(2)} 이상${b.kind?" · "+rcKindLabel(b.stage,b.kind):""} · ${new Date(b.created_at).toLocaleString()})`),
    b.still<b.count?h("span",{class:"muted"},`이후 다시 고친 ${(b.count-b.still).toLocaleString()}개는 되돌리지 않음`):null,
    h("button",{type:"button",class:"secondary small rc-undo",onclick:async e=>{if(!confirm(`일괄 저장한 ${b.still.toLocaleString()}개를 저장 전 상태로 되돌립니다. 그 뒤 직접 다시 고친 구간은 그대로 둡니다.`))return;
      const bt=e.currentTarget;bt.disabled=true;try{const r=await POST(`/api/books/${d.id}/review-items/bulk/${b.id}/undo`);toast(`${r.restored.toLocaleString()}개를 되돌렸습니다`+(r.skipped?` (다시 고친 ${r.skipped.toLocaleString()}개는 그대로)`:""));}catch(err){bt.disabled=false;}refresh();}},"되돌리기"))));
  box.append(headS,...(bulkOn?[recentS,tools,pvS]:[]),failS,list.container,pg);
  const scopes={S0:[`ocr:${d.id}`,`book:${d.id}`,`jobs:${d.id}`],S2:[`s2:${d.id}`,`s3:${d.id}`,`chars:${d.id}`,`snap:${d.id}`,`jobs:${d.id}`],S3:[`s3:${d.id}`,`s2:${d.id}`,`chars:${d.id}`,`snap:${d.id}`],
    S4:[`s4:${edId}`,`snap:${d.id}`,`jobs:${d.id}`],S5:[`s5:${edId}`,`s4:${edId}`,`snap:${d.id}`,`chars:${d.id}`],S8:[`s8:${edId}`,`jobs:${d.id}`,`chars:${d.id}`]}[stage];
  box.ready=draw().then(()=>{sub=Live.on(scopes,draw,{debounce:400});});
  return box;}

async function revS2(area,d){let off=0,snapId=null,sub,usage=null,chars=[],csig=null;const LIM=PAGE;const inc=incr();const refresh=()=>Live.now(sub);
  const statS=slot("div",{class:"card"}),pg=pager(o=>{off=o;inc.reset();refresh();},{id:"s2-pager"}),hidS=slot("div",{class:"row hidden-row"});
  const charT=liveTable(["ID","이름","별칭","설명","통합","낭독량"],{key:c=>c.id,render:c=>h("tr",{},h("td",{class:"mono"},c.id),h("td",{},c.name,c.provisional?badge("임시(묘사)","warn"):null,c.entity_type?badge(L("entity_type",c.entity_type)):null),h("td",{class:"small"},(c.aliases||[]).join(", ")),h("td",{class:"small"},Ldesc(c)),h("td",{},c.merged_into?badge("→ "+Lspeaker(c.merged_into,chars)):""),h("td",{},`${c.spoken_chars}자`))});
  const rows=liveTable(["구간","본문","유형","화자","감정/발화","신뢰도"],{key:a=>a.segment_id,render:a=>h("tr",{},h("td",{class:"mono small"},a.segment_id),h("td",{},a.preprocessed_text),h("td",{},L("kind",a.kind)),h("td",{},Lspeaker(a.speaker_id,chars),a.needs_review?badge("검토","warn"):null,a.needs_review&&a.review_reason?h("div",{class:"small muted"},Lreason(a.review_reason)):null),h("td",{},`${L("emotion",a.emotion)} / ${L("delivery",a.delivery)}`),h("td",{},a.confidence??""))});
  const draw=async(sc)=>{sc=sc||["*"];let full=inc.full;const wantChars=full||anyScope(sc,"chars:","s3:","snap:");
   const r=await (full?GET:GETq)(`/api/books/${d.id}/s2?`+q({offset:off,limit:LIM,since:inc.since,chars:wantChars?1:0,usage:full||anyScope(sc,"usage:")?1:0}));
   if(!full&&r.snapshot_id!==snapId){inc.reset();return draw(["*"]);}  // S2 re-run started a new draft
   {const c=pageClamp(off,r.total);if(c!==off){off=c;inc.reset();return draw(["*"]);}}
   let force=false;
   if(r.characters){const sg=charSig(r.characters);if(!full&&sg!==csig&&r.keys){force=true;}chars=r.characters;csig=sg;charT.update(chars.filter(c=>!c.archived_at),{initial:full});hidS.set(chars.filter(c=>c.archived_at).length,()=>[hiddenLink(d,chars,refresh)]);}
   if(force){inc.reset();full=false;const rr=await GETq(`/api/books/${d.id}/s2?`+q({offset:off,limit:LIM,chars:0,usage:0}));Object.assign(r,{rows:rr.rows,keys:null,cursor:rr.cursor,total:rr.total});}
   snapId=r.snapshot_id;inc.set(r.cursor);if(r.usage){usage=r.usage;usage.made_by=r.made_by;}const st=r.stats||{};
   statS.set([r.snapshot&&[r.snapshot.version,r.snapshot.status,r.snapshot.model],st,usage,r.failed_chunks],()=>[h("div",{class:"row"},r.snapshot?badge(`v${r.snapshot.version} ${L("snapshot_status",r.snapshot.status)}`):badge("없음"),`API 호출 청크 ${st.api_chunks||0}`,`캐시 재사용 ${st.cache_hits||0}`,`근거 부족→미상 ${st.guard_downgrades||0}`,`인접 서술로 화자 지정 ${st.rule_attributions||0}`,`소급 재지정 ${st.retro_reassigned||0}`,st.consolidation?`전권 재검증: 병합 ${st.consolidation.merges_applied}·제안 ${st.consolidation.merges_proposed}·이름 확정 ${st.consolidation.renames}`:null,r.snapshot&&r.snapshot.model?h("span",{class:"mono small"},r.snapshot.model):null),
    usage&&usage.made_by&&usage.made_by.length?h("div",{class:"small",id:"s2-made-by"},"청크별 업체·모델: "+usage.made_by.map(m=>`${L("text_provider",m.provider)||m.provider||"-"}${m.model?` · ${m.model}`:""} ${m.chunks}청크`).join(" / ")):null,
    h("div",{class:"small"},"사용량: "+((usage&&usage.groups)||[]).map(g=>`${L("text_provider",g.provider)} ${L("purpose",g.purpose)}/${g.model}: ${g.requests}회, 입력 ${g.prompt_tokens} 출력 ${g.completion_tokens} 토큰${g.requests_with_unknown_usage?`, unknown ${g.requests_with_unknown_usage}회`:""}`).join(" · "))]);
   if(full){rows.clear();rows.update(r.rows,{initial:true});}else rows.update(r.rows,{keys:r.keys||undefined,force});
   pg.show(off,r.total||0,"아직 분석 결과가 없습니다 – 진행되면 자동으로 표시됩니다");};
  area.append(statS,h("div",{class:"card"},h("h3",{},"인물 / 임시 엔티티 레지스트리"),hidS,charT.table),h("div",{class:"card",id:"s2rows"},h("h3",{},"분석된 구간"),rows.table,pg));
  await draw();sub=Live.on([`s2:${d.id}`,`chars:${d.id}`,`snap:${d.id}`,`usage:${d.id}`,`s3:${d.id}`],draw,{debounce:400});}

function speakerSelect(chars,value){return sel([["","(선택)"],["narrator","내레이터"],["system","시스템"],...chars.filter(c=>c.role==="character"&&!c.merged_into&&(!c.archived_at||c.id===value)).map(c=>[c.id,`${c.name} (${c.id})`])],value||"");}

function traitCell(d,c,refresh){const ts=c.traits||[];if(c.role!=="character")return "";
  const cat=v=>sel(Lopts("trait_category",Object.keys(LABELS.trait_category)),v);
  const list=ts.map(t=>{const cs=cat(t.category),qi=h("input",{value:t.quote,style:"min-width:160px"});
   return h("div",{class:"trait"},cs,qi,h("span",{class:"small muted"},L("trait_origin",t.origin),t.source_segment_id?" · "+t.source_segment_id:"",t.note_en?" · "+t.note_en:""),
    h("button",{class:"secondary",onclick:async()=>{const b={};if(cs.value!==t.category)b.category=cs.value;if(qi.value!==t.quote)b.quote=qi.value;if(!Object.keys(b).length)return toast("바뀐 내용이 없습니다");await PATCH(`/api/books/${d.id}/traits/${t.id}`,b);refresh();}},"저장"),
    h("button",{class:"secondary",onclick:async()=>{await DEL(`/api/books/${d.id}/traits/${t.id}`);refresh();}},"삭제"));});
  const nc=cat("voice"),nq=h("input",{placeholder:"본문 구절 (예: 걸걸한 목소리로)",style:"min-width:160px"});
  const counts=Object.keys(LABELS.trait_category).map(k=>[k,ts.filter(t=>t.category===k).length]).filter(x=>x[1]);
  return h("details",{},h("summary",{},ts.length?`${ts.length}개 – `+counts.map(([k,n])=>`${L("trait_category",k)} ${n}`).join(", "):"없음 (추가)"),
   ...list,h("div",{class:"trait"},nc,nq,h("button",{onclick:async()=>{if(!nq.value.trim())return toast("구절을 입력하세요",true);await POST(`/api/books/${d.id}/characters/${c.id}/traits`,{category:nc.value,quote:nq.value});refresh();}},"추가")));}
async function revS3(area,d,_edId,_stage,extra){let filt={status:"pending"},sub,chars=[],csig=null,off=0;const inc=incr();const refresh=()=>Live.now(sub);
  const ex=String(extra||""),focusSeg=ex.startsWith("seg=")?ex.slice(4):null,focusChar=ex.startsWith("char=")?ex.slice(5):null;let focused=false;
  if(focusSeg)filt={status:"all",segment_id:focusSeg};  // TASK-086: 'S3에서 처리' link from the '확인 필요' card
  const pg=pager(o=>{off=o;inc.reset();refresh();},{id:"s3-pager"});
  const perfBox=perfCard(d,()=>chars);
  const ctlS=slot("div",{class:"card row"}),extraS=slot();
  const items=liveTable(["본문/문맥","모델 추정","결정",""],{key:it=>it.id,render:it=>{if(it.item_type==="character_merge")return h("tr",{},h("td",{},badge(L("s3_item_type",it.item_type),"warn")," ",Lreason(it.reason)),h("td",{},""),h("td",{},""),h("td",{},h("button",{onclick:async()=>{await POST(`/api/books/${d.id}/s3/items/${it.id}/merge`,{action:"merge"});refresh();}},"통합"),h("button",{class:"secondary",onclick:async()=>{await POST(`/api/books/${d.id}/s3/items/${it.id}/merge`,{action:"dismiss"});refresh();}},"별개 인물")));
     const sp=speakerSelect(chars,it.override_speaker||(it.speaker_id!=="unknown"?it.speaker_id:"")),kd=sel(Lopts("kind",KINDS),it.override_kind||it.kind),em=sel(Lopts("emotion",EMOTIONS),it.override_emotion||it.emotion),dv=sel(Lopts("delivery",DELIVERIES),it.override_delivery||it.delivery);
     return h("tr",{"data-seg":it.segment_id},h("td",{},...(it.context||[]).map(c=>h("div",{class:c.segment_id===it.segment_id?"hl":"small muted"},c.preprocessed_text)),h("div",{class:"small"},badge(L("s3_item_type",it.item_type),"warn"),Lreason(it.reason))),
      h("td",{class:"small"},`${Lspeaker(it.speaker_id,chars)} · ${L("kind",it.kind)} · ${L("emotion",it.emotion)} / ${L("delivery",it.delivery)}`,h("div",{class:"muted"},"후보: "+(JSON.parse(it.speaker_candidates||"[]").map(x=>Lspeaker(x,chars)).join(", ")||"-")),it.confidence!=null?h("div",{class:"muted"},"신뢰도 "+it.confidence):null),
      h("td",{},sp,kd,em,dv),h("td",{},h("button",{onclick:async()=>{await POST(`/api/books/${d.id}/s3/annotations/${it.segment_id}`,{speaker_id:sp.value||null,kind:kd.value,emotion:em.value,delivery:dv.value});refresh();}},"저장"),
       it.speaker_id!=="unknown"?h("button",{class:"secondary",onclick:async()=>{await POST(`/api/books/${d.id}/s3/items/${it.id}/accept-model`);refresh();}},"모델값 확정"):null,h("button",{class:"secondary",onclick:()=>openSource(d.id,it.volume_id,it.source_start,it.source_end)},"본문 확인")));}});
  const charT=liveTable(["ID","이름","성별·연령","설명(한국어)","별칭","묘사 근거(본문)","낭독량",""],{key:c=>c.id,render:c=>{const nm=h("input",{value:c.name}),ds=h("input",{value:c.description_ko||"",placeholder:c.description?"영문: "+c.description:"설명(한국어)",title:c.description?"내부 영문 프로필: "+c.description:""}),alv=(c.aliases||[]).join(", "),al=h("input",{value:alv}),into=speakerSelect(chars,"");
     return h("tr",{"data-char":c.id},h("td",{class:"mono"},c.id,c.provisional?h("div",{},badge("임시(묘사)","warn")):null,c.origin==="auto"?h("div",{},badge("자동 생성","warn")):null,c.entity_type?h("div",{},badge(L("entity_type",c.entity_type))):null),h("td",{},nm),h("td",{},genderCell(d,c,c.gender_view,refresh)),h("td",{},ds,!c.description_ko&&c.description?h("div",{class:"small muted"},badge("영문","en")," 한국어 설명 없음 – 입력하면 화면에 표시"):null),h("td",{},al),h("td",{class:"traits"},traitCell(d,c,refresh)),h("td",{},`${c.spoken_chars}자`,c.merged_into?badge("→"+c.merged_into):""),
      h("td",{},h("button",{class:"secondary",onclick:async()=>{const body={};if(nm.value!==c.name)body.name=nm.value;if(ds.value!==(c.description_ko||""))body.description_ko=ds.value;if(al.value!==alv)body.aliases=al.value.split(",").map(x=>x.trim()).filter(Boolean);if(!Object.keys(body).length)return toast("바뀐 내용이 없습니다");await PATCH(`/api/books/${d.id}/characters/${c.id}`,body);refresh();}},"저장"),into,h("button",{class:"secondary",onclick:async()=>{if(!into.value)return;await POST(`/api/books/${d.id}/characters/${c.id}/merge`,{into:into.value});refresh();}},"통합")));}});
  charT.table.classList.add("chartable");
  const refilter=()=>{off=0;inc.reset();refresh();};
  const draw=async(sc)=>{sc=sc||["*"];const full=inc.full;const wantChars=full||anyScope(sc,"chars:","s3:","s2:");
   const r=await (full?GET:GETq)(`/api/books/${d.id}/s3?`+q({...filt,offset:off,limit:PAGE,since:inc.since,chars:wantChars?1:0,extra:full||anyScope(sc,"s3:","s2:","snap:","book:")?1:0}));
   {const c=pageClamp(off,r.total);if(c!==off){off=c;inc.reset();return draw(["*"]);}}
   let force=false;
   if(r.characters){const sg=charSig(r.characters);force=!full&&sg!==csig;chars=r.characters;if(sg!==csig)perfBox.redraw();csig=sg;charT.update(chars.filter(c=>c.role==="character"&&!c.archived_at),{initial:full,force});hidS3.set(chars.filter(c=>c.archived_at).length,()=>[hiddenLink(d,chars,refresh)]);
     const miss=chars.filter(c=>c.role==="character"&&!c.merged_into&&!c.archived_at&&!c.description_ko).length;
     const gneed=chars.filter(c=>c.role==="character"&&!c.merged_into&&!c.archived_at&&c.gender_view&&(c.gender_view.blocked||c.gender_view.review||c.gender_view.estimated)).length;
     gS.set(gneed,()=>[h("button",{class:"secondary",id:"est-gender",title:"이름·별칭·설명·본문 단서로 규칙 추정(호출 0) 후, 남은 '알 수 없음'만 모아 분석 공급자에 1회 요청합니다. 직접 고른 성별은 바꾸지 않습니다.",onclick:async e=>{e.target.disabled=true;try{const x=await POST(`/api/books/${d.id}/characters/estimate-gender`);toast(`성별 추정: 규칙 ${x.rules.set}명 · AI ${x.ai_set}명${x.requests?` (요청 ${x.requests}회)`:""} · 바뀐 인물 ${x.changed.length}명 · 확인 필요 ${x.needs_review}명`);}catch(err){}finally{e.target.disabled=false;}refresh();}},"성별·연령 다시 추정"),
      gneed?badge(`성별 확인 필요 ${gneed}명`,"warn"):badge("성별 확인 완료","ok")]);
     koS.set(miss,()=>miss?[h("button",{class:"secondary",id:"fill-ko",title:"한국어 설명이 없는 인물만 모아 Groq에 1회 요청합니다(S2 재실행 없음, 입력한 설명은 그대로)",onclick:async e=>{e.target.disabled=true;try{const x=await POST(`/api/books/${d.id}/characters/fill-description-ko`);toast(`한글 설명 ${x.filled}명 채움${x.remaining?` · 남은 인물 ${x.remaining}명`:""}`);}catch(err){}finally{e.target.disabled=false;}refresh();}},`한글 설명 채우기 (${miss}명)`)]:[h("span",{class:"small muted"},"모든 인물에 한국어 설명이 있습니다")]);}
   if(force){const rr=await GETq(`/api/books/${d.id}/s3?`+q({...filt,offset:off,limit:PAGE,chars:0,extra:0}));r.items=rr.items;r.keys=null;r.cursor=rr.cursor;}
   inc.set(r.cursor);
   ctlS.set([r.pending,r.auto_assigned,r.committed&&r.committed.version,r.source_ready,r.reason,filt,csig],()=>[badge(`미확정 ${r.pending}건`,r.pending?"warn":"ok"),
    r.auto_assigned?h("a",{href:"javascript:void 0",class:"badge warn",title:"화자를 특정하지 못한 대사를 자동으로 배정했습니다. 확정을 막지 않으며 언제든 바꿀 수 있습니다.",onclick:()=>{filt.status="auto";refilter();}},`자동 배정 ${r.auto_assigned}건 보기`):null,r.committed?badge(`확정 v${r.committed.version}`,"ok"):badge("미확정"),r.source_ready?badge("S4 진행 가능","ok"):h("span",{class:"small muted"},r.reason),
    "필터: ",sel([["pending","대기"],["auto","자동 배정"],["all","전체"],["resolved","해결"],["dismissed","기각"]],filt.status,{onchange:e=>{filt.status=e.target.value;refilter();}}),sel([["","전체 유형"],...Lopts("s3_item_type",Object.keys(LABELS.s3_item_type))],filt.item_type||"",{onchange:e=>{filt.item_type=e.target.value;refilter();}}),
    sel([["","전체 화자"],...chars.map(c=>[c.id,c.name])],filt.speaker_id||"",{onchange:e=>{filt.speaker_id=e.target.value;refilter();}}),
    h("button",{onclick:async()=>{await POST(`/api/books/${d.id}/s3/commit`);toast("S3 확정 – 결과 언어 작업(S4) 시작");refresh();}},"원문 화자 검토 전권 확정")]);
   if(full){items.clear();items.update(r.items,{initial:true});}else items.update(r.items,{keys:r.keys||undefined,force});
   pg.show(off,r.total,"조건에 맞는 검토 항목이 없습니다");
   focusS.set([filt.segment_id||null,r.total,r.source_ready],()=>filt.segment_id?[h("div",{class:"now waiting",id:"s3-focus"},h("div",{class:"grow"},h("div",{class:"t"},`구간 ${filt.segment_id}만 보는 중`),
     h("div",{class:"small"},r.total?"'확인 필요' 칸에서 고른 구간입니다. 화자·유형·감정을 고르고 [저장]하세요.":"이 구간은 S3 검토 항목에 없습니다 – S2가 아직 확정되지 않았거나(S2 확정 후 S3 검토 항목이 만들어집니다) 이미 처리했습니다. '확인 필요' 칸의 [화자 저장]으로 바로 지정할 수도 있습니다.")),
     h("button",{class:"secondary",onclick:()=>{location.hash=`#/book/${d.id}/review/S3`;}},"전체 목록 보기"))]:[]);
   if(!focused&&(focusSeg||focusChar)){const el=focusSeg?items.table.querySelector(`tr[data-seg="${CSS.escape(focusSeg)}"]`):charT.table.querySelector(`tr[data-char="${CSS.escape(focusChar)}"]`);
     if(el){focused=true;el.classList.add("rc-target");setTimeout(()=>el.scrollIntoView({block:"center"}),0);}else if(focusSeg){focused=true;document.getElementById("s3-focus")?.scrollIntoView({block:"start"});}}
   if(r.reassignments!==undefined)extraS.set([r.reassignments,r.repoints,r.metadata_blocks],()=>[
   (r.reassignments||[]).length||(r.repoints||[]).length?h("div",{class:"card"},h("h3",{},"자동 인물 추적 – 병합·이름 확정·화자 재지정 내역 (S2 청크 + 전권 재검증)"),
    h("p",{class:"small muted"},"이름 없이 등장한 인물/집단(임시 엔티티)이 나중에 밝혀지면 앞 구간 화자까지 소급 변경됩니다. 사용자가 확정한 값은 바꾸지 않습니다."),
    h("table",{},h("tr",{},h("th",{},"작업"),h("th",{},"대상"),h("th",{},"사유"),h("th",{},"출처"),h("th",{},"상태")),
     ...(r.reassignments||[]).map(x=>h("tr",{},h("td",{},badge(L("reassign_action",x.action),x.status==="proposed"?"warn":x.status==="flagged"?"warn":"ok")),h("td",{class:"mono"},x.action==="rename"?x.from_id:`${x.from_id||""} → ${x.to_id||""}`,x.segment_id?h("div",{},x.segment_id):null),h("td",{class:"small"},Lreason(x.reason||"")),h("td",{class:"small"},L("reassign_origin",x.origin)),h("td",{},L("reassign_status",x.status)))),
     ...(r.repoints||[]).map(x=>h("tr",{},h("td",{},badge("화자 재지정")),h("td",{class:"mono"},`${x.from_id} → ${x.to_id}`),h("td",{class:"small"},`앞선 구간 ${x.n}개의 화자를 소급 변경`),h("td",{class:"small"},L("reassign_origin",x.origin)),h("td",{},"적용"))))):null,
   (r.metadata_blocks||[]).length?h("div",{class:"card"},h("h3",{},"글 정보(게시글 머리말) 블록 – 기본: 읽지 않음"),h("p",{class:"small"},"권장: ",h("a",{href:`#/book/${d.id}/overview`},"개요의 '제목·글 정보 읽기'"),"에서 고르면 S8/S9만 다시 진행합니다. 아래 블록별 전환은 S1 새 버전을 만들어 S2부터 다시 진행합니다."),
    h("p",{class:"small muted"},"낭독으로 바꾸면 S1 새 버전이 만들어지고(이전 버전 보존) S2가 바뀐 청크만 다시 확인합니다. 이 블록은 내레이터가 읽습니다."),
    h("table",{},...r.metadata_blocks.map(m=>h("tr",{},h("td",{class:"mono small"},m.segment_id),h("td",{class:"small"},m.preprocessed_text),h("td",{},m.spoken?badge("낭독","ok"):badge("읽지 않음")),
      h("td",{},h("button",{class:"secondary",onclick:async()=>{const x=await POST(`/api/books/${d.id}/s3/metadata/${m.segment_id}`,{spoken:!m.spoken});toast(x.s1_committed?"S1 새 버전 확정 – S2가 이어서 진행됩니다":"S1 새 버전에 확인 항목이 있어 S1 검토에서 확정하세요");refresh();}},m.spoken?"읽지 않기":"낭독하기"),h("button",{class:"secondary",onclick:()=>openSource(d.id,m.volume_id,m.source_start,m.source_end)},"본문 확인")))))):null]);};
  const newName=h("input",{placeholder:"새 인물 이름"}),newDesc=h("input",{placeholder:"설명(한국어)"});const koS=slot("span"),gS=slot("span"),hidS3=slot("span"),focusS=slot();
  area.append(focusS,ctlS,h("div",{class:"card"},items.table,pg),perfBox,extraS,
   h("div",{class:"card"},h("h3",{},"인물 관리 (작품 공통)"),h("div",{class:"row"},newName,newDesc,h("button",{onclick:async()=>{await POST(`/api/books/${d.id}/characters`,{name:newName.value,description_ko:newDesc.value});newName.value=newDesc.value="";refresh();}},"인물 추가"),koS,gS,hidS3),
    h("p",{class:"small muted"},"성별·연령: 목소리 설계 모델은 성별이 없으면 임의로 고릅니다. 마우스를 올리면 추정 근거(이름·설명·본문 '그녀' 등)와 확신도가 보입니다. '확인 필요'는 규칙과 AI가 다르거나 단서가 약하거나 없는 인물입니다. 직접 고른 값은 다시 추정해도 바뀌지 않으며, 바꾸면 그 인물의 목소리 샘플을 새로 만들고 다시 승인해야 합니다."),
    h("p",{class:"small muted"},"설명은 화면 표시용 한국어 설명입니다. 고쳐도 목소리 설계에 쓰는 내부 영문 프로필과 번역 캐시는 바뀌지 않습니다."),
    h("p",{class:"small muted"},"묘사 근거: 본문에서 그 인물을 묘사한 구절(외형·복장, 목소리·말투, 나이·성별 단서, 성격·태도, 신분·소속)입니다. 이름 없는 엑스트라도 이 근거로 목소리를 설계합니다(S6). 추가·수정·삭제한 항목은 다시 모아도 덮어쓰지 않습니다.",
     " ",h("button",{class:"secondary",onclick:async()=>{const x=await POST(`/api/books/${d.id}/traits/collect`);toast(`규칙으로 묘사 근거 ${x.items}개 새로 수집 (Groq 호출 없음)`);refresh();}},"본문에서 묘사 근거 다시 모으기(규칙)")),charT.table));
  await draw();sub=Live.on([`s3:${d.id}`,`s2:${d.id}`,`chars:${d.id}`,`snap:${d.id}`,`book:${d.id}`],draw,{debounce:400});}

async function revS4(area,d,edId){let sub;const refresh=()=>Live.now(sub);let first=true;
  const statS=slot("div",{class:"card"});const src=h("input",{placeholder:"원문 용어"}),tgt=h("input",{placeholder:"목표 언어 용어"});
  const gl=liveTable([],{key:g=>g.id,render:g=>{const t=h("input",{value:g.target_term});return h("tr",{},h("td",{},g.source_term),h("td",{},t),h("td",{},badge(L("origin",g.origin))),h("td",{},h("button",{class:"secondary",onclick:async()=>{await PATCH(`/api/editions/${edId}/glossary/${g.id}`,{target_term:t.value});refresh();}},"저장"),h("button",{class:"danger",onclick:async()=>{await DEL(`/api/editions/${edId}/glossary/${g.id}`);refresh();}},"삭제")));}});
  const pf=liveTable([],{key:p=>p.character_id,render:p=>h("tr",{},h("td",{class:"mono"},p.character_id),h("td",{},p.display_name),h("td",{class:"small"},p.description||""),h("td",{},p.manual?badge("수동"):""))});
  const draw=async()=>{const r=await (first?GET:GETq)(`/api/editions/${edId}/s4`);const st=r.stats||{};
   statS.set([r.edition.language_name,r.edition.style,r.edition.identity,r.latest&&[r.latest.version,r.latest.status],st,r.usage,r.failed_chunks],()=>[h("div",{class:"row"},badge(r.edition.language_name),badge(L("style",r.edition.style)),r.edition.identity?badge("원문 그대로 (번역 API 0회)","ok"):null,r.latest?badge(`v${r.latest.version} ${L("snapshot_status",r.latest.status)}`):badge("미실행"),`청크 완료 ${(st.chunks_done||[]).length}`,`캐시 ${st.cache_hits||0}`,`API ${st.api_chunks||0}`),
    h("div",{class:"small"},"사용량: "+r.usage.groups.map(g=>`${L("text_provider",g.provider)} ${L("purpose",g.purpose)}/${g.model}: ${g.requests}회 ${g.prompt_tokens}+${g.completion_tokens} 토큰${g.requests_with_unknown_usage?` (unknown ${g.requests_with_unknown_usage})`:""}`).join(" · "))]);
   gl.update(r.glossary,{initial:first});pf.update(r.profiles,{initial:first});first=false;};
  area.append(statS,h("div",{class:"card"},h("h3",{},"용어집 (이 언어판 전용; 수정 시 해당 용어를 포함한 청크만 재번역)"),h("div",{class:"row"},src,tgt,h("button",{onclick:async()=>{await POST(`/api/editions/${edId}/glossary`,{source_term:src.value,target_term:tgt.value});src.value=tgt.value="";refresh();}},"추가")),gl.table),
   h("div",{class:"card"},h("h3",{},"목표 언어 인물 프로필 (ID는 원문 공통)"),pf.table));
  await draw();sub=Live.on([`s4:${edId}`,`snap:${d.id}`,`usage:${d.id}`],draw,{debounce:600});}

async function revS5(area,d,edId){let filt={status:"pending"},off=0,mode="items",sub,editable=null,chars=[],csig=null;const inc=incr();const refresh=()=>Live.now(sub);const LIM=PAGE;
  const findIn=h("input",{placeholder:"찾기(호칭 통일)"}),repIn=h("input",{placeholder:"바꾸기"});
  const segRow=(it,editable,itemId)=>{const t=h("textarea",{},it.localized_text||"");const sp=speakerSelect(chars,it.speaker_id),kd=sel(Lopts("kind",KINDS),it.kind),em=sel(Lopts("emotion",EMOTIONS),it.emotion);
   return h("tr",{},h("td",{},...(it.sources||[]).map(s=>h("div",{class:"small"},h("div",{class:"muted"},"원본: "+s.base_text),h("div",{},"전처리: "+s.preprocessed_text),s.annotation?h("div",{class:"muted"},`원문 주석: ${Lspeaker(s.annotation.speaker_id,chars)} · ${L("kind",s.annotation.kind)} · ${L("emotion",s.annotation.emotion)}`):null,h("a",{href:"javascript:void 0",onclick:()=>openSource(d.id,s.volume_id,s.source_start,s.source_end)},"[본문 확인]")))),
    h("td",{},editable?t:h("div",{},it.localized_text),h("div",{class:"small muted"},"보호: "+(JSON.parse(it.preserved_spans||"[]").join(", ")||"-")),it.alignment?h("div",{class:"small muted"},"정렬: "+L("relation",JSON.parse(it.alignment).relation)):null),
    h("td",{},editable?[sp,kd,em]:`${Lspeaker(it.speaker_id,chars)}·${L("kind",it.kind)}`,itemId?h("div",{},badge(L("s5_item_type",it.item_type),"warn"),h("span",{class:"small"},Lreason(it.reason))):null),
    h("td",{},editable?[h("button",{onclick:async()=>{await POST(`/api/editions/${edId}/s5/segments/${it.localized_segment_id}/text`,{text:t.value});refresh();}},"번역 저장"),h("button",{class:"secondary",onclick:async()=>{await POST(`/api/editions/${edId}/s5/segments/${it.localized_segment_id}/annotation`,{speaker_id:sp.value||null,kind:kd.value,emotion:em.value});refresh();}},"화자 저장"),
     itemId?h("button",{class:"secondary",onclick:async()=>{await POST(`/api/editions/${edId}/s5/items/${itemId}/accept`);refresh();}},"그대로 승인"):null,h("button",{class:"secondary",onclick:async()=>{await POST(`/api/editions/${edId}/s5/segments/${it.localized_segment_id}/retranslate`);refresh();}},"재번역"),
     h("button",{class:"secondary",onclick:()=>splitDialog(it)},"1:N 분할")]:null));};
  const splitDialog=it=>{const rows=[0,1].map(()=>({t:h("textarea",{}),s:speakerSelect(chars,it.speaker_id)}));rows[0].t.value=it.localized_text;modal(h("div",{},h("h3",{},"구간 분할 (각 부분에 원문 공통 화자 ID 지정)"),...rows.map(r=>h("div",{class:"row"},r.t,r.s)),h("button",{onclick:async()=>{await POST(`/api/editions/${edId}/s5/segments/${it.localized_segment_id}/split`,{parts:rows.map(r=>({text:r.t.value,speaker_id:r.s.value}))});document.getElementById("modal").classList.add("hidden");refresh();}},"분할 저장")));};
  const list=liveTable(["원본 / 전처리본 / 원문 주석","목표 번역","전이 주석",""],{key:it=>mode==="items"?it.id:it.localized_segment_id,
    render:it=>mode==="items"?segRow(it,editable&&it.status==="pending",it.status==="pending"?it.id:null):segRow(it,editable,null)});
  const ctlS=slot("div",{class:"card"}),pg=pager(o=>{off=o;inc.reset();refresh();},{id:"s5-pager"});
  const relist=()=>{inc.reset();refresh();};
  const draw=async(sc)=>{sc=sc||["*"];let full=inc.full;
   if(full||anyScope(sc,"chars:")){const cs=await GETq(`/api/books/${d.id}/characters`);const sg=charSig(cs);if(!full&&sg!==csig)full=true,inc.reset();chars=cs;csig=sg;}
   const r=await (full?GET:GETq)(`/api/editions/${edId}/s5?`+q({...filt,offset:mode==="items"?off:0,limit:mode==="items"?LIM:1,since:mode==="items"?inc.since:undefined}));
   if(!full&&r.editable!==editable){inc.reset();return draw(["*"]);}
   editable=r.editable;
   let rows=r.items,keys=r.keys,total=r.total,cur=r.cursor;
   if(mode!=="items"){const sg=await GETq(`/api/editions/${edId}/segments?`+q({offset:off,limit:LIM,since:inc.since}));rows=sg.rows;keys=sg.keys;total=sg.total;cur=sg.cursor;}
   {const c=pageClamp(off,total);if(c!==off){off=c;inc.reset();return draw(["*"]);}}
   inc.set(cur);
   ctlS.set([r.working&&[r.working.version,r.working.status],r.pending,r.edition.translation_completed,editable,mode,filt],()=>[h("div",{class:"row"},r.working?badge(`v${r.working.version} ${L("snapshot_status",r.working.status)}`):badge("없음"),badge(`미해결 ${r.pending}건`,r.pending?"warn":"ok"),r.edition.translation_completed?badge("번역 완료","ok"):null,
     sel([["items","검토 항목"],["all","전체 구간"]],mode,{onchange:e=>{mode=e.target.value;off=0;relist();}}),sel([["pending","대기"],["all","전체"],["resolved","해결"]],filt.status,{onchange:e=>{filt.status=e.target.value;off=0;relist();}}),
     editable?h("button",{class:"secondary",onclick:async()=>{const x=await POST(`/api/editions/${edId}/s5/bulk-accept`,{types:["number_mismatch","glossary_mismatch","kind_merge","needs_review"]});toast(`${x.accepted}건 승인`);refresh();}},"저위험 항목 일괄 승인"):null,
     editable?h("button",{onclick:async()=>{await POST(`/api/editions/${edId}/s5/commit`);toast("S5 확정 (번역 완료)");refresh();}},"번역·전이 전권 확정"):h("button",{class:"secondary",onclick:async()=>{await POST(`/api/editions/${edId}/s5/reopen`);refresh();}},"새 버전으로 수정 시작")),
    editable?h("div",{class:"row"},findIn,repIn,h("button",{class:"secondary",onclick:async()=>{const x=await POST(`/api/editions/${edId}/s5/replace`,{find:findIn.value,replace:repIn.value});toast(`${x.changed}개 구간 변경`);refresh();}},"일괄 바꾸기(보호 문자열 제외)")):null]);
   if(full){list.clear();list.update(rows,{initial:true});}else list.update(rows,{keys:keys||undefined});
   pg.show(off,total,mode==="items"?"조건에 맞는 검토 항목이 없습니다":"구간이 없습니다");};
  area.append(ctlS,h("div",{class:"card"},list.table,pg));
  await draw();sub=Live.on([`s5:${edId}`,`s4:${edId}`,`snap:${d.id}`,`chars:${d.id}`],draw,{debounce:500});}

async function revVoices(area,d,edId){area.append(h("p",{},h("a",{href:`#/book/${d.id}/voices`},"캐릭터/목소리 화면에서 S6 샘플 생성과 S7 일괄 승인을 진행합니다 →")));}

const audioEl=id=>h("audio",{controls:true,preload:"none",src:`/api/media/segment/${id}.wav`});
async function revS8(area,d,edId){let off=0,ioff=0,sub;const LIM=PAGE;const inc=incr();const refresh=()=>Live.now(sub);
  const headS=slot("div",{class:"row"}),pg=pager(o=>{off=o;inc.reset();refresh();},{id:"s8-pager"}),ipg=pager(o=>{ioff=o;inc.reset();refresh();},{id:"s8-items-pager"}),bulkS=slot("div",{class:"row s8bulk"});
  const items=liveTable([],{key:it=>it.id,render:it=>h("tr",{},h("td",{},it.segment?it.segment.localized_text:it.localized_segment_id),h("td",{class:"small"},Lreason(it.reason)),h("td",{},it.audio?audioEl(it.audio.id):null),h("td",{},badge(L("item_status",it.status))),
     h("td",{},it.status==="pending"?[it.audio_segment_id?h("button",{onclick:async()=>{await POST(`/api/editions/${edId}/s8/items/${it.id}/accept`);refresh();}},"문제 없음"):null,h("button",{class:"secondary",onclick:async()=>{await POST(`/api/editions/${edId}/s8/segments/${it.localized_segment_id}/regenerate`);refresh();}},"재생성")]:null))});
  const rows=liveTable([],{key:x=>x.localized_segment_id,render:x=>h("tr",{},h("td",{class:"small muted"},(x.sources||[]).map(s=>s.preprocessed_text).join(" ")),h("td",{},x.text),h("td",{class:"small"},Lspeaker(x.speaker_id)),h("td",{},x.reading_excluded?badge("읽기 옵션으로 제외","warn"):x.audio?audioEl(x.audio.id):badge("미생성")),h("td",{},x.audio?`${x.audio.duration_ms}ms`:""),h("td",{},h("button",{class:"secondary",onclick:async()=>{await POST(`/api/editions/${edId}/s8/segments/${x.localized_segment_id}/regenerate`);toast("재생성 예약");refresh();}},"재생성")))});
  const draw=async(sc)=>{sc=sc||["*"];if(anyScope(sc,"voices:"))inc.reset();  // approved voice changed: which clip a row uses may change
   const full=inc.full;const r=await (full?GET:GETq)(`/api/editions/${edId}/s8?`+q({offset:off,limit:LIM,item_offset:ioff,item_limit:PAGE,since:inc.since}));
   {const c=pageClamp(off,r.total_spoken),ci=pageClamp(ioff,r.items_total);if(c!==off||ci!==ioff){off=c;ioff=ci;inc.reset();return draw(["*"]);}}
   inc.set(r.cursor);
   const j=r.job,t=r.tts||{},pl=t.plan||{};
   headS.set([j&&[j.state,j.waiting_reason,j.stage,j.completed_units,j.total_units,ttsSig(j.activity),j.crash_stop,j.detail],r.total_spoken,t.failed,pl.synth,t.rtf,t.samples],()=>[
     h("div",{class:"row"},j?stateBadge(j.state,j.waiting_reason):null,j&&j.stage==="S8"?progress(j.completed_units,j.total_units):null,`낭독 구간 ${r.total_spoken}`,
       pl.total!=null?h("span",{class:"small muted"},`· 새로 합성할 구간 ${pl.synth} · 재사용 ${pl.reuse}`):null,t.failed?badge(`건너뜀 ${t.failed}`,"bad"):null,
       h("span",{class:"small muted"},`· ${t.model||""} · 배치 ${t.batch==="auto"?"자동(CPU 1)":t.batch}`)),
     j&&j.stage==="S8"&&j.state==="running"&&j.activity?h("div",{class:"ttsbox"},ttsLine(j.activity,{state:j.state})):null,
     j&&j.stage==="S8"&&j.crash_stop?h("div",{class:"ttsbox"},jobStatus(j,d.id)):null,
     j&&j.stage==="S8"&&j.state!=="running"&&!j.crash_stop&&t.rtf!=null?h("div",{class:"small muted"},`최근 실측 속도: 실제 시간의 ${t.rtf}배 (${t.samples}개 구간)`):null]);
   const fl=r.flags||{},ready=!!(j&&j.stage==="S8"&&j.state==="waiting_review"&&j.waiting_reason==="waiting_audio_review");
   bulkS.set([fl.acceptable,fl.failed,fl.accepted,ready],()=>[
     fl.acceptable?h("button",{id:"s8-accept-all",disabled:!ready,title:ready?"":"본편 TTS가 끝나 검토 대기가 되면 누를 수 있습니다",onclick:async()=>{
       if(!confirm(`${fl.acceptable}개 구간을 '문제 없음 처리'로 승인합니다.`+(fl.failed?`\n음성 생성 실패 ${fl.failed}개는 오디오가 없어 승인 대상에서 빠집니다 – [재생성]하세요.`:"")))return;
       const x=await POST(`/api/editions/${edId}/s8/items/accept-all`);
       toast(`${x.accepted}개 승인`+(x.failed_left?` · 음성 생성 실패 ${x.failed_left}개는 [재생성]이 필요합니다`:""),x.failed_left>0);refresh();}},`표시된 구간 모두 승인(${fl.acceptable}개)`):null,
     fl.acceptable&&!ready?h("span",{class:"small muted"},"본편 TTS 진행 중 – 끝나고 검토 대기가 되면 일괄 승인할 수 있습니다"):null,
     fl.failed?h("span",{class:"small warnc"},`음성 생성 실패 ${fl.failed}개는 일괄 승인에서 빠집니다 – [재생성]하세요`):null,
     fl.accepted?h("span",{class:"small muted"},`승인한 구간 ${fl.accepted}개 (아래 원문/번역문 표에서 다시 들을 수 있습니다)`):null]);
   if(full){items.clear();rows.clear();items.update(r.items,{initial:true});rows.update(r.rows,{initial:true});}
   else{items.update(r.items,{keys:r.item_keys});rows.update(r.rows,{keys:r.keys||[]});}
   pg.show(off,r.total_spoken,"아직 낭독 구간이 없습니다");ipg.show(ioff,r.items_total,"표시된 구간이 없습니다");};
  const rdC=readingCard(d,{compact:true});
  area.append(rdC,h("div",{class:"card"},headS,h("h3",{},"자동 검사에서 표시된 구간"),bulkS,items.table,ipg),h("div",{class:"card"},h("h3",{},"원문/번역문 ↔ 음성 구간"),rows.table,pg));
  await draw();sub=Live.on([`s8:${edId}`,`jobs:${d.id}`,`voices:${edId}`,`book:${d.id}`],sc=>{if(anyScope(sc||["*"],"book:")){inc.reset();rdC.reload();}return draw(sc);},{debounce:600});}

async function revS9(area,d,edId){let sub,first=true;
  const parts=liveTable(["파트","권·화","길이(PCM/MP3)","문장","검증","예외","파일"],{key:p=>p.id,render:p=>h("tr",{},h("td",{},p.base_name),h("td",{},`${p.volume_ordinal}권 · ${p.chapter_ordinal||"?"}화`),h("td",{},`${mmss(p.duration_ms)} / ${mmss(p.probe_duration_ms)}`),h("td",{class:"small mono"},`${p.segment_count} (${p.first_segment_id} ~ ${p.last_segment_id})`),
     h("td",{},badge(L("part_status",p.status),p.status==="ok"?"ok":"bad"),(p.verification.problems||[]).length?h("div",{class:"small bad"},p.verification.problems.map(Lreason).join("; ")):null,p.verification.reused?badge("재사용"):null),h("td",{class:"small"},p.exception_reason||""),
     h("td",{},h("a",{class:"btn secondary",href:`/api/media/part/${p.id}.mp3`,download:""},"MP3"),h("a",{class:"btn secondary",href:`/api/media/part/${p.id}.vtt`,download:""},"VTT"),h("a",{class:"btn secondary",href:`#/book/${d.id}/audio/${p.id}/0`},"재생")))});
  const draw=async()=>{const r=await (first?GET:GETq)(`/api/editions/${edId}/audio`);parts.update(r.parts,{initial:first});first=false;};
  area.append(h("div",{class:"card"},h("div",{class:"row"},h("button",{onclick:async()=>{await POST(`/api/editions/${edId}/s9/repackage`);toast("S9만 재패키징 (TTS 재합성 없음)");}},"재패키징"),h("a",{href:`#/book/${d.id}/editions`},"분할/비트레이트 설정")),parts.table));
  await draw();sub=Live.on([`s9:${edId}`,`book:${d.id}`],draw,{debounce:800});}

// ------------------------------------------------------------ S2P acting analysis (S3 panel, TASK-077)
async function perfPreview(d,it,btn){const box=btn.closest(".perf-row");let out=box.querySelector(".perf-preview");if(!out){out=h("div",{class:"perf-preview small"});box.append(out);}
  btn.disabled=true;try{const r=await POST(`/api/books/${d.id}/performance/segments/${it.segment_id}/preview`);out.replaceChildren(h("div",{},"지시: ",r.instruction),h("div",{class:"muted"},"합성 중…"));
   const got={};for(let k=0;k<60&&Object.keys(got).length<2;k++){for(const [m,tid] of Object.entries(r.tasks)){if(got[m])continue;
     const x=await fetch(`/api/tts-preview/${tid}`,{headers:{"X-NTS-Client":"1"}});if((x.headers.get("content-type")||"").startsWith("audio/")){got[m]={url:URL.createObjectURL(await x.blob()),st:x.headers.get("X-Preview-State")};}
     else{const j=await x.json();if(j.state==="failed"){got[m]={err:j.error||"실패"};}}}
    if(Object.keys(got).length<2)await new Promise(z=>setTimeout(z,2000));}
   out.replaceChildren(h("div",{},"지시: ",r.instruction),...["instruction","off"].map(m=>{const g=got[m];const lab=m==="instruction"?"연기 지시 있음":"지시 없음";
     return h("div",{class:"row"},h("b",{},lab),!g?h("span",{class:"muted"},"아직 합성되지 않음(클라우드 대기 중)"):g.err?h("span",{class:"bad"},g.err):h("audio",{controls:true,src:g.url}),
      g&&g.st==="done_without_instruction"?h("span",{class:"warnc"},"클라우드가 아닌 워커가 만들어 지시가 반영되지 않음"):null);}));}
  catch(e){toast(e.message||String(e));}finally{btn.disabled=false;}}
function perfCard(d,getChars){let filt="all",off=0,sub;const box=h("div",{class:"card",id:"perf-card"});const LIM=PAGE;const pg=pager(o=>{if(pg.contains(document.activeElement))document.activeElement.blur();off=o;Live.now(sub);},{id:"perf-pager"});
  const run=async(fn)=>{try{await fn();}catch(e){toast(e.message||String(e));}Live.now(sub);};
  const spanChips=it=>h("div",{class:"perf-spans"},...it.spans.map(s=>h("span",{class:"perf-span",title:s.d||""},h("span",{class:"perf-span-text"},"[",s.text,"]"),
    h("span",{class:"small muted"},L("perf_emotion",s.e),s.i!=null?` ${s.i}`:"",s.sup?` · 억제 ${s.sup}`:"",s.d?` · ${s.d}`:""))));
  const editor=it=>{const chars=getChars();const e=sel(Lopts("perf_emotion",Object.keys(LABELS.perf_emotion)),it.e||"neutral"),
     i=sel([["0","0"],["1","1"],["2","2"],["3","3"]],String(it.i??1)),sp=sel([["0","억제 0"],["1","억제 1"],["2","억제 2"],["3","억제 3"]],String(it.sup??0)),
     hid=sel([["","숨은 감정 없음"],...Lopts("perf_emotion",Object.keys(LABELS.perf_emotion))],it.hid||""),inn=sel([["","의도 -"],...Lopts("intent",Object.keys(LABELS.intent))],it.in||""),
     gap=sel(Lopts("gap",Object.keys(LABELS.gap)),it.gap||"normal"),dr=h("input",{value:it.d||"",placeholder:"연기 지시(짧게, 예: 낮고 차갑게)",maxlength:80}),
     cut=h("input",{class:"perf-cut",value:it.spans.map(s=>s.text).join("|"),title:"'|' 로 구간을 나누거나 지워서 합칩니다. 글자는 바꾸지 마세요."}),
     labs=it.spans.map(s=>sel(Lopts("perf_emotion",Object.keys(LABELS.perf_emotion)),s.e)),labBox=h("span",{},...labs);
    return h("div",{class:"perf-edit"},h("div",{class:"row"},e,i,sp,hid,inn,gap,dr),h("div",{class:"row"},h("span",{class:"small"},"구간: "),cut),h("div",{class:"row small"},"구간별 감정: ",labBox),
     h("button",{onclick:()=>run(async()=>{const parts=cut.value.split("|");if(parts.join("")!==it.text)throw new Error("구간 표시('|') 외에 글자가 바뀌었습니다");
       const bounds=[];let k=0;for(const p of parts.slice(0,-1)){k+=[...p].length;bounds.push(k);}
       const same=bounds.join()===it.spans.slice(0,-1).map(s=>s.b).join();
       await POST(`/api/books/${d.id}/performance/segments/${it.segment_id}`,{e:e.value,i:+i.value,sup:+sp.value,hid:hid.value||null,in:inn.value||null,gap:gap.value,d:dr.value,
         ...(same?{span_labels:labs.map(x=>({e:x.value}))}:{bounds})});toast("저장 – 이 대사만 다시 합성 대상이 됩니다");})},"연기 저장"),
     it.locked?h("button",{class:"secondary",onclick:()=>run(()=>POST(`/api/books/${d.id}/performance/segments/${it.segment_id}/unlock`))},"잠금 해제(다시 분석 허용)"):null);};
  const row=it=>{const chars=getChars();const open=slot("div");let shown=false;
    return h("div",{class:"perf-row"+(it.needs_review?" warn":"")},h("div",{class:"small muted"},`#${it.sequence} · 구역 ${it.zone_id||"-"}`,it.zone&&it.zone.participants.length?` · 참여 ${it.zone.participants.map(x=>Lspeaker(x,chars)).join(", ")}`:""),
     h("div",{},h("b",{},Lspeaker(it.speaker_id,chars)),it.speaker_locked?badge("사용자 확정","ok"):null,it.listener_ids.length?` → ${it.listener_ids.map(x=>Lspeaker(x,chars)).join(", ")}`:"",
      it.confidence!=null?h("span",{class:"small muted"},` · 신뢰도 ${it.confidence}`):null,it.evidence?h("span",{class:"small muted"},` · ${L("speaker_evidence",it.evidence)}`):null,
      it.suggested_speaker?h("span",{}," ",badge(`제안: ${Lspeaker(it.suggested_speaker,chars)}`,"warn"),h("button",{class:"secondary",onclick:()=>run(()=>POST(`/api/books/${d.id}/performance/segments/${it.segment_id}/accept-speaker`))},"제안 화자 적용")):null,
      it.review_reason?h("span",{class:"small"}," ",Lreason(it.review_reason)):null,it.locked?badge("연기 수정됨(잠금)","ok"):null),
     h("div",{class:"small"},L("perf_emotion",it.e||"neutral"),` 강도 ${it.i??1}`,it.sup?` · 억제 ${it.sup}`:"",(it.e2||[]).length?` · 보조 ${it.e2.map(x=>L("perf_emotion",x)).join(", ")}`:"",
      it.hid?` · 숨은 감정 ${L("perf_emotion",it.hid)}`:"",it.in?` · 의도 ${L("intent",it.in)}`:"",it.at?` · 태도 ${L("attitude",it.at)}`:"",it.tr&&it.tr!=="steady"?` · ${L("transition",it.tr)}`:"",
      it.gap&&it.gap!=="normal"?` · 앞 간격 ${L("gap",it.gap)}`:"",it.d?h("div",{},"지시: ",it.d):null),
     spanChips(it),h("div",{class:"row"},h("button",{class:"secondary small",onclick:()=>{shown=!shown;open.set(shown,()=>shown?[editor(it)]:[]);}},"수정"),
      h("button",{class:"secondary small",title:"Alibaba 클라우드로 이 대사를 연기 지시 있음/없음 두 번 합성해 비교합니다(클라우드 글자 수 사용). 로컬 nts-worker는 연기 지시를 지원하지 않습니다.",onclick:e=>perfPreview(d,it,e.target)},"연기 미리 듣기")),open);};
  const draw=async()=>{if(box.contains(document.activeElement)&&document.activeElement.matches("input,select")&&(box.querySelector(".perf-edit")||pg.contains(document.activeElement)))return;
   const r=await GETq(`/api/books/${d.id}/performance?`+q({filter:filt,offset:off,limit:LIM}));const sm=r.summary,ru=sm.run;
   {const c=pageClamp(off,r.total);if(c!==off){off=c;return draw();}}
   const z=sm.zones||{},zt=Object.values(z).reduce((a,b)=>a+b,0),act=ru&&["queued","running","waiting_quota","waiting_credential","waiting_resource","paused"].includes(ru.status);
   box.replaceChildren(h("h3",{},"대화 구역·화자·감정·연기 구간"),
    h("p",{class:"small muted"},"대화 구역(이어지는 대사 묶음) 단위로 화자·청자·감정(겉/숨은 감정, 강도·억제, 의도)과 한 문장 안의 감정 변화(연기 구간)를 분석합니다. 사용자가 정한 화자·수정한 연기는 다시 분석해도 바뀌지 않습니다. 기존과 다른 화자는 바로 바꾸지 않고 '제안'으로 표시합니다."),
    h("div",{class:"row"},ru?badge(`${L("perf_run_status",ru.status)}${zt?` · 구역 ${z.done||0}/${zt}`:""}`,ru.status==="done"?"ok":"warn"):badge("아직 분석 안 함"),
     ru&&ru.detail?h("span",{class:"small"},Lreason(ru.detail)):null,sm.needs_review?badge(`확인 필요 ${sm.needs_review}`,"warn"):null,sm.suggestions?badge(`화자 제안 ${sm.suggestions}`,"warn"):null,
     act?null:h("button",{id:"perf-run",onclick:()=>run(async()=>{const e=await GET(`/api/books/${d.id}/performance/estimate`);if(!e.available)throw new Error(e.reason);
       if(!confirm(`대화 구역 ${e.zones}개 · 대사 ${e.utterances}줄 · 요청 약 ${e.requests}회 · 토큰 약 ${e.total_tokens_est.toLocaleString()} (${e.provider} ${e.model})${e.days_est?` · 일일 한도 기준 약 ${e.days_est}일`:""}\n${e.note}\n\n시작할까요?`))return;
       await POST(`/api/books/${d.id}/performance/run`);toast("연기 분석 시작 – 작업이 없을 때 이어서 진행됩니다");})},"대화 구역·화자·감정 다시 분석"),
     act&&ru.status!=="paused"?h("button",{class:"secondary",onclick:()=>run(()=>POST(`/api/books/${d.id}/performance/control`,{action:"pause"}))},"일시정지"):null,
     act&&ru.status==="paused"?h("button",{class:"secondary",onclick:()=>run(()=>POST(`/api/books/${d.id}/performance/control`,{action:"resume"}))},"재개"):null,
     act?h("button",{class:"secondary",onclick:()=>run(()=>POST(`/api/books/${d.id}/performance/control`,{action:"cancel"}))},"취소"):null),
    h("div",{class:"row"},"보기: ",sel([["all","전체"],["review","확인 필요"],["suggest","화자 제안"],["multi","연기 구간 2개 이상"],["locked","수정한 대사"]],filt,{onchange:e=>{filt=e.target.value;off=0;Live.now(sub);}}),
),
    ...r.items.map(row),pg);pg.show(off,r.total,"조건에 맞는 대사가 없습니다");};
  sub=Live.on([`s3:${d.id}`,`chars:${d.id}`],draw,{debounce:600});draw();box.redraw=()=>Live.now(sub);return box;}

// ------------------------------------------------------------ gender / age (S3 table, S6 cards)
const GENDER_OPTS=["male","female","unknown","mixed"],AGE_OPTS=["child","teen","young_adult","adult","middle_aged","elderly","unknown"];
function genderTip(g){const out=[];if(g.source)out.push(`출처: ${L("gender_source",g.source)}`+(g.confidence!=null?` · 확신도 ${Math.round(g.confidence*100)}%`:""));
  for(const c of g.cues||[])out.push(`${L("gender",c.gender)} ← ${L("gender_cue_source",c.source)}: ${c.cue}${c.quote&&c.quote!==c.cue?` – “${c.quote}”`:""}${c.segment_id?` [${c.segment_id}]`:""} (${Math.round((c.confidence||0)*100)}%)`);
  for(const k of ["model","ai"])if(g[k]&&g[k].gender&&g[k].gender!=="unknown")out.push(`${L("gender_source",k)}: ${L("gender",g[k].gender)}${g[k].confidence!=null?` ${Math.round(g[k].confidence*100)}%`:""}${g[k].quote?` – “${g[k].quote}”`:""}${g[k].reason?` (${g[k].reason})`:""}`);
  if(g.conflict)out.push("규칙과 AI 추정이 서로 다릅니다 – 직접 골라 주세요");
  if(!out.length)out.push("단서 없음 – 직접 골라 주세요");return out.join("\n");}
function genderBadges(g){if(!g||g.builtin)return [];const b=[];
  if(g.blocked)b.push(badge(L("gender_state","blocked"),"bad"));
  else if(g.estimated)b.push(badge(`${L("gender_state","estimated")}: ${L("gender",g.gender)}`,"warn"));
  if(!g.blocked&&g.review)b.push(badge(L("gender_state",g.conflict?"conflict":"needs_review"),"warn"));
  if(g.source==="user")b.push(badge(L("gender_state","user"),"ok"));
  else if(g.source&&!g.blocked&&!g.estimated)b.push(h("span",{class:"small muted"},`${L("gender_source",g.source)}${g.confidence!=null?` ${Math.round(g.confidence*100)}%`:""}`));
  return b;}
/* select 남/여/알 수 없음/집단·혼성 + 연령; a change is the user's decision (source 'user', never re-estimated). */
function genderCell(d,c,g,after){const gv=(c.gender||"unknown"),av=(c.age||"unknown");
  const gs=sel(Lopts("gender",GENDER_OPTS),gv,{class:"gsel","aria-label":"성별",onchange:async e=>{await PATCH(`/api/books/${d.id}/characters/${c.id}`,{gender:e.target.value});toast(`${c.name}: 성별 ${L("gender",e.target.value)} (직접 지정)`);after&&after();}});
  const as=sel(Lopts("age",AGE_OPTS),av,{class:"gsel","aria-label":"연령",onchange:async e=>{await PATCH(`/api/books/${d.id}/characters/${c.id}`,{age:e.target.value});after&&after();}});
  return h("div",{class:"gcell",title:genderTip(g||{})},gs,as,h("div",{class:"small"},...genderBadges(g)));}

// ------------------------------------------------------------ voices (S6/S7)
function voiceBasis(d,r){const b=r.prompt_basis||{};if(r.character_id==="narrator"||r.character_id==="system")return null;const inf=b.inferred||{};
  const ev=(b.evidence||[]);const est=[];
  for(const k of ["gender","age"])if(inf[k])est.push(`${k==="gender"?"성별":"나이"}: ${L(k,inf[k])} (${L("inferred_source",inf[k+"_source"])})`);
  if(b.scene_role)est.push("대사 분위기: "+b.scene_role);
  return h("div",{class:"basis small"},r.auto_speaker?badge("자동 생성 화자(장면)","warn"):r.provisional?badge("이름 없는 인물","warn"):null,
   h("div",{},h("b",{},"본문 근거 "),ev.length?ev.map(t=>h("span",{class:"chip"},L("trait_category",t.category),": “",t.quote,"”",h("span",{class:"muted"}," ",L("trait_origin",t.origin)))):h("span",{class:"muted"},"없음 – ",h("a",{href:`#/book/${d.id}/review/S3`},"S3 인물 관리에서 추가"))),
   h("div",{},h("b",{},"추정 "),est.length?est.join(" · "):h("span",{class:"muted"},"없음"),(b.profile||[]).length?h("div",{class:"muted"},"프로필(모델 추정): "+b.profile.join(" / ")):null));}
async function bookVoices(body,d,ed){if(!ed){body.append(h("p",{},"활성 언어판이 아직 없습니다."));return;}let sub,first=true;const refresh=()=>Live.now(sub);
  const headS=slot("div",{class:"card"});const cards=liveList(h("div",{}),{key:r=>r.character_id,render:r=>{const pr=h("textarea",{},r.candidates.length?r.candidates[r.candidates.length-1].prompt:r.auto_prompt);const ex=h("input",{placeholder:"추가 지시(예: 더 낮은 톤, 느리게)",style:"min-width:300px"});
    const g=r.gender||{};const gc=g.builtin?null:genderCell(d,{id:r.character_id,name:r.name,gender:g.value,age:g.age_value},g,refresh);
    return h("div",{class:"card"+(g.needs_review?" gneed":"")},h("div",{class:"row"},h("b",{},r.name),h("span",{class:"mono small"},r.character_id),`낭독 ${r.spoken_chars}자 / ${r.segments}구간`,r.approved?(r.approved.stale?badge(`승인 v${r.approved.version} – 재승인 필요(성별·프로필 변경)`,"warn"):badge(`승인 v${r.approved.version}`,"ok")):badge("미승인","warn"),r.pending_request?badge("재생성 대기중","warn"):null,r.needs_new_sample?badge("샘플 재생성 필요(설정 변경)","warn"):null),
     gc?h("div",{class:"row"},h("span",{class:"small"},"성별·연령"),gc,g.blocked?h("span",{class:"small bad"},"성별을 고르기 전에는 샘플을 만들지 않습니다"):null):null,
     r.profile&&r.profile.description?h("div",{class:"small muted"},r.profile.description):null,
     voiceBasis(d,r),
     h("details",{},h("summary",{},"설계 프롬프트 편집 / 재생성"),pr,h("div",{class:"row"},ex,h("button",{class:"secondary",title:"현재 묘사 근거로 만든 자동 프롬프트로 되돌립니다",onclick:()=>{pr.value=r.auto_prompt;}},"자동 프롬프트 다시 만들기"),h("button",{onclick:async()=>{await POST(`/api/editions/${ed.id}/voices/${r.character_id}/regenerate`,{prompt:pr.value,extra_instruction:ex.value});toast("재생성 예약 (기존 후보 보존)");refresh();}},"재생성"))),
     h("table",{},...r.candidates.map(c=>h("tr",{},h("td",{},h("input",{type:"radio",name:"sel_"+r.character_id,checked:!!c.selected,disabled:!c.valid,onchange:async()=>{await POST(`/api/editions/${ed.id}/voices/select`,{candidate_id:c.id});refresh();}})),
       h("td",{},c.valid?badge("유효","ok"):badge("제외: "+Lreason(c.invalid_reason||""),"bad"),c.status==="approved"?badge(L("voice_status","approved"),"ok"):null,
        c.gender_mismatch?badge(L("gender_verdict","mismatch")+(c.quality.user_selected?" – 직접 선택":" – 일괄 승인 제외"),"bad"):null,c.current===false?badge("이전 설정 샘플","warn"):null,
        h("div",{class:"small muted"},`seed ${c.seed} · ${c.model} · ${c.duration_ms}ms`),
        c.quality.engine?h("div",{class:"small muted engine"},c.quality.engine.engine==="alibaba"?`만든 엔진: 클라우드(Alibaba) · 시스템 목소리 ${c.quality.engine.system_voice||"-"} + 설계 지시문(instruction) · ${c.quality.engine.tts_model||""}`:`만든 엔진: ${c.quality.engine.worker||"nts-worker"} (로컬 목소리 설계${c.quality.engine.device?` · ${c.quality.engine.device}`:""})`):null,
        c.quality.gender_check?h("div",{class:"small muted",title:`기대 성별 ${L("gender",c.quality.gender_check.expected_gender||"unknown")} · 불확실 구간 ${(c.quality.gender_check.band_hz||[]).join("–")}Hz · ${c.quality.gender_check.attempt}번째 생성`},`기본 주파수 ${c.f0_hz!=null?c.f0_hz+" Hz":"측정 불가"} · ${L("gender_verdict",c.quality.gender_check.verdict)}`):null),
       h("td",{},...c.samples.map(s=>h("div",{},badge(s.sample_kind==="reference"?"기준(ref)":"시험"),h("span",{class:"small"},s.text),h("audio",{controls:true,preload:"none",src:`/api/media/sample/${s.id}.wav`})))),
       h("td",{class:"small"},(c.quality.issues||[]).map(i=>L("sample_kind",i.sample)+": "+i.issues.map(x=>L("audio_issue",x)).join(", ")).join("; "))))));}});
  let onlyG=false,lastV=null;
  const draw=async()=>{const v=await (first?GET:GETq)(`/api/editions/${ed.id}/voices`);lastV=v;const tts=v.tts;const gn=(v.gender_review||[]).length;
   headS.set([tts.supported,v.job&&[v.job.state,v.job.waiting_reason],v.emotion_note,v.missing_approvals,v.gender_review,v.gender_blocked,v.gender_mismatch,onlyG],()=>[
    h("div",{class:"row gsum"},gn?badge(`성별 확인 필요 ${gn}명`,"warn"):badge("성별 확인 완료","ok"),(v.gender_blocked||[]).length?badge(`성별 미정으로 샘플 보류 ${v.gender_blocked.length}명`,"bad"):null,(v.gender_mismatch||[]).length?badge(`성별 불일치 의심 ${v.gender_mismatch.length}명`,"bad"):null,
     h("label",{class:"small"},h("input",{type:"checkbox",id:"gfilter",checked:onlyG,onchange:e=>{onlyG=e.target.checked;cards.update(onlyG?lastV.rows.filter(x=>x.gender&&x.gender.needs_review):lastV.rows,{initial:true});draw();}})," 성별 확인 필요만 보기"),
     h("span",{class:"small muted"},"성별이 정해지지 않은 인물은 목소리 설계 모델이 임의로 고르므로 샘플을 만들지 않습니다. 생성된 샘플은 기본 주파수(F0)로 성별을 검사해 어긋나면 시드를 바꿔 다시 만듭니다.")),
    h("div",{class:"row"},`언어판: ${ed.language_name}`,tts.supported===true?badge("Qwen3-TTS 지원 확인","ok"):tts.supported===false?badge("TTS 미지원 → "+L("run_state","waiting_tts_language"),"bad"):badge("지원 여부 확인 전","warn"),v.job?stateBadge(v.job.state,v.job.waiting_reason):null,
     h("button",{onclick:async()=>{const r=await POST(`/api/editions/${ed.id}/voices/approve-all`);toast(`승인 ${r.approved.length}명${r.excluded.length?`, 제외 ${r.excluded.length}: `+r.excluded.map(x=>Lspeaker(x.character_id)+": "+Lreason(x.reason)).join("; "):""}${r.missing.length?`, 미승인 ${r.missing.join(",")}`:" – S8 시작"}`,r.missing.length>0);refresh();}},"저장 / 일괄 승인"),
     h("button",{class:"secondary",onclick:async()=>{await POST(`/api/editions/${ed.id}/tts-language/recheck`);toast("S6 재확인 예약");refresh();}},"지원 재확인/샘플 생성 재개")),
    h("p",{class:"small muted"},v.emotion_note),v.missing_approvals.length?h("p",{class:"small warnc"},"승인이 필요한 화자: "+v.missing_approvals.map(x=>Lspeaker(x)).join(", ")):h("p",{class:"small ok"},"필요한 모든 화자 승인됨")]);
   cards.update(onlyG?v.rows.filter(x=>x.gender&&x.gender.needs_review):v.rows,{initial:first});first=false;};
  body.replaceChildren(headS,cards.container);
  await draw();sub=Live.on([`voices:${ed.id}`,`jobs:${d.id}`,`chars:${d.id}`],draw,{debounce:700});}

// ---------------------------------------------------------------- editions
async function bookEditions(body,d){let sub,first=true;const refresh=()=>Live.now(sub);const langIn=h("input",{list:"langs2",placeholder:"새 결과 언어 (이름/BCP 47)"});const dl=h("datalist",{id:"langs2"});const st=sel([["faithful","충실"],["localized","현지화"]],"faithful");
  langIn.addEventListener("input",async()=>{const r=await GET("/api/languages?"+q({q:langIn.value}));dl.replaceChildren(...r.map(x=>h("option",{value:x.code},`${x.name_ko} / ${x.name_en} · TTS ${x.tts.supported===false?"미지원":x.tts.supported?"지원":"확인 전"}`)));});
  // Cards keep their settings inputs while a refresh shows new job/translation state (editing protection).
  const cards=liveList(h("div",{}),{key:e=>e.id,render:e=>{const s=e.settings;const f={part_mode:sel([["duration","시간 기준"],["size","크기 기준"]],s.part_mode),part_target_minutes:h("input",{type:"number",value:s.part_target_minutes,style:"width:70px"}),part_target_mb:h("input",{type:"number",value:s.part_target_mb,style:"width:70px"}),part_grouping:sel([["chapter","화 단위 파트"],["volume","권 안에서 화 묶기"]],s.part_grouping),bitrate_kbps:h("input",{type:"number",value:s.bitrate_kbps,style:"width:70px"}),sample_rate:h("input",{type:"number",value:s.sample_rate,style:"width:80px"})};const stl=sel([["faithful","충실"],["localized","현지화"]],e.style);
    return h("div",{class:"card"},h("div",{class:"row"},h("b",{},e.language_name),badge(e.status==="active"?"활성":"비활성(보존)",e.status==="active"?"ok":""),e.identity?badge("원문 그대로"):null,e.translation_completed?badge("번역 완료","ok"):null,e.audiobook_completed?badge("MP3 완료","ok"):null,e.job?stateBadge(e.job.state,e.job.waiting_reason):null,
      e.tts.supported===false?badge("TTS 미지원 – 번역 TXT만 제공","warn"):null,
      e.status!=="active"?h("button",{class:"secondary",onclick:async()=>{await POST(`/api/books/${d.id}/editions`,{target_language:e.target_language});route();}},"활성화"):null,
      h("a",{class:"btn secondary",href:`/api/books/${d.id}/stages/S5/zip?`+q({edition_id:e.id})},"번역본 ZIP"),e.s9_snapshot_id?h("a",{class:"btn secondary",href:`#/book/${d.id}/audio`},"오디오"):null,
      e.status!=="active"?h("button",{class:"danger",onclick:async()=>{const imp=await GET(`/api/editions/${e.id}/delete-impact`);const c=prompt(`삭제 영향: ${Math.round(imp.bytes/1048576)}MB, 스냅샷 ${imp.snapshots}, MP3 ${imp.mp3_parts}, 음성 ${imp.voice_versions}.\n삭제하려면 언어 코드(${e.target_language})를 입력하세요.`);if(c===null)return;await DEL(`/api/editions/${e.id}?`+q({confirm:c}));refresh();}},"언어판 삭제"):null),
     h("div",{class:"row small"},"문체 ",stl," | MP3: ",f.part_mode," 목표 ",f.part_target_minutes,"분 / ",f.part_target_mb,"MB ",f.part_grouping," 비트레이트 ",f.bitrate_kbps,"kbps 샘플레이트 ",f.sample_rate,
      h("button",{onclick:async()=>{const v={style:stl.value};for(const [k,el] of Object.entries(f))v[k]=el.type==="number"?Number(el.value):el.value;await PATCH(`/api/editions/${e.id}/settings`,v);toast("저장됨 (분할 설정만 바꾸면 S9만 재생성)");refresh();}},"설정 저장")));}});
  body.replaceChildren(h("div",{class:"card"},h("h3",{},"언어판 전환/추가 (확정된 원문 S1~S3 재사용, 원문 재분석 없음)"),h("div",{class:"row"},langIn,dl,st,h("button",{onclick:async()=>{await POST(`/api/books/${d.id}/editions`,{target_language:langIn.value,style:st.value});toast("활성 언어 전환 – 이전 언어판은 비활성으로 보존");route();}},"이 언어로 전환/생성")),h("p",{class:"small muted"},"책당 활성 결과 언어는 1개입니다. 다른 언어판의 번역문·음성·MP3는 삭제되지 않고 계속 열람·재생·다운로드할 수 있습니다.")),cards.container);
  const draw=async()=>{const eds=await (first?GET:GETq)(`/api/books/${d.id}/editions`);cards.update(eds,{initial:first});first=false;};
  await draw();sub=Live.on([`book:${d.id}`,`jobs:${d.id}`],draw,{debounce:800});}

async function bookSettings(body,d){const s=d.settings;const mode=sel([["rules","규칙 기반(기본)"],["rules+groq","규칙 + Groq 보정 제안"]],s.preprocess_mode);
  const autoSp=h("input",{type:"checkbox",checked:s.auto_assign_speakers!==false});
  body.replaceChildren(h("div",{class:"card"},h("h3",{},"처리 설정 (텍스트 AI 모델은 설정 화면 '단계별 경로', TTS 모델은 .env)"),h("div",{class:"row"},"S1 전처리 방식: ",mode,h("button",{onclick:async()=>{await PATCH(`/api/books/${d.id}/settings`,{preprocess_mode:mode.value});toast("저장됨 – 다음 전처리 실행부터 적용");}},"저장")),
   h("div",{class:"row"},h("label",{},autoSp," S3: 화자를 특정하지 못한 대사는 자동 배정(문맥 후보 또는 '이름 없는 인물 – 장면 N')하고 확정을 막지 않음"),h("button",{onclick:async()=>{await PATCH(`/api/books/${d.id}/settings`,{auto_assign_speakers:autoSp.checked});toast("저장됨 – 다음 S3 검토 목록 생성부터 적용");}},"저장")),
   h("p",{class:"small muted"},"Groq 보정은 제안만 만들며 승인 전에는 적용되지 않습니다. 번역 문체·MP3 분할 설정은 '언어판 전환/추가' 탭에서 언어판별로 지정합니다.")));}

async function bookUsage(body,d){let first=true;const note=slot("p",{class:"small muted"});
  const nz=g=>g.neurons_est===undefined?"-":`${g.neurons_est}${g.requests_with_unknown_neurons?` (+unknown ${g.requests_with_unknown_neurons})`:""}`;
  const prov=liveTable(["공급자","요청","성공","입력 토큰","출력 토큰","usage unknown","neurons(추정)"],{key:g=>g.provider,render:g=>h("tr",{},h("td",{},L("text_provider",g.provider)),h("td",{},g.requests),h("td",{},g.ok),h("td",{},g.prompt_tokens),h("td",{},g.completion_tokens),h("td",{},g.requests_with_unknown_usage),h("td",{},nz(g)))});
  const sum=liveTable(["공급자","단계","용도","모델","요청","성공","입력 토큰","출력 토큰","usage unknown","neurons(추정)"],{key:g=>[g.provider,g.stage,g.purpose,g.model].join("|"),render:g=>h("tr",{},h("td",{},L("text_provider",g.provider)),h("td",{},g.stage),h("td",{},L("purpose",g.purpose)),h("td",{class:"mono"},g.model),h("td",{},g.requests),h("td",{},g.ok),h("td",{},g.prompt_tokens),h("td",{},g.completion_tokens),h("td",{},g.requests_with_unknown_usage),h("td",{},nz(g)))});
  const reqs=liveTable([],{key:x=>x.id,render:x=>h("tr",{},h("td",{class:"small"},fmtTime(x.started_at)),h("td",{},L("text_provider",x.provider)),h("td",{},x.stage),h("td",{},L("purpose",x.purpose)),h("td",{class:"mono small"},x.model),h("td",{},x.status),h("td",{},`${x.prompt_tokens}/${x.completion_tokens}`),h("td",{},x.neurons_est===""?"":`${x.neurons_est} n`),h("td",{},x.latency_ms+"ms"))});
  const summ=h("summary",{});const src=slot("p",{class:"small muted"});
  body.replaceChildren(h("div",{class:"card"},h("h3",{},"텍스트 AI 사용량 – 공급자별"),h("div",{class:"scroll-x"},prov.table),src),h("div",{class:"card"},h("h3",{},"단계·모델별"),note,h("div",{class:"scroll-x"},sum.table)),h("div",{class:"card"},h("details",{},summ,h("div",{class:"scroll-x"},reqs.table))));
  const draw=async()=>{const r=await (first?GET:GETq)(`/api/books/${d.id}/usage`);note.set(r.summary.note,()=>r.summary.note||"");src.set(r.summary.neurons_price_source,()=>"neurons는 "+(r.summary.neurons_price_source||"")+" 기준 추정치이며 실제 과금이 아닙니다.");prov.update(r.summary.providers||[],{initial:first});sum.update(r.summary.groups,{initial:first});reqs.update(r.rows,{initial:first});summ.textContent=`요청 내역 (최근 ${r.rows.length})`;first=false;};
  await draw();Live.on([`usage:${d.id}`],draw,{debounce:1000});}

async function bookLogs(body,d){const box=h("div",{});body.replaceChildren(box);const kinds=["errors","progress","app"];let kind="progress",lsub=null;
  const draw=async()=>{if(lsub)Live.off(lsub);
   const lg=pagedLog(kind,{book_id:d.id},e=>h("tr",{},h("td",{class:"small"},fmtTime(e.timestamp)),h("td",{},badge(e.event_type,e.level==="ERROR"?"bad":"")),h("td",{class:"small"},e.stage_id||""),h("td",{class:"small"},e.message||"",e.error_id?" "+e.error_id:"",e.completed_units!=null?` ${e.completed_units}/${e.total_units}`:"")),[],"book-logs-pager");
   box.replaceChildren(h("div",{class:"tabs"},...kinds.map(k=>h("a",{href:"javascript:void 0",class:k===kind?"active":"",onclick:()=>{kind=k;draw();}},{errors:"오류",progress:"진행",app:"운영"}[k]))),h("a",{class:"btn secondary",href:"/api/logs/download?"+q({kind,book_id:d.id})},"JSONL 다운로드"),
    h("div",{class:"small muted"},"최근 순 – 새 기록이 생기면 지금 페이지를 자동으로 다시 읽습니다."),lg.tbl.table,lg.pg);
   await lg.load(true);lsub=lg.sub();};
  await draw();}

// ------------------------------------------------------------------ player
async function bookAudio(body,d,ed,partId,startMs){const eds=d.editions_detail.filter(e=>e.s9_snapshot_id);if(!eds.length){body.append(h("p",{},"아직 완성된 MP3가 없습니다."));return;}
  let curEd=(partId&&eds.find(()=>true))?null:null;const edSel=sel(eds.map(e=>[e.id,`${e.language_name}${e.status==="active"?" (활성)":" (비활성 보존)"}`]),(ed&&ed.s9_snapshot_id)?ed.id:eds[0].id);
  const tree=h("div",{}),player=h("audio",{controls:true,preload:"metadata"}),panel=h("div",{class:"cuepanel"}),title=h("div",{class:"small"});let parts=[],cues=[],idx=-1;
  const loadEd=async(edId)=>{const r=await GET(`/api/editions/${edId}/audio`);parts=r.parts;const vols={};for(const p of parts){(vols[p.volume_ordinal]=vols[p.volume_ordinal]||{});(vols[p.volume_ordinal][p.chapter_ordinal]=vols[p.volume_ordinal][p.chapter_ordinal]||[]).push(p);}
   tree.replaceChildren(h("ul",{class:"tree"},...Object.entries(vols).map(([v,chs])=>h("li",{},`${v}권`,h("ul",{},...Object.entries(chs).map(([c,ps])=>h("li",{},`${c}화`,h("ul",{},...ps.map(p=>h("li",{},h("a",{href:"javascript:void 0",onclick:()=>play(parts.indexOf(p),0)},`${p.base_name} (${mmss(p.duration_ms)})`)," ",h("a",{href:`/api/media/part/${p.id}.mp3`,download:""},"mp3")," ",h("a",{href:`/api/media/part/${p.id}.vtt`,download:""},"vtt")))))))))));};
  const play=async(i,ms)=>{if(i<0||i>=parts.length)return;idx=i;const p=parts[i];const t=await GET(`/api/parts/${p.id}/timings`);cues=t.cues;player.src=`/api/media/part/${p.id}.mp3`;title.textContent=`${p.base_name} · ${p.volume_ordinal}권 ${p.chapter_ordinal||"?"}화`;
   panel.replaceChildren(...cues.map(c=>{const el=h("div",{class:"cue",onclick:()=>{player.currentTime=c.start_ms/1000;player.play();}},h("span",{class:"mono small muted"},mmss(c.start_ms)+" "),c.localized_text||"");c._el=el;return el;}));
   player.addEventListener("loadedmetadata",()=>{player.currentTime=(ms||0)/1000;player.play().catch(()=>{});},{once:true});try{localStorage.setItem("resume_"+d.id,JSON.stringify({part:p.id,ms:ms||0}));}catch(e){}};
  player.addEventListener("timeupdate",()=>{const t=player.currentTime*1000;let cur=null;for(const c of cues){if(c.start_ms<=t&&t<c.end_ms+300){cur=c;}}for(const c of cues)c._el&&c._el.classList.toggle("active",c===cur);if(cur&&cur._el&&!cur._shown){cur._el.scrollIntoView({block:"nearest"});}try{if(idx>=0)localStorage.setItem("resume_"+d.id,JSON.stringify({part:parts[idx].id,ms:Math.floor(t)}));}catch(e){}});
  player.addEventListener("ended",()=>play(idx+1,0));
  edSel.onchange=()=>loadEd(edSel.value);
  body.replaceChildren(h("div",{class:"card row"},"언어판: ",edSel,h("button",{class:"secondary",onclick:()=>{try{const r=JSON.parse(localStorage.getItem("resume_"+d.id)||"null");if(r){const i=parts.findIndex(p=>p.id===r.part);if(i>=0)play(i,r.ms);}}catch(e){}}},"이어듣기"),h("span",{class:"small muted"},"자동 연속 재생 · 문장을 누르면 그 위치로 이동합니다 (WebVTT/문장 시간 인덱스 기반)")),
   h("div",{class:"cols"},h("div",{class:"card"},tree),h("div",{class:"card",style:"grid-column:span 2"},title,player,panel)));
  await loadEd(edSel.value);
  if(partId){let i=parts.findIndex(p=>p.id===partId);if(i<0){for(const e of eds){await loadEd(e.id);i=parts.findIndex(p=>p.id===partId);if(i>=0){edSel.value=e.id;break;}}}if(i>=0)play(i,Number(startMs)||0);}}
