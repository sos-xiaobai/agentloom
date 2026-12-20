/* AgentLoom · offline mock adapter (visual regression only, enabled by ?mock=1)
 * Reads web/mock_snapshot.json and emulates the read APIs + a lightweight local
 * state machine for controls so the console can be reviewed without a server.
 * The default, production path never touches this file.
 */
(function (global) {
  'use strict';

  var M = { data: null, loadedAt: 0, clockBase: 0, counter: 0 };

  function clone(v) { return v == null ? v : JSON.parse(JSON.stringify(v)); }
  function nowIso() { return new Date(M.clockBase + (Date.now() - M.loadedAt)).toISOString(); }
  function fail(code, message, status) {
    var e = new Error(message || 'mock 请求失败');
    e.code = code || 'MOCK_ERROR';
    e.status = status || 400;
    throw e;
  }
  function randHex(n) {
    var s = '';
    var chars = '0123456789abcdef';
    for (var i = 0; i < n; i++) s += chars[Math.floor(Math.random() * chars.length)];
    return s;
  }
  function maxSeq(s) {
    var m = 0;
    (s.events || []).forEach(function (e) { if ((e.seq || 0) > m) m = e.seq || 0; });
    return m;
  }
  function pushEvent(s, type, message, payload) {
    var ts = nowIso();
    var seq = maxSeq(s) + 1;
    s.events = s.events || [];
    s.events.push({ seq: seq, ts: ts, type: type, message: message, payload: payload || {} });
    if (s.events.length > 600) s.events = s.events.slice(-600);
    s.server_time = ts;
    if (s.run) s.run.updated_at = ts;
    return seq;
  }
  function summaryOf(s) {
    var run = s.run || {};
    var blockers = (s.blockers || []).filter(function (b) { return b && (b.status === 'open' || b.status == null); })
      .map(function (b) { return { id: b.id, kind: b.kind, title: b.title }; });
    var current = [];
    ((s.workflow && s.workflow.nodes) || []).forEach(function (n) {
      var st = (s.nodes || {})[n.id] || {};
      if (st.status === 'running' || st.status === 'waiting') current.push(n.id);
    });
    var summary = '';
    if (run.result && run.result.summary) summary = run.result.summary;
    else if (run.error && run.error.message) summary = run.error.message;
    return {
      id: run.id, workflow: run.workflow, workflow_version: run.workflow_version,
      title: run.title || (s.workflow && s.workflow.title) || run.workflow,
      status: run.status, created_at: run.created_at, updated_at: run.updated_at,
      started_at: run.started_at, ended_at: run.ended_at,
      usage: run.usage || {}, open_blockers: blockers, current_nodes: current, summary: summary
    };
  }
  function syncRun(s) {
    if (!M.data) return;
    M.data.runs = M.data.runs || [];
    var sum = summaryOf(s);
    var found = false;
    for (var i = 0; i < M.data.runs.length; i++) {
      if (M.data.runs[i].id === sum.id) { M.data.runs[i] = sum; found = true; break; }
    }
    if (!found) M.data.runs.unshift(sum);
    M.data.runs.sort(function (a, b) { return (Date.parse(b.updated_at) || 0) - (Date.parse(a.updated_at) || 0); });
  }
  function snapOf(id) {
    var s = (M.data.snapshots || {})[id];
    if (!s) fail('RUN_NOT_FOUND', '运行不存在：' + id, 404);
    return s;
  }
  function gateOptionsFor(s, b) {
    if (b && Array.isArray(b.options) && b.options.length) return b.options;
    var spec = null;
    ((s.workflow && s.workflow.nodes) || []).forEach(function (n) { if (n.id === b.node_id) spec = n; });
    return (spec && spec.decisions) || [];
  }

  function init() {
    if (M.data) return Promise.resolve(M.data);
    return fetch('./assets/mock_snapshot.json', { cache: 'no-store' }).then(function (r) {
      if (!r.ok) throw new Error('无法读取 mock_snapshot.json（HTTP ' + r.status + '）');
      return r.json();
    }).then(function (d) {
      M.data = d;
      M.loadedAt = Date.now();
      var base = d.clock_base || '';
      if (!base && d.snapshots) {
        var ks = Object.keys(d.snapshots);
        if (ks.length) base = d.snapshots[ks[0]].server_time || '';
      }
      M.clockBase = Date.parse(base) || Date.now();
      M.counter = 0;
      return d;
    });
  }

  function handle(method, path, body) {
    body = body || {};
    var u = new URL('http://mock.local' + path);
    var parts = u.pathname.split('/').filter(Boolean).map(function (p) { try { return decodeURIComponent(p); } catch (e) { return p; } });
    if (method === 'GET') {
      if (parts[0] === 'meta') return clone(M.data.meta || {});
      if (parts[0] === 'capabilities') return clone(M.data.capabilities || {});
      if (parts[0] === 'workflows') {
        if (parts.length === 1) return { workflows: clone(M.data.workflows || []) };
        var wfname = parts[1];
        var wf = (M.data.workflow_specs || {})[wfname];
        if (!wf) fail('WORKFLOW_NOT_FOUND', '工作流不存在：' + wfname, 404);
        return clone(wf);
      }
      if (parts[0] === 'runs') {
        if (parts.length === 1) {
          var list = (M.data.runs || []).slice();
          var stq = u.searchParams.get('status');
          if (stq) list = list.filter(function (r) { return r.status === stq; });
          var wfq = u.searchParams.get('workflow');
          if (wfq) list = list.filter(function (r) { return r.workflow === wfq; });
          list.sort(function (a, b) { return (Date.parse(b.updated_at) || 0) - (Date.parse(a.updated_at) || 0); });
          return { runs: clone(list), total: list.length };
        }
        var s = snapOf(parts[1]);
        if (parts.length === 2) return clone(s);
        if (parts[2] === 'events') {
          var evs = (s.events || []).slice().sort(function (a, b) { return (a.seq || 0) - (b.seq || 0); });
          var after = Number(u.searchParams.get('after_seq') || 0);
          var limit = Number(u.searchParams.get('limit') || 500);
          var out = evs.filter(function (e) { return (e.seq || 0) > after; }).slice(0, limit);
          return { events: clone(out), last_seq: evs.length ? evs[evs.length - 1].seq : 0 };
        }
      }
      if (parts[0] === 'artifacts') {
        var aid = parts[1] || '';
        var art = (M.data.artifacts || {})[aid];
        if (!art) fail('ARTIFACT_NOT_FOUND', '工件不存在：' + aid, 404);
        return clone(art);
      }
      fail('NOT_FOUND', 'mock 不支持该接口：' + method + ' ' + path, 404);
    }

    if (method === 'POST') {
      if (parts[0] === 'runs' && parts.length === 1) return createRun(body);
      if (parts[0] === 'runs' && parts.length === 3) {
        var snap = snapOf(parts[1]);
        var act = parts[2];
        return runAction(snap, act, body);
      }
    }
    fail('NOT_FOUND', 'mock 不支持该接口：' + method + ' ' + path, 404);
  }

  function runAction(s, act, body) {
    var run = s.run || {};
    var id = run.id;
    var st = run.status;
    var label;
    if (act === 'pause') {
      if (st !== 'running' && st !== 'queued') fail('INVALID_STATE', '仅 queued / running 可暂停（当前 ' + st + '）', 409);
      run.pause_requested = false;
      run.status = 'paused';
      pushEvent(s, 'run.status_changed', '运行状态变更：' + st + ' → paused（mock 立即暂停）', { run_id: id, from: st, to: 'paused' });
      pushEvent(s, 'run.paused', '运行已暂停（mock 本地模拟）', { run_id: id });
      label = '已暂停';
    } else if (act === 'resume') {
      if (st !== 'paused') fail('INVALID_STATE', '仅 paused 可恢复（当前 ' + st + '）', 409);
      run.status = 'running';
      if (body && body.guidance) addGuidance(s, body.guidance, 'developer');
      pushEvent(s, 'run.resumed', '运行已恢复（mock 本地模拟）', { run_id: id });
      label = '已恢复';
    } else if (act === 'cancel') {
      if (['completed', 'failed', 'cancelled'].indexOf(st) >= 0) return finish(s);
      run.status = 'cancelled';
      run.cancel_requested = true;
      run.cancel_reason = (body && body.reason) || 'developer cancelled';
      run.ended_at = nowIso();
      (s.blockers || []).forEach(function (b) { if (b && (b.status === 'open' || b.status == null)) { b.status = 'dismissed'; b.resolved_at = nowIso(); } });
      Object.keys(s.nodes || {}).forEach(function (nid) {
        var n = s.nodes[nid];
        if (n.status === 'running' || n.status === 'waiting') n.status = 'pending';
        (n.attempts || []).forEach(function (a) { if (a.status === 'running') { a.status = 'cancelled'; a.ended_at = nowIso(); } });
      });
      pushEvent(s, 'run.cancelled', '运行已取消（mock 本地模拟）：' + run.cancel_reason, { run_id: id });
      label = '已取消';
    } else if (act === 'steer') {
      var msg = String((body && body.message) || '').trim();
      if (!msg) fail('INPUT_INVALID', 'message 不能为空', 422);
      if (['completed', 'failed', 'cancelled'].indexOf(st) >= 0) fail('INVALID_STATE', '运行已结束，不能 steer', 409);
      var gd = addGuidance(s, msg, (body && body.author) || 'developer');
      pushEvent(s, 'guidance.added', '开发者注入引导：' + msg.slice(0, 80), { guidance_id: gd.id, message: msg, interrupt: !!(body && body.interrupt) });
      if (body && body.interrupt) {
        Object.keys(s.nodes || {}).forEach(function (nid) {
          (s.nodes[nid].attempts || []).forEach(function (a) { if (a.status === 'running') { a.status = 'interrupted'; a.ended_at = nowIso(); } });
        });
        pushEvent(s, 'node.interrupted', '已中断当前在途尝试，将携带新引导以同一 token 重跑（mock 本地模拟）', { run_id: id });
      }
      label = '已注入引导';
    } else if (act === 'decisions') {
      var bid = body && body.blocker_id;
      var blk = (s.blockers || []).filter(function (b) { return b.id === bid && b.status === 'open'; })[0];
      if (!blk) fail('BLOCKER_NOT_FOUND', '找不到 open 的 blocker：' + bid, 409);
      if (blk.kind !== 'human_gate') fail('INVALID_STATE', '该 blocker 不是 human_gate，请使用 retry', 409);
      var opts = gateOptionsFor(s, blk);
      var choice = opts.filter(function (o) { return o.id === body.decision; })[0];
      if (!choice) fail('INVALID_DECISION', 'decision 不属于该 gate 的选项：' + body.decision, 422);
      var ts = nowIso();
      blk.status = 'resolved';
      blk.resolved_at = ts;
      blk.resolution = { decision: body.decision, comment: body.comment || '', resolved_by: 'developer' };
      var dec = { id: 'dec_mock' + randHex(6), blocker_id: bid, node_id: blk.node_id, decision: body.decision, comment: body.comment || '', data: body.data || null, created_at: ts };
      s.decisions = s.decisions || [];
      s.decisions.push(dec);
      if (blk.node_id && s.nodes[blk.node_id]) {
        var gn = s.nodes[blk.node_id];
        gn.status = 'done';
        gn.last_outcome = body.decision;
        gn.last_summary = body.comment || ('人工决策：' + (choice.label || body.decision));
        gn.ended_at = ts;
      }
      pushEvent(s, 'decision.recorded', '人工决策已记录：' + blk.node_id + ' → ' + (choice.label || body.decision), { decision: body.decision, comment: body.comment || '' });
      pushEvent(s, 'blocker.resolved', '阻塞已解除：' + blk.title, { blocker_id: bid, decision: body.decision });
      run.status = 'running';
      pushEvent(s, 'run.status_changed', '运行状态变更：blocked → running', { run_id: id, to: 'running' });
      label = '已记录决策';
    } else if (act === 'retry') {
      var bid2 = body && body.blocker_id;
      var blks = (s.blockers || []).filter(function (b) { return b.status === 'open'; });
      var target = bid2 ? blks.filter(function (b) { return b.id === bid2; })[0] : blks[0];
      if (!target) fail('NOT_BLOCKED', '没有可重试的阻塞', 409);
      if (target.kind === 'human_gate') fail('HUMAN_GATE_OPEN', 'human_gate 未决，请使用 decisions', 409);
      target.status = 'resolved';
      target.resolved_at = nowIso();
      target.resolution = { resolved_by: 'developer', extended: { steps: 8, visits: 2, agent_calls: 4, tokens: 50000, wall_seconds: 120 } };
      if (body && body.guidance) addGuidance(s, body.guidance, 'developer');
      pushEvent(s, 'run.retry_requested', '开发者请求重试并放宽预算（mock 本地模拟）', { blocker_id: target.id });
      pushEvent(s, 'blocker.resolved', '阻塞已解除：' + target.title, { blocker_id: target.id });
      run.status = 'running';
      pushEvent(s, 'run.status_changed', '运行状态变更：blocked → running', { run_id: id, to: 'running' });
      label = '已重试';
    } else {
      fail('NOT_FOUND', 'mock 不支持控制动作：' + act, 404);
    }
    return finish(s);
  }

  function addGuidance(s, message, author) {
    s.guidance = s.guidance || [];
    var gd = { id: 'gd_mock' + randHex(6), message: message, author: author || 'developer', created_at: nowIso(), status: 'active' };
    s.guidance.push(gd);
    return gd;
  }

  function finish(s) {
    s.server_time = nowIso();
    syncRun(s);
    return clone(s);
  }

  function createRun(body) {
    var name = body.workflow;
    var wf = (M.data.workflow_specs || {})[name];
    if (!wf) fail('WORKFLOW_NOT_FOUND', '工作流不存在：' + name, 404);
    var spec = wf.spec || {};
    var id = 'run_mock' + randHex(10);
    var templates = Object.keys(M.data.snapshots || {}).map(function (k) { return M.data.snapshots[k]; });
    var template = null;
    templates.forEach(function (t) {
      if (t.run && t.run.workflow === name) {
        if (!template || (t.run.status === 'completed' && template.run.status !== 'completed')) template = t;
      }
    });
    var s = template ? clone(template) : { workflow: clone(spec), edges: [], nodes: {}, blockers: [], claims: [], artifacts: [], guidance: [], decisions: [], events: [] };
    var now = nowIso();
    var inputs = {};
    Object.keys(spec.inputs || {}).forEach(function (k) {
      var d = spec.inputs[k] || {};
      if (body.inputs && Object.prototype.hasOwnProperty.call(body.inputs, k)) inputs[k] = body.inputs[k];
      else if (Object.prototype.hasOwnProperty.call(d, 'default')) inputs[k] = d.default;
    });
    s.run = {
      id: id, workflow: name, workflow_version: wf.version || spec.version || 1,
      title: (body.metadata && body.metadata.title) || spec.title || name,
      status: 'running', created_at: now, started_at: now, ended_at: null, updated_at: now,
      inputs: inputs, metadata: body.metadata || {}, state: clone(spec.state || {}), open_questions: [],
      pause_requested: false, cancel_requested: false,
      usage: { steps: 1, agent_calls: 0, tool_calls: 0, tokens: 0, input_tokens: 0, output_tokens: 0, wall_ms: 0, active_ms: 0, waiting_ms: 0 },
      error: null, result: null, cancel_reason: null
    };
    s.workflow = clone(spec);
    s.server_time = now;
    s.blockers = []; s.claims = []; s.artifacts = []; s.guidance = []; s.decisions = [];
    s.nodes = {};
    (spec.nodes || []).forEach(function (n) {
      s.nodes[n.id] = {
        id: n.id, type: n.type, title: n.title || n.id, status: 'pending', visits: 0, duration_ms: 0,
        started_at: null, ended_at: null, last_outcome: null, last_summary: '', active_attempt_id: null,
        blocker_ids: [], attempts: []
      };
    });
    var entry = spec.entry || ((spec.nodes || [])[0] && spec.nodes[0].id);
    if (entry && s.nodes[entry]) {
      s.nodes[entry].status = 'running';
      s.nodes[entry].started_at = now;
      s.nodes[entry].visits = 1;
    }
    s.events = [];
    pushEvent(s, 'run.created', '运行已创建：工作流 ' + name + ' v' + s.run.workflow_version, { run_id: id, workflow: name, title: s.run.title });
    pushEvent(s, 'run.started', '运行开始执行（mock 模式不会继续推进）', { run_id: id, entry: entry });
    s.server_time = now;
    M.data.snapshots[id] = s;
    syncRun(s);
    return clone(s);
  }

  function request(method, path, body) {
    if (!M.data) return Promise.reject(new Error('mock 数据尚未加载'));
    try {
      return Promise.resolve(handle(String(method || 'GET').toUpperCase(), path, body));
    } catch (e) {
      return Promise.reject(e);
    }
  }

  global.LoomMock = {
    init: init,
    request: request,
    get data() { return M.data; },
    get clockBase() { return M.clockBase; }
  };
})(window);
