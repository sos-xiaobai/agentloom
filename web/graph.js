/* AgentLoom · workflow graph layout & markup.
 * Pure, dependency-free. Renders whatever legal workflow the snapshot carries:
 *   - longest-path layering (DFS back-edge classification)
 *   - fork branches laid out as parallel vertical lanes, join re-centres
 *   - loop edges arced below the graph with dashed amber styling
 *   - forward edges carry outcome pills sized to the column gap
 * No demo node ids or positions are hard-coded; works for arbitrary DAGs with cycles.
 */
(function (global) {
  'use strict';

  // ── Dimensions (CSS px, before fit-scale) ────────────────────────────────
  var NODE_W = 116;
  var NODE_H = 90;
  var V_GAP = 14;
  var PAD_X = 14;
  var PAD_TOP = 30;
  var LABEL_FONT = 9.2;
  var LABEL_H = 17;
  var GAP_MIN = 22;
  var GAP_MAX = 104;
  var LABEL_MAX_TEXT_W = 84;

  var TYPE_META = {
    agent: {
      label: '智能体',
      icon: '<path d="M12 3l1.9 5.1L19 10l-5.1 1.9L12 17l-1.9-5.1L5 10l5.1-1.9z"/><path d="M18.4 15.2l.7 1.9 1.9.7-1.9.7-.7 1.9-.7-1.9-1.9-.7 1.9-.7z"/>'
    },
    tool: {
      label: '工具',
      icon: '<path d="M14.7 6.3a1 1 0 0 0 0 1.4l1.6 1.6a1 1 0 0 0 1.4 0l3.77-3.77a6 6 0 0 1-7.94 7.94l-6.91 6.91a2.12 2.12 0 0 1-3-3l6.91-6.91a6 6 0 0 1 7.94-7.94l-3.76 3.76z"/>'
    },
    fork: {
      label: '分支',
      icon: '<circle cx="5" cy="12" r="2.2"/><circle cx="19" cy="5.5" r="2.2"/><circle cx="19" cy="18.5" r="2.2"/><path d="M7.2 11.2c5-1.2 6.8-4.2 9.6-5.7M7.2 12.8c5 1.2 6.8 4.2 9.6 5.7"/>'
    },
    join: {
      label: '汇合',
      icon: '<circle cx="5" cy="5.5" r="2.2"/><circle cx="5" cy="18.5" r="2.2"/><circle cx="19" cy="12" r="2.2"/><path d="M7.2 6.8c5 1.2 6.8 4.2 9.6 5.2M7.2 17.2c5-1.2 6.8-4.2 9.6-5.2"/>'
    },
    human_gate: {
      label: '人工门',
      icon: '<circle cx="9" cy="7.5" r="3.4"/><path d="M2.8 20.5v-1.2a5 5 0 0 1 5-5h2.4a5 5 0 0 1 5 5v1.2"/><path d="M15.8 11.2l2.2 2.2 4-4.2"/>'
    },
    end: {
      label: '结束',
      icon: '<path d="M5.5 21V4"/><path d="M5.5 4.8h12.2l-2.2 4 2.2 4H5.5"/>'
    }
  };

  var STATUS_META = {
    pending: { label: '待执行', short: '待执行' },
    running: { label: '运行中', short: '运行中' },
    waiting: { label: '等待人工', short: '等待人工' },
    done: { label: '已完成', short: '已完成' },
    failed: { label: '失败', short: '失败' }
  };

  var TERMINAL_RUN = { completed: 1, failed: 1, cancelled: 1 };

  // ── Tiny helpers ─────────────────────────────────────────────────────────
  function esc(value) {
    return String(value == null ? '' : value)
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;')
      .replace(/'/g, '&#39;');
  }

  function clamp(v, lo, hi) { return Math.max(lo, Math.min(hi, v)); }

  function textWidth(text, size) {
    size = size || LABEL_FONT;
    var w = 0;
    var chars = Array.from(String(text == null ? '' : text));
    for (var i = 0; i < chars.length; i++) {
      var c = chars[i];
      if (/[\u2E80-\u9FFF\uF900-\uFAFF\uFF00-\uFFEF]/.test(c)) w += size * 1.0;
      else if (c === ' ') w += size * 0.32;
      else if (/[iIl1.,:;'"`|!\[\]()]/.test(c)) w += size * 0.34;
      else if (/[A-Z@#%&mwMW]/.test(c)) w += size * 0.7;
      else if (c === '_' || c === '-') w += size * 0.52;
      else w += size * 0.57;
    }
    return w;
  }

  function fitLabel(text, maxW) {
    text = String(text == null ? '' : text);
    if (textWidth(text, LABEL_FONT) <= maxW) return text;
    var chars = Array.from(text);
    var out = '';
    for (var i = 0; i < chars.length; i++) {
      if (textWidth(out + chars[i] + '…', LABEL_FONT) > maxW) break;
      out += chars[i];
    }
    return (out || chars[0] || '') + '…';
  }

  function formatDuration(ms) {
    if (ms == null || isNaN(Number(ms))) return '—';
    ms = Math.max(0, Number(ms));
    if (ms < 1000) return Math.round(ms) + 'ms';
    if (ms < 60000) {
      var s = ms / 1000;
      return (s < 10 ? s.toFixed(1) : Math.round(s)) + 's';
    }
    var totalS = Math.round(ms / 1000);
    var m = Math.floor(totalS / 60);
    var rem = totalS % 60;
    if (m < 60) return m + 'm' + (rem ? rem + 's' : '');
    var h = Math.floor(m / 60);
    return h + 'h' + (m % 60) + 'm';
  }

  // ── Edge normalisation ───────────────────────────────────────────────────
  function edgesFromNext(specNodes) {
    var out = [];
    specNodes.forEach(function (n) {
      var next = n && n.next;
      if (next && typeof next === 'object') {
        Object.keys(next).forEach(function (label) {
          if (next[label]) out.push({ id: 'e_' + n.id + '_' + label + '_' + next[label], from: n.id, to: next[label], label: label, kind: 'outcome' });
        });
      }
    });
    return out;
  }

  function normaliseGraph(snapshot) {
    var wf = (snapshot && snapshot.workflow) || {};
    var specNodes = Array.isArray(wf.nodes) ? wf.nodes.slice() : [];
    var nodeById = new Map();
    specNodes.forEach(function (n) { if (n && n.id) nodeById.set(n.id, n); });
    var runNodes = (snapshot && snapshot.nodes) || {};

    var rawEdges = (snapshot && Array.isArray(snapshot.edges) && snapshot.edges.length)
      ? snapshot.edges.slice()
      : edgesFromNext(specNodes);

    var edges = [];
    var seen = new Set();
    function addEdge(e) {
      if (!e || !e.from || !e.to || !nodeById.has(e.from) || !nodeById.has(e.to)) return;
      var label = e.label != null ? e.label : (e.outcome != null ? e.outcome : '');
      if (typeof label !== 'string') label = String(label);
      var kind = e.kind || 'outcome';
      if (kind === 'fork' && (label === 'branch' || label === '分支')) label = '';
      var key = e.from + '|' + e.to + '|' + label + '|' + kind;
      if (seen.has(key)) return;
      seen.add(key);
      edges.push({
        id: e.id || ('e_' + edges.length),
        from: e.from, to: e.to, label: label, kind: kind
      });
    }
    rawEdges.forEach(addEdge);

    // Fork / join metadata from the node specs.
    var forks = [];
    specNodes.forEach(function (n) {
      if (n.type === 'fork' && Array.isArray(n.branches) && n.branches.length) {
        forks.push({ id: n.id, branches: n.branches.slice(), join: n.join || '' });
      }
    });

    // Fill in missing structural edges if the snapshot only carried outcome edges.
    forks.forEach(function (f) {
      f.branches.forEach(function (b) {
        if (nodeById.has(b) && !edges.some(function (e) { return e.from === f.id && e.to === b; })) {
          addEdge({ from: f.id, to: b, label: '', kind: 'fork' });
        }
      });
    });

    // Branch membership (BFS inside each branch, stopping at join / other branches).
    var owner = new Map(); // nodeId -> {forkId, index}
    forks.forEach(function (f) {
      f.sets = [];
      f.branches.forEach(function (root, idx) {
        var set = new Set();
        if (nodeById.has(root) && !owner.has(root)) {
          set.add(root);
          owner.set(root, { forkId: f.id, index: idx });
          var q = [root];
          while (q.length) {
            var v = q.shift();
            edges.forEach(function (e) {
              if (e.from !== v || e.to === f.join || e.to === f.id) return;
              if (owner.has(e.to)) return;
              var target = nodeById.get(e.to);
              if (!target) return;
              if (target.type === 'join' || target.type === 'fork') return;
              set.add(e.to);
              owner.set(e.to, { forkId: f.id, index: idx });
              q.push(e.to);
            });
          }
        }
        f.sets.push(set);
      });

      // Add missing branch-terminal → join edges.
      if (f.join && nodeById.has(f.join)) {
        f.sets.forEach(function (set) {
          set.forEach(function (nid) {
            var hasInsideOut = edges.some(function (e) { return e.from === nid && set.has(e.to) && e.to !== nid; });
            if (!hasInsideOut && !edges.some(function (e) { return e.from === nid && e.to === f.join; })) {
              addEdge({ from: nid, to: f.join, label: '', kind: 'join' });
            }
          });
        });
      }
    });

    // Adjacency in spec order + entry.
    var outgoing = new Map();
    var incoming = new Map();
    specNodes.forEach(function (n) { outgoing.set(n.id, []); incoming.set(n.id, []); });
    edges.forEach(function (e, i) {
      outgoing.get(e.from).push(i);
      incoming.get(e.to).push(i);
    });

    var entry = wf.entry && nodeById.has(wf.entry) ? wf.entry : null;
    if (!entry) {
      for (var i = 0; i < specNodes.length; i++) {
        if (!incoming.get(specNodes[i].id).length) { entry = specNodes[i].id; break; }
      }
    }
    if (!entry && specNodes.length) entry = specNodes[0].id;

    // DFS to classify back edges.
    var color = {}; // 0 unvisited, 1 on stack, 2 done
    specNodes.forEach(function (n) { color[n.id] = 0; });
    var backSet = new Set();
    function dfs(v) {
      color[v] = 1;
      var outs = outgoing.get(v) || [];
      for (var k = 0; k < outs.length; k++) {
        var ei = outs[k];
        var e = edges[ei];
        if (color[e.to] === 1) { backSet.add(ei); }
        else if (color[e.to] === 0) { dfs(e.to); }
      }
      color[v] = 2;
    }
    var roots = [];
    if (entry) roots.push(entry);
    specNodes.forEach(function (n) { if (color[n.id] === 0) roots.push(n.id); });
    roots.forEach(function (r) { if (color[r] === 0) dfs(r); });

    // Longest-path layering on the DAG (ignore back edges).
    var indeg = {};
    specNodes.forEach(function (n) { indeg[n.id] = 0; });
    edges.forEach(function (e, i) { if (!backSet.has(i)) indeg[e.to] += 1; });
    var layer = {};
    specNodes.forEach(function (n) { layer[n.id] = 0; });
    var q = [];
    specNodes.forEach(function (n) { if (indeg[n.id] === 0) q.push(n.id); });
    var guard = 0;
    while (q.length && guard++ < 10000) {
      var v = q.shift();
      (outgoing.get(v) || []).forEach(function (ei) {
        if (backSet.has(ei)) return;
        var e = edges[ei];
        if (layer[e.to] < layer[v] + 1) layer[e.to] = layer[v] + 1;
        indeg[e.to] -= 1;
        if (indeg[e.to] === 0) q.push(e.to);
      });
    }
    // Fallback for any node left in a residual cycle (defensive).
    specNodes.forEach(function (n) {
      if (indeg[n.id] > 0) {
        var preds = incoming.get(n.id) || [];
        var best = 0;
        preds.forEach(function (ei) { if (!backSet.has(ei) && layer[edges[ei].from] < 300) best = Math.max(best, layer[edges[ei].from] + 1); });
        if (best) layer[n.id] = best;
      }
    });

    // Rows: fork branches sit in parallel vertical lanes; mainline centred.
    var maxBranches = 1;
    forks.forEach(function (f) { maxBranches = Math.max(maxBranches, f.branches.length); });
    var mainRow = forks.length ? (maxBranches - 1) / 2 : 0;
    var rowOf = {};
    specNodes.forEach(function (n) {
      var o = owner.get(n.id);
      if (o) {
        var f = forks.find(function (x) { return x.id === o.forkId; }) || { branches: [] };
        var k = f.branches.length || 1;
        rowOf[n.id] = mainRow + (o.index - (k - 1) / 2);
      } else {
        rowOf[n.id] = mainRow;
      }
    });

    // Resolve same-layer collisions (e.g. a completed end and a failed end share a layer).
    // Nodes in one layer must be at least one full row apart: branch-lane nodes keep their
    // lane; colliding mainline nodes are re-packed onto the nearest free lanes.
    (function () {
      var byLayer = new Map();
      specNodes.forEach(function (n) {
        var c = layer[n.id];
        if (!byLayer.has(c)) byLayer.set(c, []);
        byLayer.get(c).push(n.id);
      });
      byLayer.forEach(function (ids) {
        if (ids.length < 2) return;
        var collides = false;
        for (var i = 0; i < ids.length && !collides; i++) {
          for (var j = i + 1; j < ids.length; j++) {
            if (Math.abs(rowOf[ids[i]] - rowOf[ids[j]]) < 0.99) { collides = true; break; }
          }
        }
        if (!collides) return;
        // First keep unique branch-lane rows (spec order); then re-pack every remaining or
        // colliding node onto the nearest free row (>= 1 full row away from kept rows).
        var keptRows = [];
        var keptIds = new Set();
        ids.forEach(function (id) {
          if (!owner.has(id)) return;
          var r = rowOf[id];
          if (!keptRows.some(function (x) { return Math.abs(x - r) < 0.99; })) {
            keptRows.push(r);
            keptIds.add(id);
          }
        });
        ids.forEach(function (id) {
          if (keptIds.has(id)) return;
          var orig = rowOf[id];
          var cands = [];
          for (var r = -2; r <= maxBranches + 4; r++) cands.push(r);
          cands.sort(function (a, b) {
            return (Math.abs(a - mainRow) - Math.abs(b - mainRow)) || (Math.abs(a - orig) - Math.abs(b - orig)) || a - b;
          });
          var best = null;
          for (var ci = 0; ci < cands.length; ci++) {
            var c = cands[ci];
            if (!keptRows.some(function (x) { return Math.abs(x - c) < 0.99; })) { best = c; break; }
          }
          if (best == null) best = orig;
          rowOf[id] = best;
          keptRows.push(best);
          keptIds.add(id);
        });
      });
    })();

    // ── Horizontal metrics: gaps sized to the widest outcome pill ─────────
    var maxLayer = 0;
    specNodes.forEach(function (n) { maxLayer = Math.max(maxLayer, layer[n.id]); });
    var gaps = new Array(Math.max(0, maxLayer)).fill(GAP_MIN);
    edges.forEach(function (e, i) {
      if (backSet.has(i)) return;
      var a = layer[e.from], b = layer[e.to];
      if (b === a + 1 && e.label) {
        var shown = fitLabel(e.label, LABEL_MAX_TEXT_W);
        var pillW = textWidth(shown, LABEL_FONT) + 10;
        gaps[a] = Math.max(gaps[a], Math.min(GAP_MAX, pillW + 2));
      }
    });
    var colX = [];
    colX[0] = PAD_X;
    for (var c = 0; c < maxLayer; c++) colX[c + 1] = colX[c] + NODE_W + gaps[c];

    // Vertical metrics.
    var rows = specNodes.map(function (n) { return rowOf[n.id]; });
    var minRow = rows.length ? Math.min.apply(null, rows) : 0;
    var maxRow = rows.length ? Math.max.apply(null, rows) : 0;
    var yOf = function (row) { return PAD_TOP + (row - minRow) * (NODE_H + V_GAP); };
    var rowsBottom = yOf(maxRow) + NODE_H;
    var backCount = backSet.size;
    var H = rowsBottom + 18 + backCount * 18 + 12;

    var nodePos = {};
    var nodeList = [];
    specNodes.forEach(function (n, idx) {
      var pos = {
        id: n.id,
        title: n.title || n.id,
        type: n.type || 'agent',
        role: n.role || '',
        layer: layer[n.id],
        row: rowOf[n.id],
        x: colX[layer[n.id]] || PAD_X,
        y: yOf(rowOf[n.id]),
        order: idx
      };
      nodePos[n.id] = pos;
      nodeList.push(pos);
    });

    // Skip-layer forward edges route above the graph; count for top inset.
    var skipEdges = [];
    edges.forEach(function (e, i) {
      if (backSet.has(i)) return;
      if (layer[e.to] > layer[e.from] + 1) skipEdges.push({ edge: e, index: i });
    });
    var totalW = (specNodes.length ? colX[maxLayer] + NODE_W : NODE_W) + PAD_X;

    // ── Edge paths ─────────────────────────────────────────────────────────
    var outEdges = [];
    var placedLabels = [];
    // Node rects participate in collision avoidance so pills never sit on top of cards.
    specNodes.forEach(function (n) {
      var p = nodePos[n.id];
      placedLabels.push({ x: p.x + NODE_W / 2, y: p.y + NODE_H / 2, w: NODE_W + 4, h: NODE_H + 2 });
    });
    function overlaps(r) {
      for (var i = 0; i < placedLabels.length; i++) {
        var p = placedLabels[i];
        if (Math.abs(p.x - r.x) < (p.w + r.w) / 2 + 2 && Math.abs(p.y - r.y) < (p.h + r.h) / 2 + 2) return true;
      }
      return false;
    }
    function placeLabel(x, y, w) {
      var offsets = [0, -LABEL_H - 2, LABEL_H + 2, -2 * (LABEL_H + 2), 2 * (LABEL_H + 2), -3 * (LABEL_H + 2), 3 * (LABEL_H + 2), -4 * (LABEL_H + 2), 4 * (LABEL_H + 2)];
      for (var k = 0; k < offsets.length; k++) {
        var cand = y + offsets[k];
        if (cand - LABEL_H / 2 < 2 || cand + LABEL_H / 2 > H - 2) continue;
        var r = { x: x, y: cand, w: w, h: LABEL_H };
        if (!overlaps(r)) { placedLabels.push(r); return r; }
      }
      var last = { x: x, y: y, w: w, h: LABEL_H };
      placedLabels.push(last);
      return last;
    }

    var backIdx = 0;
    edges.forEach(function (e, i) {
      var a = nodePos[e.from], b = nodePos[e.to];
      if (!a || !b) return;
      var isBack = backSet.has(i);
      var isSkip = !isBack && layer[e.to] > layer[e.from] + 1;
      var isStruct = e.kind === 'fork' || e.kind === 'join';
      var srcState = (runNodes[e.from] && runNodes[e.from].status) || 'pending';
      var dstState = (runNodes[e.to] && runNodes[e.to].status) || 'pending';
      var cls = 'default';
      if (isBack) cls = 'back';
      else if (srcState === 'running' || dstState === 'running') cls = 'active';
      else if (dstState === 'waiting') cls = 'wait';
      else if (srcState === 'done' || srcState === 'failed') {
        var last = runNodes[e.from] && runNodes[e.from].last_outcome;
        if (last != null && e.label && String(last) === String(e.label)) cls = 'traversed';
      }
      if (cls === 'default' && (e.kind === 'error' || e.label === 'error')) cls = 'error';
      if (cls === 'default' && isStruct && !e.label) cls = 'struct';

      var d, midX, midY, labelText;
      var sx = a.x + NODE_W - 2;
      var sy = a.y + NODE_H / 2;
      if (isBack) {
        var ex = b.x + NODE_W / 2;
        var ey = b.y + NODE_H;
        var bx = a.x + NODE_W / 2;
        var by = a.y + NODE_H;
        var baseY = rowsBottom + 20 + backIdx * 18;
        if (Math.abs(ex - bx) < 6) { ex += 18; }
        d = 'M' + bx + ' ' + by + ' C' + bx + ' ' + baseY + ' ' + ex + ' ' + baseY + ' ' + ex + ' ' + ey;
        midX = (bx + ex) / 2;
        midY = (by + ey) / 8 + 0.75 * baseY;
        backIdx += 1;
      } else if (isSkip) {
        var sk = skipEdges.findIndex(function (x) { return x.index === i; });
        var topY = Math.max(4, PAD_TOP - 10 - Math.max(0, sk) * 5);
        var tx0 = a.x + NODE_W / 2, ty0 = a.y;
        var tx1 = b.x + NODE_W / 2, ty1 = b.y;
        d = 'M' + tx0 + ' ' + ty0 + ' C' + tx0 + ' ' + topY + ' ' + tx1 + ' ' + topY + ' ' + tx1 + ' ' + ty1;
        midX = (tx0 + tx1) / 2;
        midY = (ty0 + ty1) / 8 + 0.75 * topY;
      } else {
        var tX = b.x - 2;
        var tY = b.y + NODE_H / 2;
        var dx = clamp(Math.abs(tX - sx) * 0.55, 18, 58);
        d = 'M' + sx + ' ' + sy + ' C' + (sx + dx) + ' ' + sy + ' ' + (tX - dx) + ' ' + tY + ' ' + tX + ' ' + tY;
        midX = (sx + tX) / 2;
        midY = (sy + tY) / 2;
      }

      var fullLabel = e.label || '';
      labelText = fullLabel ? fitLabel(fullLabel, LABEL_MAX_TEXT_W) : '';
      if (isBack && labelText) labelText = '↺ ' + labelText;
      var pillW = labelText ? textWidth(labelText, LABEL_FONT) + 10 : 0;
      var label = null;
      if (labelText) {
        var pos = placeLabel(midX, midY, pillW);
        var lcls = isBack ? 'back' : (cls === 'active' ? 'active' : (cls === 'wait' ? 'wait' : (cls === 'traversed' ? 'traversed' : (cls === 'error' ? 'error' : 'default'))));
        label = { x: pos.x, y: pos.y, w: pillW, h: LABEL_H, text: labelText, full: fullLabel, cls: lcls };
      }
      outEdges.push({ id: e.id, from: e.from, to: e.to, d: d, cls: cls, label: label, isBack: isBack, isSkip: isSkip, kind: e.kind });
    });

    return {
      nodes: nodePos, nodeList: nodeList, edges: outEdges,
      width: totalW, height: H,
      padTop: PAD_TOP, rowsBottom: rowsBottom,
      maxLayer: maxLayer, backCount: backCount, skipCount: skipEdges.length,
      forkCount: forks.length,
      entry: entry
    };
  }

  // ── SVG edges ────────────────────────────────────────────────────────────
  function markerDefs() {
    var colors = {
      default: '#3c5168', traversed: '#5f819d', active: '#4cc9bb',
      wait: '#dfa752', back: '#d8a04f', struct: '#314658', error: '#75494e'
    };
    var out = '<defs>';
    Object.keys(colors).forEach(function (k) {
      out += '<marker id="arrow-' + k + '" viewBox="0 0 8 8" refX="7.2" refY="4" markerWidth="7" markerHeight="7" markerUnits="userSpaceOnUse" orient="auto">' +
        '<path d="M0.6 0.8 L7.6 4 L0.6 7.2 Z" fill="' + colors[k] + '"/></marker>';
    });
    out += '</defs>';
    return out;
  }

  function edgesSvg(layout) {
    var s = markerDefs();
    layout.edges.forEach(function (e) {
      var marker = 'arrow-' + (e.cls === 'default' ? 'default' : e.cls);
      s += '<path class="edge edge--' + e.cls + '" d="' + e.d + '" marker-end="url(#' + marker + ')"/>';
    });
    layout.edges.forEach(function (e) {
      if (!e.label) return;
      var l = e.label;
      var x = l.x - l.w / 2, y = l.y - LABEL_H / 2;
      s += '<g class="elabel elabel--' + l.cls + '">' +
        '<title>' + esc(l.full) + (e.isBack ? ' · 回到先前节点的循环边' : '') + '</title>' +
        '<rect x="' + x.toFixed(1) + '" y="' + y.toFixed(1) + '" width="' + l.w.toFixed(1) + '" height="' + LABEL_H + '" rx="9"/>' +
        '<text x="' + l.x.toFixed(1) + '" y="' + (l.y + 0.5).toFixed(1) + '" text-anchor="middle" dominant-baseline="central">' + esc(l.text) + '</text>' +
        '</g>';
    });
    return s;
  }

  // ── Node markup ──────────────────────────────────────────────────────────
  function nodeInfo(node, snapshot, terminal) {
    var runNodes = (snapshot && snapshot.nodes) || {};
    var st = runNodes[node.id] || {};
    var status = st.status || 'pending';
    var typeMeta = TYPE_META[node.type] || TYPE_META.agent;
    var statusText;
    if (status === 'pending') statusText = terminal ? '未到达' : '待执行';
    else statusText = (STATUS_META[status] || { label: status }).label;
    return {
      status: status,
      statusText: statusText,
      typeMeta: typeMeta,
      visits: st.visits != null ? st.visits : 0,
      duration: st.duration_ms,
      outcome: st.last_outcome,
      summary: st.last_summary || ''
    };
  }

  function nodesHtml(layout, snapshot, selectedId) {
    var run = (snapshot && snapshot.run) || {};
    var terminal = !!TERMINAL_RUN[run.status];
    var html = '';
    layout.nodeList.forEach(function (n) {
      var info = nodeInfo(n, snapshot, terminal);
      var cls = 'gnode gnode--' + n.type + ' gstatus--' + info.status;
      if (selectedId === n.id) cls += ' is-selected';
      if (info.status === 'running') cls += ' is-current';
      if (info.status === 'waiting') cls += ' is-waiting';
      var roleHtml = n.role ? '<span class="gnode__role">' + esc(n.role) + '</span>' : '';
      var flag = '';
      if (info.status === 'running') flag = '<span class="gnode__flag gnode__flag--run">当前</span>';
      else if (info.status === 'waiting') flag = '<span class="gnode__flag gnode__flag--wait">待决策</span>';
      var meta = (info.duration != null ? formatDuration(info.duration) : '—') + ' · ' + (info.visits || 0) + ' 次';
      var aria = n.title + '，' + info.typeMeta.label + (n.role ? '，角色 ' + n.role : '') + '，' + info.statusText + '，' + meta;
      var tip = n.title + ' · ' + info.typeMeta.label + (n.role ? ' / ' + n.role : '') + ' · ' + info.statusText +
        ' · 访问 ' + (info.visits || 0) + ' 次' + (info.outcome != null ? ' · outcome ' + info.outcome : '');
      html += '<button type="button" class="' + cls + '" data-node-id="' + esc(n.id) + '" ' +
        'style="left:' + n.x + 'px;top:' + n.y + 'px;width:' + NODE_W + 'px;height:' + NODE_H + 'px" ' +
        'aria-label="' + esc(aria) + '" aria-pressed="' + (selectedId === n.id ? 'true' : 'false') + '" title="' + esc(tip) + '">' +
        flag +
        '<span class="gnode__top">' +
          '<svg class="gnode__ico" viewBox="0 0 24 24" width="11" height="11" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">' + info.typeMeta.icon + '</svg>' +
          '<span class="gnode__type">' + esc(info.typeMeta.label) + '</span>' +
        '</span>' +
        '<span class="gnode__title">' + esc(n.title) + '</span>' +
        roleHtml +
        '<span class="gnode__bottom">' +
          '<span class="gnode__status"><i class="gnode__dot" aria-hidden="true"></i>' + esc(info.statusText) + '</span>' +
          '<span class="gnode__meta mono">' + esc(meta) + '</span>' +
        '</span>' +
      '</button>';
    });
    return html;
  }

  function graphMarkup(layout, snapshot, selectedId) {
    var run = (snapshot && snapshot.run) || {};
    return {
      edges: edgesSvg(layout),
      nodes: nodesHtml(layout, snapshot, selectedId),
      stats: {
        nodes: layout.nodeList.length,
        edges: layout.edges.length,
        loops: layout.backCount,
        forks: layout.forkCount,
        layers: layout.maxLayer + 1
      }
    };
  }

  global.LoomGraph = {
    TYPE_META: TYPE_META,
    computeLayout: normaliseGraph,
    graphMarkup: graphMarkup,
    formatDuration: formatDuration,
    textWidth: textWidth,
    escapeHtml: esc,
    NODE_W: NODE_W,
    NODE_H: NODE_H
  };
})(window);
