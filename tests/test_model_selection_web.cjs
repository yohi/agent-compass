const test = require("node:test");
const assert = require("node:assert/strict");
const {webcrypto, createHash} = require("node:crypto");

// Load the real, fixed local application module with a minimal DOM/fetch
// harness. Tests are sequential; restore all globals and module cache after
// each scenario. No dynamic code evaluation, network or browser dependency.
const task = "implementation", model = "gpt-6.2-sol";
const asOf = "2026-12-04";
const evidence = {id:"MS-003", ja:"候補", en:"Candidate", inspected:asOf,
  expires:"2027-03-04", effort:"medium", locator:"section", publisher:"OpenAI",
  url:"https://developers.openai.com/api/docs/guides/model-selection"};
const selection = {schema_version:1, policy:{ranking:"disabled"}, evaluations:[],
  tasks:[{id:task, ja:"実装", en:"Implementation"}],
  models:[{id:model, family:"OpenAI GPT", name:"GPT-6.2 Sol"},
    {id:"gpt-6.2-astra", family:"OpenAI GPT", name:"GPT-6.2 Astra"}],
  matrix:{[task]:[{model:{id:model}, evidence:[evidence]}]}};
const path = "api/v1/model-selection.json";
const normal = {schema_version:1, version:"test", registry_sha256:"a".repeat(64),
  last_knowledge_update:"2026-12-04T18:00:00Z",
  practices:[], sources:[], targets:[], generation:{harnesses:{}, frameworks:[]}};
function fixtureFor(value){
  const bytes=Buffer.from(JSON.stringify(value));
  const manifest={schema_version:1, base_url:"https://yohi.github.io/agent-compass/",
    files:{[path]:{bytes:bytes.length, sha256:createHash("sha256").update(bytes).digest("hex")}}};
  return {bytes,manifest};
}
function deferred(){
  let resolve, reject;
  const promise=new Promise((yes,no)=>{resolve=yes;reject=no;});
  return {promise, resolve, reject};
}
class Element {
  constructor(){this.children=[];this.attrs={};this.value="";this.checked=false;this.disabled=false;this.selected=false;this.handlers={};this.text="";}
  get textContent(){return this.text+this.children.map(x=>x.textContent).join("");}
  set textContent(value){this.text=String(value);this.children=[];}
  append(...nodes){this.children.push(...nodes);}
  prepend(...nodes){this.children.unshift(...nodes);}
  replaceChildren(...nodes){this.text="";this.children=nodes;}
  get selectedOptions(){return this.children.filter(x=>x.selected);}
  setAttribute(name,value){this.attrs[name]=String(value);}
  getAttribute(name){return this.attrs[name]??null;}
  addEventListener(event, fn){this.handlers[event]=fn;}
  fire(event){this.handlers[event]?.();}
}
const response = obj => ({ok:true,json:async()=>obj});
const binary = raw => ({ok:true,arrayBuffer:async()=>raw});
async function until(predicate){
  for(let i=0;i<100;i++){
    if(predicate())return;
    await new Promise(resolve=>setTimeout(resolve, 5));
  }
  assert.fail("expected asynchronous state not reached");
}
function harness(selectionPayload=selection, storedTimezone=null, registryPayload=normal,
  {storedTheme=null,storageThrows=false,systemDark=false}={}){
  const fixture=fixtureFor(selectionPayload);
  const pending = Object.fromEntries(["./data.json","./api/v1/manifest.json","./"+path]
    .map(p=>[p,deferred()]));
  const nodes=new Map();
  const storage=new Map();
  const mediaQuery={matches:systemDark,handlers:{}};
  mediaQuery.addEventListener=(event,handler)=>{mediaQuery.handlers[event]=handler;};
  const setSystemDark=value=>{
    mediaQuery.matches=value;
    mediaQuery.handlers.change?.({matches:value});
  };
  if(storedTimezone!==null)storage.set("agent-compass-timezone",storedTimezone);
  if(storedTheme!==null)storage.set("agent-compass-theme",storedTheme);
  const get=id=>{
    if(!nodes.has(id)){
      const node=new Element();
      if(id==="timezone-toggle")node.textContent="UTC";
      if(id==="knowledge-updated-label")node.textContent="ナレッジ更新（UTC）";
      if(id==="knowledge-updated")node.textContent="—";
      nodes.set(id,node);
    }
    return nodes.get(id);
  };
  class FixedDate extends Date {
    constructor(...args){super(...(args.length?args:[asOf+"T12:00:00Z"]));}
  }
  const globals={document:{getElementById:get,createElement:()=>new Element(),
    querySelectorAll:()=>[],documentElement:{dataset:{}}},
    matchMedia:()=>mediaQuery,
    fetch:url=>pending[url].promise,
    localStorage:{
      getItem:key=>{if(storageThrows){throw new Error("storage unavailable");}return storage.get(key)??null;},
      setItem:(key,value)=>{if(storageThrows){throw new Error("storage unavailable");}storage.set(key,value);},
    },
    crypto:webcrypto, Date:FixedDate};
  const previous=new Map();
  const appPath=require.resolve("../web/app.js");
  const previousModule=require.cache[appPath];
  function cleanup(){
    delete require.cache[appPath];
    if(previousModule!==undefined){
      require.cache[appPath]=previousModule;
    }
    for(const [key,descriptor] of previous){
      if(descriptor===undefined){
        delete globalThis[key];
      }else{
        Object.defineProperty(globalThis,key,descriptor);
      }
    }
  }
  try{
    for(const [key,value] of Object.entries(globals)){
      previous.set(key,Object.getOwnPropertyDescriptor(globalThis,key));
      Object.defineProperty(globalThis,key,{value,configurable:true,writable:true});
    }
    delete require.cache[appPath];
    require("../web/app.js");
    return {get,pending,cleanup,fixture,storage,registryPayload,setSystemDark};
  }catch(error){
    cleanup();
    throw error;
  }
}
test("overview reflects saved timezone and theme before registry fetch completes",()=>{
  const h=harness(selection,"JST");
  try{
    assert.equal(h.get("timezone-toggle").getAttribute("role"),"switch");
    assert.equal(h.get("timezone-toggle").getAttribute("aria-checked"),"true");
    assert.equal(h.get("timezone-toggle").getAttribute("aria-label"),"JSTで表示");
    assert.equal(h.get("knowledge-updated-label").textContent,"ナレッジ更新 (JST)");
    assert.equal(h.get("knowledge-updated").textContent,"—");
  }finally{
    h.cleanup();
  }
  const dark=harness(selection,null,normal,{storedTheme:"dark"});
  try{
    assert.equal(globalThis.document.documentElement.dataset.theme,"dark");
    assert.equal(dark.get("theme-toggle").type,"button");
    assert.equal(dark.get("theme-toggle").getAttribute("aria-pressed"),null);
    assert.equal(dark.get("theme-toggle").getAttribute("aria-label"),"ライトモードに切り替え");
    assert.equal(dark.get("theme-toggle").textContent,"ライト");
    dark.get("language").fire("click");
    assert.equal(dark.get("theme-toggle").getAttribute("aria-label"),"Switch to light mode");
  }finally{
    dark.cleanup();
  }
});
test("overview theme toggle persists explicit choice and tolerates unavailable storage",()=>{
  const h=harness();
  try{
    assert.equal(globalThis.document.documentElement.dataset.theme,undefined);
    h.get("theme-toggle").fire("click");
    assert.equal(globalThis.document.documentElement.dataset.theme,"dark");
    assert.equal(h.storage.get("agent-compass-theme"),"dark");
    assert.equal(h.get("theme-toggle").getAttribute("aria-pressed"),null);
    assert.equal(h.get("theme-toggle").getAttribute("aria-label"),"ライトモードに切り替え");
    h.get("theme-toggle").fire("click");
    assert.equal(globalThis.document.documentElement.dataset.theme,"light");
    assert.equal(h.storage.get("agent-compass-theme"),"light");
    assert.equal(h.get("theme-toggle").getAttribute("aria-label"),"ダークモードに切り替え");
    h.get("language").fire("click");
    assert.equal(h.get("theme-toggle").getAttribute("aria-label"),"Switch to dark mode");
  }finally{
    h.cleanup();
  }
  const unavailable=harness(selection,null,normal,{storageThrows:true});
  try{
    assert.equal(globalThis.document.documentElement.dataset.theme,undefined);
    unavailable.get("theme-toggle").fire("click");
    assert.equal(globalThis.document.documentElement.dataset.theme,"dark");
  }finally{
    unavailable.cleanup();
  }
});
test("portal theme control reflects system dark mode without storing an override",()=>{
  const h=harness(selection,null,normal,{systemDark:true});
  try{
    assert.equal(globalThis.document.documentElement.dataset.theme,undefined);
    assert.equal(h.get("theme-toggle").getAttribute("aria-pressed"),null);
    assert.equal(h.get("theme-toggle").getAttribute("aria-label"),"ライトモードに切り替え");
  }finally{
    h.cleanup();
  }
});
test("portal theme control tracks live system changes until the user chooses a theme",()=>{
  const h=harness();
  try{
    const button=h.get("theme-toggle");
    assert.equal(button.getAttribute("aria-pressed"),null);
    h.setSystemDark(true);
    assert.equal(globalThis.document.documentElement.dataset.theme,undefined);
    assert.equal(button.getAttribute("aria-pressed"),null);
    assert.equal(button.getAttribute("aria-label"),"ライトモードに切り替え");
    button.fire("click");
    assert.equal(globalThis.document.documentElement.dataset.theme,"light");
    h.setSystemDark(false);
    assert.equal(button.getAttribute("aria-pressed"),null);
    assert.equal(button.getAttribute("aria-label"),"ダークモードに切り替え");
  }finally{
    h.cleanup();
  }
});
test("portal theme control and stylesheet support explicit and system palettes",()=>{
  const fs=require("node:fs");
  const html=fs.readFileSync("web/index.html","utf8");
  const css=fs.readFileSync("web/style.css","utf8");
  assert.match(html,/<button id="theme-toggle" type="button" aria-label="ダークモードに切り替え">ダーク<\/button>/);
  assert.doesNotMatch(html,/<button id="theme-toggle"[^>]*aria-pressed/);
  assert.match(html,/<button id="timezone-toggle"[^>]*role="switch"/);
  assert.match(html,/<button id="timezone-toggle"[^>]*aria-label="JSTで表示"[^>]*aria-checked="false"/);
  assert.match(css,/\[data-theme="light"\]/);
  assert.match(css,/\[data-theme="dark"\]/);
  assert.match(css,/@media\(prefers-color-scheme:dark\)/);
  assert.match(css,/color-scheme:\s*light/);
  assert.match(css,/color-scheme:\s*dark/);
  for(const role of ["target","category","status","evaluation"]){
    assert.match(css,new RegExp(String.raw`\.tag-${role}\{`));
    assert.match(css,new RegExp("--badge-"+role+"-bg"));
    assert.match(css,new RegExp("--badge-"+role+"-ink"));
  }
});
test("overview timezone defaults to UTC and toggle saves JST",async()=>{
  const h=harness();
  try{
    await ordinaryReady(h);
    assert.match(h.get("knowledge-updated").textContent,/2026-12-04 18:00 UTC/);
    assert.equal(h.get("timezone-toggle").getAttribute("role"),"switch");
    assert.equal(h.get("timezone-toggle").getAttribute("aria-checked"),"false");
    assert.equal(h.get("timezone-toggle").getAttribute("aria-label"),"JSTで表示");
    h.get("gen-output").hidden=false;
    h.get("gen-status").textContent="Draft generated";
    h.get("audit-output").append(new Element());
    h.get("timezone-toggle").fire("click");
    assert.match(h.get("knowledge-updated").textContent,/2026-12-05 03:00 JST/);
    assert.equal(h.get("timezone-toggle").getAttribute("aria-checked"),"true");
    assert.equal(h.get("timezone-toggle").getAttribute("aria-label"),"JSTで表示");
    assert.equal(h.storage.get("agent-compass-timezone"),"JST");
    assert.equal(h.get("gen-output").hidden,false);
    assert.equal(h.get("gen-status").textContent,"Draft generated");
    assert.equal(h.get("audit-output").children.length,1);
  }finally{
    h.cleanup();
  }
});
test("overview restores saved JST and rejects an invalid timezone preference",async()=>{
  const saved=harness(selection,"JST");
  try{
    await ordinaryReady(saved);
    assert.match(saved.get("knowledge-updated").textContent,/2026-12-05 03:00 JST/);
  }finally{
    saved.cleanup();
  }
  const invalid=harness(selection,"PST");
  try{
    await ordinaryReady(invalid);
    assert.match(invalid.get("knowledge-updated").textContent,/2026-12-04 18:00 UTC/);
  }finally{
    invalid.cleanup();
  }
});
test("practice cards localize not_verified and apply role-specific badges",async()=>{
  const registry={
    ...normal,
    targets:[{id:"opencode",name:"OpenCode",kind:"harness"}],
    sources:[{id:"SRC-1",publisher:"Fixture",url:"https://fixture.example/source"}],
    practices:[{
      id:"BP-001",target:"opencode",category:"review",status:"active",
      ja:"確認を行う。",en:"Review changes.",scope:"OpenCode projects",
      reviewed:"2026-12-01",local_eval:"not_verified",evidence:["SRC-1"],
    }],
  };
  const h=harness(selection,null,registry);
  try{
    await ordinaryReady(h);
    const card=h.get("practice-list").children[0];
    const descendants=[];
    const visit=node=>{descendants.push(node);for(const child of node.children)visit(child);};
    visit(card);
    const badge=descendants.find(node=>(node.className||"").includes("tag-evaluation"));
    assert.ok(badge,"local evaluation should have a semantic badge class");
    assert.equal(badge.textContent,"未検証");
    for(const role of ["target","category","status"]){
      assert.ok(descendants.some(node=>(node.className||"").includes("tag-"+role)),
        role+" should have a semantic badge class");
    }
    assert.equal(registry.practices[0].local_eval,"not_verified");
    assert.match(card.textContent,/評価ケースなし/);
    assert.doesNotMatch(card.textContent,/状態は未検証のまま/);
    assert.ok(descendants.some(node=>node!==badge
      &&node.textContent.includes("2026-12-01")));
    h.get("language").fire("click");
    const englishCard=h.get("practice-list").children[0],englishNodes=[];
    const visitEnglish=node=>{englishNodes.push(node);for(const child of node.children)visitEnglish(child);};
    visitEnglish(englishCard);
    assert.equal(englishNodes.find(node=>(node.className||"").includes("tag-evaluation")).textContent,"not_verified");
    assert.equal(h.get("timezone-toggle").getAttribute("aria-label"),"Display in JST");
  }finally{
    h.cleanup();
  }
});
test("missing public empirical evidence is unknown rather than explicit NOT_RUN in both languages",async()=>{
  const registry={
    ...normal,
    targets:[{id:"opencode",name:"OpenCode",kind:"harness"}],
    sources:[{id:"SRC-1",publisher:"Fixture",url:"https://fixture.example/source"}],
    practices:[{
      id:"BP-001",target:"opencode",category:"review",status:"active",
      ja:"確認を行う。",en:"Review changes.",scope:"OpenCode projects",
      reviewed:"2026-12-01",local_eval:"not_verified",evidence:["SRC-1"],
    }],
    evaluation_cases:[{
      id:"CASE-1",practice_id:"BP-001",claim:"A narrow fixture claim.",
      method:"static check",scope:{kind:"fixture",path:"AGENTS.md"},
      limitations:["No behavior claim."],reproduction:["Run the fixture."],
    }],
    evaluation_evidence:[],
  };
  const h=harness(selection,null,registry);
  try{
    await ordinaryReady(h);
    let card=h.get("practice-list").children[0];
    assert.match(card.textContent,/公開実測証拠なし/);
    assert.match(card.textContent,/実行状態は未観測/);
    assert.doesNotMatch(card.textContent,/NOT_RUN/);
    h.get("language").fire("click");
    card=h.get("practice-list").children[0];
    assert.match(card.textContent,/No published empirical evidence/);
    assert.match(card.textContent,/Execution status is unobserved/);
    assert.doesNotMatch(card.textContent,/NOT_RUN/);
  }finally{
    h.cleanup();
  }
});
test("explicit execution states and result labels stay distinct in Japanese and English",async()=>{
  const registry={
    ...normal,
    targets:[{id:"opencode",name:"OpenCode",kind:"harness"}],
    sources:[{id:"SRC-1",publisher:"Fixture",url:"https://fixture.example/source"}],
    practices:[{
      id:"BP-001",target:"opencode",category:"review",status:"active",
      ja:"確認を行う。",en:"Review changes.",scope:"OpenCode projects",
      reviewed:"2026-12-01",local_eval:"not_verified",evidence:["SRC-1"],
    }],
    evaluation_cases:[{
      id:"CASE-1",practice_id:"BP-001",claim:"A narrow fixture claim.",
      method:"static check",scope:{kind:"fixture",path:"AGENTS.md"},
      limitations:["No behavior claim."],reproduction:["Run the fixture."],
    }],
    evaluation_evidence:[
      ["NOT_RUN","not_verified"],["failed","not_verified"],["UNKNOWN","not_verified"],
      ["executed","supported"],["executed","mixed"],["executed","contradicted"],
    ].map(([execution_status,result],index)=>({
      evaluation_id:"EV-"+index,practice_id:"BP-001",case_id:"CASE-1",
      execution_status,result,provenance:"synthetic_fixture",
      environment:{python:"fixture"},target_commit:"a".repeat(40),
      evidence_ref:"synthetic://fixture/EV-"+index,
    })),
  };
  const h=harness(selection,null,registry);
  try{
    await ordinaryReady(h);
    let card=h.get("practice-list").children[0];
    assert.match(card.textContent,/合成Fixture/);
    assert.match(card.textContent,/未実行/);
    assert.match(card.textContent,/失敗/);
    assert.match(card.textContent,/不明（明示record）/);
    assert.match(card.textContent,/支持/);
    assert.match(card.textContent,/一部一致/);
    assert.match(card.textContent,/反証/);
    h.get("language").fire("click");
    card=h.get("practice-list").children[0];
    assert.match(card.textContent,/SYNTHETIC FIXTURE/);
    assert.match(card.textContent,/NOT_RUN \(explicit record\)/);
    assert.match(card.textContent,/Failed \(explicit record\)/);
    assert.match(card.textContent,/UNKNOWN \(explicit record\)/);
    assert.match(card.textContent,/Supported/);
    assert.match(card.textContent,/Mixed/);
    assert.match(card.textContent,/Contradicted/);
  }finally{
    h.cleanup();
  }
});
test("practice cards separate official sources from explicitly synthetic empirical fixtures",async()=>{
  const registry={
    ...normal,
    targets:[{id:"opencode",name:"OpenCode",kind:"harness"}],
    sources:[{id:"SRC-1",publisher:"Official Publisher",url:"https://fixture.example/source"}],
    practices:[{
      id:"BP-001",target:"opencode",category:"review",status:"active",
      ja:"確認を行う。",en:"Review changes.",scope:"OpenCode projects",
      reviewed:"2026-12-01",local_eval:"not_verified",evidence:["SRC-1"],
    }],
    evaluation_cases:[{
      id:"CASE-1",practice_id:"BP-001",claim:"A narrow fixture claim.",
      method:"static check",scope:{kind:"fixture",path:"AGENTS.md"},
      limitations:["Does not measure agent effectiveness."],reproduction:["Run the fixed fixture."],
    }],
    evaluation_evidence:[{
      evaluation_id:"EV-FIXTURE",practice_id:"BP-001",case_id:"CASE-1",
      execution_status:"executed",result:"supported",provenance:"synthetic_fixture",
      environment:{python:"fixture"},target_commit:"a".repeat(40),
      evidence_ref:"synthetic://fixture/EV-FIXTURE",
    }],
  };
  const h=harness(selection,null,registry);
  try{
    await ordinaryReady(h);
    const card=h.get("practice-list").children[0];
    const text=card.textContent;
    assert.match(text,/Official Publisher/);
    assert.match(text,/ローカル実測証拠/);
    assert.match(text,/A narrow fixture claim\./);
    assert.match(text,/合成Fixture/);
    assert.match(text,/Does not measure agent effectiveness\./);
    assert.match(text,/EV-FIXTURE/);
    assert.equal(registry.practices[0].local_eval,"not_verified");
  }finally{
    h.cleanup();
  }
});
function failClosed(h){
  assert.equal(h.get("ms-run").disabled,true);
  assert.match(h.get("ms-output").textContent,/INSUFFICIENT_EVIDENCE/);
  assert.doesNotMatch(h.get("ms-output").textContent,/CONDITIONAL/);
}
async function ordinaryReady(h,payload=h.registryPayload){
  h.pending["./data.json"].resolve(response(payload));
  await until(()=>h.get("generate").disabled===false);
}
async function selectionReady(h){
  h.pending["./api/v1/manifest.json"].resolve(response(h.fixture.manifest));
  h.pending["./"+path].resolve(binary(h.fixture.bytes));
  await until(()=>!h.get("ms-run").disabled);
}
test("successful selection in both registry completion orders, explicit attestation required",async()=>{
  for(const selectionFirst of [false,true]){
    const h=harness();
    try{
      assert.equal(h.get("ms-run").disabled,true);
      if(selectionFirst){await selectionReady(h);await ordinaryReady(h);}
      else{await ordinaryReady(h);await selectionReady(h);}
      h.get("ms-task").value=task;
      h.get("ms-models").children[0].selected=true;
      h.get("ms-models").children[1].selected=true;
      h.get("ms-run").fire("click");
      assert.match(h.get("ms-output").textContent,/INSUFFICIENT_EVIDENCE/);
      assert.doesNotMatch(h.get("ms-output").textContent,/CONDITIONAL/);
      h.get("ms-confirm").checked=true;
      h.get("ms-run").fire("click");
      assert.match(h.get("ms-output").textContent,/CONDITIONAL/);
      assert.match(h.get("ms-output").textContent,/MS-003/);
      const output=h.get("ms-output").textContent;
      assert.ok(output.indexOf("gpt-6.2-astra") < output.indexOf("gpt-6.2-sol"));
      h.get("ms-task").fire("change");
      assert.equal(h.get("ms-confirm").checked,false);
      h.get("ms-run").fire("click");
      assert.match(h.get("ms-output").textContent,/INSUFFICIENT_EVIDENCE/);
    }finally{
      h.cleanup();
    }
  }
});
test("unknown evidence state never becomes a conditional recommendation",async()=>{
  const unknown=JSON.parse(JSON.stringify(selection));
  unknown.matrix[task][0].evidence[0].state="FUTURE_STATE";
  const h=harness(unknown);
  try{
    await ordinaryReady(h);
    await selectionReady(h);
    h.get("ms-task").value=task;
    h.get("ms-models").children[0].selected=true;
    h.get("ms-confirm").checked=true;
    h.get("ms-run").fire("click");
    assert.match(h.get("ms-output").textContent,/INSUFFICIENT_EVIDENCE/);
    assert.doesNotMatch(h.get("ms-output").textContent,/CONDITIONAL/);
  }finally{
    h.cleanup();
  }
});
for(const mode of ["manifest-http","manifest-network","evidence-http","evidence-network","digest"]){
  test(mode+" remains fail-closed in both completion orders and languages",async()=>{
    for(const failureFirst of [true,false]){
      const h=harness();
      try{
        if(!failureFirst)await ordinaryReady(h);
        if(mode==="manifest-http")h.pending["./api/v1/manifest.json"].resolve({ok:false});
        else if(mode==="manifest-network")h.pending["./api/v1/manifest.json"].reject(new Error("offline"));
        else{
          h.pending["./api/v1/manifest.json"].resolve(response(h.fixture.manifest));
          if(mode==="evidence-http")h.pending["./"+path].resolve({ok:false});
          else if(mode==="evidence-network"){
            // Let the application attach its rejection handler first.
            await new Promise(resolve=>setImmediate(resolve));
            h.pending["./"+path].reject(new Error("offline"));
          }else{
            const corrupt=Buffer.from(h.fixture.bytes);corrupt[0]^=1;
            h.pending["./"+path].resolve(binary(corrupt));
          }
        }
        await until(()=>h.get("ms-output").textContent.includes("INSUFFICIENT_EVIDENCE"));
        failClosed(h);
        h.get("language").fire("click");
        failClosed(h);assert.match(h.get("ms-output").textContent,/Verified snapshot unavailable/);
        if(failureFirst)await ordinaryReady(h);
        failClosed(h);
        h.get("language").fire("click");
        failClosed(h);assert.match(h.get("ms-output").textContent,/検証済みスナップショット/);
        h.get("ms-confirm").checked=true;
        h.get("ms-confirm").fire("change");
        failClosed(h);
        h.get("ms-run").fire("click");
        failClosed(h);
        // No verified data became selectable; even a forced click cannot
        // generate a candidate after the failure.
        assert.equal(h.get("ms-models").children.length,0);
      }finally{
        h.cleanup();
      }
    }
  });
}
