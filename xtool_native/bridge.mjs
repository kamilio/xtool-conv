// Read the installed serialization modules; never start Electron or load its entry point.
// Verified against Studio 1.9.11, app.asar/.vite/renderer/editor/static/js/:
// src.DdHWCitr.js: Yi (XcsSnapshotDeserializer), Ui (XcsSnapshotSerializer), yn (version).
// src.CrP113uu.js: z (ZIP reader), ae (canonical validator), ot (open-load validator).
import fs from 'node:fs';
import vm from 'node:vm';
import {createHash} from 'node:crypto';

const CORE = 'src.DdHWCitr.js';
const BRIDGE = 'src.CrP113uu.js';
const MODULE_HASH = '2dce002a26375e349a9f74834e6c338e1fe287506c5d95892205cd0cb97f9b1b';

async function main() {
  if (Number(process.versions.node.split('.')[0]) < 22)
    throw Error(`Unsupported Node.js ${process.versions.node}; native Studio check requires Node.js 22 or newer`);
  const archive = fs.openSync(process.argv[2], 'r');
  let core, bridge, context;
  try {
    function read(offset, size) {
      const bytes = Buffer.alloc(size);
      if (fs.readSync(archive, bytes, 0, size, offset) !== size) throw Error('Truncated Studio app archive');
      return bytes;
    }
    const prefix = read(0, 16);
    const header = JSON.parse(read(16, prefix.readUInt32LE(12)));
    const dataOffset = 8 + prefix.readUInt32LE(4);
    function entry(name) {
      let item = header;
      for (const part of name.split('/')) item = item?.files?.[part];
      if (!item || item.unpacked || item.link || item.offset === undefined)
        throw Error(`Unsupported Studio runtime: missing bundled ${name}`);
      return read(dataOffset + Number(item.offset), item.size).toString('utf8');
    }
    const version = JSON.parse(entry('package.json')).version;
    if (version !== '1.9.11') throw Error(`Unsupported Studio runtime ${version}; verified version is 1.9.11`);
    // No process, require, fetch, browser storage, Electron IPC, or device globals.
    // The hash pin is the trust boundary; node:vm alone is not a security sandbox.
    const quiet = {debug() {}, info() {}, warn() {}, error() {}, log() {}};
    context = vm.createContext({TextEncoder, TextDecoder, btoa, atob, console: quiet});
    const modules = new Map(), sources = new Map();
    function module(name) {
      if (!modules.has(name)) {
        if (!/^[\w.-]+\.js$/.test(name)) throw Error('Unsupported Studio module import');
        const source = entry(`.vite/renderer/editor/static/js/${name}`);
        sources.set(name, source);
        modules.set(name, new vm.SourceTextModule(source, {context, identifier: name}));
      }
      return modules.get(name);
    }
    try {
      bridge = module(BRIDGE);
      await bridge.link(specifier => {
        if (!specifier.startsWith('./')) throw Error('Unsupported Studio module import');
        return module(specifier.slice(2));
      });
    } catch (error) {
      throw Error(`Unsupported Studio runtime: cannot load serialization module graph: ${error.message}`);
    }
    const hash = createHash('sha256');
    for (const name of [...sources.keys()].sort()) hash.update(name + '\0' + sources.get(name) + '\0');
    if (hash.digest('hex') !== MODULE_HASH)
      throw Error('Unsupported Studio runtime: serialization module hash changed; native check needs re-verification');
    await bridge.evaluate({timeout: 5000});
    core = module(CORE);
  } finally {
    fs.closeSync(archive);
  }
  context.core = core.namespace;
  context.bridge = bridge.namespace;
  context.input = new Uint8Array(fs.readFileSync(0));
  context.production = process.argv[3] === 'production';
  return await vm.runInContext(`(${check.toString()})()`, context, {timeout: 20000});
}

async function check() {
  const assert = (condition, message) => { if (!condition) throw Error(message); };
  const equal = (a, b) => core.Zn(a) === core.Zn(b);
  const vfs = bridge.ot(input);
  const files = new Map(vfs.entries.filter(e => e.kind === 'file').map(e => [e.path, e.content]));
  const json = name => files.get(name)?.type === 'json' ? files.get(name).value : undefined;
  const project = json('project.json');
  assert(project?.schemaMeta?.format === 'directory', 'Expected a directory-format .xs project');
  assert(Array.isArray(project.modules?.canvases), 'Missing project modules.canvases');
  const vectors = Object.assign({}, ...vfs.entries.filter(e => e.path.startsWith('vectors/svg/data-'))
    .map(e => e.content.value?.entries ?? {}));
  function ids(displays) {
    const result = displays.map(d => d.id).sort();
    assert(result.every(id => typeof id === 'string' && id), 'Missing native display ID');
    assert(new Set(result).size === result.length, 'Duplicate native display IDs');
    return result;
  }
  function jigRoles(displays) {
    return displays.filter(d => Object.hasOwn(d.customData?.xtoolConv ?? {}, 'flipJig'))
      .map(d => ({id: d.id, role: roleSnapshot(d.customData.xtoolConv.flipJig)}))
      .sort((a, b) => a.id.localeCompare(b.id));
  }
  function roleSnapshot(value, roundNumbers = false) {
    if (typeof value === 'number') {
      assert(Number.isFinite(value), 'Durable flip-jig role metadata contains a nonfinite number');
      return roundNumbers && !Number.isInteger(value) ? Number(value.toFixed(6)) : value;
    }
    if (Array.isArray(value)) return value.map(item => roleSnapshot(item, roundNumbers));
    if (value && typeof value === 'object')
      return Object.fromEntries(Object.entries(value).map(([key, item]) => [key, roleSnapshot(item, roundNumbers)]));
    return value;
  }
  function rolesEqual(a, b) {
    if (a === b) return true;
    if (!a || !b || typeof a !== 'object' || typeof b !== 'object'
        || Array.isArray(a) !== Array.isArray(b) || (Array.isArray(a) && a.length !== b.length)) return false;
    const keys = Object.keys(a);
    return equal(keys.sort(), Object.keys(b).sort()) && keys.every(key => rolesEqual(a[key], b[key]));
  }
  // Capture source geometry before the native parser mutates vector references.
  function geometry(display, source = false) {
    const result = {id: display.id, type: display.type, transform: display.transform,
      width: display.width, height: display.height};
    if (display.type === 'PATH') {
      result.path = source && display.vectorRef ? vectors[display.vectorRef.vectorHash] : display.dPath;
      if (production) assert(typeof result.path === 'string' && result.path.trim(),
        `Native PATH ${display.id} has no hydrated path geometry`);
    } else if (display.type === 'TEXT') {
      result.text = display.text;
      result.glyphs = (display.charJSONs ?? []).map(d => geometry(d, source));
      if (production) assert(result.glyphs.length, `Native TEXT ${display.id} has no saved glyph geometry`);
    } else if (display.type === 'BITMAP' || display.type === 'BITMAP_3D') {
      const resource = source && files.get(display.resourcePath);
      if (resource?.type === 'binary') {
        let bytes = '';
        for (let i = 0; i < resource.value.length; i += 32768)
          bytes += String.fromCharCode(...resource.value.subarray(i, i + 32768));
        result.pixels = btoa(bytes);
      } else result.pixels = display.base64?.split(',')[1];
      if (production) assert(result.pixels?.length, `Native BITMAP ${display.id} has no hydrated image data`);
    } else if (display.type === 'CIRCLE') {
      if (production) assert([display.width, display.height].every(n => Number.isFinite(n) && n > 0),
        `Native CIRCLE ${display.id} has no nonempty dimensions`);
    } else if (production) {
      throw Error(`Unverified native geometry type ${display.type} on display ${display.id}`);
    }
    return result;
  }
  const expectedRoles = [];
  const expected = project.modules.canvases.map(id => {
    const header = json(`canvases/${id}.json`);
    assert(header?.id === id, `Missing or mismatched native canvas header ${id}`);
    assert(Array.isArray(header.chunkLayout?.chunkIndexes), `Missing native chunk layout ${id}`);
    const displays = header.chunkLayout.chunkIndexes.flatMap(index => {
      const chunk = json(`canvases/${id}/displays-${index}.json`);
      assert(Array.isArray(chunk?.displays), `Missing native canvas chunk ${id}/${index}`);
      return chunk.displays;
    }).filter(d => !d.__versionGuard && d.id !== '__xtool_version_guard__');
    // Freeze nested source metadata before the vendor loader can mutate it.
    expectedRoles.push({id, roles: jigRoles(displays)});
    return {id, ids: ids(displays), geometry: displays.map(d => geometry(d, true)).sort((a, b) => a.id.localeCompare(b.id))};
  });
  assert(new Set(expected.map(c => c.id)).size === expected.length, 'Duplicate canvas IDs');
  const sourceProcessing = core.Zn(vfs.entries.filter(e => e.kind === 'file' && e.path.startsWith('devices/')
    && e.path.endsWith('.json')).map(e => e.content.value.processing));
  const model = new core.K().deserialize(vfs);
  core.zt(model.project.version);
  assert(sourceProcessing === core.Zn(model.devices.map(d => d.processing)),
    'Native loading changed processing settings or bindings');
  const required = model.project.appMinRequiredVersion;
  if (required) {
    // Same numeric dotted comparison used by projectStore.validateProjectVersion.
    const actual = '1.9.11'.split('.'), wanted = required.split('.');
    for (let i = 0; i < Math.max(actual.length, wanted.length); i++) {
      const a = parseInt(actual[i] ?? '0'), b = parseInt(wanted[i] ?? '0');
      assert(!(a < b), `Project requires Studio ${required}; installed runtime is 1.9.11`);
      if (a > b) break;
    }
  }
  const validation = await bridge.ht(model, vfs, {throwOnError: true});
  function snapshot(canvases) {
    return canvases.map(c => {
      const displays = c.displays.filter(d => !d.__versionGuard && d.id !== '__xtool_version_guard__');
      return {id: c.id, ids: ids(displays), geometry: displays.map(d => geometry(d)).sort((a, b) => a.id.localeCompare(b.id))};
    });
  }
  const loaded = snapshot(model.canvases);
  const loadedRoles = model.canvases.map(c => ({id: c.id, roles: jigRoles(c.displays)}));
  assert(rolesEqual(expectedRoles, loadedRoles), 'Native loading changed durable flip-jig role metadata');
  assert(equal(expected, loaded), 'Native loading changed canvas/display IDs or path, glyph, or bitmap geometry');
  if (production) assert(loaded.length && loaded.every(c => c.ids.length), 'Native loading produced an empty canvas');
  const processing = core.Zn([model.devices, model.profiles]);
  const saved = new core.J().serialize(model);
  const restored = new core.K().deserialize(saved);
  const roundtrip = snapshot(restored.canvases);
  const roundtripRoles = restored.canvases.map(c => ({id: c.id, roles: jigRoles(c.displays)}));
  assert(rolesEqual(roleSnapshot(loadedRoles, true), roundtripRoles),
    'Native serialization changed durable flip-jig role metadata beyond six-decimal numeric normalization');
  // Studio deliberately rounds numeric display coordinates to six decimal places.
  function geometryEqual(a, b) {
    if (typeof a === 'number' && typeof b === 'number') return Math.abs(a - b) <= 0.00000051;
    if (a === b) return true;
    if (!a || !b || typeof a !== 'object' || typeof b !== 'object') return false;
    const keys = Object.keys(a);
    return equal(keys.sort(), Object.keys(b).sort()) && keys.every(k => geometryEqual(a[k], b[k]));
  }
  assert(geometryEqual(loaded, roundtrip), 'Native serialization changed canvas/display IDs or path, glyph, or bitmap geometry');
  assert(processing === core.Zn([restored.devices, restored.profiles]),
    'Native serialization changed device settings, processing bindings, profiles, or patches');
  const editProbes = [], sequentialEditProbes = [];
  if (production) for (const device of model.devices) {
    const canvases = new Map(model.canvases.map(c => [c.id, new Set(c.displays.map(d => d.id))]));
    const scopes = Object.entries(device.processing).flatMap(([canvasId, canvas]) =>
      Object.keys(canvas.modes).map(mode => ({deviceId: device.id, canvasId, mode})));
    function workspaceFrom(config = device, profiles = model.profiles) {
      const workspace = new core.Qt({projectPath: 'memory://native-check', cacheProvider: new core.h()});
      workspace.deviceManager.getOrCreateDevice(device.id).fromDirectorySchema(
        JSON.parse(JSON.stringify(config)), {sharedProfiles: profiles});
      workspace.deviceManager.activeDeviceId = device.id;
      return workspace;
    }
    function parameters(engine, scopes) {
      const result = [];
      for (const {canvasId: cid, mode: name} of scopes) {
        for (const binding of engine.getBindingsByCanvasMode(cid, name)) {
          if (binding.shadowOf) continue;
          const displays = binding.displayIds.filter(id => canvases.get(cid)?.has(id));
          if (!displays.length) continue;
          for (const patchId of binding.patchIds ?? []) assert(engine.getPatch(patchId),
            `Native parameter edit/load leaves missing patch ${patchId} on canvas ${cid}`);
          const resolved = engine.resolveParamsForBinding(binding, name);
          assert(resolved, `Native processing cannot resolve binding ${binding.bindingId}`);
          for (const id of displays) result.push({canvas: cid, mode: name, id,
            type: resolved.processingType, values: {...resolved.values}, material: resolved.material});
        }
      }
      return result.sort((a, b) => `${a.canvas}/${a.mode}/${a.id}`.localeCompare(`${b.canvas}/${b.mode}/${b.id}`));
    }
    for (const [canvasId, canvas] of Object.entries(device.processing)) for (const mode of Object.keys(canvas.modes)) {
      // A fresh native memory workspace for every single-canvas probe.
      const workspace = workspaceFrom();
      const engine = workspace.getActiveCore();
      engine.setActiveMode(canvasId, mode);
      const before = parameters(engine, scopes), updates = new Map();
      for (const item of before) if (item.canvas === canvasId && item.mode === mode) {
        const field = ['power', 'speed', 'repeat'].find(key => Number.isFinite(item.values[key]));
        assert(field, `Native edit probe has no supported numeric parameter for ${item.id}`);
        const value = item.values[field] + (field === 'power' && item.values[field] >= 100 ? -1 : 1);
        updates.set(item.id, {[field]: value});
        item.values[field] = value;
        // Native manual parameter edits intentionally remove the material preset association.
        delete item.material;
      }
      if (!updates.size) continue;
      workspace.updateDisplayParamsBatch(updates, {scope: {deviceId: device.id, canvasId, mode}});
      const after = parameters(engine, scopes);
      for (const item of after) if (item.canvas === canvasId && item.mode === mode) delete item.material;
      assert(equal(before, after), `Native edit on canvas ${canvasId} changed unintended effective processing values`);
      const exported = engine.exportV2DeviceConfig({id: device.id, useProfileRefs: true});
      for (const [cid, c] of Object.entries(exported.processing)) for (const m of Object.values(c.modes)) {
        for (const binding of m.bindings) {
          if (binding.shadowOf || !binding.displayIds.some(id => canvases.get(cid)?.has(id))) continue;
          for (const patchId of binding.patchIds ?? []) assert(m.patches[patchId],
            `Native save after parameter edit leaves missing patch ${patchId} on canvas ${cid}`);
        }
      }
      editProbes.push({device_id: device.id, canvas_id: canvasId, mode, displays: updates.size});
    }
    // The native device exporter emits active modes only. Fresh probes above
    // cover every stored mode; sequential export/reload covers active modes.
    const activeScopes = scopes.filter(s => s.mode === (device.processing[s.canvasId].activeMode || 'LASER_PLANE'));
    const initial = parameters(workspaceFrom().getActiveCore(), activeScopes);
    const key = item => `${item.canvas}/${item.mode}/${item.id}`;
    const inScope = (item, scope) => item.canvas === scope.canvasId && item.mode === scope.mode;
    for (let a = 0; a < activeScopes.length; a++) for (let b = a + 1; b < activeScopes.length; b++) {
      const first = activeScopes[a], second = activeScopes[b];
      const types = new Set(initial.filter(item => inScope(item, first)).map(item => item.type));
      for (const type of types) {
        if (!initial.some(item => inScope(item, second) && item.type === type)) continue;
        let workspace = workspaceFrom(), engine = workspace.getActiveCore();
        const expected = initial.map(item => ({...item, values: {...item.values}})), touched = new Set();
        const settings = core.Zn(activeScopes.map(scope => ({
          data: engine.getProcessingData(scope.canvasId, scope.mode),
          ignored: engine.getIgnoredDisplayIds(scope.canvasId, scope.mode),
        })));
        const verify = () => {
          const actual = parameters(engine, activeScopes);
          for (const item of actual) if (touched.has(key(item))) delete item.material;
          assert(equal(expected, actual),
            `Native sequential parameter edit changed unintended values or untouched materials (${type})`);
          assert(settings === core.Zn(activeScopes.map(scope => ({
            data: engine.getProcessingData(scope.canvasId, scope.mode),
            ignored: engine.getIgnoredDisplayIds(scope.canvasId, scope.mode),
          }))), 'Native sequential parameter edit changed mode settings or ignored displays');
        };
        for (const [scope, restore] of [[first, false], [second, false], [first, true]]) {
          const updates = new Map();
          for (const item of initial.filter(item => inScope(item, scope) && item.type === type)) {
            const field = ['power', 'speed', 'repeat'].find(name => Number.isFinite(item.values[name]));
            assert(field, `Native sequential edit has no numeric parameter for ${item.id}`);
            const value = item.values[field] + (restore ? 0 : field === 'power' && item.values[field] >= 100 ? -1 : 1);
            updates.set(item.id, {[field]: value});
            const wanted = expected.find(other => key(other) === key(item));
            wanted.values[field] = value;
            delete wanted.material;
            touched.add(key(item));
          }
          workspace.updateDisplayParamsBatch(updates, {scope});
          verify();
          const exported = engine.exportV2DeviceConfig({id: device.id, useProfileRefs: true});
          const profiles = {profiles: Object.fromEntries(engine.getAllProfiles().map(p => [p.id, p]))};
          workspace = workspaceFrom(exported, profiles);
          engine = workspace.getActiveCore();
          verify();
        }
        sequentialEditProbes.push({device_id: device.id, canvases: [first.canvasId, second.canvasId],
          modes: [first.mode, second.mode], processing_type: type, edits: 3, native_reloads: 3,
          edited_displays: touched.size, untouched_displays: initial.length - touched.size});
      }
    }
  }
  return {
    studio_version: '1.9.11', runtime_hash: '2dce002a26375e349a9f74834e6c338e1fe287506c5d95892205cd0cb97f9b1b',
    check: 'native snapshot serialization and in-memory parameter edits (no editor rendering or device processing)',
    project_version: model.project.version,
    canvases: loaded.map((c, i) => ({
      id: c.id, source_displays: expected[i].ids.length, loaded_displays: c.ids.length,
      roundtrip_displays: roundtrip[i].ids.length,
      paths: c.geometry.filter(d => d.type === 'PATH').length,
      texts: c.geometry.filter(d => d.type === 'TEXT').length,
      glyphs: c.geometry.reduce((n, d) => n + (d.glyphs?.length ?? 0), 0),
      bitmaps: c.geometry.filter(d => d.type === 'BITMAP' || d.type === 'BITMAP_3D').length,
      jig_roles: loadedRoles[i].roles.length,
    })),
    geometry_preserved: true, processing_preserved: true, jig_roles_preserved: true, edit_probes: editProbes,
    sequential_edit_probes: sequentialEditProbes,
    sequential_edit_scope: 'active modes, numeric parameter edits; type switches/profile replacement untested',
    warnings: validation.findings,
  };
}

main().then(report => console.log(JSON.stringify(report))).catch(error => {
  console.log(JSON.stringify({error: error.message}));
  process.exitCode = 1;
});
