/* TASK-091: text-AI provider connections (opencode-style "provider connect"), model management and per-stage
   (connection, model) routes on the settings screen; one card per connection on the worker screen.
   Keys are only ever typed in (password fields) and shown masked – there is no way to read one back.
   TASK-092: the DB is the only source – nothing is read from .env (no import / re-import / '.env 순서로 되돌리기'). */
const TextAI=(()=>{
  const PURPOSE_KO={preprocess:"S1 전처리 보정",analysis:"S2 분석",translation:"S4 번역",alignment:"S4 정렬"};
  const keyBadge=c=>c.key_unreadable?badge("키 다시 입력 필요","bad"):!c.key_configured?badge("키 없음","bad"):
    badge(`키 ${c.key_hint||"설정됨"}`,"ok");
  const stateKo=s=>L("conn_state",s)||s;
  const stateCls=s=>s==="ready"?"ok":(s==="user_disabled"||s==="unused"||s==="overloaded"||s==="quota")?"warn":"bad";
  let data=null,routes=null,host=null,selModel=null;
  const pending={};          // purpose → unsaved route entries (kept across redraws until saved / discarded)
  const listeners={};        // name → fn, called after a saved change so other parts of the page refresh too
  function onChange(name,fn){listeners[name]=fn;}
  async function changed(){await refresh();for(const fn of Object.values(listeners)){try{await fn();}catch(e){}}}
  async function load(){[data,routes]=await Promise.all([GET("/api/text-ai/connections"),GET("/api/text-ai/routes")]);}
  async function refresh(){await load();draw();}
  function mount(el){host=el;host.replaceChildren(h("div",{class:"card"},"텍스트 AI 연결을 읽는 중…"));refresh();return host;}
  function draw(){if(!host)return;host.replaceChildren(connCard(),modelCard(),routeCard());}
  const usageLine=u=>u?`최근 24시간 ${u.requests_24h||0}회`+(u.daily_request_limit?` / 일일 ${u.daily_request_limit}`:"")+
    ` · 최근 1분 ${u.requests_last_minute||0}`+(u.rpm_limit?` / RPM ${u.rpm_limit}`:"")+(u.rate_limited_24h?` · 429 ${u.rate_limited_24h}`:"")+
    (u.overloaded_24h?` · 혼잡 ${u.overloaded_24h}`:"")+(u.neurons_today?` · 오늘 neurons ${u.neurons_today.neurons}`+(u.daily_neuron_budget?` / ${u.daily_neuron_budget}`:""):""):"";
  const summary=c=>Object.entries(c.settings||{}).filter(([k,v])=>v!==null&&v!==""&&v!==undefined).map(([k,v])=>`${data.field_ko[k]||k} ${v}${c.overrides&&k in c.overrides?"*":""}`).join(" · ");

  // ------------------------------------------------------------ 공급자 연결
  function connCard(){
    const prices=Object.entries(data.cf_neuron_prices||{});
    return h("div",{class:"card",id:"conn-card"},
      h("div",{class:"row"},h("h3",{class:"grow",style:"margin:0"},"공급자 연결"),
        h("button",{id:"conn-add",onclick:()=>form(null)},"+ 연결 추가")),
      h("p",{class:"small muted"},"같은 종류(NVIDIA·Groq·Cloudflare·OpenAI 호환)를 여러 개 등록할 수 있습니다. 사용량·한도·켜기/끄기는 연결마다 따로입니다. "+
        "키는 DB에 암호화해 저장하고 화면에는 앞뒤 몇 글자만 보입니다(키를 다시 볼 수는 없고, 바꿀 때 새 값을 넣습니다). "+
        `암호화 열쇠: ${data.secret_key_source==="env"?".env NTS_SECRET_KEY":"data/secret.key"} – 잃으면 저장된 키를 풀 수 없으니 data/와 함께 백업하세요.`),
      data.connections.length?null:h("div",{class:"now action",id:"conn-empty"},h("div",{class:"grow"},h("div",{class:"t"},"텍스트 AI 연결이 없습니다"),
        h("div",{class:"m"},"[+ 연결 추가]로 공급자 계정(키)을 등록하고, '모델 관리'에서 모델을, '단계별 경로'에서 단계마다 (연결, 모델)을 넣으세요. 그 전까지 텍스트 AI 단계는 '연결 없음'으로 기다립니다(멈추거나 실패하지 않음)."))),
      ...data.connections.map(connItem),
      prices.length&&data.connections.some(c=>c.kind==="cloudflare")?h("details",{class:"small"},h("summary",{},"Cloudflare neurons 단가표 (추정용, .env CF_NEURON_PRICES)"),
        h("table",{class:"small"},h("tr",{},h("th",{},"모델"),h("th",{},"입력 1M 토큰"),h("th",{},"출력 1M 토큰")),...prices.map(([m,r])=>h("tr",{},h("td",{class:"mono"},m),h("td",{},r.input_per_m),h("td",{},r.output_per_m))))):null);}
  function connItem(c){
    const sw=h("input",{type:"checkbox",checked:!!(c.switch&&c.switch.enabled),"data-conn-switch":c.id,onchange:async e=>{await PATCH(`/api/text-ai/connections/${c.id}`,{enabled:e.target.checked});toast(`${c.name} ${e.target.checked?"켬":"끔"}`);changed();}});
    const ck=c.check;
    return h("div",{class:"conn-item","data-conn":c.id},
      h("div",{class:"row"},h("label",{class:"row",style:"gap:.4em"},sw,h("b",{},c.name)),badge(c.kind_label),h("span",{class:"small mono muted"},c.id),
        c.used_for.length?h("span",{class:"small"},"사용: "+c.used_for.map(p=>PURPOSE_KO[p]||p).join(", ")):h("span",{class:"small muted"},"어느 단계에도 안 씀")),
      h("div",{class:"small"},keyBadge(c),c.kind==="cloudflare"&&c.account_hint?h("span",{class:"mono"},` 계정 ${c.account_hint}`):null),
      h("div",{class:"small mono wrap"},c.base_url||""),
      h("div",{class:"small muted wrap"},summary(c)),
      h("div",{class:"small"},usageLine(c.usage)),
      ck?h("div",{class:"small"},`마지막 확인 ${fmtTime(ck.checked_at)}: `,ck.ok?badge(ck.method==="call"?"호출 성공":`모델 ${c.listed_models.length}개`,"ok"):badge(L("cred_state",ck.state)||ck.state,"bad"),ck.error?h("span",{class:"muted"}," "+String(ck.error).slice(0,160)):null):null,
      h("div",{class:"row"},h("button",{class:"small","data-conn-check":c.id,onclick:async()=>{const r=await POST(`/api/text-ai/connections/${c.id}/check`);toast(r.ok?`${c.name}: 연결 확인 성공`:`${c.name}: ${L("cred_state",r.state)||r.state}`,!r.ok);changed();}},"연결 확인"),
        h("button",{class:"small secondary",onclick:()=>form(c)},"수정"),
        h("button",{class:"small secondary",onclick:()=>{selModel=c.id;draw();document.getElementById("model-card").scrollIntoView();}},"모델"),
        h("button",{class:"small danger",onclick:()=>del(c)},"삭제")));}
  async function del(c){const used=c.used_for.length?`\n이 연결을 쓰는 단계: ${c.used_for.map(p=>PURPOSE_KO[p]||p).join(", ")} – 그 단계 경로에서 빠집니다.`:"";
    if(!confirm(`'${c.name}' 연결을 삭제할까요?${used}\n사용량 기록은 남습니다.`))return;await DEL(`/api/text-ai/connections/${c.id}`);toast(`${c.name} 삭제`);changed();}
  function form(c){const add=!c;const kinds=data.kinds;let kind=add?"nvidia":c.kind;
    const ksel=sel(Object.keys(kinds).map(k=>[k,kinds[k].label]),kind,{id:"cf-kind",disabled:!add});
    const name=h("input",{id:"cf-name",value:add?"":c.name,placeholder:"예: NVIDIA 계정 B"});
    const cid=add?h("input",{id:"cf-id",placeholder:"비우면 자동(예: nvidia-2)",class:"mono"}):null;
    const key=h("input",{id:"cf-key",type:"password",autocomplete:"off",placeholder:add?"API 키":"바꿀 때만 새 키 입력 (지금 "+(c.key_hint||"없음")+")",class:"mono"});
    const acct=h("input",{id:"cf-acct",type:"password",autocomplete:"off",placeholder:add?"Cloudflare 계정 ID":"바꿀 때만 입력",class:"mono"});
    const url=h("input",{id:"cf-url",class:"mono",value:add?"":(c.base_url_custom||"")});
    const en=h("input",{type:"checkbox",id:"cf-enabled",checked:true});
    const lim=h("div",{class:"form-grid"});const fields={};
    const drawKind=()=>{kind=ksel.value;const kd=kinds[kind];url.placeholder=kd.base_url||"https://…/v1";acct.parentElement&&(acct.parentElement.style.display=kd.needs_account_id?"":"none");
      lim.replaceChildren();for(const f of kd.fields){if(f==="max_output_tokens")continue;const cur=add?"":((c.overrides||{})[f]??"");const dv=kd.settings[f];
        const ch=data.choices[f];const el=ch?sel([["",`기본값 (${dv??"-"})`],...ch.map(x=>[x,x])],String(cur)):h("input",{type:"number",step:"any",value:cur,placeholder:`기본값 ${dv??"-"}`});
        el.dataset.field=f;fields[f]=el;lim.append(h("label",{class:"small"},data.field_ko[f]||f,el));}};
    ksel.addEventListener("change",drawKind);
    const box=h("div",{class:"conn-form"},h("h3",{},add?"연결 추가":`연결 수정 – ${c.name}`),
      h("label",{class:"small"},"종류",ksel),h("label",{class:"small"},"표시 이름",name),cid?h("label",{class:"small"},"연결 ID(바꿀 수 없음)",cid):null,
      h("label",{class:"small"},"API 키",key),h("label",{class:"small"},"계정 ID (Cloudflare)",acct),h("label",{class:"small"},"base URL (비우면 기본값)",url),
      h("h4",{},"한도·기본 설정 (비우면 종류 기본값)"),lim,add?h("label",{class:"row small"},en,"켜서 시작"):null,
      h("div",{class:"row"},h("button",{id:"cf-save",onclick:async()=>{const limits={};for(const [f,el] of Object.entries(fields))limits[f]=el.value;
        const body={name:name.value.trim(),base_url:url.value.trim(),limits};if(key.value.trim())body.api_key=key.value.trim();if(acct.value.trim())body.account_id=acct.value.trim();
        if(add){body.kind=kind;body.enabled=en.checked;if(cid.value.trim())body.id=cid.value.trim();await POST("/api/text-ai/connections",body);toast("연결을 추가했습니다 – [연결 확인]으로 키를 확인하세요");}
        else{await PATCH(`/api/text-ai/connections/${c.id}`,body);toast("저장했습니다 (다음 호출부터)");}
        document.getElementById("modal").classList.add("hidden");changed();}},"저장"),
        h("button",{class:"secondary",onclick:()=>document.getElementById("modal").classList.add("hidden")},"닫기")));
    modal(box);drawKind();}

  // ------------------------------------------------------------ 모델 관리
  function modelCard(){const cs=data.connections;if(!cs.length)return h("div",{class:"card",id:"model-card"},h("h3",{},"모델 관리"),h("p",{},"먼저 연결을 추가하세요."));
    if(!selModel||!cs.some(x=>x.id===selModel))selModel=cs[0].id;const c=cs.find(x=>x.id===selModel);const kd=data.kinds[c.kind];
    const pick=sel(cs.map(x=>[x.id,`${x.name} (${x.id})`]),selModel,{id:"model-conn",onchange:e=>{selModel=e.target.value;draw();}});
    const dl=h("datalist",{id:`listed-${c.id}`},...(c.listed_models||[]).map(m=>h("option",{value:m})));
    const inp=h("input",{id:"model-new",class:"mono",list:`listed-${c.id}`,placeholder:(c.listed_models||[]).length?"목록에서 고르거나 직접 입력":"모델 ID 직접 입력 ([연결 확인]으로 목록을 받을 수 있음)"});
    return h("div",{class:"card",id:"model-card"},h("h3",{},"모델 관리"),h("div",{class:"row"},"연결 ",pick,h("button",{class:"small secondary",onclick:async()=>{const r=await POST(`/api/text-ai/connections/${c.id}/check`);toast(r.ok?`모델 목록 ${ (r.models||[]).length}개`:`${L("cred_state",r.state)||r.state}`,!r.ok);changed();}},"모델 목록 받기")),dl,
      h("div",{class:"row"},inp,h("button",{id:"model-add",onclick:async()=>{const m=inp.value.trim();if(!m)return toast("모델 ID를 입력하세요",true);await POST(`/api/text-ai/connections/${c.id}/models`,{model:m});toast(`${m} 등록`);changed();}},"모델 등록")),
      c.models.length?null:h("p",{class:"small muted"},"등록된 모델이 없습니다."),
      ...c.models.map(m=>modelItem(c,kd,m)),
      h("p",{class:"small muted"},"모델별 설정은 비우면 연결(종류) 기본값을 따릅니다. 최대 출력 토큰은 단계가 정한 값보다 작을 때만 줄입니다."));}
  function modelItem(c,kd,m){const els={};const opts=m.options||{};
    const grid=h("div",{class:"form-grid"},...kd.model_fields.map(f=>{const ch=data.choices[f];const dv=f==="max_output_tokens"?"단계 기본값":(c.settings||{})[f];
      const el=ch?sel([["",`기본값 (${dv??"-"})`],...ch.map(x=>[x,x])],String(opts[f]??"")):h("input",{type:"number",step:"any",value:opts[f]??"",placeholder:`기본값 ${dv??"-"}`});els[f]=el;return h("label",{class:"small"},data.field_ko[f]||f,el);}));
    return h("div",{class:"conn-item","data-model":`${c.id}|${m.model}`},h("div",{class:"row"},h("b",{class:"mono wrap"},m.model)),grid,
      h("div",{class:"row"},h("button",{class:"small",onclick:async()=>{const o={};for(const [f,el] of Object.entries(els))o[f]=el.value;await PATCH(`/api/text-ai/connections/${c.id}/models`,{model:m.model,options:o});toast("모델 설정 저장 (다음 호출부터)");changed();}},"저장"),
        h("button",{class:"small secondary",onclick:async()=>{const r=await POST(`/api/text-ai/connections/${c.id}/test`,{model:m.model});modal(h("div",{},h("p",{},r.ok?badge("시험 호출 성공","ok"):badge("실패","bad")," ",`${c.name} · ${m.model}`),r.ok?null:h("p",{class:"small"},r.error||"")));changed();}},"시험 호출"),
        h("button",{class:"small danger",onclick:async()=>{if(!confirm(`${m.model}를 이 연결에서 지울까요? 이 모델을 쓰는 경로 항목도 빠집니다.`))return;await POST(`/api/text-ai/connections/${c.id}/models/remove`,{model:m.model});changed();}},"삭제")));}

  // ------------------------------------------------------------ 단계별 경로
  function routeCard(){const fb=routes.fallback||{};
    const fbBox=h("label",{class:"row",style:"align-items:flex-start;gap:.5em;flex-wrap:nowrap"},h("input",{type:"checkbox",id:"model-fallback",checked:!!fb.enabled,onchange:async e=>{await POST("/api/text-ai/fallback",{enabled:e.target.checked});toast(e.target.checked?"같은 업체 예비 모델 켬":"같은 업체 예비 모델 끔");changed();}}),
      h("span",{},h("b",{},"같은 업체 예비 모델 사용"),h("div",{class:"small muted"},`한 단계에 같은 연결의 모델을 둘 이상 넣으면(두 번째부터 예비 모델) 첫 모델이 연속 ${fb.after||3}번 과부하(503)일 때 ${durKo(fb.cooldown_s||900)} 동안 다음 모델로 보내고, 그 뒤 첫 모델을 다시 시도합니다. 청크마다 만든 모델은 기록됩니다. 주의: 모델이 섞이면 청크마다 판단 경향(화자·감정)이 다를 수 있습니다. 끄면 첫 모델만 쓰고 혼잡이 풀릴 때까지 기다립니다.`)));
    return h("div",{class:"card",id:"route-card"},h("h3",{},"단계별 경로 – (연결, 모델) 순서"),
      h("p",{class:"small muted"},"호출마다 위에서부터 켜져 있고 한도·혼잡·모델 문제로 막히지 않은 첫 항목으로 보냅니다(모두 막히면 이유를 표시하고 기다림, 유료로 넘어가지 않음). 같은 종류의 다른 계정도 따로 넣을 수 있습니다 – 계정 A가 한도에 걸리면 B로 넘어갑니다. 경로가 빈 단계는 '연결 없음'으로 기다립니다. "+routes.note),
      ...routes.purposes.map(routeBlock),fbBox);}
  const clearBtn=(s,e)=>!s||!s.skip?null:s.skip.code==="model_unavailable"?h("button",{class:"small secondary",onclick:async()=>{await POST("/api/text-ai/models/clear-unavailable",{provider:e.conn,model:e.model});changed();}},"사용 불가 표시 지우기"):
    s.skip.code==="overloaded"?h("button",{class:"small secondary",onclick:async()=>{await POST("/api/text-ai/overload/clear",{provider:e.conn,model:e.model});changed();}},"혼잡 상태 지우기"):null;
  function routeBlock(pu){
    const key=e=>`${e.conn}|${e.model}`;
    const saved=pu.entries.filter(e=>e.model).map(e=>({conn:e.conn,model:e.model}));
    const savedKeys=new Set(saved.map(key));
    const conns=routes.connections;
    let ent=pending[pu.purpose]?pending[pu.purpose].filter(e=>conns.some(x=>x.id===e.conn)).map(e=>({...e})):saved.map(e=>({...e}));
    const st=Object.fromEntries(pu.entries.map(e=>[key(e),e]));
    const isDirty=()=>JSON.stringify(ent)!==JSON.stringify(saved);
    const list=h("div",{}),picker=h("div",{}),dirty=h("span",{"data-route-dirty":pu.purpose});
    const saveBtn=h("button",{"data-route-save":pu.purpose,onclick:()=>save()},"경로 저장");
    const undoBtn=h("button",{class:"secondary","data-route-undo":pu.purpose,onclick:()=>{ent=saved.map(e=>({...e}));delete pending[pu.purpose];picker.replaceChildren();redraw();}},"변경 취소");
    const redraw=()=>{
      if(isDirty())pending[pu.purpose]=ent.map(e=>({...e}));else delete pending[pu.purpose];
      list.replaceChildren(...ent.map((e,i)=>{const s=savedKeys.has(key(e))?st[key(e)]:null;const cn=conns.find(x=>x.id===e.conn);
      const backup=ent.slice(0,i).some(x=>x.conn===e.conn);
      return h("div",{class:"route-row"+(s?"":" new"),"data-route":`${pu.purpose}:${i}`},h("span",{class:"route-n"},`${i+1}.`),
        h("div",{class:"grow"},h("b",{},cn?cn.name:e.conn)," ",h("span",{class:"mono small wrap"},e.model),backup?h("span",{class:"small muted"}," (같은 연결 예비 모델)"):null,
          h("div",{class:"small"},s?(s.usable?badge("사용 가능","ok"):badge(L("route_skip",s.skip.code)||s.skip.code,s.skip.code==="user_disabled"?"warn":"bad")):badge("새 항목 – 저장 전","warn"),s&&s.skip&&s.skip.message?h("span",{class:"muted"}," "+String(s.skip.message).slice(0,120)):null,clearBtn(s,e)),
          s&&s.format&&s.format.of?h("div",{class:"small muted","data-model-format":`${pu.purpose}:${i}`},`최근 형식 오류 ${s.format.errors}/${s.format.of}`):null,
          s&&s.overload?h("div",{class:"small warnc"},overloadText(s.overload)):null),
        h("div",{class:"route-btns"},h("button",{class:"small secondary",title:"위로","aria-label":"위로",disabled:i===0,onclick:()=>{[ent[i-1],ent[i]]=[ent[i],ent[i-1]];redraw();}},"▲"),
          h("button",{class:"small secondary",title:"아래로","aria-label":"아래로",disabled:i===ent.length-1,onclick:()=>{[ent[i+1],ent[i]]=[ent[i],ent[i+1]];redraw();}},"▼"),
          h("button",{class:"small danger",title:"빼기","aria-label":"빼기",onclick:()=>{ent.splice(i,1);redraw();}},"✕")));}));
      if(!ent.length)list.replaceChildren(h("div",{class:"small bad","data-route-empty":pu.purpose},"연결 없음 – 이 단계는 항목을 넣고 저장할 때까지 기다립니다."+(conns.length?"":" 먼저 위 '공급자 연결'에서 연결을 추가하세요.")));
      const d=isDirty();dirty.replaceChildren(d?badge("저장하지 않은 변경","warn"):"");saveBtn.disabled=!d;undoBtn.style.display=d?"":"none";
      if(picker.firstChild)openPicker(picker.dataset.conn);};
    // [+ 항목]: pick a connection, then one of ITS registered models (those already in the route are greyed out)
    function openPicker(cid){
      const cur=conns.find(x=>x.id===cid)||conns.find(x=>(x.models||[]).some(m=>!ent.some(e=>e.conn===x.id&&e.model===m)))||conns[0];
      if(!cur){picker.replaceChildren(h("div",{class:"route-picker small"},"먼저 위 '공급자 연결'에서 연결을 추가하세요."));return;}
      picker.dataset.conn=cur.id;
      const csel=sel(conns.map(x=>[x.id,`${x.name} (모델 ${(x.models||[]).length}개)`]),cur.id,{"data-route-conn":pu.purpose,"aria-label":"연결",onchange:e=>openPicker(e.target.value)});
      const ms=cur.models||[];
      const body=ms.length?h("div",{class:"route-models","data-route-models":pu.purpose},...ms.map(m=>{const inRoute=ent.some(e=>e.conn===cur.id&&e.model===m);
          return h("button",{class:"small "+(inRoute?"secondary":""),disabled:inRoute,"data-route-pick":m,title:inRoute?"이미 경로에 있음":"이 모델을 경로 끝에 추가",
            onclick:()=>{ent.push({conn:cur.id,model:m});redraw();}},m,inRoute?h("span",{class:"muted"}," (이미 있음)"):null);}))
        :h("div",{class:"small","data-route-nomodel":pu.purpose},"이 연결에 등록된 모델이 없습니다. ",
          h("a",{href:"javascript:void 0","data-route-register":cur.id,onclick:()=>{selModel=cur.id;const mc=document.getElementById("model-card");if(mc){mc.replaceWith(modelCard());document.getElementById("model-card").scrollIntoView();}}},"모델 관리에서 등록"));
      picker.replaceChildren(h("div",{class:"route-picker"},h("label",{class:"small"},"연결 ",csel),h("div",{class:"small muted"},"모델 – 누르면 경로 끝에 추가(▲▼로 순서 조정):"),body,
        h("div",{class:"row"},h("button",{class:"small secondary","data-route-pick-close":pu.purpose,onclick:()=>{picker.replaceChildren();}},"닫기"))));}
    async function save(){if(!ent.length&&!confirm(`${pu.stage} 경로를 비울까요? 이 단계는 '연결 없음'으로 기다립니다.`))return;
      const r=await PUT(`/api/text-ai/routes/${pu.purpose}`,{entries:ent});delete pending[pu.purpose];
      toast(!ent.length?"경로를 비웠습니다 – 이 단계는 '연결 없음'":r.regrouped?"저장 – 같은 연결의 항목을 처음 나온 자리로 모았습니다":"경로 저장 (다음 호출부터)");await changed();}
    redraw();
    return h("div",{class:"route-block","data-purpose":pu.purpose},h("h4",{},`${pu.stage} ${PURPOSE_KO[pu.purpose]||""} `,pu.no_connection?badge("연결 없음","bad"):badge(`${pu.entries.length}개 항목`,"ok")," ",dirty),
      list,picker,
      h("div",{class:"row"},h("button",{class:"small secondary","data-route-add":pu.purpose,disabled:!conns.length,onclick:()=>openPicker(picker.dataset.conn)},"+ 항목"),saveBtn,undoBtn));}

  // ------------------------------------------------------------ worker screen
  function workerCards(list){if(!list||!list.length)return null;
    return h("div",{class:"card",id:"text-conn-workers"},h("h3",{},"텍스트 AI 연결 (연결마다 하나)"),
      h("div",{class:"cols"},...list.map(c=>h("div",{class:"conn-item","data-conn-card":c.id},
        h("div",{class:"row"},h("label",{class:"row",style:"gap:.4em"},h("input",{type:"checkbox",checked:!!(c.switch&&c.switch.enabled),"data-conn-switch":c.id,onchange:async e=>{await POST("/api/workers/toggle",{key:`llm:${c.id}`,enabled:e.target.checked});toast(`${c.name} ${e.target.checked?"사용 중":"꺼짐"}`);}}),h("b",{},c.name)),badge(c.kind_label||c.kind)),
        h("div",{},badge(stateKo(c.state),stateCls(c.state)),c.used_for.length?h("span",{class:"small"},c.used_for.map(p=>PURPOSE_KO[p]||p).join(", ")):null),
        h("div",{class:"small"},usageLine(c.usage)),
        c.held.length?h("div",{class:"small warnc"},"한도 대기: "+c.held.map(x=>`${x.model} ~${fmtTime(new Date(x.until*1000).toISOString())}`).join(", ")):null,
        c.congested.length?h("div",{class:"small warnc"},"혼잡: "+c.congested.join(", ")):null,
        c.thread.length?h("div",{class:"small muted"},"워커: "+c.thread.map(t=>`${t.worker_id} (${L("worker_state",t.state)||t.state})${t.current?" – 호출 중":""}`).join(", ")):null,
        c.key_hint?h("div",{class:"small mono muted"},`키 ${c.key_hint}`):null))));}
  return {mount,refresh,workerCards,onChange,changed};
})();
