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
  constructor(){this.children=[];this.value="";this.checked=false;this.disabled=false;this.selected=false;this.handlers={};this.text="";}
  get textContent(){return this.text+this.children.map(x=>x.textContent).join("");}
  set textContent(value){this.text=String(value);this.children=[];}
  append(...nodes){this.children.push(...nodes);}
  prepend(...nodes){this.children.unshift(...nodes);}
  replaceChildren(...nodes){this.text="";this.children=nodes;}
  get selectedOptions(){return this.children.filter(x=>x.selected);}
  addEventListener(event, fn){this.handlers[event]=fn;}
  fire(event){this.handlers[event]();}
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
function harness(selectionPayload=selection){
  const fixture=fixtureFor(selectionPayload);
  const pending = Object.fromEntries(["./data.json","./api/v1/manifest.json","./"+path]
    .map(p=>[p,deferred()]));
  const nodes=new Map();
  const get=id=>{
    if(!nodes.has(id)){
      nodes.set(id,new Element());
    }
    return nodes.get(id);
  };
  class FixedDate extends Date {
    constructor(...args){super(...(args.length?args:[asOf+"T12:00:00Z"]));}
  }
  const globals={document:{getElementById:get,createElement:()=>new Element(),
    querySelectorAll:()=>[],documentElement:{}}, fetch:url=>pending[url].promise,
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
    return {get,pending,cleanup,fixture};
  }catch(error){
    cleanup();
    throw error;
  }
}
function failClosed(h){
  assert.equal(h.get("ms-run").disabled,true);
  assert.match(h.get("ms-output").textContent,/INSUFFICIENT_EVIDENCE/);
  assert.doesNotMatch(h.get("ms-output").textContent,/CONDITIONAL/);
}
async function ordinaryReady(h){
  h.pending["./data.json"].resolve(response(normal));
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
