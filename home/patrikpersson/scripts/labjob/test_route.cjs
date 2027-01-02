const {test} = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const code = fs.readFileSync(__dirname + "/route.js", "utf8");

function fixture(overrides={}) {
  const local = overrides.local || "z840";
  const peer = local === "t14" ? "z840" : "t14";
  const workspace = {root:"/home/user/Code/evergreen",exists:true,revision:"a",writable:true,dirty:false};
  const hosts = {z840:{available:true},t14:{available:true}};
  hosts[peer].checkout = {...workspace,...overrides.remote};
  const ctx = {local,managed:"evergreen",workspace,hosts};
  Object.assign(workspace,overrides.workspace);
  if (overrides.busy) hosts.t14.available = false;
  const calls = [];
  const tools = {
    async exec_command({cmd}) {
      calls.push(cmd);
      if (cmd==="labjob prepare") hosts[peer].checkout.revision = "a";
      return {exit_code:0,output:JSON.stringify(ctx)};
    },
    async mcp__t3_code__t3_environment_links() {
      return {structuredContent:{links:[{label:peer,environmentId:"peer",status:"reachable",access:"approval-required",...overrides.link}]}};
    },
    async mcp__t3_code__t3_project_list({environmentId}) {
      if (overrides.computeOnly && environmentId)
        return {structuredContent:{projects:[{id:"compute",workspaceRoot:"/home/patrikpersson/homelab-compute"}]}};
      return {structuredContent:{projects:environmentId && overrides.missing ? [] :
        [{id:environmentId || local,workspaceRoot:workspace.root}]}};
    },
    async mcp__t3_code__t3_thread_list() { return {structuredContent:{total:overrides.active || 0}}; },
    async mcp__t3_code__orchestrator_capabilities({environmentId}) {
      return {structuredContent:{inheritedProviderInstanceId:"codex",inheritedModel:"gpt",runtimeMode:"full-access",
        providers:[{providerInstanceId:"codex",canRunChildTask:true,models:[{id:"gpt"}]},
          {providerInstanceId:"claudeAgent",canRunChildTask:!environmentId,models:[{id:"opus"}],constraints:["signed out"]}]}};
    }
  };
  return {route:eval(code),calls};
}
test("live eligible target uses supervised T14 and the exact model",async()=>{
  const plan=await fixture().route();
  assert.equal(plan.host,"t14");
  assert.deepEqual(plan.target,{projectId:"peer",environmentId:"peer",providerInstanceId:"codex",model:"gpt"});
  assert.equal(plan.runtimeMode,"approval-required");
});
test("Evergreen never substitutes an available model or requires an extra login",async()=>{
  const plan=await fixture().route({provider:"claudeAgent",model:"opus"});
  assert.equal(plan.host,"z840");
  assert.match(plan.reasons.t14.join(),/signed out/);
  assert.equal((await fixture().route({model:"other"})).host,"blocked");
});
test("avoid unsafe projects, edits, stale environments and wrong hosts",async()=>{
  for (const opts of [{missing:true},{workspace:{dirty:true}},{remote:{dirty:true}},{busy:true},
    {link:{status:"expired"}},{link:{access:"read-only"}},{remote:{revision:"b"},active:1}]) {
    const {route,calls}=fixture(opts);
    assert.equal((await route()).host,"z840");
    assert.deepEqual(calls,["labjob context"]);
  }
  assert.equal((await fixture().route({paths:["/tank/work/tmp/source"]})).host,"z840");
  assert.equal((await fixture({remote:{shallow:true}}).route({history:true})).host,"z840");
  assert.equal((await fixture().route({mode:"full-access"})).host,"z840");
  assert.equal((await fixture({busy:true}).route({host:"t14"})).host,"queue");
});
test("managed clean copy refreshes once, then revision is rechecked",async()=>{
  const {route,calls}=fixture({remote:{revision:"b"}});
  assert.equal((await route()).host,"t14");
  assert.deepEqual(calls,["labjob context","labjob prepare","labjob context"]);
});
test("T14 can target z840 through the reverse link",async()=>{
  const plan=await fixture({local:"t14"}).route({host:"z840"});
  assert.equal(plan.host,"z840");
  assert.equal(plan.target.environmentId,"peer");
});

test("explicit standalone work can use Homelab compute without access to files",async()=>{
  const {route}=fixture({workspace:{dirty:true},computeOnly:true});
  assert.equal((await route()).host,"z840");
  const plan=await route({standalone:true});
  assert.equal(plan.host,"t14");
  assert.equal(plan.target.projectId,"compute");
  assert.equal(plan.revision,undefined);
  await assert.rejects(route({standalone:true,paths:["/tank/path"]}));
});
