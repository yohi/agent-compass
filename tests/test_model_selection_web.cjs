const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const {webcrypto, createHash} = require("node:crypto");

// Execute the real application script with a minimal DOM/fetch harness. No
// browser dependency, external network, or copied production state machine.
const app = fs.readFileSync("web/app.js", "utf8");
const task = "implementation", model = "gpt-6.2-sol";
const evidence = {id:"MS-003", ja:"候補", en:"Candidate", inspected:"2026-11-29",
  expires:"2027-02-27", effort:"medium", locator:"section", publisher:"OpenAI",
  url:"https://developers.openai.com/api/docs/guides/model-selection"};
const selection = {schema_version:1, policy:{ranking:"disabled"}, evaluations:[],
  tasks:[{id:task, ja:"実装", en:"Implementation"}],
  models:[{id:model, family:"OpenAI GPT", name:"GPT-6.2 Sol"}],
  matrix:{[task]:[{model:{id:model}, evidence:[evidence]}]}};
const bytes = Buffer.from(JSON.stringify(selection));
const path = "api/v1/model-selection.json";
const manifest = {schema_version:1, base_url:"https://yohi.github.io/agent-compass/",
  files:{[path]:{bytes:bytes.length, sha256:createHash("sha256").update(bytes).digest("hex")}}};
const normal = {schema_version:1, version:"test", registry_sha256:"a".repeat(64),
  practices:[], sources:[], targets:[], generation:{harnesses:{}, frameworks:[]}};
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
function harness(){
  const pending = Object.fromEntries(["./data.json","./api/v1/manifest.json","./"+path]
    .map(p=>[p,deferred()]));
  const nodes=new Map();
  const get=id=>{if(!nodes.has(id))nodes.set(id,new Element());return nodes.get(id);};
  class FixedDate extends Date {
    constructor(...args){super(...(args.length?args:["2026-11-29T12:00:00Z"]));}
  }
  const context=vm.createContext({document:{getElementById:get,createElement:()=>new Element(),
    querySelectorAll:()=>[],documentElement:{}}, fetch:url=>pending[url].promise,
    crypto:webcrypto, TextDecoder, URL, Date:FixedDate});
  vm.runInContext(app,context);
  return {get,pending,context};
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
  h.pending["./api/v1/manifest.json"].resolve(response(manifest));
  h.pending["./"+path].resolve(binary(bytes));
  await until(()=>!h.get("ms-run").disabled);
}
test("successful selection in both registry completion orders, explicit attestation required",async()=>{
  for(const selectionFirst of [false,true]){
    const h=harness();
    assert.equal(h.get("ms-run").disabled,true);
    if(selectionFirst){await selectionReady(h);await ordinaryReady(h);}
    else{await ordinaryReady(h);await selectionReady(h);}
    h.get("ms-task").value=task;
    h.get("ms-models").children[0].selected=true;
    h.get("ms-run").fire("click");
    assert.match(h.get("ms-output").textContent,/INSUFFICIENT_EVIDENCE/);
    assert.doesNotMatch(h.get("ms-output").textContent,/CONDITIONAL/);
    h.get("ms-confirm").checked=true;
    h.get("ms-run").fire("click");
    assert.match(h.get("ms-output").textContent,/CONDITIONAL/);
    assert.match(h.get("ms-output").textContent,/MS-003/);
    h.get("ms-task").fire("change");
    assert.equal(h.get("ms-confirm").checked,false);
    h.get("ms-run").fire("click");
    assert.match(h.get("ms-output").textContent,/INSUFFICIENT_EVIDENCE/);
  }
});
for(const mode of ["manifest-http","manifest-network","evidence-http","evidence-network","digest"]){
  test(mode+" remains fail-closed in both completion orders and languages",async()=>{
    for(const failureFirst of [true,false]){
      const h=harness();
      if(!failureFirst)await ordinaryReady(h);
      if(mode==="manifest-http")h.pending["./api/v1/manifest.json"].resolve({ok:false});
      else if(mode==="manifest-network")h.pending["./api/v1/manifest.json"].reject(Error("offline"));
      else{
        h.pending["./api/v1/manifest.json"].resolve(response(manifest));
        if(mode==="evidence-http")h.pending["./"+path].resolve({ok:false});
        else if(mode==="evidence-network"){
          // Let the application attach its rejection handler first.
          await new Promise(resolve=>setImmediate(resolve));
          h.pending["./"+path].reject(Error("offline"));
        }else{
          const corrupt=Buffer.from(bytes);corrupt[0]^=1;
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
      assert.equal(vm.runInContext("selectionData === undefined",h.context),true);
    }
  });
}
