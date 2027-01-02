// Loaded by T3 Code inside functions.exec. No tokens, copied credentials or cached providers.
// Return a placement and the exact target fields. Never launch, upgrade access or change models.
(async ({provider, model, host, standalone = false, paths = [], history = false, write = false, prepare = true,
         mode = "approval-required"} = {}) => {
  const call = async (name, args = {}) => {
    const response = await tools["mcp__t3_code__" + name](args);
    if (response.isError || !response.structuredContent)
      throw Error(name + " failed: " + (response.content?.[0]?.text || "empty reply").slice(0, 180));
    return response.structuredContent;
  };
  const run = async (cmd) => {
    let r = await tools.exec_command({cmd, yield_time_ms: 10000});
    let stdout = r.output;
    while (r.session_id) {
      r = await tools.write_stdin({session_id: r.session_id, chars:"", yield_time_ms:10000});
      stdout += r.output;
    }
    if (r.exit_code !== 0) throw Error(cmd + " failed: " + stdout.slice(-240));
    // SSH diagnostics share the tool output stream. The client prints one JSON line.
    const line = stdout.trim().split("\n").reverse().find(x => x.startsWith("{"));
    if (!line) throw Error(cmd + " did not return a placement record");
    return JSON.parse(line);
  };
  const access = ["read-only", "approval-required", "auto-accept-edits", "auto", "full-access"];
  if (access.indexOf(mode) < 1) throw Error("Unknown runtime mode");
  const [links, first, here] = await Promise.all([
    call("t3_environment_links"), run("labjob context"), call("orchestrator_capabilities",
      model ? {search:model} : {})
  ]);
  const {local, managed, workspace} = first;
  if (!["z840","t14"].includes(local)) throw Error("Use the local T3 environment on z840 or t14");
  const peer = local === "t14" ? "z840" : "t14";
  const link = links.links.find(x => x.label === peer);
  if (provider && !model && provider !== here.inheritedProviderInstanceId)
    throw Error("Specify the requested provider's model");
  provider ??= here.inheritedProviderInstanceId;
  model ??= here.inheritedModel;
  if (!provider || !model) throw Error("Supply provider and model");
  if (standalone && (history || paths.length || write))
    throw Error("Standalone tasks cannot require files, history or edits");
  const required = new Set(host ? [host] : []);
  for (const p of paths) {
    if (/^\/(tank|srv)(\/|$)/.test(p)) required.add("z840");
    else if (!p.startsWith(workspace.root + "/") || p.split("/").includes("..")) required.add(local);
  }
  if (required.size > 1 || [...required].some(n => !["z840","t14"].includes(n)))
    throw Error("Resolve conflicting host requirements");
  const projects = async (env, root) => {
    let cursor = 0;
    do {
      const page = await call("t3_project_list", {...env, cursor, limit:100});
      const p = page.projects.find(p => p.workspaceRoot === root && !p.archivedAt && !p.deletedAt);
      if (p) return p;
      cursor = page.nextCursor;
    } while (cursor != null);
  };
  const candidates = {};
  async function check(name, ctx, refresh) {
    const remote = name !== local;
    const c = candidates[name] = {reasons:[]};
    const reject = why => c.reasons.push(why);
    if (required.size && !required.has(name)) reject("requested files or service live on " + [...required][0]);
    if (remote && (!link || link.status !== "reachable")) {reject("T3 link " + (link?.status || "missing")); return;}
    const env = remote ? {environmentId: link.environmentId} : {};
    if (remote && access.indexOf(link.access) < access.indexOf(mode)) reject("link permits " + link.access);
    if (access.indexOf(here.runtimeMode) < access.indexOf(mode)) reject("caller permits " + here.runtimeMode);
    const capacity = ctx.hosts[name];
    const repo = remote ? capacity?.checkout : ctx.workspace;
    const independent = standalone && remote && name === "t14";
    if (!independent && remote && !managed) reject("source belongs to the local workspace");
    if (!independent && remote && workspace.dirty) reject("uncommitted source edits");
    if (!independent && remote && repo?.dirty) reject("destination has local edits");
    if (!independent && remote && managed && !repo?.exists) reject("checkout missing or unavailable");
    if (write && repo && !repo.writable) reject("checkout not writable");
    if (history && (repo?.shallow || !repo?.revision)) reject("history unavailable");
    const [caps, project] = await Promise.all([
      remote ? call("orchestrator_capabilities",{...env, search:model}) : here,
      projects(env, independent ? "/home/patrikpersson/homelab-compute" : workspace.root)
    ]);
    if (!project) reject("T3 project missing");
    const p = caps.providers.find(x => x.providerInstanceId === provider);
    if (!p?.canRunChildTask) reject(provider + ": " + (p?.constraints?.[0] || "unavailable"));
    else if (!p.models.some(x => x.id === model)) reject(model + " unavailable");
    else if (p.runtimeModes && !p.runtimeModes.includes(mode)) reject("provider does not support " + mode);
    if (!independent && remote && managed && repo?.exists && repo.revision !== workspace.revision) {
      if (refresh && prepare && !c.reasons.length && capacity.available && local === "z840") {
        const open = await call("t3_thread_list",{...env,projectId:project.id,settled:false,limit:1});
        if (!open.total) {
          await run("labjob prepare");
          const fresh = await run("labjob context");
          if (fresh.workspace.dirty || fresh.workspace.revision !== workspace.revision)
            throw Error("source changed during preparation");
          return check(name,fresh,false);
        }
      }
      reject("revision differs");
    }
    if (!c.reasons.length) {
      c.target={...env,projectId:project.id,providerInstanceId:p.providerInstanceId,model};
      c.ready=!!capacity?.available;
      if (!c.ready) reject(capacity?.reason || "capacity unavailable");
    }
  }
  await Promise.all([local, peer].map(async name => {
    try { await check(name,first,true); }
    catch (e) { candidates[name]={reasons:[String(e.message)]}; }
  }));
  const choice = ["t14","z840"].find(n => candidates[n].ready);
  return {host:choice || (Object.values(candidates).some(c=>c.target) ? "queue" : "blocked"),
          revision:standalone ? undefined : workspace.revision, target:candidates[choice]?.target, runtimeMode:mode,
          reasons:Object.fromEntries(Object.entries(candidates).map(([k,v])=>[k,v.reasons]))};
})
