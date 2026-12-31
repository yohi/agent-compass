"use strict";
const $=id=>document.getElementById(id);
let data, lang="ja", bundle=null, serial=0;
const tr=(ja,en)=>lang==="ja"?ja:en;
const el=(tag,text,cls)=>{const n=document.createElement(tag);if(text!==undefined)n.textContent=text;if(cls)n.className=cls;return n;};
const TIMEZONE_KEY="agent-compass-timezone";
const THEME_KEY="agent-compass-theme";
let timezone=readTimezone();
let selectedTheme=readTheme();
function readTheme(){
  try{
    const value=localStorage.getItem(THEME_KEY);
    return value==="light"||value==="dark"?value:null;
  }catch{return null;}
}
function systemTheme(){
  try{return matchMedia("(prefers-color-scheme: dark)").matches?"dark":"light";}
  catch{return "light";}
}
function activeTheme(){return selectedTheme||systemTheme();}
function applyTheme(theme){
  if(theme)document.documentElement.dataset.theme=theme;
  else delete document.documentElement.dataset.theme;
}
function renderThemeControl(){
  const dark=activeTheme()==="dark",button=$("theme-toggle");
  button.type="button";
  button.textContent=tr(dark?"ライト":"ダーク",dark?"Light":"Dark");
  button.setAttribute("aria-label",dark
    ?tr("ライトモードに切り替え","Switch to light mode")
    :tr("ダークモードに切り替え","Switch to dark mode"));
}
function watchSystemTheme(){
  try{
    const query=matchMedia("(prefers-color-scheme: dark)");
    const onChange=()=>{if(!selectedTheme)renderThemeControl();};
    if(typeof query.addEventListener==="function")query.addEventListener("change",onChange);
  }catch{}
}
function toggleTheme(){
  selectedTheme=activeTheme()==="dark"?"light":"dark";
  applyTheme(selectedTheme);
  try{localStorage.setItem(THEME_KEY,selectedTheme);}catch{}
  renderThemeControl();
}
function readTimezone(){
  try{return localStorage.getItem(TIMEZONE_KEY)==="JST"?"JST":"UTC";}
  catch{return "UTC";}
}
function formatKnowledgeTimestamp(value){
  const date=new Date(value);
  if(!Number.isFinite(date.getTime()))return "";
  const zone=timezone==="JST"?"Asia/Tokyo":"UTC";
  const parts=Object.fromEntries(new Intl.DateTimeFormat("en-CA",{
    timeZone:zone,year:"numeric",month:"2-digit",day:"2-digit",
    hour:"2-digit",minute:"2-digit",second:"2-digit",hourCycle:"h23",
  }).formatToParts(date).map(part=>[part.type,part.value]));
  const seconds=parts.second==="00"?"":":"+parts.second;
  return `${parts.year}-${parts.month}-${parts.day} ${parts.hour}:${parts.minute}${seconds} ${timezone}`;
}
function renderTimezoneControl(){
  $("knowledge-updated-label").textContent=tr("ナレッジ更新","Knowledge updated")+" ("+timezone+")";
  const button=$("timezone-toggle");
  button.setAttribute("role","switch");
  button.setAttribute("aria-label",tr("JSTで表示","Display in JST"));
  button.setAttribute("aria-checked",String(timezone==="JST"));
}
function renderKnowledgeTimestamp(){
  $("knowledge-updated").textContent=data.last_knowledge_update
    ? formatKnowledgeTimestamp(data.last_knowledge_update)
    : tr("記録された更新なし","No committed knowledge update");
}
function toggleTimezone(){
  timezone=timezone==="UTC"?"JST":"UTC";
  try{localStorage.setItem(TIMEZONE_KEY,timezone);}catch{}
  renderTimezoneControl();
  if(data)renderKnowledgeTimestamp();
}
function link(text,url){
  const a=el("a",text);
  const parsed=new URL(url);
  if(parsed.protocol!=="https:")throw Error("Unsafe evidence URL");
  a.href=parsed.href;a.rel="noopener noreferrer";return a;
}
function options(id,rows,initial){
  const s=$(id), previous=s.value;s.replaceChildren();
  for(const [value,label] of rows){const o=el("option",label);o.value=value;s.append(o);}
  if(rows.some(r=>r[0]===previous))s.value=previous;
  else if(initial && rows.some(r=>r[0]===initial))s.value=initial;
}
const all=()=>["",tr("すべて","All")];
const none=()=>["",tr("指定なし","None")];
const targetMap=()=>new Map(data.targets.map(t=>[t.id,t]));
const sourceMap=()=>new Map(data.sources.map(s=>[s.id,s]));
function card(p){
  const t=targetMap().get(p.target), s=sourceMap(), n=el("article",undefined,"practice");
  const meta=el("div",undefined,"meta");meta.append(el("span",p.id),el("span",t.name,"tag tag-target"),el("span",p.category,"tag tag-category"),el("span",p.status,"tag tag-status"));n.append(meta);
  n.append(el("p",p[lang],"rule-text"));
  const scope=el("p",p.scope,"scope");scope.lang="en";n.append(scope);
  n.append(el("p",tr("確認日：","Reviewed: ")+p.reviewed,"scope"));
  const evaluation=el("p",tr("ローカル実測：","Local eval: "),"scope");
  const evaluationLabel=p.local_eval==="not_verified"&&lang==="ja"?"未検証":p.local_eval;
  evaluation.append(el("span",evaluationLabel,"tag tag-evaluation"));n.append(evaluation);
  const evidence=el("div",undefined,"evidence");
  p.evidence.forEach(id=>{
    const source=s.get(id);
    evidence.append(link(source.publisher+" · "+id,source.url));
    if(source.monitoring?.status==="suspended")
      evidence.append(document.createTextNode(tr("（監視停止中・履歴上の根拠）"," (suspended; historical evidence)")));
  });
  n.append(evidence);appendEmpiricalEvaluation(n,p);return n;
}
function appendEmpiricalEvaluation(cardNode,p){
  const section=el("section",undefined,"empirical-evidence");
  section.append(el("h4",tr("ローカル実測証拠","Local empirical evaluation")));
  const cases=(data.evaluation_cases||[]).filter(item=>item.practice_id===p.id);
  const records=(data.evaluation_evidence||[]).filter(item=>item.practice_id===p.id);
  if(!cases.length){
    section.append(el("p",tr(
      "評価ケースなし。公開実測証拠なし。Practice状態はここから判断できません。",
      "No evaluation case or published empirical evidence. Practice status cannot be inferred here."
    ),"muted"));
  }
  for(const item of cases){
    const group=el("div",undefined,"evaluation-case");
    group.append(el("p",item.claim,"evaluation-claim"));
    group.append(el("p",tr("評価ケース：","Case: ")+item.id,"muted"));
    const kindLabels={
      static_instruction_artifact_check:tr("静的Artifact","Static Artifact"),
      fixed_command_execution:tr("Command Execution","Command Execution"),
      reported_runtime_observation:tr("Runtime Observation","Runtime Observation"),
    };
    group.append(el("p",tr("証拠種別：","Evidence type: ")
      +(kindLabels[item.method]||item.method),"tag"));
    group.append(el("p",tr("範囲：","Scope: ")+JSON.stringify(item.scope),"muted"));
    const matching=records.filter(record=>record.case_id===item.id);
    if(!matching.length){
      group.append(el("p",tr(
        "公開実測証拠なし。実行状態は未観測（UNKNOWN）。",
        "No published empirical evidence. Execution status is unobserved (UNKNOWN)."
      ),"tag"));
    }
    for(const record of matching){
      const fixture=record.provenance==="synthetic_fixture";
      const executionLabels={
        NOT_RUN:tr("未実行（明示record）","NOT_RUN (explicit record)"),
        failed:tr("失敗（明示record）","Failed (explicit record)"),
        UNKNOWN:tr("不明（明示record）","UNKNOWN (explicit record)"),
        executed:tr("実行済み","Executed"),
      };
      const resultLabels={
        supported:tr("支持","Supported"),
        mixed:tr("一部一致","Mixed"),
        contradicted:tr("反証","Contradicted"),
        not_verified:tr("未検証","Not verified"),
      };
      group.append(el("p",fixture
        ?tr("合成Fixture · 実測結果ではありません","SYNTHETIC FIXTURE · not an actual measurement")
        :record.evidence_kind==="runtime_observation"
          ?tr("報告されたRuntime Observation · 独立検証なし","Reported Runtime Observation · not independently verified")
          :record.evidence_kind==="command_execution"
            ?tr("固定allowlistによるCommand Execution","Command Execution from fixed allowlist")
            :tr("静的Artifact評価","Static Artifact evaluation"),"tag"));
      if(record.evidence_kind==="runtime_observation"){
        group.append(el("p",tr("来歴：","Provenance: ")+record.provenance
          +" · "+tr("実行証明：","Execution attestation: ")
          +(record.execution_attestation||"unverified"),"muted"));
        const observation=record.observations||{};
        for(const field of ["harness_version","explicit_load","trigger_info","permission_check"]){
          if(Object.prototype.hasOwnProperty.call(observation,field)){
            group.append(el("p",field+": "+observation[field],"muted"));
          }
        }
      }else if(record.evidence_kind==="command_execution"){
        group.append(el("p",tr("出力本文は保存せず、byte数とdigestのみ記録。再実行なし。","Output text is not retained; only byte counts and digests are recorded. No re-execution."),"muted"));
        for(const observation of record.observations||[]){
          group.append(el("p",observation.command_id+": "+observation.execution_status
            +" · exit "+observation.exit_code
            +" · stdout "+observation.stdout_bytes+" B"
            +" · stderr "+observation.stderr_bytes+" B","muted"));
        }
      }
      group.append(el("p",tr("実行状態：","Execution: ")
        +(executionLabels[record.execution_status]||record.execution_status)
        +" · "+tr("判定：","Result: ")
        +(resultLabels[record.result]||record.result),"muted"));
      group.append(el("p",tr("環境：","Environment: ")+JSON.stringify(record.environment),"muted"));
      group.append(el("p",tr("対象Commit：","Target commit: ")+record.target_commit,"muted"));
      group.append(el("p",tr("証拠参照：","Evidence reference: ")+record.evidence_ref,"muted"));
    }
    for(const limitation of item.limitations||[]){
      group.append(el("p",tr("制約：","Limitation: ")+limitation,"muted"));
    }
    section.append(group);
  }
  cardNode.append(section);
}
function filters(){
  options("kind",[all(),...["common","harness","model","family"].map(x=>[x,x])]);
  const kind=$("kind").value;
  options("target",[all(),...data.targets.filter(t=>!kind||t.kind===kind).map(t=>[t.id,t.name])]);
  options("category",[all(),...[...new Set(data.practices.map(p=>p.category))].sort().map(x=>[x,x])]);
  options("practice-status",[all(),...[...new Set(data.practices.map(p=>p.status))].sort().map(x=>[x,x])]);
}
function list(){
  const q=$("query").value.normalize("NFKC").toLowerCase().trim(), kind=$("kind").value, t=$("target").value;
  const cat=$("category").value, state=$("practice-status").value, targets=targetMap(), sources=sourceMap();
  const rows=data.practices.filter(p=>{
    const words=[p.id,p.en,p.ja,p.scope,p.target,targets.get(p.target).name,p.category,p.status,...p.evidence.map(id=>sources.get(id).publisher)].join(" ").normalize("NFKC").toLowerCase();
    return (!kind||targets.get(p.target).kind===kind)&&(!t||p.target===t)&&(!cat||p.category===cat)&&(!state||p.status===state)&&q.split(/\s+/).every(v=>words.includes(v));
  });
  const out=$("practice-list");out.replaceChildren(...rows.map(card));
  $("result-count").textContent=rows.length+" / "+data.practices.length;
  if(!rows.length)out.append(el("p",tr("該当する推奨事項なし。未登録は非推奨を意味しません。","No matching practices. Unregistered does not mean discouraged."),"muted"));
}
function comparison(){
  for(const x of ["a","b"]){
    const target=$("compare-"+x).value, rows=data.practices.filter(p=>p.target===target);
    const out=$("compare-out-"+x);out.replaceChildren(...rows.map(card));
    if(!rows.length)out.append(el("p",tr("推奨事項は未登録です。","No registered practices."),"muted"));
  }
}
function profileOptions(prefix){
  options(prefix+"-harness",Object.keys(data.generation.harnesses).map(id=>[id,targetMap().get(id).name]),"opencode");
  options(prefix+"-model",[none(),...data.targets.filter(t=>["model","family"].includes(t.kind)).map(t=>[t.id,t.name])]);
  options(prefix+"-framework",[none(),...data.generation.frameworks.map(id=>[id,targetMap().get(id).name])]);
}
function profile(prefix){return {harness:$(prefix+"-harness").value,model:$(prefix+"-model").value,framework:$(prefix+"-framework").value};}
function clearGenerator(){
  serial++;bundle=null;$("gen-output").hidden=true;$("gen-status").textContent="";
}
function preview(){if(bundle)$("gen-preview").textContent=bundle[$("gen-file").value];}
async function generate(){
  clearGenerator();const request=serial,p=profile("gen"),key=[p.harness,p.model,p.framework,lang].join("|"), entry=data.profiles[key];
  $("gen-status").textContent=tr("取得中…","Loading…");
  try{
    if(!entry||!/^bundles\/[a-z0-9._-]+\.json$/.test(entry.path))throw Error("Invalid profile");
    const r=await fetch("./"+entry.path,{cache:"no-store"});if(!r.ok)throw Error("Bundle unavailable");
    const bytes=await r.arrayBuffer();
    const hash=Array.from(new Uint8Array(await crypto.subtle.digest("SHA-256",bytes)),n=>n.toString(16).padStart(2,"0")).join("");
    if(hash!==entry.sha256)throw Error("Bundle identity mismatch");
    const next=JSON.parse(new TextDecoder().decode(bytes));
    if(!["AGENTS.draft.md","CONFIGURATION.md","EVIDENCE.md"].every(k=>typeof next[k]==="string"))throw Error("Invalid bundle");
    if(serial!==request)return;bundle=next;$("gen-output").hidden=false;preview();
    $("gen-status").textContent=tr("生成候補・未適用。プロジェクト固有情報は要記入。","Draft only. Complete project-specific fields.");
  }catch(e){if(serial===request)$("gen-status").textContent=tr("取得失敗。再試行してください。","Unable to load verified bundle. Retry.");}
}
function audit(){
  const out=$("audit-output");out.replaceChildren();
  try{
    const result=CompassAudit.run($("audit-input").value,data,profile("audit"));
    out.append(el("p",result.verdict+" · "+result.findings.length+tr("件の確認候補"," review candidates")+" · "+result.lines+tr("行"," lines"),"tag"));
    if(result.omitted)out.append(el("p",tr("表示上限超過：","Omitted: ")+result.omitted));
    const practices=new Map(data.practices.map(p=>[p.id,p])), sources=sourceMap();
    for(const f of result.findings){
      const n=el("article",undefined,"practice");
      n.append(el("h3",f.rule+" — "+CompassAudit.labels[f.kind][lang==="ja"?1:0]));
      n.append(el("p",f.lines.length?"Lines: "+f.lines.join(", "):tr("ファイル全体","Whole file"),"muted"));
      n.append(el("p",tr("文脈と適用範囲を確認。必要な制約は維持する。","Inspect context and scope; retain necessary constraints.")));
      if(f.protectedContext)n.append(el("p",tr("保護・承認境界の可能性。自動緩和禁止。","Potential protected boundary. No automatic relaxation."),"scope"));
      if(!f.evidence.length)n.append(el("p",tr("適用範囲内の直接根拠なし。","No scoped supporting practice."),"muted"));
      for(const id of f.evidence){const p=practices.get(id);const l=el("p",id+" · "+p.local_eval+" ");for(const sid of p.evidence)l.append(link(sid,sources.get(sid).url),document.createTextNode(" "));n.append(l);}
      out.append(n);
    }
    out.append(el("p",tr("0件でも適合性を保証しません。入力は送信・保存しません。","Zero findings does not imply compliance. Input is not sent or stored."),"muted"));
  }catch(e){out.append(el("p",tr("入力が上限を超えているか無効です。","Invalid or oversized input.")));}
}
let selectionData, selectionState="LOADING";
function renderSelectionState(){
  const ready=selectionState==="READY"&&selectionData!==undefined;
  $("ms-run").disabled=!ready;
  $("ms-output").replaceChildren();
  if(selectionState==="FAILED"){
    $("ms-output").textContent="INSUFFICIENT_EVIDENCE — "+tr("検証済みスナップショットを取得できません。","Verified snapshot unavailable.");
  }else if(!ready){
    $("ms-output").textContent=tr("モデル選択の根拠を取得中…","Loading model selection evidence…");
  }
}
async function loadSelection(){
  const mr=await fetch("./api/v1/manifest.json",{cache:"no-store"});
  if(!mr.ok)throw new Error("manifest");
  const m=await mr.json(),path="api/v1/model-selection.json";
  if(m.schema_version!==1||m.base_url!=="https://yohi.github.io/agent-compass/")throw new Error("schema");
  const r=await fetch("./"+path,{cache:"no-store"});if(!r.ok)throw new Error("selection");
  const bytes=await r.arrayBuffer();
  const hash=Array.from(new Uint8Array(await crypto.subtle.digest("SHA-256",bytes)),n=>n.toString(16).padStart(2,"0")).join("");
  if(bytes.byteLength!==m.files[path].bytes||hash!==m.files[path].sha256)throw new Error("identity");
  const d=JSON.parse(new TextDecoder().decode(bytes));
  if(d.schema_version!==1||d.policy.ranking!=="disabled"||d.evaluations.length!==0)throw new Error("policy");
  selectionData=d;selectionState="READY";selectionOptions();renderSelectionState();
}
function selectionOptions(){
  if(selectionState!=="READY"||!selectionData)return;
  options("ms-task",selectionData.tasks.map(t=>[t.id,t[lang]]));
  const selected=new Set(Array.from($("ms-models").selectedOptions,o=>o.value));
  $("ms-models").replaceChildren(...selectionData.models.map(m=>{
    const o=el("option",m.family+" / "+m.name+" ("+m.id+")");
    o.value=m.id;o.selected=selected.has(m.id);return o;
  }));
}
function showSelection(){
  const out=$("ms-output");out.replaceChildren();
  if(selectionState!=="READY"||!selectionData){renderSelectionState();return;}
  if(!$("ms-confirm").checked){
    out.append(el("p","INSUFFICIENT_EVIDENCE — "+tr("利用条件未確認","Operational constraints unconfirmed")));
    return;
  }
  const task=$("ms-task").value,today=new Date().toISOString().slice(0,10);
  // Exact ASCII model IDs, deterministic presentation order, not a ranking.
  const ids=Array.from($("ms-models").selectedOptions,o=>o.value)
    .sort((a,b)=>a===b?0:a<b?-1:1);
  const rows=new Map((selectionData.matrix[task]||[]).map(x=>[x.model.id,x]));
  let candidates=0;
  for(const id of ids){
   const row=rows.get(id),ev=(row?.evidence||[]).filter(e=>
     (!Object.prototype.hasOwnProperty.call(e,"state")||e.state==="ACTIVE")&&
     e.inspected<=today&&today<=e.expires);
    const n=el("article",undefined,"practice");
    n.append(el("h3",id+" — "+(ev.length?"CONDITIONAL":"INSUFFICIENT_EVIDENCE")));
    if(ev.length){
      candidates++;
      for(const e of ev){
        n.append(el("p",e[lang]),el("p",e.id+" · "+e.locator+" · "+e.inspected+" → "+e.expires,"scope"),
                 el("p",e.effort||tr("推論設定未指定","Effort unspecified"),"scope"),link(e.publisher,e.url));
      }
      n.append(el("p",tr("提供元の試験候補。利用前に原典を確認。性能・互換性は未証明。","Vendor starting candidate; verify the original source. Performance and compatibility not established."),"muted"));
    }else n.append(el("p",tr("対象タスク・モデルの有効な根拠なし。","No current exact task/model evidence."),"muted"));
    out.append(n);
  }
  out.prepend(el("p",(candidates?"CONDITIONAL":"INSUFFICIENT_EVIDENCE")+" · NOT_COMPARABLE","tag"));
}
$("ms-run").addEventListener("click",showSelection);
for(const id of ["ms-task","ms-models","ms-confirm"])$(id).addEventListener("change",()=>{
  if(id==="ms-models"||id==="ms-task")$("ms-confirm").checked=false;
  renderSelectionState();
});
renderSelectionState();
loadSelection().catch(()=>{
  selectionData=undefined;selectionState="FAILED";renderSelectionState();
});
function render(){
  document.documentElement.lang=lang;$("language").textContent=lang==="ja"?"EN":"日本語";
  for(const n of document.querySelectorAll("[data-ja][data-en]"))n.textContent=n.dataset[lang];
  renderThemeControl();
  renderTimezoneControl();
  selectionOptions();renderSelectionState();
  if(!data)return;
  const stats=$("stats");stats.replaceChildren(...[[data.practices.length,tr("推奨事項","Practices")],[data.sources.length,tr("公式情報源","Sources")],[data.targets.length,tr("対象","Targets")]].map(([v,t])=>{const n=el("div",undefined,"stat");n.append(el("strong",String(v)),el("span",t));return n;}));
  $("version").textContent="v"+data.version+" · Registry "+data.registry_sha256.slice(0,12);
  renderKnowledgeTimestamp();
  $("software-version").textContent="v"+data.version;
  $("latest-change-summary").textContent=data.latest_change_summary?.[lang]
    || data.latest_change_summary?.en
    || tr("記録された変更なし","No committed knowledge change");
  $("registry-digest").textContent=data.registry_sha256;
  $("selection-digest").textContent=data.model_selection_sha256;
  $("source-commit").textContent=data.source_commit;
  filters();list();
  const rows=data.targets.map(t=>[t.id,t.name]);options("compare-a",rows,"gpt-6.2-astra");options("compare-b",rows,"claude-sonnet-5.5");comparison();
  profileOptions("gen");profileOptions("audit");
  $("source-list").replaceChildren(...data.sources.map(s=>{
    const n=el("article");
    n.append(el("h3",s.publisher+" · "+s.id),el("p",s.kind+" · "+s.target+" · "+s.checked,"muted"),link(s.url,s.url));
    if(s.monitoring?.status==="suspended")
      n.append(el("p",tr("監視停止中：","Monitoring suspended: ")+s.monitoring.reason,"muted"));
    return n;
  }));
  clearGenerator();$("audit-output").replaceChildren();
}
$("language").addEventListener("click",()=>{lang=lang==="ja"?"en":"ja";render();});
$("timezone-toggle").addEventListener("click",toggleTimezone);
applyTheme(selectedTheme);
renderThemeControl();
watchSystemTheme();
$("theme-toggle").addEventListener("click",toggleTheme);
renderTimezoneControl();
$("query").addEventListener("input",()=>{if(data)list();});
for(const id of ["kind","target","category","practice-status"])$(id).addEventListener("change",()=>{if(data){if(id==="kind")filters();list();}});
for(const id of ["compare-a","compare-b"])$(id).addEventListener("change",()=>{if(data)comparison();});
for(const id of ["gen-harness","gen-model","gen-framework"])$(id).addEventListener("change",clearGenerator);
for(const id of ["audit-harness","audit-model","audit-framework","audit-input"])$(id).addEventListener("input",()=>$("audit-output").replaceChildren());
$("generate").addEventListener("click",()=>{if(data)generate();});
$("gen-file").addEventListener("change",preview);
$("gen-copy").addEventListener("click",async()=>{if(bundle){try{await navigator.clipboard.writeText(bundle[$("gen-file").value]);$("gen-status").textContent=tr("コピーしました。","Copied.");}catch(e){$("gen-status").textContent=tr("コピーできません。手動で選択してください。","Clipboard unavailable. Select text manually.");}}});
$("gen-download").addEventListener("click",()=>{if(!bundle)return;const name=$("gen-file").value,url=URL.createObjectURL(new Blob([bundle[name]],{type:"text/markdown;charset=utf-8"}));const a=el("a");a.href=url;a.download=name;a.click();setTimeout(()=>URL.revokeObjectURL(url),1000);});
$("audit-run").addEventListener("click",()=>{if(data)audit();});
for(const id of ["generate","audit-run"])$(id).disabled=true;
fetch("./data.json",{cache:"no-store"}).then(r=>{if(!r.ok)throw Error("Registry unavailable");return r.json();}).then(d=>{
  if(d.schema_version!==1)throw Error("Registry schema unsupported");data=d;render();$("status").textContent="";
  for(const id of ["generate","audit-run"])$(id).disabled=false;
}).catch(()=>{$("status").textContent="Registry unavailable / Registryを取得できません。";});
