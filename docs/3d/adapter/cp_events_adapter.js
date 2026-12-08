/*
 * Эталонный адаптер потока cp-events/1 для 3D-клиента CryptoPilot (Phase 07.3).
 * Без зависимостей и без Three.js: только данные. Сцена подписывается на onState и сама решает, как анимировать.
 *
 * Состав:
 *   CorpStateReducer — чистое состояние офиса: снимок + события → Operational/Visual State каждого сотрудника
 *                      (повторяет правила сервера corp/state.py и docs/3d/SPEC_v1.md §3).
 *   connectCpEvents  — подключение к /api/events/stream: проверка протокола и scope, дедупликация по server_seq,
 *                      resync, reconnect, сторож тишины (3 × heartbeat_s). Ничего не пишет на сервер.
 * Работает в браузере (window.CpEvents) и в Node (module.exports) — Node используется в тестах пакета.
 */
(function (root) {
  "use strict";

  var PROTOCOL = "cp-events/1";
  var TERMINAL = { "task.succeeded": 1, "task.failed": 1, "task.cancelled": 1, "task.timed_out": 1 };
  var SNAP = "__snapshot__";          // состояние, известное только из снимка (без идентификатора задачи)

  function tsMs(ts) { return ts ? Date.parse(ts) : null; }

  function CorpStateReducer(employees) {
    this.lastSeq = 0;
    this.registry = {};                 // agent_id → {department_id, operational_status, enabled}
    this.agents = {};                   // agent_id → внутреннее состояние
    var self = this;
    (employees || []).forEach(function (e) { self._register(e); });
  }

  CorpStateReducer.prototype._register = function (e) {
    this.registry[e.agent_id] = { department_id: e.department_id, operational_status: e.operational_status,
                                  enabled: e.enabled !== false };
  };

  CorpStateReducer.prototype._agent = function (id) {
    var a = this.agents[id];
    if (!a) {
      a = this.agents[id] = { open: {}, awaiting: {}, lastDone: null, lastTs: null, pending: {} };
    }
    return a;
  };

  /** Снимок (`snapshot` потока или GET /api/agents) заменяет состояние целиком. */
  CorpStateReducer.prototype.applySnapshot = function (snap) {
    var self = this;
    this.agents = {};
    (snap.agents || []).forEach(function (s) {
      self._register(s);
      var a = self._agent(s.agent_id);
      a.lastTs = s.last_event_ts || null;
      if (s.operational_state === "running") a.open[SNAP] = s.current_task || "";
      if (s.operational_state === "awaiting_approval") a.awaiting[SNAP] = 1;
      if (s.operational_state === "error") a.lastDone = "task.failed";
      (s.pending_handoffs || []).forEach(function (to, i) { a.pending[SNAP + i] = to; });
    });
    this.lastSeq = snap.server_seq || 0;
  };

  /** Событие журнала. Возвращает false для дубля (server_seq ≤ lastSeq). Неизвестные типы и поля не ломают. */
  CorpStateReducer.prototype.apply = function (e) {
    if (typeof e.server_seq === "number") {
      if (e.server_seq <= this.lastSeq) return false;
      this.lastSeq = e.server_seq;
    }
    if (!e.agent_id) return true;
    var a = this._agent(e.agent_id), t = e.type, h = e.handoff || {};
    a.lastTs = e.ts || a.lastTs;
    if (t === "task.started") {
      a.open[e.task_id] = (e.payload || {}).name || "";
      delete a.awaiting[e.task_id]; delete a.awaiting[SNAP];
    } else if (TERMINAL[t]) {
      delete a.open[e.task_id]; delete a.open[SNAP]; delete a.awaiting[SNAP];
      a.lastDone = t;
    } else if (t === "task.retry_scheduled") {   // SPEC §3.3: повтор ждёт в очереди — агент не «работает»
      delete a.open[e.task_id]; delete a.open[SNAP];
      a.lastDone = t; a.indicator = {type: "retry", ts: e.ts};
    } else if (t === "handoff.lost") {          // SPEC §5: отправитель больше не «несёт» результат; краткий индикатор
      if (h.result_id in a.pending) delete a.pending[h.result_id];
      else { for (var j in a.pending) { if (j.indexOf(SNAP) === 0 && a.pending[j] === h.to_agent_id) { delete a.pending[j]; break; } } }
      a.indicator = {type: "handoff_lost", ts: e.ts};
    } else if (t === "task.awaiting_approval") {
      a.awaiting[e.task_id] = 1;
    } else if (t === "handoff.sent") {
      a.pending[h.result_id] = h.to_agent_id;
    } else if (t === "handoff.ack") {
      var src = this.agents[h.from_agent_id];
      if (src) {
        if (h.result_id in src.pending) delete src.pending[h.result_id];
        else {                          // передача известна только из снимка: снять одну на того же адресата
          var to = h.to_agent_id || e.agent_id;              // ack пишет получатель
          for (var k in src.pending) { if (k.indexOf(SNAP) === 0 && src.pending[k] === to) { delete src.pending[k]; break; } }
        }
      }
    }
    return true;
  };

  CorpStateReducer.prototype.operational = function (id) {
    var r = this.registry[id] || {}, a = this.agents[id];
    if (r.operational_status === "planned" || r.operational_status === "unavailable") return r.operational_status;
    if (r.enabled === false) return "disabled";
    if (a && Object.keys(a.open).length) return "running";
    if (a && Object.keys(a.awaiting).length) return "awaiting_approval";
    if (a && (a.lastDone === "task.failed" || a.lastDone === "task.timed_out")) return "error";
    return "idle";
  };

  /** Визуальное состояние на момент nowMs (простой считается от последнего события агента). */
  CorpStateReducer.prototype.visual = function (id, nowMs) {
    var st = this.operational(id), a = this.agents[id];
    if (st === "planned" || st === "unavailable") return "not_hired";
    if (st === "disabled") return "away";
    if ((st === "running" || st === "idle") && a) {
      var tos = Object.keys(a.pending).map(function (k) { return a.pending[k]; }).sort();
      if (tos.length && this.registry[tos[0]]) return "walking_to:" + this.registry[tos[0]].department_id;
    }
    if (st === "running") return "at_desk_working";
    if (st === "awaiting_approval") return "visiting_owner_office";
    if (st === "error") return "at_console_alert";
    var last = a ? tsMs(a.lastTs) : null;
    var idle = last === null ? null : ((nowMs === undefined ? Date.now() : nowMs) - last) / 1000;
    if (idle === null || idle > 3600) return "resting";
    return idle < 600 ? "at_desk_idle" : "coffee_break";
  };

  CorpStateReducer.prototype.states = function (nowMs) {
    var out = {}, self = this;
    Object.keys(this.registry).sort().forEach(function (id) {
      out[id] = { operational_state: self.operational(id), visual_state: self.visual(id, nowMs) };
    });
    return out;
  };

  /**
   * Подключение к потоку. opts: {url, expectedScope, reducer, onState(states, reason), onStatus(status, detail),
   * EventSource, withCredentials}. Возвращает {close()}. Токен в URL не передавать (SPEC §8).
   */
  function connectCpEvents(opts) {
    var ES = opts.EventSource || root.EventSource;
    var reducer = opts.reducer || new CorpStateReducer();
    var es = null, watchdog = null, heartbeatS = 15, closed = false;
    var status = function (s, d) { if (opts.onStatus) opts.onStatus(s, d); };
    var emit = function (reason) { if (opts.onState) opts.onState(reducer.states(), reason); };

    function arm() {
      if (watchdog) clearTimeout(watchdog);
      watchdog = setTimeout(function () { status("stale", "нет данных дольше 3 × heartbeat_s"); reopen(reducer.lastSeq); },
                            3 * heartbeatS * 1000);
    }
    function reopen(since) {
      if (es) es.close();
      if (closed) return;
      var url = opts.url + (since ? (opts.url.indexOf("?") < 0 ? "?" : "&") + "since=" + since : "");
      es = new ES(url, { withCredentials: opts.withCredentials !== false });
      es.addEventListener("hello", function (m) {
        var d = JSON.parse(m.data);
        if (d.protocol !== PROTOCOL) { status("unsupported_protocol", d.protocol); close(); return; }
        if (opts.expectedScope && d.scope !== opts.expectedScope) { status("session_expired", d.scope); close(); return; }
        heartbeatS = d.heartbeat_s || heartbeatS; arm(); status("connected", d.scope);
      });
      es.addEventListener("snapshot", function (m) { reducer.applySnapshot(JSON.parse(m.data)); arm(); emit("snapshot"); });
      es.addEventListener("agent_event", function (m) { if (reducer.apply(JSON.parse(m.data))) emit("event"); arm(); });
      es.addEventListener("heartbeat", function () { arm(); });
      es.addEventListener("resync", function () { status("resync"); reducer.lastSeq = 0; reopen(null); });
      es.addEventListener("reconnect", function () { reopen(reducer.lastSeq); });
      es.onerror = function () { status("reconnecting"); };   // браузер сам переподключится с Last-Event-ID
    }
    function close() { closed = true; if (watchdog) clearTimeout(watchdog); if (es) es.close(); status("closed"); }
    reopen(null);
    return { close: close, reducer: reducer };
  }

  var api = { PROTOCOL: PROTOCOL, CorpStateReducer: CorpStateReducer, connectCpEvents: connectCpEvents };
  if (typeof module !== "undefined" && module.exports) module.exports = api;
  else root.CpEvents = api;
})(typeof globalThis !== "undefined" ? globalThis : this);
