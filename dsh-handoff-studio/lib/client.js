/**
 * Browser half of `dsh-handoff-studio`: the full task panel.
 *
 * Registers a sidebar entry (`sidebar.panellist`) and its matching `main` key — DSH
 * requires them as a pair; a sidebar row without a main key throws on click.
 *
 * This is a deliberate port of the original Python panel's surface, not a subset:
 * mode switch (manual/auto), auto configuration, new task, sync, status filter,
 * pagination, the task drawer with all eight actions, the run modal (executor, model,
 * effort, session resume, work-dir mode, auto-merge/deploy/commit), the session
 * picker, log history, security mode and the deliver/advance progress readouts.
 *
 * All data comes from the Python studio engine through the host half's same-origin
 * proxy (`/handoff-studio/panel/*`), so there is no CORS and no second port visible
 * to the browser.
 *
 * Styling uses only `--dsw-alias-*` theme tokens so light/dark and host theming work.
 */
window.__ModuleLoader__.load({
  id: "dsh-handoff-studio",
  factory: function (require) {
    var module = { exports: {} };
    var exports = module.exports;
    Object.defineProperty(exports, Symbol.toStringTag, { value: "Module" });

    var React = require("react");
    var h = React.createElement;
    var useState = React.useState;
    var useEffect = React.useEffect;
    var useCallback = React.useCallback;
    var useMemo = React.useMemo;
    var useRef = React.useRef;

    var PANEL_ID = "handoff-studio";
    var LABEL = "工作台";
    var API = "/handoff-studio/panel";
    var AWAITING_BUSINESS_EVIDENCE = "awaiting_business_evidence";
    var BUSINESS_EVIDENCE_PENDING_LABEL = "自动检查通过，待补证据";

    var STATUSES = [
      "open", "claimed", "in_progress", "delivered", "awaiting_merge",
      "merged", "deployed", "verifying", "verified", "frontend_accepted",
      "failed", "cancelled",
    ];

    // -- 样式 ----------------------------------------------------------------
    var CSS = [
      ".hs-root{display:flex;flex-direction:column;flex:1 1 0;min-height:0;min-width:0;",
      "background:var(--dsw-alias-bg-base);color:var(--dsw-alias-label-primary);font-size:13px;}",
      ".hs-bar{display:flex;align-items:center;gap:10px;padding:8px 14px;flex:0 0 auto;",
      "border-bottom:1px solid var(--dsw-alias-border-l1);flex-wrap:wrap;}",
      ".hs-title{font-weight:600;}",
      ".hs-muted{color:var(--dsw-alias-label-secondary);}",
      ".hs-spacer{flex:1 1 auto;}",
      ".hs-dot{width:7px;height:7px;border-radius:50%;flex:0 0 auto;}",
      ".hs-dot.on{background:var(--dsw-alias-state-success-primary);}",
      ".hs-dot.off{background:var(--dsw-alias-state-idle-primary);}",
      ".hs-btn{font:inherit;font-size:12px;line-height:1;padding:5px 10px;border-radius:6px;",
      "border:1px solid var(--dsw-alias-border-l1);cursor:pointer;background:transparent;",
      "color:var(--dsw-alias-label-primary);}",
      ".hs-btn:hover:not(:disabled){border-color:var(--dsw-alias-border-l2);}",
      ".hs-btn:disabled{opacity:.5;cursor:default;}",
      // 品牌色在深色主题下是近白色、浅色主题下是近黑色，所以文字必须用主题提供的
      // 反色标签色，不能写死 #fff——写死会在深色主题里变成「白底白字」的一块空白。
      ".hs-btn.primary{background:var(--dsw-alias-brand-primary);border-color:var(--dsw-alias-brand-primary);",
      "color:var(--dsw-alias-label-primary-inverted);}",
      ".hs-btn.danger{color:var(--dsw-alias-state-error-primary);border-color:var(--dsw-alias-state-error-primary);}",
      ".hs-btn.sm{font-size:11px;padding:3px 8px;}",
      ".hs-select,.hs-input,.hs-textarea{font:inherit;font-size:12px;padding:4px 6px;border-radius:6px;",
      "background:var(--dsw-alias-bg-layer-1);color:var(--dsw-alias-label-primary);",
      "border:1px solid var(--dsw-alias-border-l1);}",
      ".hs-textarea{width:100%;min-height:90px;line-height:1.5;resize:vertical;font-size:12.5px;}",
      ".hs-mode{display:flex;border:1px solid var(--dsw-alias-border-l1);border-radius:7px;overflow:hidden;}",
      ".hs-mode button{border:none;border-radius:0;padding:5px 12px;background:transparent;",
      "font:inherit;font-size:12px;cursor:pointer;color:var(--dsw-alias-label-primary);}",
      ".hs-mode button.active{background:var(--dsw-alias-brand-primary);",
      "color:var(--dsw-alias-label-primary-inverted);}",
      ".hs-body{flex:1 1 0;min-height:0;display:flex;flex-direction:column;overflow:hidden;}",
      ".hs-scroll{overflow:auto;flex:1 1 0;min-height:0;}",
      ".hs-notice{padding:8px 14px;font-size:12px;border-bottom:1px solid var(--dsw-alias-border-l1);",
      "color:var(--dsw-alias-state-warn-primary);}",
      ".hs-notice.err{color:var(--dsw-alias-state-error-primary);}",

      ".hs-run{flex:0 0 auto;border-bottom:1px solid var(--dsw-alias-border-l1);",
      "background:var(--dsw-alias-bg-layer-1);padding:10px 14px;}",
      ".hs-run-head{display:flex;align-items:center;gap:10px;flex-wrap:wrap;margin-bottom:8px;}",
      ".hs-log{max-height:210px;overflow:auto;white-space:pre-wrap;word-break:break-word;",
      "font-family:ui-monospace,SFMono-Regular,Consolas,monospace;font-size:12px;line-height:1.6;",
      "background:var(--dsw-alias-bg-base);border-radius:6px;padding:8px 10px;",
      "border:1px solid var(--dsw-alias-border-l1);}",
      ".hs-log .ln-tool{color:var(--dsw-alias-brand-primary);}",
      ".hs-log .ln-warn{color:var(--dsw-alias-state-warn-primary);}",
      ".hs-log .ln-end{color:var(--dsw-alias-state-success-primary);}",
      ".hs-log .ln-err{color:var(--dsw-alias-state-error-primary);}",
      ".hs-live-dot{display:inline-block;width:7px;height:7px;border-radius:50%;",
      "background:var(--dsw-alias-state-success-primary);margin-right:5px;}",

      ".hs-table{width:100%;border-collapse:collapse;}",
      ".hs-table th,.hs-table td{text-align:left;padding:7px 12px;",
      "border-bottom:1px solid var(--dsw-alias-border-l1);vertical-align:top;}",
      ".hs-table th{color:var(--dsw-alias-label-secondary);font-size:12px;font-weight:500;}",
      ".hs-table tbody tr{cursor:pointer;}",
      ".hs-table tbody tr:hover{background:var(--dsw-alias-bg-layer-1);}",
      ".hs-table tbody tr.sel{background:var(--dsw-alias-bg-layer-1);",
      "box-shadow:inset 3px 0 0 var(--dsw-alias-brand-primary);}",
      ".hs-id{font-family:ui-monospace,SFMono-Regular,Consolas,monospace;font-size:11.5px;",
      "text-decoration:underline;text-underline-offset:3px;cursor:pointer;}",
      // 任务 id 一列刻意不设宽度上限：ho- 前缀加 25 位随机段约 41 字符（≈283px），
      // 截断省略号会让人「看不全、对不上」；标题列是弹性列，让给它就行。
      ".hs-tidcell{white-space:nowrap;}",
      ".hs-tidcell .hs-id{display:inline-block;vertical-align:bottom;}",
      ".hs-tidcell .hs-btn{margin-top:4px;}",
      ".hs-chip{display:inline-block;padding:1px 8px;border-radius:10px;font-size:11.5px;",
      "border:1px solid var(--dsw-alias-border-l1);white-space:nowrap;}",
      ".hs-chip.st-open{color:var(--dsw-alias-brand-primary);border-color:var(--dsw-alias-brand-primary);}",
      ".hs-chip.st-claimed,.hs-chip.st-in_progress,.hs-chip.hs-pending-evidence{color:var(--dsw-alias-state-warn-primary);",
      "border-color:var(--dsw-alias-state-warn-primary);}",
      ".hs-chip.st-verified,.hs-chip.st-frontend_accepted{color:var(--dsw-alias-state-success-primary);",
      "border-color:var(--dsw-alias-state-success-primary);}",
      ".hs-chip.st-failed{color:var(--dsw-alias-state-error-primary);",
      "border-color:var(--dsw-alias-state-error-primary);}",
      ".hs-chip.ex-dsh{color:var(--dsw-alias-brand-primary);border-style:dashed;}",
      ".hs-chip.ex-codex{color:var(--dsw-alias-label-secondary);border-style:dashed;}",
      ".hs-chip.ex-zcode{color:var(--dsw-alias-state-success-primary);border-style:dashed;}",
      ".hs-empty{padding:40px 16px;text-align:center;color:var(--dsw-alias-label-secondary);}",
      // 分组标题行：按目标仓库折叠，不参与选中/悬停，点它不该打开任务
      ".hs-table tbody tr.hs-grouprow{cursor:default;background:var(--dsw-alias-bg-layer-1);}",
      ".hs-table tbody tr.hs-grouprow:hover{background:var(--dsw-alias-bg-layer-1);}",
      ".hs-table tbody tr.hs-grouprow td{padding:6px 12px;font-size:12px;",
      "color:var(--dsw-alias-label-secondary);border-bottom:1px solid var(--dsw-alias-border-l1);}",
      ".hs-groupname{font-family:ui-monospace,SFMono-Regular,Consolas,monospace;",
      "color:var(--dsw-alias-label-primary);margin-right:8px;}",
      ".hs-groupcount{opacity:.75;}",
      ".hs-fail{color:var(--dsw-alias-state-error-primary);font-size:11.5px;}",
      ".hs-pager{display:flex;align-items:center;gap:8px;padding:8px 14px;",
      "border-top:1px solid var(--dsw-alias-border-l1);font-size:12px;",
      "color:var(--dsw-alias-label-secondary);flex-wrap:wrap;}",
      ".hs-pager button{padding:3px 9px;}",

      ".hs-drawer{position:absolute;top:0;right:0;bottom:0;width:min(720px,94%);",
      "background:var(--dsw-alias-bg-overlay);border-left:1px solid var(--dsw-alias-border-l1);",
      "display:flex;flex-direction:column;box-shadow:-8px 0 24px rgba(0,0,0,.18);z-index:5;}",
      ".hs-dhead{display:flex;align-items:center;gap:10px;padding:12px 16px;",
      "border-bottom:1px solid var(--dsw-alias-border-l1);flex:0 0 auto;}",
      ".hs-dtitle{font-weight:600;flex:1 1 auto;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;}",
      ".hs-dbody{overflow:auto;padding:14px 16px;flex:1 1 0;min-height:0;}",
      ".hs-sec{margin-bottom:18px;}",
      ".hs-sec h3{font-size:12px;margin:0 0 7px;font-weight:600;letter-spacing:.3px;",
      "color:var(--dsw-alias-label-secondary);}",
      ".hs-kv{display:grid;grid-template-columns:112px 1fr;gap:4px 10px;font-size:12.5px;}",
      ".hs-kv .k{color:var(--dsw-alias-label-secondary);}",
      ".hs-pre{background:var(--dsw-alias-bg-base);border:1px solid var(--dsw-alias-border-l1);",
      "border-radius:8px;padding:10px 12px;white-space:pre-wrap;word-break:break-word;",
      "font-family:ui-monospace,SFMono-Regular,Consolas,monospace;font-size:12px;",
      "max-height:280px;overflow:auto;}",
      ".hs-conversation-head{display:flex;align-items:center;justify-content:space-between;gap:8px;}",
      ".hs-conversation-head h3{margin:0;}",
      ".hs-conversation-list{list-style:none;padding:0;margin:8px 0 0;display:grid;gap:8px;}",
      ".hs-conversation-item{padding:8px 10px;border:1px solid var(--dsw-alias-border-l1);",
      "border-radius:8px;background:var(--dsw-alias-bg-base);}",
      ".hs-conversation-meta{display:flex;align-items:center;flex-wrap:wrap;gap:6px;margin-bottom:4px;}",
      ".hs-conversation-text{white-space:pre-wrap;overflow-wrap:anywhere;}",
      ".hs-conversation-reply{border-left:2px solid var(--dsw-alias-border-l1);padding-left:8px;margin-top:8px;}",
      ".hs-conversation-actions{display:flex;flex-wrap:wrap;gap:6px;margin-top:8px;}",
      ".hs-timeline{border-left:2px solid var(--dsw-alias-border-l1);margin-left:6px;padding-left:14px;}",
      ".hs-timeline .ev{position:relative;padding-bottom:9px;}",
      ".hs-timeline .ev::before{content:'';position:absolute;left:-19px;top:6px;width:7px;height:7px;",
      "border-radius:50%;background:var(--dsw-alias-border-l2);}",
      ".hs-timeline .meta{color:var(--dsw-alias-label-secondary);font-size:11.5px;}",
      ".hs-wrap{position:relative;flex:1 1 0;min-height:0;display:flex;flex-direction:column;overflow:hidden;}",
      ".hs-row{display:flex;gap:10px;align-items:center;flex-wrap:wrap;}",
      ".hs-btnrow{display:flex;gap:8px;flex-wrap:wrap;}",
      ".hs-err{color:var(--dsw-alias-state-error-primary);font-size:12px;}",
      ".hs-hint{color:var(--dsw-alias-label-secondary);font-size:11.5px;margin-top:5px;line-height:1.5;}",
      ".hs-qa{display:flex;flex-direction:column;gap:12px;}",
      ".hs-probe{display:flex;flex-direction:column;gap:4px;font-size:12px;line-height:1.6;}",
      ".hs-probe-row{display:flex;gap:6px;align-items:center;}",
      ".hs-probe-dot{width:14px;text-align:center;font-weight:700;}",
      ".hs-probe-dot.ok{color:var(--dsw-alias-state-success-primary);}",
      ".hs-probe-dot.bad{color:var(--dsw-alias-state-error-primary);}",
      ".hs-probe-dot.unk{color:var(--dsw-alias-label-secondary);}",
      ".hs-findings{display:flex;flex-direction:column;gap:10px;margin-top:8px;}",
      ".hs-finding{border-left:3px solid var(--dsw-alias-border-l2);padding-left:10px;display:flex;flex-direction:column;gap:2px;}",
      ".hs-finding-head{display:flex;gap:6px;align-items:center;font-size:12.5px;}",
      ".hs-qa-item{border-left:3px solid var(--dsw-alias-brand-primary);padding-left:10px;display:flex;flex-direction:column;gap:4px;}",
      ".hs-qa-q{font-size:12.5px;font-weight:600;line-height:1.5;}",
      ".hs-steer{display:flex;gap:8px;margin-top:8px;align-items:center;}",
      ".hs-steer .hs-input{flex:1 1 auto;}",

      ".hs-overlay{position:fixed;inset:0;background:rgba(0,0,0,.45);z-index:60;",
      "display:flex;align-items:center;justify-content:center;padding:24px;}",
      ".hs-modal{background:var(--dsw-alias-bg-overlay);border:1px solid var(--dsw-alias-border-l1);",
      "border-radius:12px;width:min(680px,94vw);max-height:88vh;display:flex;flex-direction:column;}",
      ".hs-modal.wide{width:min(880px,94vw);}",
      ".hs-mhead{padding:14px 18px;border-bottom:1px solid var(--dsw-alias-border-l1);",
      "font-weight:600;display:flex;align-items:center;gap:8px;}",
      // 弹窗高度是「按内容自适应、超过 88vh 才收缩」。所以正文不能用 flex:1 1 0：
      // 基准为 0 的弹性项在自适应高度的列容器里会被压成 0 高，字段全部被裁掉、
      // 只剩一行提示。用 0 1 auto 让它先按内容取高，仅在触顶时收缩。
      ".hs-mbody{padding:16px 18px;overflow:auto;flex:0 1 auto;min-height:0;}",
      ".hs-mfoot{padding:12px 18px;border-top:1px solid var(--dsw-alias-border-l1);",
      "display:flex;justify-content:flex-end;gap:8px;}",
      ".hs-formrow{margin-bottom:14px;}",
      ".hs-formrow label{display:block;color:var(--dsw-alias-label-secondary);",
      "font-size:12px;margin-bottom:5px;}",
      ".hs-formrow .hs-select,.hs-formrow .hs-input{width:100%;}",
      // 宽版弹窗里成对的短字段并排，避免单个输入框被拉满整行。
      ".hs-cols2{display:grid;grid-template-columns:1fr 1fr;gap:0 18px;}",
      "@media (max-width:640px){.hs-cols2{grid-template-columns:1fr;}}",
      ".hs-cards{display:flex;gap:10px;}",
      ".hs-card{flex:1 1 0;border:1px solid var(--dsw-alias-border-l1);border-radius:9px;",
      "padding:9px 11px;cursor:pointer;}",
      ".hs-card.sel{border-color:var(--dsw-alias-brand-primary);",
      "background:color-mix(in srgb,var(--dsw-alias-brand-primary) 12%,transparent);}",
      ".hs-card .nm{font-weight:600;font-size:12.5px;}",
      ".hs-card .note{color:var(--dsw-alias-label-secondary);font-size:11.5px;margin-top:2px;}",
      ".hs-checks{display:flex;gap:16px;flex-wrap:wrap;}",
      ".hs-checks label{display:flex;align-items:center;gap:6px;cursor:pointer;",
      "color:var(--dsw-alias-label-primary);font-size:12.5px;margin:0;}",
      // 候选模型链：每行一条，顺序即优先级。模型名占满剩余宽度，档位和按钮定宽，
      // 这样几行的列能对齐——不对齐的话「第几个」根本扫不出来。
      //
      // 宽度必须带 `.hs-formrow` 前缀：通用规则 `.hs-formrow .hs-select{width:100%}`
      // 的优先级是 (0,2,0)，只写 `.hs-fb-effort`（(0,1,0)）根本盖不住。盖不住的
      // 后果不是「档位宽一点」，而是同一行两个 100% 宽的下拉互相挤爆——档位吃掉
      // 整行、模型被压成一条缝，右边的上移/下移/删除直接被推出弹窗看不见。
      ".hs-fb{display:flex;flex-direction:column;gap:6px;}",
      ".hs-fb-row{display:flex;align-items:center;gap:6px;}",
      ".hs-fb-idx{width:18px;flex:0 0 auto;text-align:right;",
      "color:var(--dsw-alias-label-secondary);font-size:11.5px;}",
      ".hs-formrow .hs-fb .hs-fb-model{flex:1 1 auto;min-width:0;width:auto;}",
      ".hs-formrow .hs-fb .hs-fb-effort{width:120px;flex:0 0 auto;}",
      // 行内按钮不参与收缩：它们是定宽图标，被压扁就点不中了。
      ".hs-fb-row .hs-btn{flex:0 0 auto;}",
      ".hs-fb-warn{color:var(--dsw-alias-state-warn-primary);font-size:11px;",
      "white-space:nowrap;flex:0 0 auto;}",
      // 「加一个」是整块的操作入口，不该被拉成整行宽（看起来像又一个下拉）。
      ".hs-fb-add{width:auto;align-self:flex-start;}",
      ".hs-sesslist{border:1px solid var(--dsw-alias-border-l1);border-radius:8px;",
      "max-height:260px;overflow:auto;}",
      ".hs-sess{padding:7px 11px;border-bottom:1px solid var(--dsw-alias-border-l1);",
      "cursor:pointer;display:flex;gap:10px;align-items:center;font-size:12px;}",
      ".hs-sess:hover{background:var(--dsw-alias-bg-layer-1);}",
      ".hs-sess.sel{background:var(--dsw-alias-bg-layer-1);",
      "box-shadow:inset 3px 0 0 var(--dsw-alias-brand-primary);}",
      ".hs-sess .sid{font-family:ui-monospace,SFMono-Regular,Consolas,monospace;font-size:11.5px;}",
      ".hs-sess .stt{flex:1 1 auto;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;}",
      ".hs-sess .stm{color:var(--dsw-alias-label-secondary);font-size:11px;}",
      ".hs-toast{position:fixed;bottom:24px;left:50%;transform:translateX(-50%);",
      "background:var(--dsw-alias-bg-overlay);border:1px solid var(--dsw-alias-border-l1);",
      "padding:9px 18px;border-radius:8px;z-index:100;box-shadow:0 6px 24px rgba(0,0,0,.3);",
      "font-size:12.5px;}",
      ".hs-toast.err{border-color:var(--dsw-alias-state-error-primary);",
      "color:var(--dsw-alias-state-error-primary);}",
    ].join("");

    function Styles() {
      return h("style", { "data-plugin-css": "dsh-handoff-studio" }, CSS);
    }

    // -- HTTP ----------------------------------------------------------------
    function apiRequest(path, init) {
      return fetch(API + path, init).then(function (response) {
        return response.json().then(function (body) {
          if (!response.ok) {
            var message = (body && (body.message || body.error)) || "HTTP " + response.status;
            var error = new Error(message);
            error.body = body;
            throw error;
          }
          return body;
        });
      });
    }

    function apiGet(path) {
      return apiRequest(path, { headers: { accept: "application/json" } });
    }

    function apiPost(path, payload) {
      return apiRequest(path, {
        method: "POST",
        headers: { accept: "application/json", "content-type": "application/json" },
        body: JSON.stringify(payload || {}),
      });
    }

    function q(value) {
      return encodeURIComponent(value);
    }

    // -- 工具 ----------------------------------------------------------------
    function fmtTime(value) {
      if (!value) return "";
      var match = /^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2})/.exec(String(value));
      if (match) return match[2] + "-" + match[3] + " " + match[4] + ":" + match[5];
      return String(value);
    }

    function awaitingBusinessEvidence(status, outcome) {
      return status === "deployed" && outcome === AWAITING_BUSINESS_EVIDENCE;
    }

    function currentSharedReport(task) {
      var report = (task.result || {}).report;
      return report && task.attempt > 0 && report.attempt === task.attempt && report.body
        ? report
        : null;
    }

    function acceptanceReportSource(report) {
      switch (report.source) {
        case "runner": return "执行器提交";
        case "submitted": return "交付方补交";
        case "engine": return "引擎自动摘要（不算业务证据）";
        default: return "来源未标记";
      }
    }

    function statusChip(status, outcome) {
      if (awaitingBusinessEvidence(status, outcome)) {
        return h("span", { className: "hs-chip st-deployed hs-pending-evidence", title: status }, BUSINESS_EVIDENCE_PENDING_LABEL);
      }
      return h("span", { className: "hs-chip st-" + status }, status || "?");
    }

    function acceptanceProgress(deliver, advance, pump, taskId) {
      if (taskId) {
        if (deliver && deliver.task_id !== taskId) deliver = null;
        if (advance && advance.task_id !== taskId) advance = null;
      }
      // 优先显示正在进行的操作；闲置时只显示最新一轮，避免旧的恢复推进盖住新验收。
      if (advance && (!deliver || !advance.done || (deliver.done && advance.started_at > deliver.started_at))) {
        if (!advance.done) return "恢复推进进行中：" + advance.task_id + " …";
        var progress = "恢复推进：" + (
          advance.result === AWAITING_BUSINESS_EVIDENCE ? BUSINESS_EVIDENCE_PENDING_LABEL : (advance.result || "done")
        ) + (advance.error ? " ✘ " + advance.error : "");
        if (advance.result === "verified" && pump && pump.pending) {
          progress += "；完成通知还有 " + pump.pending + " 条待发";
        }
        return progress;
      }
      if (!deliver) return "";
      if (!deliver.done) return "验收进行中：" + deliver.task_id + " …";
      var prefix = "上次验收：" + deliver.task_id;
      if (deliver.error) return prefix + " ✘ " + deliver.error;
      var result = deliver.result || {};
      if (result.result === AWAITING_BUSINESS_EVIDENCE) {
        return prefix + " · " + BUSINESS_EVIDENCE_PENDING_LABEL + (result.evidence_gap ? "：" + result.evidence_gap : "");
      }
      if (result.result === "verified" || result.result === "already_verified") return prefix + " ✔";
      return prefix + " · " + (result.message || (result.result === "failed" ? "验收未通过" : "验收已结束"));
    }

    function executorChip(name) {
      if (!name) return null;
      return h("span", { className: "hs-chip ex-" + name }, name);
    }

    /**
     * 按目标仓库把任务分组，组内保持传入顺序（列表已按更新时间倒序）。
     *
     * 后端 `/api/tasks` 的 brief 里本来就有 repo（task.target.repo），所以分组在
     * 前端做即可，不额外增加一次请求；分页作用于整批任务，因此分组也只是对
     * 「本页」的展示做折叠，不会改变翻页行为。
     */
    function groupTasks(tasks) {
      var order = [];
      var buckets = {};
      (tasks || []).forEach(function (task) {
        var repo = task.repo || "";
        if (!Object.prototype.hasOwnProperty.call(buckets, repo)) {
          buckets[repo] = [];
          order.push(repo);
        }
        buckets[repo].push(task);
      });
      return order.map(function (repo) {
        return { repo: repo, tasks: buckets[repo] };
      });
    }

    /**
     * 这个任务能跳过去看的 DSH 会话 id；没有就返回 null。
     *
     * 优先取会话列表（`/api/tasks/:id/sessions`，attempt 倒序）里第一条
     * `session-…` 记录——那是「最新一轮真正用过的会话」，包含被宿主打断、
     * 没来得及写 result 的那一轮；列表还没有时退回 `result.executor_session_id`
     * （完成任务会有）。`run-…` 是本轮 run 的句柄而不是会话 id（事件里的
     * codex.completed 记的就是它），拿去打开只会「会话不存在」，必须滤掉。
     */
    function latestDshSession(rows, fallbackId) {
      var list = rows || [];
      for (var i = 0; i < list.length; i += 1) {
        var id = String((list[i] && list[i].id) || "").trim();
        if (id.lastIndexOf("session-", 0) === 0) return id;
      }
      var fallback = String(fallbackId || "").trim();
      return fallback.lastIndexOf("session-", 0) === 0 ? fallback : null;
    }

    /**
     * 列表里「执行器」前的任务 ID 列：任务 ID + 「打开会话」。
     *
     * ID 从标题下方挪到这里，标题列只留标题与失败原因；ID 完整显示不截断
     * （省略号会让人「看不全、对不上」），点它（或点行任意处）仍打开详情
     * 抽屉。「打开会话」点击时才去查这个任务的会话（列表 brief 里没有会话
     * id），拿到就跳；整个表格每 3 秒随轮询重渲染，所以必须按需查询而不是
     * 随行预取。
     */
    function TaskIdCell(props) {
      return h(
        "td",
        { className: "hs-tidcell" },
        h("div", { className: "hs-id hs-muted", title: props.task.id }, props.task.id),
        h(
          "button",
          {
            type: "button",
            className: "hs-btn sm",
            disabled: !props.canJump,
            title: props.canJump
              ? "跳到这个任务最新一轮的 DSH 会话"
              : "当前 DSH 界面没有 uiWorkspace 服务，无法跳转会话",
            onClick: function (event) {
              event.stopPropagation();
              props.onJump(props.task.id);
            },
          },
          "打开会话",
        ),
      );
    }

    /** 一个按钮，带「为什么不能点」的提示。 */
    function ActionButton(props) {
      var disabled = Boolean(props.disabled);
      return h(
        "button",
        {
          type: "button",
          className: "hs-btn" + (props.variant ? " " + props.variant : ""),
          disabled: disabled,
          title: props.title || (disabled ? props.reason : ""),
          onClick: function (event) {
            event.stopPropagation();
            if (disabled) {
              // 灰掉的按钮也要有反馈：点一下说清为什么不能用
              if (props.reason) props.onBlocked && props.onBlocked(props.reason);
              return;
            }
            props.onClick();
          },
        },
        props.label,
      );
    }

    function Field(props) {
      return h(
        "div",
        { className: "hs-formrow" },
        props.label ? h("label", null, props.label) : null,
        props.children,
        props.hint ? h("div", { className: "hs-hint" }, props.hint) : null,
      );
    }

    /**
     * 某个模型真正支持的思考档位。
     *
     * 为什么不能直接用 executor.efforts：那是执行器的**静态全集**（dsh 的
     * ["low","medium","high"]），和模型无关。真实档位来自模型目录里每个模型自己的
     * reasoning.efforts，而且同 id 的模型在不同 provider 下档位并不相同——
     * 例如 deepseek-v4.1-flash 在 trae 是 low/high/xhigh、在 workbuddy 是
     * low/high/max。宿主侧 `_efforts_for()` 只按 id 取第一条匹配，结果就是
     * 面板显示 max、实际校验用的是 xhigh。
     *
     * 所以这里按 (provider, model) 精确匹配；匹配不到再退回执行器全集，
     * 绝不在拿不到目录时伪造一个档位列表。
     */
    /**
     * 目录里这个模型那一行;没有就返回 null。
     *
     * 和 `effortsFor()` 的区别是有意义的一个:「空档位集合」和「目录里查不到」
     * 在界面上必须是两种处理——前者说明模型不接受思考档位(提交上去会被宿主
     * 整轮拒掉),后者只是这会儿没有元数据,不能据此动用户的选择。
     */
    function modelRow(executor, provider, modelId) {
      var models = (executor && executor.models) || [];
      for (var i = 0; i < models.length; i += 1) {
        if (models[i].id !== modelId) continue;
        // 有 provider 就要求一起对上,避免拿到同名但不同路由的元数据
        if (provider && models[i].provider && models[i].provider !== provider) continue;
        return models[i];
      }
      return null;
    }

    function effortsFor(executor, provider, modelId) {
      var models = (executor && executor.models) || [];
      var mine = null;
      for (var i = 0; i < models.length; i += 1) {
        if (models[i].id !== modelId) continue;
        // 有 provider 就要求一起对上，避免拿到同名但不同路由的档位
        if (provider && models[i].provider && models[i].provider !== provider) continue;
        mine = models[i];
        break;
      }
      var reasoning = mine && mine.reasoning;
      var efforts = (reasoning && reasoning.efforts) || [];
      var ids = [];
      for (var j = 0; j < efforts.length; j += 1) {
        var id = efforts[j] && efforts[j].id;
        if (id) ids.push(String(id));
      }
      if (ids.length) return ids;
      // 模型没有声明档位（或不支持思考）：返回空，别拿执行器全集冒充
      if (mine) return [];
      return ((executor && executor.efforts) || []).slice();
    }

    /**
     * 顶栏「通知」按键的文案。
     *
     * 三件事必须一眼看出来：投递线程还在不在跑（✗ 表示没在跑）、还欠几条没发出去、
     * 有多少是水位之前的历史积压（那些不会自动重发，得人工处理）。
     *
     * 为什么要把这个状态摆到顶栏：完成通知是两段式的（store 只写 outbox，投递由
     * 常驻线程负责）。少了那一段时，任务会显示 verified 而前端什么都没收到，
     * 界面上没有任何地方能看出「还欠一条通知」。
     */
    function pumpLabel(pump) {
      if (!pump) return "";
      var text =
        "通知 " +
        (pump.running ? "" : "✗ ") +
        "pending " +
        (pump.pending == null ? "?" : pump.pending);
      if (pump.stale) text += "（历史 " + pump.stale + "）";
      return text;
    }

    /**
     * 隔离模式选择器。
     *
     * 引擎里没有独立的「隔离」字段：隔离与否完全由 work_dir 是否为空决定
     * （workspace.py 的 Workspace：direct 非空就跳过隔离 worktree）。
     * 所以这里把它做成一个显式的二选一，只负责把选择翻译成 work_dir：
     *   worktree → null（建隔离 worktree + 分支，交付走 PR；续跑时引擎会
     *              自动复用该任务上一轮的 worktree，不需要额外选项）
     *   custom   → 用户填的路径（直接在该目录改，不建 worktree）
     * 不要在这里新造一个引擎不认的 isolation 参数——那会让界面显示的
     * 和引擎实际做的对不上。
     */
    function IsolationPicker(props) {
      var mode = props.mode;
      var setMode = props.setMode;
      var path = props.path;
      var setPath = props.setPath;
      var workDirs = props.workDirs || [];

      var hints = {
        worktree: "建隔离 worktree + 分支，agent 的改动不回落到你的工作区，交付走 PR。",
        custom: "直接用这个目录跑，不建 worktree：改动直接落在该目录，已有 PR 链路不适用。",
      };
      if (props.strategy === "continue") {
        hints.worktree = "续跑会复用该任务上一轮的 worktree，上下文和文件都对得上。";
      }

      return h(
        Field,
        { label: "隔离模式", hint: hints[mode] || "" },
        h(
          "div",
          { className: "hs-cards" },
          h(
            "div",
            {
              className: "hs-card" + (mode === "worktree" ? " sel" : ""),
              onClick: function () {
                setMode("worktree");
              },
            },
            h("div", { className: "nm" }, "隔离 worktree"),
            h("div", { className: "note" }, "推荐 · 不污染你的目录"),
          ),
          h(
            "div",
            {
              className: "hs-card" + (mode === "custom" ? " sel" : ""),
              onClick: function () {
                setMode("custom");
              },
            },
            h("div", { className: "nm" }, "指定目录"),
            h("div", { className: "note" }, "原地改 · 不走 PR"),
          ),
        ),
        mode === "custom"
          ? h(
              "div",
              { style: { marginTop: 8 } },
              workDirs.length
                ? h(
                    "select",
                    {
                      className: "hs-select",
                      value: workDirs.some(function (item) {
                        return item.path === path;
                      })
                        ? path
                        : "",
                      onChange: function (event) {
                        setPath(event.target.value);
                      },
                    },
                    h("option", { value: "" }, "选一个已登记的仓库目录…"),
                    workDirs.map(function (item) {
                      return h("option", { key: item.repo, value: item.path }, item.path);
                    }),
                  )
                : null,
              h("input", {
                className: "hs-input",
                style: workDirs.length ? { marginTop: 6 } : null,
                placeholder: "D:\\project\\your-repo",
                value: path,
                onChange: function (event) {
                  setPath(event.target.value);
                },
              }),
            )
          : null,
      );
    }

    /**
     * 访问权限隔离选择器（三档沙箱）。
     *
     * 这些取值不是我们编的：宿主 @deepseek-ai/dsh-sandbox 的 SandboxMode 就是
     * read-only / workspace-write / danger-full-access 三个。它和上面的
     * 「隔离模式」是两件不同的事：
     *   隔离模式   → 改动落在哪个目录（worktree 还是指定目录），是**位置**问题
     *   访问权限   → agent 在该目录里能读能写多少，是**权限**问题
     *
     * dsh 的通路是让宿主的权限服务切换预设（它一次写沙箱档位 + 审批策略，
     * 和用户在 DSH 界面点那一档等价，顶部的权限名字才会显示「完全权限」而不是
     * custom）；codex 走 --sandbox 参数。这里只负责选值，落盘由各执行器实现。
     */
    function SandboxPicker(props) {
      var value = props.value;
      var setValue = props.setValue;
      var options = props.modes || ["read-only", "workspace-write", "danger-full-access"];

      var LABELS = {
        "read-only": { name: "只读", note: "能读不能写，最安全" },
        "workspace-write": { name: "工作区可写", note: "推荐 · 只能改工作目录" },
        "danger-full-access": { name: "完全权限", note: "沙箱全开 + 免审批 · 谨慎使用" },
      };

      return h(
        Field,
        {
          label: "访问权限隔离",
          hint:
            value === "read-only"
              ? "agent 只能读，任何写入都会被沙箱拒绝——适合只让它分析的任务。任务无人值守，所以审批不询问；DSH 顶部会把这种组合显示成 Custom。"
              : value === "danger-full-access"
                ? "沙箱全开、不再询问审批，DSH 顶部会显示「完全权限」。只在完全信任的任务上用。"
                : value === "workspace-write"
                  ? "写入被限制在工作目录内，越界会被拒绝。任务无人值守，所以审批不询问；DSH 顶部会把这种组合显示成 Custom。"
                  : // 没选任何一档：不要在这里暗示已隔离，否则等于骗人
                    "没选就是跟随 DSH 部署的默认档位；想确保隔离请显式选一档。",
        },
        h(
          "div",
          { className: "hs-cards" },
          options.map(function (mode) {
            var meta = LABELS[mode] || { name: mode, note: "" };
            return h(
              "div",
              {
                key: mode,
                className: "hs-card" + (value === mode ? " sel" : ""),
                onClick: function () {
                  setValue(mode);
                },
              },
              h("div", { className: "nm" }, meta.name),
              h("div", { className: "note" }, meta.note),
            );
          }),
        ),
      );
    }

    /**
     * 候选模型链选择器（全自动配置用）。
     *
     * 解决的是「主模型额度用完了，接下来怎么办」：以前只有一串模型下拉，
     * 跑着跑着额度耗尽就整轮失败、任务退回队列等人发现。这里给一张有序的
     * 候选表，运行器按顺序往下试。
     *
     * 三条界面规则，都是踩过的坑：
     *   1. 顺序就是优先级，所以能上移/下移，而不是只给个多选框；
     *   2. 同一条不能重复出现（重复只会让额度耗尽时白等两轮），加的时候就拦；
     *   3. 模型已经不在可用目录里时**标出来但保留**，让人自己决定删不删——
     *      静默删掉会让人的配置在某次目录变动后「自己消失」。
     */
    function FallbackPicker(props) {
      var items = props.items || [];
      var models = props.models || [];
      var setItems = props.setItems;

      function block(reason) {
        if (props.onBlocked) props.onBlocked(reason);
      }

      function key(item) {
        return (item.provider ? item.provider + "/" : "") + item.model;
      }

      function splitKey(raw) {
        var cut = raw.indexOf("/");
        // provider 来自目录的 group.id（trae / workbuddy / openai-codex…），
        // 不含斜杠；所以第一个斜杠就是分隔符。
        if (cut < 0) return { provider: null, model: raw };
        return { provider: raw.slice(0, cut) || null, model: raw.slice(cut + 1) };
      }

      function effortsOf(provider, model) {
        // 只按目录里该模型自己声明的档位给候选，绝不拿执行器全集冒充
        return effortsFor({ models: models }, provider || null, model);
      }

      /** 这条候选还在不在当前目录里？不在的话下拉要按「已保存」保留它。 */
      function known(item) {
        for (var i = 0; i < models.length; i += 1) {
          if (models[i].id !== item.model) continue;
          if (!item.provider || models[i].provider === item.provider) return true;
        }
        return false;
      }

      function add() {
        var used = {};
        for (var i = 0; i < items.length; i += 1) used[key(items[i])] = true;
        for (var j = 0; j < models.length; j += 1) {
          var candidate = {
            provider: models[j].provider || null,
            model: models[j].id,
            effort: null,
          };
          if (!used[key(candidate)]) {
            setItems(items.concat([candidate]));
            return;
          }
        }
        // 全部模型都已经在链里：明确说一句，而不是点了没反应
        block("可用的模型都已经在候选列表里了");
      }

      function remove(index) {
        var next = items.slice();
        next.splice(index, 1);
        setItems(next);
      }

      function move(index, delta) {
        var target = index + delta;
        if (target < 0 || target >= items.length) return;
        var next = items.slice();
        var moving = next.splice(index, 1)[0];
        next.splice(target, 0, moving);
        setItems(next);
      }

      function change(index, patch) {
        setItems(
          items.map(function (item, at) {
            return at === index ? Object.assign({}, item, patch) : item;
          }),
        );
      }

      var available = models.length > 0;

      return h(
        Field,
        {
          label: "后备模型（额度用完接着跑）",
          hint: available
            ? items.length
              ? "按顺序尝试：当前模型额度用尽 / 被限流 / 鉴权失败时自动换下一个，直到有一个跑通。" +
                "换模型会用新模型重跑这一轮（不接续上一个模型的会话）。"
              : "留空 = 不换模型：当前模型不可用时这一轮直接失败。加几个候选，自动模式就不用别人盯着。"
            : "读不到 DSH 的模型目录，暂时没法加候选；先确认插件与执行器在线。",
        },
        h(
          "div",
          { className: "hs-fb" },
          items.length
            ? items.map(function (item, index) {
                return h(
                  "div",
                  { className: "hs-fb-row", key: key(item) + "#" + index },
                  h("span", { className: "hs-fb-idx" }, String(index + 1)),
                  h(
                    "select",
                    {
                      className: "hs-select hs-fb-model",
                      value: key(item),
                      onChange: function (event) {
                        var picked = splitKey(event.target.value);
                        for (var i = 0; i < items.length; i += 1) {
                          if (
                            i !== index &&
                            items[i].model === picked.model &&
                            (items[i].provider || "") === (picked.provider || "")
                          ) {
                            block("这个模型已经在候选列表里了");
                            return;
                          }
                        }
                        var allowed = effortsOf(picked.provider, picked.model);
                        // 换了模型，旧档位可能不属于它——留着会被宿主拒掉
                        var keep = item.effort && allowed.indexOf(item.effort) >= 0 ? item.effort : null;
                        change(index, { provider: picked.provider, model: picked.model, effort: keep });
                      },
                    },
                    models.map(function (tuple) {
                      var tupleKey = (tuple.provider ? tuple.provider + "/" : "") + tuple.id;
                      var label = tuple.name || tuple.id;
                      if (tuple.provider_name) label += " · " + tuple.provider_name;
                      return h("option", { key: tupleKey, value: tupleKey }, label);
                    }),
                    // 已保存但已不在目录里的候选：给一个占位 option，否则下拉会
                    // 静默跳到第一项，看起来像配置被改了。
                    known(item)
                      ? null
                      : h(
                          "option",
                          { key: key(item), value: key(item) },
                          item.model + "（已不在目录）",
                        ),
                  ),
                  h(
                    "select",
                    {
                      className: "hs-select hs-fb-effort",
                      value: item.effort || "",
                      onChange: function (event) {
                        change(index, { effort: event.target.value || null });
                      },
                    },
                    h("option", { value: "" }, "默认思考"),
                    effortsOf(item.provider, item.model).map(function (id) {
                      return h("option", { key: id, value: id }, id);
                    }),
                  ),
                  item.available === false
                    ? h("span", { className: "hs-fb-warn", title: "这个模型已经不在可用目录里" }, "不在目录")
                    : null,
                  h(
                    "button",
                    {
                      type: "button",
                      className: "hs-btn sm",
                      disabled: index === 0,
                      title: "上移（更早被尝试）",
                      onClick: function () {
                        move(index, -1);
                      },
                    },
                    "↑",
                  ),
                  h(
                    "button",
                    {
                      type: "button",
                      className: "hs-btn sm",
                      disabled: index === items.length - 1,
                      title: "下移",
                      onClick: function () {
                        move(index, 1);
                      },
                    },
                    "↓",
                  ),
                  h(
                    "button",
                    {
                      type: "button",
                      className: "hs-btn sm danger",
                      title: "从候选链里去掉",
                      onClick: function () {
                        remove(index);
                      },
                    },
                    "删",
                  ),
                );
              })
            : h("div", { className: "hs-muted", style: { fontSize: 12 } }, "还没有后备模型"),
          h(
            "button",
            {
              type: "button",
              className: "hs-btn sm hs-fb-add",
              style: { marginTop: 8 },
              disabled: !available,
              onClick: add,
            },
            "+ 加一个后备模型",
          ),
        ),
      );
    }

    function Modal(props) {
      var ref = useRef(null);
      useEffect(
        function () {
          function onKey(event) {
            if (event.key === "Escape") props.onClose();
          }
          document.addEventListener("keydown", onKey);
          return function () {
            document.removeEventListener("keydown", onKey);
          };
        },
        [props.onClose],
      );
      return h(
        "div",
        {
          className: "hs-overlay",
          onMouseDown: function (event) {
            if (event.target === ref.current) props.onClose();
          },
          ref: ref,
        },
        h(
          "div",
          {
            className: "hs-modal" + (props.wide ? " wide" : ""),
            role: "dialog",
            "aria-modal": "true",
            "aria-label": props.title,
          },
          h("div", { className: "hs-mhead" }, props.title),
          h("div", { className: "hs-mbody" }, props.children),
          h("div", { className: "hs-mfoot" }, props.footer),
        ),
      );
    }

    // -- 执行弹窗 ------------------------------------------------------------
    function RunModal(props) {
      var options = props.options || { executors: [] };
      var taskId = props.taskId;
      // 自动执行配置（state.auto）里保存的默认模型：执行弹窗的默认模型以它为准。
      // 弹窗是同一套执行链路的手动入口，打开时应该和自动配置是同一个默认模型；
      // 面板里残留的 studio.selected_model/provider 是别的入口留下的旧选择，
      // 拿它拼到上一个模型上会出现「模型是 qwenwork 的、provider 却是 workbuddy」。
      // 上次提交过的选项：自动配置没给主模型（或执行器不同）时才按它还原。
      var lastRun = options.last_run || {};
      // 初始值直接取「上次提交过的那组」：用 useEffect 事后 setState 会让
      // 弹窗先按默认值渲染一帧再跳变，人能看见闪一下，静态渲染也测不出来。
      // 没有记录时才退回面板当前选择 + 硬编码默认值。
      var seedExecutor = lastRun.executor || "dsh";
      var autoCfg = options.auto || {};
      var seedExecutorRow = null;
      var allExecutors = options.executors || [];
      for (var ei = 0; ei < allExecutors.length; ei += 1) {
        if (allExecutors[ei].id === seedExecutor) {
          seedExecutorRow = allExecutors[ei];
          break;
        }
      }
      if (!seedExecutorRow) seedExecutorRow = allExecutors[0] || {};
      var autoModel = String(autoCfg.model || "");
      // 自动配置选了执行器时，只有弹窗当前执行器和它一致才套用它的模型，
      // 否则会把 codex 的模型名塞进 dsh 的下拉里。
      var autoActive =
        !!autoModel && (!autoCfg.executor || autoCfg.executor === seedExecutor);
      var autoProvider = autoActive ? String(autoCfg.provider || "") : "";
      // 自动配置只存了 model、没存 provider 时，从模型目录里找带该模型的第一条
      // 路由，不能沿用面板上的旧 provider：同名模型未必挂在同一条路由下。
      if (autoActive && !autoProvider) {
        var autoRows = seedExecutorRow.models || [];
        for (var ai = 0; ai < autoRows.length; ai += 1) {
          if (autoRows[ai].id === autoModel && autoRows[ai].provider) {
            autoProvider = autoRows[ai].provider;
            break;
          }
        }
      }
      var seedModel = autoActive
        ? autoModel
        : lastRun.model || seedExecutorRow.selected_model || "";
      var seedProvider = autoActive
        ? autoProvider
        : lastRun.provider || seedExecutorRow.selected_provider || "";
      var seedEffort = autoActive
        ? String(autoCfg.effort || "")
        : lastRun.effort || seedExecutorRow.selected_effort || "";
      var seedSandbox =
        lastRun.sandbox ||
        lastRun.codex_sandbox ||
        options.codex_sandbox_default ||
        "";
      var seedDirMode =
        lastRun.dir_mode === "custom" && lastRun.work_dir ? "custom" : "worktree";

      var execState = useState(seedExecutor);
      var executor = execState[0];
      var setExecutor = execState[1];
      var modelState = useState(seedModel);
      var model = modelState[0];
      var setModel = modelState[1];
      // 选中的 provider：同名模型会挂在多条路由下（档位还可能不同），只记
      // 裸 model id 时下拉里两个同名选项分不出来，还原「上次那条」也无从谈起。
      var providerState = useState(seedProvider);
      var provider = providerState[0];
      var setProvider = providerState[1];
      var effortState = useState(seedEffort);
      var effort = effortState[0];
      var setEffort = effortState[1];
      var dirModeState = useState(seedDirMode);
      var dirMode = dirModeState[0];
      var setDirMode = dirModeState[1];
      var dirPathState = useState(lastRun.work_dir || "");
      var dirPath = dirPathState[0];
      var setDirPath = dirPathState[1];
      var automergeState = useState(
        typeof lastRun.auto_merge === "boolean" ? lastRun.auto_merge : true,
      );
      var autoMerge = automergeState[0];
      var setAutoMerge = automergeState[1];
      var waitDeployState = useState(
        typeof lastRun.wait_deployment === "boolean" ? lastRun.wait_deployment : true,
      );
      var waitDeploy = waitDeployState[0];
      var setWaitDeploy = waitDeployState[1];
      var autoCommitState = useState(
        typeof lastRun.auto_commit === "boolean" ? lastRun.auto_commit : false,
      );
      var autoCommit = autoCommitState[0];
      var setAutoCommit = autoCommitState[1];
      var sandboxState = useState(seedSandbox);
      var sandbox = sandboxState[0];
      var setSandbox = sandboxState[1];
      var sessionsState = useState([]);
      var sessions = sessionsState[0];
      var setSessions = sessionsState[1];
      var resumeState = useState("");
      var resumeSession = resumeState[0];
      var setResumeSession = resumeState[1];
      var busy = useState(false);
      var working = busy[0];
      var setWorking = busy[1];
      var errorState = useState("");
      var error = errorState[0];
      var setError = errorState[1];

      var current = useMemo(
        function () {
          var list = options.executors || [];
          for (var i = 0; i < list.length; i += 1) {
            if (list[i].id === executor) return list[i];
          }
          return list[0] || { models: [], efforts: [] };
        },
        [options, executor],
      );

      // 打开时带入选择：优先还原「上次提交过的那组」，没有记录才退回
      // 面板当前模型 + 硬编码默认值。这就是「默认选择我上次提交的选项」。
      // 这里不再用 effect 事后 setState——初始值已经算好了（见上面的 seed*），
      // 再跑一遍只会让首帧和后续状态打架。
      useEffect(
        function () {
          // 只做一件事：没有上次记录时，把面板当前选择补进来（初始值已经
          // 按 seed 算过一次，这里只在 lastRun 完全为空时兜底）。
          if (lastRun.model) return;
          if (current.selected_model) setModel(current.selected_model);
          if (current.selected_provider) setProvider(current.selected_provider);
          if (current.selected_effort) setEffort(current.selected_effort);
        },
        // 只跑一次：之后由用户操作驱动
        [],
      );

      // 换执行器 → 换模型/档位候选
      useEffect(
        function () {
          var models = current.models || [];
          var has = false;
          for (var i = 0; i < models.length; i += 1) {
            if (models[i].id !== model) continue;
            // 带了 provider 就要求一起对上：同名模型在不同路由下都可能存在
            if (provider && models[i].provider && models[i].provider !== provider) continue;
            has = true;
          }
          if (!has) {
            setModel(current.selected_model || (models[0] ? models[0].id : ""));
            setProvider(current.selected_provider || (models[0] ? models[0].provider : "") || "");
          }
          var efforts = current.efforts || [];
          if (effort && efforts.indexOf(effort) < 0) setEffort("");
        },
        [executor],
      );

      // 换模型也要重新校验档位:候选严格来自该模型自己声明的那组。一个都没声明
      // 时同样要清——那不是「随便挑」,是「不接受思考档位」;把上一个模型的档位
      // 留在 state 里,提交时会静默带上它,任务第一条 turn 就 UNSUPPORTED。
      useEffect(
        function () {
          if (!effort || !model) return;
          // 目录里查不到就别动:拿不到元数据不等于「它不支持」
          if (!modelRow(current, provider || null, model)) return;
          if (effortsFor(current, provider || null, model).indexOf(effort) < 0) setEffort("");
        },
        [model, provider],
      );

      // 载入会话列表（用于续跑）
      useEffect(
        function () {
          if (!taskId) return;
          apiGet("/api/tasks/" + q(taskId) + "/sessions?executor=" + q(executor))
            .then(function (body) {
              setSessions(body.sessions || []);
            })
            .catch(function () {
              setSessions([]);
            });
        },
        [taskId, executor],
      );

      var models = current.models || [];
      // 档位跟着「选中的模型」走，而不是执行器的静态全集。
      // 未选模型时（跟随配置）才退回执行器全集。
      var efforts = model
        ? effortsFor(current, provider || null, model)
        : (current.efforts || []).slice();

      function submit() {
        setWorking(true);
        setError("");
        // provider 一起提交：同名模型会挂在多个 provider 下（档位还可能不同），
        // 只发裸 model id 时后端只能按目录顺序猜一条路由，还原出来的
        // 「上次那条」就悄悄换成了另一条。
        var payload = {
          executor: executor,
          model: model || null,
          provider: provider || null,
          effort: effort || null,
          resume_session_id: resumeSession || null,
          // codex 的 sandbox 走 --sandbox；dsh 的 sandbox 走 session 的
          // sandbox/mode 事件。同一个取值，两条通路，所以都从 sandbox 发。
          codex_sandbox: executor === "codex" ? sandbox || null : null,
          sandbox: executor !== "codex" ? sandbox || null : null,
          auto_merge: autoMerge,
          wait_deployment: waitDeploy,
          auto_commit: autoCommit,
          work_dir: dirMode === "custom" ? dirPath : null,
        };
        apiPost("/api/tasks/" + q(taskId) + "/run", payload)
          .then(function () {
            props.onDone();
          })
          .catch(function (exc) {
            setError(exc.message || String(exc));
          })
          .then(function () {
            setWorking(false);
          });
      }

      return h(
        Modal,
        {
          title: "执行任务",
          wide: true,
          onClose: props.onClose,
          footer: [
            h(
              "button",
              { key: "c", type: "button", className: "hs-btn", onClick: props.onClose },
              "取消",
            ),
            h(
              "button",
              {
                key: "g",
                type: "button",
                className: "hs-btn primary",
                disabled: working,
                onClick: submit,
              },
              working ? "启动中…" : "开始执行",
            ),
          ],
        },
        h("div", { className: "hs-hint", style: { marginBottom: 10 } }, taskId),
        h(
          "div",
          { className: "hs-formrow" },
          h("label", null, "执行器"),
          h(
            "div",
            { className: "hs-cards" },
            (options.executors || []).map(function (item) {
              return h(
                "div",
                {
                  key: item.id,
                  className: "hs-card" + (item.id === executor ? " sel" : ""),
                  onClick: function () {
                    setExecutor(item.id);
                  },
                },
                h("div", { className: "nm" }, item.label),
                h("div", { className: "note" }, item.note || item.id),
              );
            }),
          ),
        ),
        h(
          Field,
          {
            label: "模型",
            hint:
              executor === "dsh"
                ? "来自 DSH 当前可路由的模型。选模型后档位会换成该模型声明的那组。"
                : "留空 = 跟随该执行器的配置。",
          },
          h(
            "div",
            { className: "hs-row" },
            models.length
              ? h(
                  "select",
                  {
                    className: "hs-select",
                    style: { flex: "1 1 auto" },
                    // value 用 `provider/model`：同名模型挂在多条路由下时，
                    // 只有带上 provider 才分得清「上次选的是哪一条」。
                    value: (provider ? provider + "/" : "") + model,
                    onChange: function (event) {
                      var raw = event.target.value;
                      var cut = raw.indexOf("/");
                      var nextProvider = cut < 0 ? "" : raw.slice(0, cut);
                      var nextModel = cut < 0 ? raw : raw.slice(cut + 1);
                      setProvider(nextProvider);
                      setModel(nextModel);
                      if (executor === "dsh") {
                        apiPost("/api/studio/options", {
                          model: nextModel,
                          provider: nextProvider || null,
                        }).catch(function () {});
                      }
                    },
                  },
                  h("option", { value: "" }, "跟随配置"),
                  models.map(function (item) {
                    // 同一个 model id 可能挂在多个 provider 下（档位还不一样），
                    // 只写名字会出现两个一模一样、选不出差别的选项——带上 provider。
                    var key = (item.provider ? item.provider + "/" : "") + item.id;
                    var label = item.name || item.id;
                    if (item.provider_name) label += " · " + item.provider_name;
                    return h("option", { key: key, value: key }, label);
                  }),
                )
              : h("input", {
                  className: "hs-input",
                  style: { flex: "1 1 auto" },
                  placeholder: "留空 = 跟随配置",
                  value: model,
                  onChange: function (event) {
                    setModel(event.target.value);
                  },
                }),
            h(
              "select",
              {
                className: "hs-select",
                style: { width: 170 },
                value: effort,
                onChange: function (event) {
                  setEffort(event.target.value);
                },
              },
              h("option", { value: "" }, "默认思考"),
              efforts.map(function (id) {
                return h("option", { key: id, value: id }, id);
              }),
            ),
          ),
        ),
        executor === "codex"
          ? h(
              Field,
              {
                label: "Codex 安全模式（--sandbox）",
                hint: "进程启动参数，改了从下一轮生效；执行中可在顶部横幅切换。",
              },
              h(
                "select",
                {
                  className: "hs-select",
                  value: sandbox,
                  onChange: function (event) {
                    setSandbox(event.target.value);
                  },
                },
                (options.codex_sandbox_options || []).map(function (id) {
                  return h("option", { key: id, value: id }, id);
                }),
              ),
            )
          : executor === "dsh"
            ? h(SandboxPicker, {
                value: sandbox,
                setValue: setSandbox,
                modes: options.sandbox_modes,
              })
            : null,
        h(
          Field,
          {
            label: "接续会话（可选）",
            hint: sessions.length
              ? "置顶的是本任务历史会话；接续可以带着已读过的上下文。"
              : "这个任务还没有可续跑的历史会话。",
          },
          sessions.length
            ? h(
                "div",
                { className: "hs-sesslist" },
                h(
                  "div",
                  {
                    className: "hs-sess" + (resumeSession === "" ? " sel" : ""),
                    onClick: function () {
                      setResumeSession("");
                    },
                  },
                  h("span", { className: "stt" }, "新开一个会话"),
                ),
                sessions.map(function (item) {
                  return h(
                    "div",
                    {
                      key: item.id,
                      className: "hs-sess" + (resumeSession === item.id ? " sel" : ""),
                      onClick: function () {
                        setResumeSession(item.id);
                      },
                    },
                    h("span", { className: "sid" }, item.id.slice(0, 18)),
                    h("span", { className: "stt" }, item.title || ""),
                    item.attempt ? h("span", { className: "stm" }, "attempt " + item.attempt) : null,
                  );
                }),
              )
            : null,
        ),
        h(IsolationPicker, {
          mode: dirMode,
          setMode: setDirMode,
          path: dirPath,
          setPath: setDirPath,
          workDirs: options.work_dirs || [],
        }),
        h(
          Field,
          { label: "执行选项" },
          h(
            "div",
            { className: "hs-checks" },
            h(
              "label",
              null,
              h("input", {
                type: "checkbox",
                checked: autoMerge,
                disabled: dirMode === "custom",
                onChange: function (event) {
                  setAutoMerge(event.target.checked);
                },
              }),
              "自动合并（过 gate 后）",
            ),
            h(
              "label",
              null,
              h("input", {
                type: "checkbox",
                checked: waitDeploy,
                onChange: function (event) {
                  setWaitDeploy(event.target.checked);
                },
              }),
              "等部署对齐",
            ),
            h(
              "label",
              null,
              h("input", {
                type: "checkbox",
                checked: autoCommit,
                disabled: dirMode !== "custom",
                onChange: function (event) {
                  setAutoCommit(event.target.checked);
                },
              }),
              "目录模式自动提交并推送",
            ),
          ),
        ),
        error ? h("div", { className: "hs-err" }, error) : null,
      );
    }

    // -- 共享报告编辑弹窗 -----------------------------------------------------
    /**
     * 手工编辑共享报告，或让模型从任务事实生成草稿。实测证据写在同一正文里。
     *
     * 刻意分成两步：
     *   1. 生成草稿（submit=false）：只回填到文本框，可改。
     *   2. 提交（submit=true）：写进交接仓，可选顺带重跑验收。
     *
     * 不能合成一步。证据提交后会进 Git 历史，而模型很容易把「测试通过」
     * 写成「已修复」——先把草稿摆给人读，是这一层唯一的意义。
     *
     * 模型下拉的 value 用 `provider/model`：同一个 model id 会挂在多个
     * provider 下（档位还可能不同），只写裸 id 就把「选了哪条路由」丢了。
     */
    function EvidenceModal(props) {
      var task = props.task || {};
      var report = currentSharedReport(task);
      // 自动摘要和来源未标记的报告只供阅读，不预填成可提交的业务证据。
      var currentBody = report && (report.source === "runner" || report.source === "submitted") ? report.body : "";
      var options = props.options || { models: [] };
      var models = options.models || [];
      var modelState = useState("");
      var model = modelState[0];
      var setModel = modelState[1];
      var effortState = useState("");
      var effort = effortState[0];
      var setEffort = effortState[1];
      var bodyState = useState(currentBody);
      var body = bodyState[0];
      var setBody = bodyState[1];
      var busyState = useState(false);
      var busy = busyState[0];
      var setBusy = busyState[1];
      var errorState = useState("");
      var error = errorState[0];
      var setError = errorState[1];
      var warnState = useState([]);
      var warnings = warnState[0];
      var setWarnings = warnState[1];
      var infoState = useState("");
      var info = infoState[0];
      var setInfo = infoState[1];
      // 问答采集：数据不在手上时，先让模型问「缺什么」，人逐条答。
      // 答完的 qa 会连问题和答案一起回灌，第二轮只问还没答的。
      var questionsState = useState([]);
      var questions = questionsState[0];
      var setQuestions = questionsState[1];
      var answersState = useState({});
      var answers = answersState[0];
      var setAnswers = answersState[1];
      var askedState = useState("");
      var asked = askedState[0];
      var setAsked = askedState[1];
      // 服务端只读探测结果：会话 cookie 在交接仓本地，由后端去 dev 取数，
      // 面板只显示。这样人不用开 DevTools 复制 JSON。
      var probeState = useState(null);
      var probe = probeState[0];
      var setProbe = probeState[1];
      // 会话填写：默认收起。不收起会让一个偶发操作占满整个弹窗。
      var sessionOpenState = useState(false);
      var sessionOpen = sessionOpenState[0];
      var setSessionOpen = sessionOpenState[1];
      var sessionTextState = useState("");
      var sessionText = sessionTextState[0];
      var setSessionText = sessionTextState[1];
      var sessionNoteState = useState("");
      var sessionNote = sessionNoteState[0];
      var setSessionNote = sessionNoteState[1];
      // 详细解析 + 给 AI 的修复指令：验证后展开，可复制
      var detailOpenState = useState(false);
      var detailOpen = detailOpenState[0];
      var setDetailOpen = detailOpenState[1];
      var copyNoteState = useState("");
      var copyNote = copyNoteState[0];
      var setCopyNote = copyNoteState[1];

      function keyOf(provider, id) {
        return (provider ? provider + "/" : "") + (id || "");
      }

      function split(raw) {
        var text = typeof raw === "string" ? raw : "";
        var cut = text.indexOf("/");
        if (cut < 0) return { provider: null, model: text };
        return { provider: text.slice(0, cut) || null, model: text.slice(cut + 1) };
      }

      /** 该模型自己声明的档位；目录里没有就返回空（不拿执行器全集冒充）。 */
      function effortsOf(provider, id) {
        for (var i = 0; i < models.length; i += 1) {
          if (models[i].id !== id) continue;
          if (provider && models[i].provider && models[i].provider !== provider) continue;
          return ((models[i].reasoning || {}).efforts || [])
            .map(function (item) {
              return item && item.id;
            })
            .filter(Boolean);
        }
        return [];
      }

      // 打开时带入面板当前选的模型/档位
      useEffect(
        function () {
          if (models.length === 0 || model) return;
          if (options.selected_model) {
            setModel(keyOf(options.selected_provider, options.selected_model));
          } else {
            setModel(keyOf(models[0].provider, models[0].id));
          }
          if (options.selected_effort) setEffort(options.selected_effort);
        },
        [models],
      );

      // 换模型后旧档位可能不被新模型接受，按新 (provider, model) 重算
      useEffect(
        function () {
          if (!effort || !model) return;
          var picked = split(model);
          var allowed = effortsOf(picked.provider, picked.model);
          if (allowed.length && allowed.indexOf(effort) < 0) setEffort(allowed[0]);
        },
        [model],
      );

      var pickedNow = split(model);
      var allowedEfforts = model ? effortsOf(pickedNow.provider, pickedNow.model) : [];

      function payloadFor(doSubmit, alsoDeliver) {
        var picked = split(model);
        return {
          task_id: task.id,
          attempt: task.attempt,
          // provider 与 model 必须成对：宿主侧缺一个就整轮拒掉
          provider: picked.provider || null,
          model: picked.model || null,
          effort: effort || null,
          submit: doSubmit === true,
          deliver_after: alsoDeliver === true,
        };
      }

      function fail(exc) {
        setError((exc && exc.message) || String(exc));
      }

      function generate() {
        if (!model) {
          setError("请先选择模型");
          return;
        }
        if (body.trim() && !window.confirm("用 AI 草稿替换编辑框中的内容？已提交的共享报告不会改变，直到你提交新正文。")) return;
        setBusy(true);
        setError("");
        setInfo("");
        apiPost("/api/evidence/generate", payloadFor(false, false))
          .then(function (result) {
            setWarnings(result.warnings || []);
            if (!result.ok) {
              setError(result.error || "生成结果不可提交");
              return;
            }
            setBody(result.body || "");
            setInfo(
              "已生成草稿（" +
                (result.length || 0) +
                " 字符，" +
                (result.provider || "") +
                "/" +
                (result.model || "") +
                (result.effort ? " · " + result.effort : "") +
                "）。请先通读再决定是否提交。",
            );
          })
          .catch(fail)
          .then(function () {
            setBusy(false);
          });
      }

      /** 把已答的问答收集成 [{question, answer}]，空答案不收。 */
      function answeredList() {
        var out = [];
        for (var i = 0; i < questions.length; i += 1) {
          var answer = (answers[i] || "").trim();
          if (!answer) continue;
          out.push({ question: questions[i].question, answer: answer });
        }
        return out;
      }

      /**
       * 问「还缺什么数据」。
       *
       * 和「生成草稿」是两条路：生成假设数据已在手上，提问假设数据不在手上。
       * 数据没拿到就生成，只会得到一份「未取得」的报告，被验收判待补证据。
       */
      function ask() {
        if (!model) {
          setError("请先选择模型");
          return;
        }
        setBusy(true);
        setError("");
        setInfo("");
        var picked = split(model);
        apiPost("/api/evidence/interview", {
          task_id: task.id,
          provider: picked.provider || null,
          model: picked.model || null,
          effort: effort || null,
          known: asked,
          qa: answeredList(),
        })
          .then(function (result) {
            setQuestions(result.questions || []);
            setAsked(result.answered || "");
            if (result.done) {
              setInfo("所需数据已齐备，可以点「生成草稿」了");
            } else {
              setInfo(
                (result.message || "") +
                  "（" +
                  (result.provider || "") +
                  "/" +
                  (result.model || "") +
                  "）",
              );
            }
          })
          .catch(fail)
          .then(function () {
            setBusy(false);
          });
      }

      /** 把问答记录并进提示词并要求重新出题：已答的不会再问一遍。 */
      function regenerate() {
        setQuestions([]);
        setAnswers({});
        ask();
      }

      /**
       * 自动取数：让服务端用本地会话 cookie 去 dev 跑只读探测。
       *
       * 这是「人肉复制 JSON」的替代品。会话本来就在交接仓里，没道理让人去浏览器
       * 里找请求再贴回来——那一步既费事，又常把整串 Set-Cookie 当成请求头贴错。
       */
      function runProbe() {
        setBusy(true);
        setError("");
        setInfo("");
        apiPost("/api/evidence/probe", { task_id: task.id, payment_id: 86 })
          .then(function (result) {
            setProbe(result);
            if (result.auth_failed) {
              setError(
                (result.error || "会话无效或已过期") +
                  " 请重新登录 dev，把新的会话写到 .handoff-run/secrets/saas-test-session。",
              );
              return;
            }
            var passed = 0;
            var failed = [];
            var checks = result.checks || {};
            Object.keys(checks).forEach(function (key) {
              if (checks[key] === "pass") passed += 1;
              else failed.push(key);
            });
            setInfo(
              "已取到 dev 真实数据（" +
                (result.version && result.version.sha
                  ? result.version.sha.slice(0, 7)
                  : "?") +
                "）：" +
                passed +
                " 项符合" +
                (failed.length ? "，" + failed.length + " 项不符合/未取得：" + failed.join("、") : "，全部符合"),
            );
            // 取到的真实观测直接并进回答区，省得人再手工整理一遍
            var lines = [];
            var d = (result.detail || {}).data || {};
            if (d && Object.keys(d).length) {
              lines.push(
                "detail: " + JSON.stringify({
                  status: d.status,
                  coverage: d.coverage,
                  allowedActions: d.allowedActions,
                  bankReceipts: d.bankReceipts,
                }),
              );
            }
            var lists = result.lists || {};
            ["pending", "paid"].forEach(function (name) {
              var node = lists[name] || {};
              lines.push(
                name + " 列表: http=" + node.http + " count=" + (node.count == null ? "?" : node.count),
              );
            });
            if (lines.length) setAsked((asked ? asked + "\n\n" : "") + lines.join("\n"));
          })
          .catch(fail)
          .then(function () {
            setBusy(false);
          });
      }

      /**
       * 保存用户贴进来的会话 cookie。
       *
       * 刻意做一次「保存后立刻探测」：贴错格式（比如把整串 Set-Cookie 当请求头）
       * 和会话真过期，报错都是 401，光看保存成功分不出来。这里顺手跑一次，
       * 当场告诉他是哪一种。
       */
      function saveSession() {
        var text = (sessionText || "").trim();
        if (!text) {
          setSessionNote("还没有贴内容");
          return;
        }
        setBusy(true);
        setSessionNote("");
        setError("");
        apiPost("/api/evidence/session", { cookie: text })
          .then(function (result) {
            if (!result.ok) {
              setSessionNote("保存失败：" + (result.error || "内容为空"));
              return;
            }
            setSessionNote(
              "已保存（" + result.name + "，" + result.length + " 字符）。正在验证…",
            );
            // 保存后立刻验一次，省得人以为存好就完事
            return apiPost("/api/evidence/probe", { task_id: task.id, payment_id: 86 }).then(
              function (probed) {
                setProbe(probed);
                if (probed.auth_failed) {
                  setSessionNote(
                    "已保存，但会话无效（" + (probed.error || "401") + "）。请确认复制的是最新值。",
                  );
                } else {
                  setSessionNote("已保存并验证通过，可以点「生成草稿」了");
                  setSessionText("");
                }
              },
            );
          })
          .catch(function (exc) {
            setSessionNote("保存失败：" + ((exc && exc.message) || String(exc)));
          })
          .then(function () {
            setBusy(false);
          });
      }

      /** 复制到剪贴板；失败时把文本选中让人手动复制，不要静默失败。 */
      function copyText(text, label) {
        if (!text) {
          setCopyNote("没有可复制的内容");
          return;
        }
        function fallback() {
          setCopyNote("自动复制被拒，请手动全选文本框内容复制");
        }
        try {
          if (navigator.clipboard && navigator.clipboard.writeText) {
            navigator.clipboard.writeText(text).then(
              function () {
                setCopyNote("已复制" + (label ? "：" + label : ""));
              },
              fallback,
            );
            return;
          }
        } catch (exc) {
          fallback();
          return;
        }
        fallback();
      }

      function submit(alsoDeliver) {
        if (!body.trim()) {
          setError("请先填写共享报告正文");
          return;
        }
        setBusy(true);
        setError("");
        setInfo("");
        var payload = payloadFor(true, alsoDeliver);
        // 提交的是文本框里的最终文本：人可能已经改过，
        // 让后端重新生成会把那些修改冲掉。
        payload.body = body;
        apiPost("/api/evidence/generate", payload)
          .then(function (result) {
            setWarnings(result.warnings || []);
            if (result.submitted !== true) {
              setError(result.error || "共享报告未提交，请核对正文后重试");
              return;
            }
            setInfo(
              "已提交第 " +
                result.attempt +
                " 轮共享报告；revision " +
                ((result.submit && result.submit.revision) || "?") +
                (alsoDeliver && !result.deliver_error ? "。验收已启动，请查看验收结果。" : "。请重跑验收以核对报告。"),
            );
            if (result.deliver_error) setError("未能启动验收：" + result.deliver_error);
            props.onDone(result);
          })
          .catch(fail)
          .then(function () {
            setBusy(false);
          });
      }

      return h(
        Modal,
        {
          title: "编辑共享报告",
          wide: true,
          onClose: props.onClose,
          footer: [
            h("button", { key: "c", type: "button", className: "hs-btn", onClick: props.onClose }, "关闭"),
            h(
              "button",
              {
                key: "p",
                type: "button",
                className: "hs-btn",
                disabled: busy,
                title:
                  "用交接仓里的会话 cookie，服务端直接去 dev 跑只读探测（version / detail / pending / paid）。不用开 DevTools 复制 JSON。",
                onClick: runProbe,
              },
              probe ? "重新取数" : "自动取数",
            ),
            h(
              "button",
              {
                key: "k",
                type: "button",
                className: "hs-btn",
                disabled: busy,
                title: "填 dev 的会话 cookie。保存后会立刻验证它是否有效。",
                onClick: function () {
                  setSessionOpen(!sessionOpen);
                },
              },
              sessionOpen ? "收起填会话" : "填会话",
            ),
            h(
              "button",
              {
                key: "a",
                type: "button",
                className: "hs-btn",
                disabled: busy,
                title:
                  "数据还没拿到时先点这个：模型只出问题清单，不写证据。按清单去取数据再回来生成。",
                onClick: ask,
              },
              questions.length ? "继续问" : "需要什么数据？",
            ),
            h(
              "button",
              { key: "g", type: "button", className: "hs-btn", disabled: busy, onClick: generate },
              busy ? "生成中…" : "生成草稿",
            ),
            h(
              "button",
              {
                key: "s",
                type: "button",
                className: "hs-btn",
                disabled: busy || !body.trim(),
                onClick: function () {
                  submit(false);
                },
              },
              "提交共享报告",
            ),
            h(
              "button",
              {
                key: "d",
                type: "button",
                className: "hs-btn primary",
                disabled: busy || !body.trim(),
                onClick: function () {
                  submit(true);
                },
              },
              "提交并重跑验收",
            ),
          ],
        },
        h(
          Field,
          {
            label: "模型",
            hint: models.length
              ? "来自 DSH 当前可路由的模型。选模型后档位换成该模型自己声明的那组。"
              : "目录里没有模型，可手输 provider/model。",
          },
          h(
            "div",
            { className: "hs-row" },
            models.length
              ? h(
                  "select",
                  {
                    className: "hs-select",
                    style: { flex: "1 1 auto" },
                    value: model,
                    onChange: function (event) {
                      setModel(event.target.value);
                    },
                  },
                  h("option", { value: "" }, "请选择模型"),
                  models.map(function (item) {
                    var key = keyOf(item.provider, item.id);
                    var label = item.name || item.id;
                    if (item.provider_name) label += " · " + item.provider_name;
                    return h("option", { key: key, value: key }, label);
                  }),
                )
              : h("input", {
                  className: "hs-input",
                  style: { flex: "1 1 auto" },
                  placeholder: "provider/model",
                  value: model,
                  onChange: function (event) {
                    setModel(event.target.value);
                  },
                }),
            h(
              "select",
              {
                className: "hs-select",
                style: { width: 170 },
                value: effort,
                onChange: function (event) {
                  setEffort(event.target.value);
                },
              },
              h("option", { value: "" }, "默认思考"),
              allowedEfforts.map(function (id) {
                return h("option", { key: id, value: id }, id);
              }),
            ),
          ),
        ),
        sessionOpen
          ? h(
              Field,
              {
                label: "填 dev 会话 cookie",
                hint: "把 dropspot_saas_session 的值贴进来就行。裸值、name=value、整串 Set-Cookie 都能识别；属性部分会自动剥掉。",
              },
              h(
                "div",
                { className: "hs-session" },
                h("textarea", {
                  className: "hs-input",
                  style: { minHeight: 72, fontFamily: "monospace" },
                  placeholder: "粘贴 dropspot_saas_session 的值（64 个字符），或整行 name=value",
                  value: sessionText,
                  onChange: function (event) {
                    setSessionText(event.target.value);
                  },
                }),
                h(
                  "div",
                  { className: "hs-hint" },
                  "怎么拿：登录 dev → F12 → Application → Cookies → api.dropspot.lunaxtech.dev → 复制 dropspot_saas_session 的 Value。",
                ),
                h(
                  "div",
                  { className: "hs-row", style: { marginTop: 8 } },
                  h(
                    "button",
                    {
                      type: "button",
                      className: "hs-btn primary",
                      disabled: busy,
                      onClick: saveSession,
                    },
                    busy ? "验证中…" : "保存并验证",
                  ),
                ),
                sessionNote ? h("div", { className: "hs-hint" }, sessionNote) : null,
                h(
                  "div",
                  { className: "hs-hint" },
                  "保存位置：.handoff-run/secrets/saas-test-session。值不会写进证据正文。",
                ),
              ),
            )
          : null,
        probe
          ? h(
              Field,
              {
                label: "dev 只读探测结果",
                hint: "服务端用本地会话直接取的。pass=符合期望，fail=与期望不符，missing=没取到（不等于不符）。",
              },
              h(
                "div",
                { className: "hs-probe" },
                h(
                  "div",
                  { className: "hs-hint" },
                  "版本：" +
                    ((probe.version && probe.version.sha) || "?") +
                    "（HTTP " +
                    ((probe.version && probe.version.http) || "?") +
                    "）",
                ),
                probe.auth_failed
                  ? h("div", { className: "hs-err" }, "会话无效：" + (probe.error || "401"))
                  : null,
                Object.keys(probe.checks || {}).map(function (key) {
                  var state = probe.checks[key];
                  return h(
                    "div",
                    { key: key, className: "hs-probe-row" },
                    h(
                      "span",
                      {
                        className:
                          "hs-probe-dot " +
                          (state === "pass" ? "ok" : state === "fail" ? "bad" : "unk"),
                      },
                      state === "pass" ? "✓" : state === "fail" ? "✗" : "?",
                    ),
                    h("span", null, key + "：" + state),
                  );
                }),
                h(
                  "div",
                  { className: "hs-row", style: { marginTop: 8 } },
                  h(
                    "button",
                    {
                      type: "button",
                      className: "hs-btn sm",
                      onClick: function () {
                        setDetailOpen(!detailOpen);
                      },
                    },
                    detailOpen ? "收起详细解析" : "查看详细解析",
                  ),
                  probe.repair_prompt
                    ? h(
                        "button",
                        {
                          type: "button",
                          className: "hs-btn sm primary",
                          onClick: function () {
                            copyText(probe.repair_prompt, "给 AI 的修复指令");
                          },
                        },
                        "复制修复指令",
                      )
                    : null,
                ),
                copyNote ? h("div", { className: "hs-hint" }, copyNote) : null,
                detailOpen
                  ? h(
                      "div",
                      { className: "hs-findings" },
                      (probe.findings || []).map(function (item) {
                        return h(
                          "div",
                          { key: item.key, className: "hs-finding" },
                          h(
                            "div",
                            { className: "hs-finding-head" },
                            h(
                              "span",
                              {
                                className:
                                  "hs-probe-dot " +
                                  (item.state === "pass" ? "ok" : item.state === "fail" ? "bad" : "unk"),
                              },
                              item.state === "pass" ? "✓" : item.state === "fail" ? "✗" : "?",
                            ),
                            h("strong", null, item.title),
                          ),
                          h("div", { className: "hs-hint" }, "期望：" + item.expected),
                          item.actual !== null && item.actual !== undefined
                            ? h(
                                "div",
                                { className: "hs-hint" },
                                "实际：" +
                                  (typeof item.actual === "string"
                                    ? item.actual
                                    : JSON.stringify(item.actual)),
                              )
                            : null,
                          item.state !== "pass" && item.consequence
                            ? h("div", { className: "hs-hint" }, "影响：" + item.consequence)
                            : null,
                        );
                      }),
                      probe.repair_prompt
                        ? h(
                            "div",
                            { style: { marginTop: 10 } },
                            h("div", { className: "hs-hint" }, "给 AI 的修复指令（可直接复制）："),
                            h("textarea", {
                              className: "hs-input",
                              readOnly: true,
                              style: { minHeight: 220, fontFamily: "monospace" },
                              value: probe.repair_prompt,
                            }),
                          )
                        : null,
                    )
                  : null,
              ),
            )
          : null,
        questions.length
          ? h(
              Field,
              {
                label: "还缺这些数据（模型提问）",
                hint: "按「怎么取」去拿数据，填在下面。填完点「继续问」，已答的不会再问一遍；齐了再生成草稿。",
              },
              h(
                "div",
                { className: "hs-qa" },
                questions.map(function (item, index) {
                  return h(
                    "div",
                    { key: index, className: "hs-qa-item" },
                    h("div", { className: "hs-qa-q" }, index + 1 + ". " + (item.question || "")),
                    item.why ? h("div", { className: "hs-hint" }, "为什么需要：" + item.why) : null,
                    item.how ? h("div", { className: "hs-hint" }, "怎么取：" + item.how) : null,
                    h("textarea", {
                      className: "hs-input",
                      style: { minHeight: 72, fontFamily: "monospace" },
                      placeholder: "把取到的响应/结果原样贴这里（不要贴 cookie / token）",
                      value: answers[index] || "",
                      onChange: function (event) {
                        var next = Object.assign({}, answers);
                        next[index] = event.target.value;
                        setAnswers(next);
                      },
                    }),
                  );
                }),
              ),
              h(
                "div",
                { className: "hs-row", style: { marginTop: 8 } },
                h(
                  "button",
                  { type: "button", className: "hs-btn", disabled: busy, onClick: regenerate },
                  "继续问（按已答内容）",
                ),
              ),
            )
          : null,
        h(
          Field,
          {
            label: "共享报告正文（可编辑）",
            hint: "把业务实测写在同一份报告里。生成后请通读，核对事实并脱敏；提交将更新本轮共享报告，写入 Git 历史并向验收方展示。",
          },
          h("textarea", {
            className: "hs-input",
            style: { minHeight: 320, fontFamily: "monospace" },
            value: body,
            disabled: busy,
            placeholder: "填写实测场景、执行者、环境与版本、预期、实际结果和未覆盖项；也可以先生成草稿。",
            onChange: function (event) {
              setBody(event.target.value);
            },
          }),
        ),
        warnings.length
          ? h(
              "div",
              { className: "hs-hint" },
              warnings.map(function (item, index) {
                return h("div", { key: index }, "⚠ " + item);
              }),
            )
          : null,
        info ? h("div", { className: "hs-hint" }, info) : null,
        error ? h("div", { className: "hs-err" }, error) : null,
      );
    }

    // -- 新建任务弹窗 --------------------------------------------------------
    function NewTaskModal(props) {
      var options = props.options || {};
      var projects = useMemo(
        function () {
          return (options.projects || []).filter(function (item) {
            return item.role === "backend";
          });
        },
        [options],
      );
      var titleState = useState("");
      var title = titleState[0];
      var setTitle = titleState[1];
      var repoState = useState(projects[0] ? projects[0].id : "");
      var repo = repoState[0];
      var setRepo = repoState[1];
      var requirementState = useState("");
      var requirement = requirementState[0];
      var setRequirement = requirementState[1];
      var envState = useState((options.environments || [])[0] || "dev");
      var environment = envState[0];
      var setEnvironment = envState[1];
      var outState = useState("");
      var outOfScope = outState[0];
      var setOutOfScope = outState[1];
      var evidenceState = useState(false);
      var requireBusinessEvidence = evidenceState[0];
      var setRequireBusinessEvidence = evidenceState[1];
      var busyState = useState(false);
      var busy = busyState[0];
      var setBusy = busyState[1];
      var errorState = useState("");
      var error = errorState[0];
      var setError = errorState[1];

      function submit() {
        setBusy(true);
        setError("");
        apiPost("/api/tasks/create", {
          title: title,
          requirement: requirement,
          repo: repo,
          environment: environment,
          out_of_scope: outOfScope,
          require_business_evidence: requireBusinessEvidence,
        })
          .then(function (body) {
            props.onDone(body);
          })
          .catch(function (exc) {
            setError(exc.message || String(exc));
          })
          .then(function () {
            setBusy(false);
          });
      }

      return h(
        Modal,
        {
          title: "新建任务",
          onClose: props.onClose,
          footer: [
            h("button", { key: "c", type: "button", className: "hs-btn", onClick: props.onClose }, "取消"),
            h(
              "button",
              {
                key: "g",
                type: "button",
                className: "hs-btn primary",
                disabled: busy || !title.trim() || !requirement.trim() || !repo,
                onClick: submit,
              },
              busy ? "创建中…" : "创建",
            ),
          ],
        },
        h(
          Field,
          { label: "标题（一句话，二十字以内）" },
          h("input", {
            className: "hs-input",
            value: title,
            maxLength: 200,
            onChange: function (event) {
              setTitle(event.target.value);
            },
          }),
        ),
        h(
          Field,
          { label: "目标项目" },
          projects.length
            ? h(
                "select",
                {
                  className: "hs-select",
                  value: repo,
                  onChange: function (event) {
                    setRepo(event.target.value);
                  },
                },
                projects.map(function (item) {
                  return h("option", { key: item.id, value: item.id }, item.id);
                }),
              )
            : h("div", { className: "hs-err" }, "没有已登记的 backend 项目"),
        ),
        h(
          Field,
          {
            label: "需求（字段级：接口、方法、请求、响应、边界）",
            hint: "写清楚到后端能照着做。不要写「以某文档为准」。",
          },
          h("textarea", {
            className: "hs-textarea",
            rows: 7,
            value: requirement,
            onChange: function (event) {
              setRequirement(event.target.value);
            },
          }),
        ),
        h(
          Field,
          { label: "验收环境" },
          h(
            "select",
            {
              className: "hs-select",
              value: environment,
              onChange: function (event) {
                setEnvironment(event.target.value);
              },
            },
            (options.environments || []).map(function (name) {
              return h("option", { key: name, value: name }, name);
            }),
          ),
        ),
        h(
          Field,
          { label: "共享报告", hint: "勾选后，即使自动检查通过，本轮共享报告也必须包含脱敏的业务实测证据。" },
          h(
            "div",
            { className: "hs-checks" },
            h(
              "label",
              null,
              h("input", {
                type: "checkbox",
                name: "require_business_evidence",
                checked: requireBusinessEvidence,
                onChange: function (event) {
                  setRequireBusinessEvidence(event.target.checked);
                },
              }),
              "必须提供业务实测证据",
            ),
          ),
        ),
        h(
          Field,
          { label: "不在范围内（换行或逗号分隔）", hint: "明确不做的事，防止顺手改别的。" },
          h("textarea", {
            className: "hs-textarea",
            rows: 3,
            value: outOfScope,
            onChange: function (event) {
              setOutOfScope(event.target.value);
            },
          }),
        ),
        error ? h("div", { className: "hs-err" }, error) : null,
      );
    }

    // -- 自动模式配置弹窗 ----------------------------------------------------
    function AutoConfigModal(props) {
      var options = props.options || {};
      var auto = props.auto || {};
      var executorState = useState(auto.executor || "dsh");
      var executor = executorState[0];
      var setExecutor = executorState[1];
      var strategyState = useState(auto.session_strategy || "new");
      var strategy = strategyState[0];
      var setStrategy = strategyState[1];
      var workDirState = useState(auto.work_dir || "");
      var workDir = workDirState[0];
      var setWorkDir = workDirState[1];
      // 隔离模式不是独立字段：work_dir 有值就是「指定目录」，没有就是「隔离 worktree」。
      // 初始值由已保存的配置反推，用户改了再翻译回 work_dir。
      var isolationState = useState(auto.work_dir ? "custom" : "worktree");
      var isolation = isolationState[0];
      var setIsolation = isolationState[1];
      var modelState = useState(auto.model || "");
      var model = modelState[0];
      var setModel = modelState[1];
      // 模型挂在哪条 provider 路由也要一起记住：deepseek-v4.1-flash 同时在
      // trae 和 workbuddy 下（档位还不同），只存裸 model id 的话，自动派单
      // 只能按目录顺序猜一条路由——猜中的永远是第一条，这正是「配置里选的
      // workbuddy，跑起来总是 trae」的根因。
      var providerState = useState(auto.provider || "");
      var provider = providerState[0];
      var setProvider = providerState[1];
      var effortState = useState(auto.effort || "");
      var effort = effortState[0];
      var setEffort = effortState[1];
      // 访问权限隔离：已保存的档位，空 = 跟随部署默认
      var sandboxState = useState(auto.sandbox || "");
      var sandbox = sandboxState[0];
      var setSandbox = sandboxState[1];
      // 后备模型链：主模型额度用尽时按顺序往下试。存在 auto.fallback_models。
      // 每条只认 {provider, model, effort}，多出来的字段提交时会被丢掉。
      var fallbacksState = useState(function () {
        var saved = Array.isArray(auto.fallback_models) ? auto.fallback_models : [];
        return saved
          .filter(function (item) {
            return item && typeof item.model === "string" && item.model.trim();
          })
          .map(function (item) {
            return {
              provider: item.provider || null,
              model: String(item.model).trim(),
              effort: item.effort || null,
            };
          });
      });
      var fallbacks = fallbacksState[0];
      var setFallbacks = fallbacksState[1];
      // 候选链的就地提示（「重复了」「都在列表里了」）。放在选择器下面而不是
      // 弹窗底部的统一报错里，否则看不出是哪一行触发的。
      var fbNoteState = useState("");
      var fbNote = fbNoteState[0];
      var setFbNote = fbNoteState[1];

      var current = useMemo(
        function () {
          var list = options.executors || [];
          for (var i = 0; i < list.length; i += 1) {
            if (list[i].id === executor) return list[i];
          }
          return list[0] || { models: [], efforts: [] };
        },
        [options, executor],
      );

      // 面板的 options 是启动时拉的；如果这会儿还没到（比如刚打开面板就点了配置），
      // 自己补拉一次，否则模型下拉会是空的、让人以为「没有模型可选」。
      var fetchedState = useState(null);
      var fetched = fetchedState[0];
      var setFetched = fetchedState[1];
      useEffect(
        function () {
          if ((options.executors || []).length) return;
          var alive = true;
          apiPost("/api/studio/options", {})
            .then(function (body) {
              if (alive) setFetched(body || null);
            })
            .catch(function () {});
          return function () {
            alive = false;
          };
        },
        [options],
      );

      var view = (options.executors || []).length ? options : fetched || options;
      var currentView = useMemo(
        function () {
          var list = view.executors || [];
          for (var i = 0; i < list.length; i += 1) {
            if (list[i].id === executor) return list[i];
          }
          return list[0] || { models: [], efforts: [] };
        },
        [view, executor],
      );

      // 换执行器 → 换模型候选；旧选择不属于新执行器就退回「跟随配置」，
      // 否则会把 codex 的模型名发给 dsh，或者反过来。
      //
      // 关键：目录还没到（首次打开、刚启动面板）时 models 是空的，这时绝不能
      // 把已保存的 model 清掉——那正是「自动配置保存了模型，再进去变成跟随配置」
      // 的根因。目录为空时保留选择，等目录到了再校验；只有目录**确实有内容**、
      // 且里面找不到这个模型时，才说明它不属于当前执行器/已下架，才清掉。
      // 校验必须连 provider 一起对上：同名模型在多条路由下都可能存在。
      useEffect(
        function () {
          var models = currentView.models || [];
          if (!models.length) return; // 目录未就绪：保留已保存的选择
          var known = false;
          for (var i = 0; i < models.length; i += 1) {
            if (models[i].id !== model) continue;
            // 带 provider 就要求一起对上，别把同名但另一条路由的行当成已选
            if (provider && models[i].provider && models[i].provider !== provider) continue;
            known = true;
          }
          if (model && !known) {
            setModel("");
            setProvider("");
          } else if (!model && provider) {
            // 「跟随配置」时 provider 没有意义：留着它，下次选模型时下拉会
            // 停在一条没有 model 的空路由上，看起来像没选中任何东西。
            setProvider("");
          }
        },
        [executor, currentView.models, model, provider],
      );

      // 档位必须跟着**模型**重新校验：不同模型的档位集合不同（v4.1-flash 是
      // low/high/xhigh，gpt-6.1 是 low/medium/high/xhigh/max/ultra）。
      // 只在换执行器时校验是不够的——换了模型仍会留着上一个模型的档位，
      // 提交后被宿主拒掉（"模型 X 不支持思考程度 Y"）。
      // 校验按 (provider, model) 取档位：同名模型在 trae 是 xhigh、在 workbuddy
      // 是 max，只按 id 取第一条会把另一条路由的档位当成这里的。
      useEffect(
        function () {
          if (!effort || !model) return;
          // 目录里查不到就别动:拿不到元数据不等于「它不支持」
          if (!modelRow(currentView, provider || null, model)) return;
          var allowed = effortsFor(currentView, provider || null, model);
          // 空集合也算「不支持」:留着上一个模型的档位,派单时会被宿主整轮拒掉
          if (allowed.indexOf(effort) < 0) setEffort("");
        },
        [model, provider],
      );
      var autoMergeState = useState(auto.auto_merge !== false);
      var autoMerge = autoMergeState[0];
      var setAutoMerge = autoMergeState[1];
      var waitDeployState = useState(auto.wait_deployment !== false);
      var waitDeploy = waitDeployState[0];
      var setWaitDeploy = waitDeployState[1];
      var autoCommitState = useState(Boolean(auto.auto_commit));
      var autoCommit = autoCommitState[0];
      var setAutoCommit = autoCommitState[1];
      // 并行任务数：只在隔离 worktree 模式下真的生效（引擎那边会夹回 1）。
      // 这里如实显示「指定目录模式只能串行」，而不是让人配了 3 却看着一直单跑。
      var parallelState = useState(
        Number(auto.max_parallel) >= 1 ? Math.floor(Number(auto.max_parallel)) : 1,
      );
      var parallel = parallelState[0];
      var setParallel = parallelState[1];
      var busyState = useState(false);
      var busy = busyState[0];
      var setBusy = busyState[1];
      var errorState = useState("");
      var error = errorState[0];
      var setError = errorState[1];

      function submit() {
        setBusy(true);
        setError("");
        // 隔离模式翻译回引擎认识的 work_dir：只有「指定目录」才带路径。
        // 选了指定目录却留空，等于没选——直接拦下来，别让它悄悄跑成隔离 worktree。
        if (isolation === "custom" && !workDir.trim()) {
          setBusy(false);
          setError("隔离模式选了「指定目录」，请填一个目录路径；想要隔离 worktree 就把模式切回去。");
          return;
        }
        apiPost("/api/mode", {
          mode: props.mode,
          auto: {
            executor: executor,
            session_strategy: strategy,
            model: model || null,
            // provider 与 model 成对存：同名多路由时，自动派单靠它精确定位这条
            // 路由，不再按目录顺序猜（猜的结果永远是第一条，比如 trae）。
            provider: model ? provider || null : null,
            effort: effort || null,
            // 访问权限隔离只对 dsh 生效（codex 用 codex_sandbox）
            sandbox: executor === "dsh" ? sandbox || null : null,
            work_dir: isolation === "custom" ? workDir.trim() : null,
            auto_merge: autoMerge,
            wait_deployment: waitDeploy,
            auto_commit: autoCommit,
            // 并行只在隔离 worktree 下生效：指定目录模式所有任务写同一个目录，
            // 引擎会夹回 1。这里照实提交人填的值，由引擎决定并回报实际值。
            max_parallel: isolation === "custom" ? 1 : Math.max(1, Math.floor(Number(parallel) || 1)),
            // 后备模型链只在 dsh 下有实际意义（codex/zcode 的模型来自各自
            // 配置文件，换模型不由这个面板管）。非 dsh 提交空表，免得让人以为
            // 一条 dsh 的候选链对 codex 也生效。
            fallback_models: executor === "dsh" ? fallbacks : [],
          },
        })
          .then(function () {
            props.onDone();
          })
          .catch(function (exc) {
            setError(exc.message || String(exc));
          })
          .then(function () {
            setBusy(false);
          });
      }

      return h(
        Modal,
        {
          title: "全自动模式配置",
          wide: true,
          onClose: props.onClose,
          footer: [
            h("button", { key: "c", type: "button", className: "hs-btn", onClick: props.onClose }, "取消"),
            h(
              "button",
              { key: "g", type: "button", className: "hs-btn primary", disabled: busy, onClick: submit },
              busy ? "保存中…" : "保存并应用",
            ),
          ],
        },
        h(
          "div",
          { className: "hs-hint", style: { marginBottom: 12 } },
          isolation === "custom"
            ? "全自动模式会自动认领 open 的任务；指定目录模式必须串行——同一时刻只跑一单。"
            : "全自动模式会自动认领 open 的任务；隔离 worktree 下可以并行，每个任务各自一份目录与分支。",
        ),
        h(
          "div",
          { className: "hs-cols2" },
          h(
            Field,
            { label: "执行器" },
            h(
              "select",
              {
                className: "hs-select",
                value: executor,
                onChange: function (event) {
                  setExecutor(event.target.value);
                },
              },
              (view.executors || []).map(function (item) {
                return h("option", { key: item.id, value: item.id }, item.label + "（" + item.id + "）");
              }),
            ),
          ),
          h(
            Field,
            { label: "会话策略" },
            h(
              "select",
              {
                className: "hs-select",
                value: strategy,
                onChange: function (event) {
                  setStrategy(event.target.value);
                },
              },
              h("option", { value: "new" }, "每次新会话"),
              h("option", { value: "continue" }, "接续该任务上次的会话"),
            ),
          ),
        ),
        h(IsolationPicker, {
          mode: isolation,
          setMode: setIsolation,
          path: workDir,
          setPath: setWorkDir,
          workDirs: (view && view.work_dirs) || [],
          strategy: strategy,
        }),
        // 并行任务数。只在隔离 worktree 下有效：指定目录模式所有任务写同一个目录，
        // 引擎会夹回 1，这里就如实禁用并说明原因，而不是让人配了 3 却一直是单跑。
        h(
          Field,
          {
            label: "并行任务数",
            hint:
              isolation === "custom"
                ? "指定目录模式只能串行：多个 agent 写同一个目录会互相提交对方的改动。"
                : "每个任务一份隔离 worktree + 一条分支，互不干扰。会上浮本机资源与模型额度占用。",
          },
          h(
            "select",
            {
              className: "hs-select",
              value: isolation === "custom" ? 1 : parallel,
              disabled: isolation === "custom",
              onChange: function (event) {
                setParallel(Number(event.target.value) || 1);
              },
            },
            [1, 2, 3, 4, 5, 6, 7, 8].map(function (count) {
              return h("option", { key: count, value: count }, count + " 单并行");
            }),
          ),
        ),
        // 访问权限隔离：只对 dsh 有意义（codex 有自己那套 --sandbox 横幅）。
        executor === "dsh"
          ? h(SandboxPicker, {
              value: sandbox,
              setValue: setSandbox,
              modes: view && view.sandbox_modes,
            })
          : null,
        h(
          "div",
          { className: "hs-cols2" },
          h(
            Field,
            {
              label: "模型",
              hint:
                executor === "dsh"
                  ? "来自 DSH 当前可路由的模型；同名模型按 provider 分行。留空 = 跟随配置。"
                  : "留空 = 跟随该执行器的配置。",
            },
            (currentView.models || []).length
              ? h(
                  "select",
                  {
                    className: "hs-select",
                    // value 必须用 `provider/model`：同名模型挂在多条路由下时，
                    // 裸 id 会让两个 option 的 value 一模一样，受控 select 会把
                    // 选中项解析回第一条——「点了 workbuddy 的 deepseek，选中
                    // 却跳回 trae」正是这条。执行弹窗早已这么修，这里补齐。
                    value: (provider ? provider + "/" : "") + model,
                    onChange: function (event) {
                      var raw = event.target.value;
                      var cut = raw.indexOf("/");
                      var nextProvider = cut < 0 ? "" : raw.slice(0, cut);
                      var nextModel = cut < 0 ? raw : raw.slice(cut + 1);
                      setProvider(nextProvider);
                      setModel(nextModel);
                      // dsh 的档位是「每个模型声明一组」，换模型要重新拉一次候选。
                      if (executor === "dsh") {
                        apiPost("/api/studio/options", {
                          model: nextModel,
                          provider: nextProvider || null,
                        }).catch(function () {});
                      }
                    },
                  },
                  h("option", { value: "" }, "跟随配置"),
                  (currentView.models || []).map(function (item) {
                    // 同一个 model id 可能出现在多个 provider 下，且档位不同。
                    // key 与 value 都用 provider/id，标签也带上 provider——
                    // 否则两行长得一样，选不出差别，也分不清选的是哪条。
                    var key = (item.provider ? item.provider + "/" : "") + item.id;
                    var label = item.name || item.id;
                    if (item.provider_name) label += " · " + item.provider_name;
                    return h("option", { key: key, value: key }, label);
                  }),
                )
              : h("input", {
                  className: "hs-input",
                  placeholder: "留空 = 跟随配置",
                  value: model,
                  onChange: function (event) {
                    setModel(event.target.value);
                  },
                }),
          ),
          h(
            Field,
            {
              label: "思考档位",
              hint: model
                ? (effortsFor(currentView, provider || null, model).length
                    ? "只列 " + (provider ? provider + "/" : "") + model + " 自己声明的档位；留空 = 用模型默认。"
                    : "该模型没有声明思考档位（或它不支持），留空即用默认。")
                : "先选模型再看档位；留空 = 用模型默认。",
            },
            (function () {
              // 档位候选严格来自当前选中的模型；没选模型就没得选，
              // 不再拿执行器的全集冒充（那正是「选 A 模型却能选 B 的档位」的根因）。
              // 同名模型按 (provider, model) 取档位，别拿另一条路由的那组。
              var allowed = model
                ? effortsFor(currentView, provider || null, model)
                : (currentView.efforts || []);
              return allowed.length
                ? h(
                    "select",
                    {
                      className: "hs-select",
                      value: effort,
                      onChange: function (event) {
                        setEffort(event.target.value);
                      },
                    },
                    h("option", { value: "" }, "默认思考"),
                    allowed.map(function (id) {
                      return h("option", { key: id, value: id }, id);
                    }),
                  )
                : h("input", {
                    className: "hs-input",
                    // 模型不接受思考档位:留成可编辑的输入框等于让人白填一个会被
                    // 宿主整轮拒掉的值。禁用显示,提交时档位是 null(用模型默认)。
                    placeholder: "该模型不支持思考档位",
                    value: "",
                    disabled: true,
                  });
            })(),
          ),
        ),
        // 后备模型链：只在 dsh 下出现。codex/zcode 的模型来自各自的配置文件，
        // 换模型不是这个面板的事——把控件藏起来比放一个不生效的下拉诚实。
        executor === "dsh"
          ? h(
              "div",
              null,
              h(FallbackPicker, {
                items: fallbacks,
                models: currentView.models || [],
                setItems: setFallbacks,
                // 「加不进去 / 重复了」这类拒绝要就地说明：写在弹窗最底部会被
                // 当成一个莫名其妙的报错。
                onBlocked: function (reason) {
                  setFbNote(reason);
                },
              }),
              fbNote ? h("div", { className: "hs-hint" }, fbNote) : null,
            )
          : null,
        h(
          Field,
          { label: "执行选项" },
          h(
            "div",
            { className: "hs-checks" },
            h(
              "label",
              null,
              h("input", {
                type: "checkbox",
                checked: autoMerge,
                onChange: function (event) {
                  setAutoMerge(event.target.checked);
                },
              }),
              "自动合并",
            ),
            h(
              "label",
              null,
              h("input", {
                type: "checkbox",
                checked: waitDeploy,
                onChange: function (event) {
                  setWaitDeploy(event.target.checked);
                },
              }),
              "等部署",
            ),
            h(
              "label",
              null,
              h("input", {
                type: "checkbox",
                checked: autoCommit,
                onChange: function (event) {
                  setAutoCommit(event.target.checked);
                },
              }),
              "目录模式自动提交",
            ),
          ),
        ),
        error ? h("div", { className: "hs-err" }, error) : null,
      );
    }

    // -- 会话选择弹窗 --------------------------------------------------------
    function SessionModal(props) {
      var searchState = useState("");
      var search = searchState[0];
      var setSearch = searchState[1];
      var visible = useMemo(
        function () {
          if (!search.trim()) return props.sessions;
          var needle = search.trim().toLowerCase();
          return props.sessions.filter(function (item) {
            return (
              String(item.id || "").toLowerCase().indexOf(needle) >= 0 ||
              String(item.title || "").toLowerCase().indexOf(needle) >= 0 ||
              String(item.cwd || "").toLowerCase().indexOf(needle) >= 0
            );
          });
        },
        [props.sessions, search],
      );
      return h(
        Modal,
        {
          title: "选择会话（" + props.executor + "）",
          onClose: props.onClose,
          footer: [h("button", { key: "c", type: "button", className: "hs-btn", onClick: props.onClose }, "关闭")],
        },
        h("input", {
          className: "hs-input",
          style: { width: "100%", marginBottom: 10 },
          placeholder: "搜索 id / 标题 / 目录…",
          value: search,
          onChange: function (event) {
            setSearch(event.target.value);
          },
        }),
        visible.length
          ? h(
              "div",
              { className: "hs-sesslist", style: { maxHeight: 380 } },
              visible.map(function (item) {
                return h(
                  "div",
                  {
                    key: item.id,
                    className: "hs-sess" + (item.id === props.selected ? " sel" : ""),
                    onClick: function () {
                      props.onPick(item.id);
                    },
                  },
                  h("span", { className: "sid" }, item.id.slice(0, 20)),
                  h("span", { className: "stt" }, item.title || ""),
                  h("span", { className: "stm" }, fmtTime(item.updated_at)),
                );
              }),
            )
          : h("div", { className: "hs-empty" }, "没有可用的会话"),
      );
    }

    var CONVERSATION_STATUSES = new Map([
      ["queued", ["已排队", "st-open"]],
      ["running", ["后端处理中", "st-in_progress"]],
      ["replied", ["已回复", "st-verified"]],
      ["failed", ["处理失败", "st-failed"]],
      ["blocked", ["处理受阻", "st-in_progress"]],
    ]);

    function conversationTime(label, value) {
      return typeof value === "string" && value
        ? h("time", { className: "hs-muted", dateTime: value }, label + " " + fmtTime(value))
        : null;
    }

    var CONVERSATION_DECISIONS = {
      approve: {
        label: "在原会话执行 · 创建独立待审 PR",
        verb: "批准",
        confirm: "批准在原会话执行这条代码变更请求，并创建独立待审 PR？不会合并、部署或访问线上数据，原任务的验收状态不变。",
        success: "已批准，请查看留言的处理状态和交付。",
      },
      reject: {
        label: "不执行此追加",
        verb: "拒绝",
        confirm: "确认不执行这条代码变更请求？这条留言将关闭，不启动执行，也不改变原任务的验收状态。",
        success: "已标记为不执行，留言保留在历史中。",
      },
    };

    function canDecideConversation(decision, capability, message) {
      if (message?.kind !== "change" || message.status !== "queued" || message.delivery?.task_id) return false;
      return decision === "approve" ? capability === true && message.approve_change === true
        : decision === "reject" && message.reject_change === true;
    }

    function conversationPrUrl(value) {
      if (typeof value !== "string" || !/^https?:\/\//i.test(value)) return null;
      try {
        var url = new URL(value);
        return url.hostname && !url.username && !url.password ? url.href : null;
      } catch (_) {
        return null;
      }
    }

    function conversationDelivery(delivery) {
      var id = typeof delivery?.task_id === "string" ? delivery.task_id.trim() : "";
      var pr = conversationPrUrl(delivery?.pr_url);
      if (!id && !pr) return null;
      return h("div", { className: "hs-conversation-reply hs-conversation-text" },
        h("div", { className: "hs-muted" }, "独立变更交付"),
        id ? h("div", null, "交付任务：", h("code", null, id)) : null,
        pr ? h("a", { href: pr, target: "_blank", rel: "noopener noreferrer" }, "查看待审 PR") : null,
      );
    }

    function ConversationHistory(props) {
      var messages = props.messages;
      if (!messages) return props.error ? null : h("div", { className: "hs-hint", role: "status" }, "正在读取留言…");
      if (!messages.length) return h("div", { className: "hs-hint" }, "暂无协作留言。");
      return h("ol", { className: "hs-conversation-list", "aria-label": "留言历史", role: "list" },
        messages.map(function (message) {
          var status = CONVERSATION_STATUSES.get(message.status) || ["状态未知", ""];
          var attempt = message.attempt == null ? message.submitted_attempt : message.attempt;
          return h("li", { className: "hs-conversation-item", key: message.id },
            h("div", { className: "hs-conversation-meta" },
              h("strong", null, message.kind === "change" ? "代码变更请求" : "只读提问"),
              h("span", { className: "hs-chip " + status[1] }, status[0]),
              Number.isInteger(attempt) && attempt > 0 ? h("span", { className: "hs-muted" }, "第 " + attempt + " 轮") : null,
              conversationTime("提交", message.submitted_at),
              conversationTime("结束", message.finished_at),
            ),
            h("div", { className: "hs-conversation-text" }, typeof message.text === "string" ? message.text : ""),
            typeof message.reply === "string" && message.reply.trim()
              ? h("div", { className: "hs-conversation-reply" },
                  h("div", { className: "hs-muted" }, "后端回复"),
                  h("div", { className: "hs-conversation-text" }, message.reply),
                )
              : null,
            conversationDelivery(message.delivery),
            conversationActions(props, message),
          );
        }),
      );
    }

    var AGENT_QUESTION_STATUSES = new Map([
      ["answered", ["已提交回答 · 等待后端接收", "st-in_progress"]],
      ["delivered", ["后端已接收", "st-verified"]],
      ["expired", ["已失效", "st-failed"]],
    ]);

    function AgentQuestionHistory(props) {
      if (!props.records?.length) return null;
      return h("ol", { className: "hs-conversation-list", "aria-label": "后端提问与回答记录", role: "list" },
        props.records.map(function (record) {
          var answers = Array.isArray(record.answers) ? record.answers : [];
          var validAttempt = Number.isInteger(record.attempt) && record.attempt > 0;
          var active = validAttempt && record.attempt === props.task?.attempt && props.task?.status === "in_progress";
          var waiting = record.status === "waiting" && active;
          var label = AGENT_QUESTION_STATUSES.get(record.status) || ["状态未知", ""];
          if (record.status === "waiting") {
            label = !waiting ? AGENT_QUESTION_STATUSES.get("expired")
              : record.response_mode === "agent" ? ["前端 Agent 处理中", "st-in_progress"] : ["需要人工回答", "st-open"];
          } else if (record.status === "expired" && answers.length) {
            label = ["已失效 · 未确认回答送达后端", "st-failed"];
          }
          // Legacy stored answers predate the Agent route and were entered manually.
          var author = record.answered_by ?? "human";
          var source = author === "agent" ? "前端 Agent" : author === "human" ? "人工" : "未记录";
          return h("li", { className: "hs-conversation-item", key: record.id },
            h("div", { className: "hs-conversation-meta" },
              h("strong", null, "后端提问"),
              h("span", { className: "hs-chip " + label[1] }, label[0]),
              validAttempt ? h("span", { className: "hs-muted" }, "第 " + record.attempt + " 轮") : null,
              answers.length ? h("span", { className: "hs-muted" }, "回答来源：" + source) : null,
              conversationTime("提问", record.created_at),
              conversationTime("已提交", record.answered_at),
              record.status === "delivered" ? conversationTime("已接收", record.delivered_at) : null,
            ),
            record.questions.map(function (question) {
              var answer = answers.find(function (item) { return item.id === question.id; });
              var parts = [];
              if (Array.isArray(answer?.selected) && answer.selected.length) parts.push(answer.selected.join("、"));
              if (typeof answer?.custom === "string" && answer.custom.trim()) parts.push(answer.custom);
              return h("div", { className: "hs-conversation-reply hs-conversation-text", key: question.id },
                h("strong", null, question.question),
                question.header ? h("div", { className: "hs-muted" }, question.header) : null,
                question.detail ? h("div", { className: "hs-muted" }, question.detail) : null,
                !waiting ? h("div", null, answer ? parts.join("；") || "（未填写）" : "未回答") : null,
              );
            }),
          );
        }),
      );
    }

    function conversationActions(props, message) {
      if (typeof props.onDecision !== "function" || props.error) return null;
      var buttons = ["approve", "reject"].filter(function (decision) {
        return canDecideConversation(decision, props.canApprove, message);
      }).map(function (decision) {
        var action = CONVERSATION_DECISIONS[decision];
        var inProgress = props.acting?.id === message.id && props.acting.decision === decision;
        return h("button", {
          key: decision, className: "hs-btn sm", type: "button", disabled: props.loading || Boolean(props.acting),
          onClick: function () { props.onDecision(decision, message.id); },
        }, inProgress ? action.verb + "中…" : action.label);
      });
      return buttons.length ? h("div", { className: "hs-conversation-actions" }, buttons) : null;
    }

    function initialConversationView() {
      return { messages: null, agentQuestions: [], loading: true, error: "", canApprove: false, acting: null, decisionNote: "", decisionError: "" };
    }

    function closedConversationDecision(message) {
      return Object.assign({}, message, { approve_change: false, reject_change: false });
    }

    function watchTaskConversation(taskId, onUpdate) {
      var path = "/api/tasks/" + q(taskId) + "/conversation";
      var view = initialConversationView();
      var closed = false;
      var inFlight = null;
      var timer;
      var unconfirmed = null;
      var decided = new Map();

      function publish(patch) {
        if (!closed) {
          view = Object.assign({}, view, patch);
          onUpdate(view);
        }
      }

      // Start the next poll only after the previous operation settles, and read only in a visible detail.
      function schedule() {
        if (!closed) timer = setTimeout(function () {
          if (document.hidden) schedule();
          else refresh(false);
        }, 10000);
      }

      function refresh(explicit) {
        if (inFlight) return inFlight;
        clearTimeout(timer);
        if (explicit) publish({ loading: true });
        inFlight = apiGet(path).then(function (body) {
          if (!Array.isArray(body.messages)) throw new Error("返回的留言记录无效");
          var messages = body.messages.filter(function (message) {
            return message && typeof message.id === "string";
          }).map(function (message) {
            if (!decided.has(message.id)) return message;
            return message.status === "queued" ? decided.get(message.id) : closedConversationDecision(message);
          });
          var canApprove = body.capabilities?.approve_change === true;
          var agentQuestions = Array.isArray(body.agent_questions) ? body.agent_questions.filter(function (record) {
            return record && typeof record.id === "string" && Array.isArray(record.questions);
          }) : [];
          var patch = { messages: messages, agentQuestions: agentQuestions, loading: false, error: "", canApprove: canApprove };
          if (unconfirmed) {
            var candidate = messages.find(function (message) { return message.id === unconfirmed.id; });
            if (unconfirmed.decision === "approve" && typeof candidate?.delivery?.task_id === "string" && candidate.delivery.task_id) {
              decided.set(candidate.id, closedConversationDecision(candidate));
              patch.decisionNote = "留言已批准，请查看当前处理状态和独立交付。";
              patch.decisionError = "";
            } else if (canDecideConversation(unconfirmed.decision, canApprove, candidate)) {
              patch.decisionNote = "操作仍未确认；已刷新留言，如仍允许可手动重试。";
            } else {
              if (candidate && candidate.status !== "queued") decided.set(candidate.id, closedConversationDecision(candidate));
              patch.decisionNote = "已刷新留言，请查看当前处理状态；不会自动重试。";
              patch.decisionError = "";
            }
            unconfirmed = null;
          }
          publish(patch);
        }).catch(function (error) {
          // A failed read may hide revocation or a decision whose response was lost.
          publish({ loading: false, error: error.message, canApprove: false });
        }).finally(function () {
          inFlight = null;
          if (!view.acting) schedule();
        });
        return inFlight;
      }

      function eligible(decision, id) {
        return !view.loading && !view.error && canDecideConversation(decision, view.canApprove,
          (view.messages || []).find(function (message) { return message.id === id; }));
      }

      async function decide(decision, id) {
        if (closed || view.acting || !eligible(decision, id)) return;
        var action = CONVERSATION_DECISIONS[decision];
        if (!window.confirm(action.confirm)) return;
        clearTimeout(timer);
        publish({ acting: { id: id, decision: decision }, decisionNote: "正在" + action.verb + "…", decisionError: "" });
        var sent = false;
        try {
          // Let an outstanding read finish; if it discovers revoked eligibility, do not POST.
          if (inFlight) await inFlight;
          if (closed) return;
          if (!eligible(decision, id)) {
            publish({ decisionNote: "该留言已不可" + action.verb + "，请查看当前处理状态。" });
            return;
          }
          sent = true;
          var receipt = await apiPost(path + "/" + decision, { message_id: id });
          if (!receipt?.message || receipt.message.id !== id || !CONVERSATION_STATUSES.has(receipt.message.status)
            || receipt.message.status === "queued" || (decision === "approve" && !receipt.message.delivery?.task_id)) {
            throw new Error("未收到" + action.verb + "回执");
          }
          decided.set(id, closedConversationDecision(receipt.message));
          publish({
            messages: view.messages.map(function (message) {
              return message.id === id ? decided.get(id) : message;
            }),
            decisionNote: action.success,
          });
        } catch (error) {
          unconfirmed = { id: id, decision: decision };
          publish({ decisionNote: action.verb + "未确认，正在刷新留言，不会自动重试。", decisionError: error.message, canApprove: false });
        } finally {
          if (!closed) {
            if (sent) await refresh(false);
            publish({ acting: null });
            schedule();
          }
        }
      }

      refresh(false);
      return {
        refresh: function () { if (!closed && !view.acting) return refresh(true); },
        decide: decide,
        close: function () { closed = true; clearTimeout(timer); },
      };
    }

    function TaskConversation(props) {
      var state = useState(initialConversationView);
      var view = state[0];
      var setView = state[1];
      var controller = useRef(null);
      useEffect(function () {
        var subscription = watchTaskConversation(props.taskId, setView);
        controller.current = subscription;
        return function () {
          subscription.close();
          controller.current = null;
        };
      }, [props.taskId]);

      return h("section", { className: "hs-sec", "aria-label": "任务协作留言" },
        h("div", { className: "hs-conversation-head" },
          h("h3", null, "任务协作留言"),
          h("button", {
            type: "button", className: "hs-btn sm", disabled: view.loading || Boolean(view.acting),
            onClick: function () { if (controller.current) controller.current.refresh(); },
          }, view.loading ? "读取中…" : "刷新留言"),
        ),
        h("div", { className: "hs-hint" }, "查看前端留言和后端提问；如需人工回答，请在前端面板提交。"),
        view.error ? h("div", { className: "hs-err hs-conversation-text", role: "status" }, "读取留言失败：" + view.error) : null,
        view.decisionNote ? h("div", { className: "hs-conversation-text " + (view.decisionError ? "hs-err" : "hs-hint"), role: "status" },
          view.decisionNote, view.decisionError ? "\n" + view.decisionError : null,
        ) : null,
        h(AgentQuestionHistory, { records: view.agentQuestions, task: props.task }),
        h(ConversationHistory, {
          messages: view.messages, error: view.error, loading: view.loading, canApprove: view.canApprove,
          acting: view.acting,
          onDecision: function (decision, id) { if (controller.current) controller.current.decide(decision, id); },
        }),
      );
    }

    // -- 抽屉 ----------------------------------------------------------------
    function Drawer(props) {
      var detail = props.detail;
      var bodyRef = useRef(null);
      var liveRef = useRef(null);
      if (!detail) return null;
      var task = detail.task || {};
      var isConversationDelivery = Boolean(task.conversation_origin);
      var events = detail.events || [];
      var result = task.result || {};
      var pendingEvidence = awaitingBusinessEvidence(task.status, result.verification_outcome);
      var failure = task.failure;
      var run = props.run;
      var isRunning = Boolean(run && run.phase === "running" && run.task_id === task.id);

      useEffect(
        function () {
          var node = liveRef.current;
          if (node) node.scrollTop = node.scrollHeight;
        },
        [run && run.log_total, isRunning],
      );

      // 这个任务跑过的 DSH 会话（attempt 倒序）。「打开会话」要拿最新一轮真正
      // 用过的 session id：result.executor_session_id 只在完整跑完的一轮才有，
      // 被宿主打断的那轮只有会话索引里有（引擎把两份来源合并返回）。
      var sessionRowsState = useState(null);
      var sessionRows = sessionRowsState[0];
      var setSessionRows = sessionRowsState[1];
      useEffect(
        function () {
          if (!task.id) return undefined;
          var closed = false;
          apiGet("/api/tasks/" + q(task.id) + "/sessions?executor=dsh")
            .then(function (body) {
              if (!closed) setSessionRows(body.sessions || []);
            })
            .catch(function () {
              if (!closed) setSessionRows([]);
            });
          return function () {
            closed = true;
          };
        },
        [task.id],
      );

      // 能跳过去的会话 id；null = 这个任务还没有可打开的 DSH 会话。
      var openableSession = latestDshSession(sessionRows, result.executor_session_id);
      var openSessionWhy = props.onOpenSession
        ? "这个任务还没有可打开的 DSH 会话（还没在 dsh 执行器上跑过一轮）。"
        : "当前 DSH 界面没有 uiWorkspace 服务，无法跳转会话。";

      // 每个按钮的启用规则与原面板逐条对齐
      var canRun = ["open", "failed", "cancelled"].indexOf(task.status) >= 0;
      var canRetry = task.status === "failed";
      var hasLease = ["claimed", "in_progress"].indexOf(task.status) >= 0;
      var canDeliver = ["merged", "deployed", "verifying"].indexOf(task.status) >= 0;
      var canResend = ["verified", "failed"].indexOf(task.status) >= 0;
      var canAccept = task.status === "verified";
      var canAdvance =
        ["delivered", "awaiting_merge", "merged", "deployed", "verifying"].indexOf(task.status) >= 0;
      var deployment = task.deployment || {};
      var canReverify =
        ["deployed", "verified"].indexOf(task.status) >= 0 ||
        (task.status === "failed" &&
          ((failure && failure.stage === "verification") ||
            (deployment.status === "deployed" && deployment.target_sha && deployment.observed_sha)));

      var runWhy =
        "当前状态 " + task.status + " 不能直接执行（只有 open / failed / cancelled 可以）。卡在 in_progress 的话先「释放租约」。";
      var retryWhy = "只有 failed 能重新入队（当前 " + task.status + "）。";
      var releaseWhy = "只有 claimed / in_progress 才有租约（当前 " + task.status + "）。";
      var deliverWhy = "只有 merged / deployed / verifying 能验收（当前 " + task.status + "）。";
      var resendWhy = "只有 verified / failed 才有完成通知可重发（当前 " + task.status + "）。";
      var acceptWhy = pendingEvidence
        ? BUSINESS_EVIDENCE_PENDING_LABEL
        : "只有 verified 才能标记前端已验收（当前 " + task.status + "）。";
      var advanceWhy =
        "恢复推进只接手交付链路中途断掉的状态（delivered / awaiting_merge / merged / deployed / verifying；当前 " +
        task.status +
        "）。";
      var reverifyWhy =
        "重新验收只对 deployed / verified、failed(verification) 或 failed 但交付已部署的任务开放（当前 " +
        task.status +
        (failure && failure.stage ? "，失败阶段 " + failure.stage : "") +
        "）。";

      var acceptance = task.acceptance || {};
      var checks = acceptance.checks || [];
      var report = currentSharedReport(task);
      var requiresEvidence = task.require_business_evidence === true;
      var canEditReport = !isConversationDelivery && requiresEvidence && task.status === "deployed" && task.attempt > 0;
      var notifyInfo = props.notifyInfo;
      var prUrl = isConversationDelivery ? conversationPrUrl(result.pr_url) : result.pr_url;

      return h(
        "div",
        { className: "hs-drawer" },
        h(
          "div",
          { className: "hs-dhead" },
          h("span", { className: "hs-dtitle" }, task.title || task.id || ""),
          statusChip(task.status, result.verification_outcome),
          h("button", { type: "button", className: "hs-btn", onClick: props.onClose }, "✕"),
        ),
        h(
          "div",
          { className: "hs-dbody", ref: bodyRef },
          isRunning
            ? h(
                "div",
                { className: "hs-sec" },
                h("h3", null, "执行实况"),
                h(
                  "div",
                  { className: "hs-log", ref: liveRef },
                  (run.logs || []).map(function (line, index) {
                    return h(LogLine, { key: index, text: line });
                  }),
                ),
              )
            : null,

          failure
            ? h(
                "div",
                { className: "hs-sec" },
                h("h3", null, "失败原因（" + (failure.stage || "?") + "）"),
                h("div", { className: "hs-pre hs-err" }, failure.message || ""),
              )
            : null,

          // 完成通知的送达情况。以前这块完全不可见：任务 verified 了、前端却没
          // 收到事件，人只能在 outbox 里数 pending。现在这里直接说清「送到哪 /
          // 送没送到 / 为什么没送到」。
          h(
            "div",
            { className: "hs-sec" },
            h("h3", null, "完成通知"),
            notifyInfo && notifyInfo.reason === "no_event"
              ? h(
                  "div",
                  { className: "hs-hint" },
                  "这个任务还没有完成通知（只有 verified / failed 才会生成，且需要创建时登记过前端回程地址）。",
                )
              : notifyInfo
                ? h(
                    "div",
                    null,
                    h(
                      "div",
                      { className: "hs-kv" },
                      kv("状态", notifyInfo.delivered ? "已送达前端 ✔" : "待发送 / 重试中"),
                      kv("目标", notifyInfo.target),
                      kv("revision", notifyInfo.revision),
                      kv("任务状态", notifyInfo.status),
                      kv("尝试次数", notifyInfo.attempts),
                      kv("送达时间", fmtTime(notifyInfo.delivered_at)),
                      kv("最近错误", notifyInfo.last_error),
                    ),
                    notifyInfo.delivered
                      ? null
                      : h(
                          "div",
                          { className: "hs-hint" },
                          "投递线程会自动重试（指数退避）。若一直是这个状态，看顶部「通知」指示灯里报的原因——常见是前端监听端口没起或不在允许网段。",
                        ),
                  )
                : h("div", { className: "hs-hint" }, "查不到这个任务的通知记录。"),
          ),

          h(
            "div",
            { className: "hs-sec" },
            h("h3", null, "基本信息"),
            h(
              "div",
              { className: "hs-kv" },
              kv("任务 ID", task.id),
              kv("状态", task.status),
              kv("尝试次数", task.attempt),
              kv("目标仓库", (task.target || {}).repo),
              kv("基线分支", (task.target || {}).base_ref),
              kv("执行器", result.executor),
              kv(
                "会话",
                result.executor_session_id || openableSession
                  ? h(
                      "span",
                      { style: { display: "inline-flex", gap: 8, alignItems: "center", flexWrap: "wrap" } },
                      result.executor_session_id || openableSession,
                      openableSession && props.onOpenSession
                        ? h(
                            "button",
                            {
                              type: "button",
                              className: "hs-btn sm",
                              title: "跳到这个任务最新一轮的 DSH 会话",
                              onClick: function (event) {
                                event.stopPropagation();
                                props.onOpenSession(openableSession);
                              },
                            },
                            "打开会话",
                          )
                        : null,
                    )
                  : null,
              ),
              kv(
                "PR",
                prUrl
                  ? h("a", { href: prUrl, target: "_blank", rel: "noopener noreferrer" }, prUrl)
                  : null,
              ),
              kv("合并 SHA", result.merge_sha),
              kv("部署", (task.deployment || {}).status),
              kv("工作区", result.worktree),
              kv("租约", task.claim ? task.claim.worker_id : null),
              kv("创建时间", fmtTime(task.created_at)),
              kv("更新时间", fmtTime(task.updated_at)),
            ),
          ),

          task.id && !isConversationDelivery ? h(TaskConversation, { key: task.id, taskId: task.id, task: task }) : null,

          h(
            "div",
            { className: "hs-sec" },
            h("h3", null, "共享报告"),
            h(
              "div",
              { className: "hs-kv" },
              kv("业务实测证据", requiresEvidence ? "必须提供" : "非必需"),
              report ? kv("来源", acceptanceReportSource(report)) : null,
            ),
            acceptance.report ? h("div", { className: "hs-pre" }, "报告要求：\n" + acceptance.report) : null,
            report
              ? h("div", { className: "hs-pre" }, report.body)
              : h("div", { className: "hs-hint" }, "本轮尚无共享报告。"),
            pendingEvidence ? h("div", { className: "hs-hint" }, "请在共享报告中补充本轮业务实测证据，再重跑验收。") : null,
            canEditReport
              ? h(ActionButton, {
                  label: "编辑共享报告…",
                  title: "手工补充实测结果，或用 AI 起草后确认提交",
                  onClick: function () {
                    props.onOpenEvidence(task);
                  },
                })
              : requiresEvidence && ["verified", "frontend_accepted", "cancelled"].indexOf(task.status) === -1
                ? h("div", { className: "hs-hint" }, "仅在任务已有执行轮次且处于已部署状态时可提交实测证据。")
                : null,
          ),

          isConversationDelivery ? h("div", { className: "hs-sec" },
            h("h3", null, "独立待审 PR"),
            h("div", { className: "hs-hint" }, "协作留言产生的独立交付；不能从常规任务流程启动、重试、合并或验收。"),
          ) : h(
            "div",
            { className: "hs-sec" },
            h("h3", null, "操作"),
            h(
              "div",
              { className: "hs-btnrow" },
              h(ActionButton, {
                label: "▶ 执行…",
                variant: "primary",
                disabled: !canRun,
                reason: runWhy,
                onBlocked: props.onBlocked,
                onClick: function () {
                  props.onOpenRun(task.id);
                },
              }),
              h(ActionButton, {
                label: "▶ 继续上次会话",
                disabled: !canRun,
                reason: runWhy,
                title: "接着这个任务上一次的执行会话继续，不用从头交代上下文",
                onBlocked: props.onBlocked,
                onClick: function () {
                  props.onResumeLast(task.id);
                },
              }),
              // 返回对应会话：把主区域切到这个任务最新一轮的 DSH 会话。
              // 这是「看这单到底做了什么」最快的路——比翻执行日志直观得多。
              h(ActionButton, {
                label: "↗ 打开会话",
                disabled: !openableSession || !props.onOpenSession,
                reason: openSessionWhy,
                // 禁用时提示要说明「为什么不能点」，能点时才说明「点了会做什么」
                title:
                  !openableSession || !props.onOpenSession
                    ? openSessionWhy
                    : "跳到这个任务最新一轮的 DSH 会话（主区域切到该会话的对话视图）",
                onBlocked: props.onBlocked,
                onClick: function () {
                  props.onOpenSession(openableSession);
                },
              }),
              h(ActionButton, {
                label: "重新入队",
                disabled: !canRetry,
                reason: retryWhy,
                onBlocked: props.onBlocked,
                onClick: function () {
                  props.onAction("POST", "/api/tasks/" + q(task.id) + "/retry", null, "已重新入队");
                },
              }),
              h(ActionButton, {
                label: "释放租约",
                disabled: !hasLease,
                reason: releaseWhy,
                onBlocked: props.onBlocked,
                onClick: function () {
                  props.onAction(
                    "POST",
                    "/api/tasks/" + q(task.id) + "/release",
                    { reason: "studio 释放租约" },
                    "租约已释放",
                  );
                },
              }),
              h(ActionButton, {
                label: "验收（deliver）",
                disabled: !canDeliver,
                reason: deliverWhy,
                onBlocked: props.onBlocked,
                onClick: function () {
                  props.onAction("POST", "/api/deliver", { task_id: task.id }, "验收已启动");
                },
              }),
              // 强制进入验收：不管任务当前停在什么状态、有没有 PR/提交，都调用
              // 引擎的 force 路径，直接对当前部署环境跑同一套验收检查。没有
              // 可对齐的提交时以环境当前版本为目标；检查失败会如实记录。
              h(ActionButton, {
                label: "直接进入验收",
                variant: "primary",
                title: "跳过状态与交付物前置条件，对当前部署环境跑验收检查；没有 PR/提交时以环境当前版本为目标。不能跳过业务证据要求，仍受验收锁约束。",
                onBlocked: props.onBlocked,
                onClick: function () {
                  props.onAction(
                    "POST",
                    "/api/deliver",
                    { task_id: task.id, force: true },
                    "已强制执行验收（后台执行）",
                  );
                },
              }),
              h(ActionButton, {
                label: "重发完成通知",
                disabled: !canResend,
                reason: resendWhy,
                title: "把完成通知再发一次到创建任务的前端监听端口",
                onBlocked: props.onBlocked,
                onClick: function () {
                  props.onAction(
                    "POST",
                    "/api/tasks/" + q(task.id) + "/resend-notify",
                    null,
                    "完成通知已重发",
                  );
                },
              }),
              h(ActionButton, {
                label: "前端已验收",
                disabled: !canAccept,
                reason: acceptWhy,
                title: "前端收到完成通知并自行验收成功后点这里，把任务标记为 frontend_accepted 终态",
                onBlocked: props.onBlocked,
                onClick: function () {
                  props.onAction(
                    "POST",
                    "/api/tasks/" + q(task.id) + "/accept",
                    { reason: "studio：前端验收通过" },
                    "已标记前端已验收",
                  );
                },
              }),
              h(ActionButton, {
                label: "重新验收",
                disabled: !canReverify,
                reason: reverifyWhy,
                title:
                  "清除上一次验收结果回到 deployed 并立即重跑部署对齐 + 检查；不重跑执行器、不加 attempt",
                onBlocked: props.onBlocked,
                onClick: function () {
                  props.onAction(
                    "POST",
                    "/api/tasks/" + q(task.id) + "/reverify",
                    { reason: "studio：重新验收" },
                    "重新验收已启动（后台执行）",
                  );
                },
              }),
              h(ActionButton, {
                label: "恢复推进",
                disabled: !canAdvance,
                reason: advanceWhy,
                title: "把中断的后续流程接起来：自动合并 / 重新推送 / 部署对齐 / 验收",
                onBlocked: props.onBlocked,
                onClick: function () {
                  props.onAction(
                    "POST",
                    "/api/tasks/" + q(task.id) + "/advance",
                    null,
                    "恢复推进已启动（后台执行）",
                  );
                },
              }),
            ),
            h(
              "div",
              { className: "hs-hint" },
              "灰掉的按钮点一下会告诉你为什么不能用。「恢复推进」只接手交付后中断的任务，不会伪造 merged / verified。「重新验收」不重跑执行器：清掉旧验收结果直接重跑检查。",
            ),
            props.progress ? h("div", { className: "hs-hint" }, props.progress) : null,
          ),

          h(
            "div",
            { className: "hs-sec" },
            h("h3", null, "需求"),
            h("div", { className: "hs-pre" }, task.requirement || "（空）"),
          ),

          checks.length
            ? h(
                "div",
                { className: "hs-sec" },
                h("h3", null, "验收（环境 " + ((task.acceptance || {}).environment || "—") + "）"),
                h(
                  "div",
                  { className: "hs-pre" },
                  checks
                    .map(function (check) {
                      if (check.type === "http") {
                        return "http " + check.method + " " + check.url + " → " + check.expect_status;
                      }
                      if (check.type === "openapi_diff") {
                        return "openapi_diff " + check.expected_path + " ↔ " + check.actual_url;
                      }
                      return check.type + " " + (check.repo || "") + ":" + (check.name || "");
                    })
                    .join("\n"),
                ),
              )
            : null,

          h(
            "div",
            { className: "hs-sec" },
            h("h3", null, "执行日志"),
            h(
              "div",
              { className: "hs-btnrow", style: { marginBottom: 6 } },
              props.logFiles.length
                ? props.logFiles.map(function (file) {
                    return h(
                      "button",
                      {
                        key: file.name,
                        type: "button",
                        className: "hs-btn sm",
                        onClick: function () {
                          props.onLog(file.attempt || file.name);
                        },
                      },
                      file.name,
                    );
                  })
                : h("span", { className: "hs-muted" }, "这个任务还没有日志文件"),
            ),
            props.logText ? h("div", { className: "hs-pre" }, props.logText) : null,
          ),

          h(
            "div",
            { className: "hs-sec" },
            h("h3", null, "事件时间线（最近 " + Math.min(events.length, 40) + " / 共 " + events.length + "）"),
            h(
              "div",
              { className: "hs-timeline" },
              events.length
                ? events
                    .slice()
                    .reverse()
                    .slice(0, 40)
                    .map(function (event, index) {
                      return h(
                        "div",
                        { className: "ev", key: index },
                        h(
                          "div",
                          null,
                          event.type || "",
                          " ",
                          event.status ? statusChip(event.status) : null,
                        ),
                        h(
                          "div",
                          { className: "meta" },
                          [event.at || event.created_at, event.summary].filter(Boolean).join(" · "),
                        ),
                      );
                    })
                : h("div", { className: "hs-muted" }, "（还没有事件）"),
            ),
          ),
        ),
      );
    }

    function kv(key, value) {
      return [
        h("div", { className: "k", key: "k-" + key }, key),
        h(
          "div",
          { key: "v-" + key },
          value === null || value === undefined || value === "" ? "—" : value,
        ),
      ];
    }

    function LogLine(props) {
      var text = props.text || "";
      var cls = "";
      if (text.indexOf("⚠") === 0) cls = "ln-warn";
      else if (text.indexOf("■") === 0) cls = "ln-end";
      else if (text.indexOf("🔧") === 0 || text.indexOf("▶") === 0) cls = "ln-tool";
      return h("div", { className: cls }, text);
    }

    // -- 主面板 --------------------------------------------------------------
    function Panel(props) {
      // 宿主（apply 闭包）注入的「跳到某个 DSH 会话」能力；宿主没有
      // uiWorkspace 服务时它是 undefined，抽屉里的按钮会明确说明原因。
      var openSessionInHost = props && typeof props.openSession === "function" ? props.openSession : null;
      var tasksState = useState([]);
      var tasks = tasksState[0];
      var setTasks = tasksState[1];
      var countState = useState(0);
      var count = countState[0];
      var setCount = countState[1];
      var stateState = useState(null);
      var state = stateState[0];
      var setState = stateState[1];
      var optionsState = useState(null);
      var options = optionsState[0];
      var setOptions = optionsState[1];
      var selectedState = useState(null);
      var selectedId = selectedState[0];
      var setSelectedId = selectedState[1];
      var detailState = useState(null);
      var detail = detailState[0];
      var setDetail = detailState[1];
      var toastState = useState(null);
      var toast = toastState[0];
      var setToast = toastState[1];
      var busyState = useState("");
      var busy = busyState[0];
      var setBusy = busyState[1];
      var filterState = useState("");
      var filter = filterState[0];
      var setFilter = filterState[1];
      // 任务 ID 搜索框。原样透传给引擎 `/api/tasks?q=…`（任务单全文匹配，
      // ID 与标题都搜得到）；输入变化立刻生效并回到第一页。
      var searchState = useState("");
      var search = searchState[0];
      var setSearch = searchState[1];
      var pageState = useState(1);
      var page = pageState[0];
      var setPage = pageState[1];
      var pageSizeState = useState(20);
      var pageSize = pageSizeState[0];
      var setPageSize = pageSizeState[1];
      var pagesState = useState(1);
      var pages = pagesState[0];
      var setPages = pagesState[1];
      var logFilesState = useState([]);
      var logFiles = logFilesState[0];
      var setLogFiles = logFilesState[1];
      var logTextState = useState("");
      var logText = logTextState[0];
      var setLogText = logTextState[1];
      var steerState = useState(function () { return new Map(); });
      var steerDrafts = steerState[0];
      var setSteerDrafts = steerState[1];
      var bannerState = useState(true);
      var bannerShown = bannerState[0];
      var setBannerShown = bannerState[1];
      // 横幅正在盯哪一单。null = 跟着最近一单（active），保持老行为。
      //
      // 多任务并行时「最近一单」会被后开的那单抢走，人在看 A 的日志、刷新一下
      // 就跳到了 B。点了某一单之后这里就钉住它，直到那单从 runs 里消失。
      var watchState = useState(null);
      var watchedTaskId = watchState[0];
      var setWatchedTaskId = watchState[1];
      var followState = useState(true);
      var follow = followState[0];
      var setFollow = followState[1];
      var runModalState = useState(null);
      var runModal = runModalState[0];
      var setRunModal = runModalState[1];
      // AI 证据弹窗存整个 task 对象：生成时要拿 require_business_evidence、
      // attempt、部署 SHA 等字段拼提示词，只存 id 还得再查一次。
      var evidenceModalState = useState(null);
      var evidenceModal = evidenceModalState[0];
      var setEvidenceModal = evidenceModalState[1];
      var evidenceOptionsState = useState(null);
      var evidenceOptions = evidenceOptionsState[0];
      var setEvidenceOptions = evidenceOptionsState[1];
      var newModalState = useState(false);
      var newModal = newModalState[0];
      var setNewModal = newModalState[1];
      var autoModalState = useState(false);
      var autoModal = autoModalState[0];
      var setAutoModal = autoModalState[1];
      var sessionsState = useState(null);
      var sessionModal = sessionsState[0];
      var setSessionModal = sessionsState[1];
      var notifyInfoState = useState(null);
      var notifyInfo = notifyInfoState[0];
      var setNotifyInfo = notifyInfoState[1];
      var logRef = useRef(null);
      var aliveRef = useRef(true);
      var stateRequest = useRef(0);
      var steerRequest = useRef(false);

      var notify = useCallback(function (text, isError) {
        if (aliveRef.current) setToast({ text: text, err: Boolean(isError) });
      }, []);

      var fail = useCallback(
        function (error) {
          notify((error && error.message) || String(error), true);
        },
        [notify],
      );

      var loadState = useCallback(
        function () {
          var request = ++stateRequest.current;
          return apiGet("/api/state")
            .then(function (body) {
              if (!aliveRef.current || request !== stateRequest.current) return;
              setState(body);
              return body;
            })
            .catch(function (error) {
              if (request === stateRequest.current) fail(error);
            });
        },
        [fail],
      );

      var loadOptions = useCallback(
        function () {
          return apiPost("/api/studio/options", {})
            .then(function (body) {
              if (aliveRef.current) setOptions(body);
            })
            .catch(fail);
        },
        [fail],
      );

      var loadTasks = useCallback(
        function () {
          var query = "?page=" + page + "&page_size=" + pageSize;
          if (filter) query += "&status=" + q(filter);
          if (search && search.trim()) query += "&q=" + q(search.trim());
          return apiGet("/api/tasks" + query)
            .then(function (body) {
              if (!aliveRef.current) return;
              setTasks(body.tasks || []);
              setCount(body.total || 0);
              setPages(body.pages || 1);
            })
            .catch(fail);
        },
        [fail, filter, page, pageSize, search],
      );

      // 轮询：状态和执行日志都靠它
      useEffect(function () {
        aliveRef.current = true;
        loadState().then(function (body) {
          if (!body) return;
          return apiPost("/api/studio/options", {});
        }).then(function (body) {
          if (body && aliveRef.current) setOptions(body);
        }).catch(function () {});
        loadTasks();
        var timer = setInterval(function () {
          loadState();
          loadTasks();
        }, 3000);
        return function () {
          aliveRef.current = false;
          clearInterval(timer);
        };
        // eslint-disable-next-line react-hooks/exhaustive-deps
      }, [loadState, loadTasks]);

      // 自动滚到最新
      useEffect(
        function () {
          var node = logRef.current;
          // 跟随的是**横幅正在盯的那一单**，不是最近一单：并行时钉住了 B，
          // 还按 active（A）的 log_total 触发，就会「B 出新日志但滚不动」。
          var list = (state && state.runs) || [];
          var run = state && state.active;
          if (watchedTaskId) {
            for (var i = 0; i < list.length; i += 1) {
              if (list[i] && list[i].task_id === watchedTaskId) {
                run = list[i];
                break;
              }
            }
          }
          if (node && follow) node.scrollTop = node.scrollHeight;
        },
        [
          watchedTaskId,
          follow,
          // 直接依赖「那一单的日志条数」：换了盯的对象或它长了日志都会重跑。
          state && state.runs
            ? (state.runs.find(function (item) {
                return item && item.task_id === (watchedTaskId || (state.active && state.active.task_id));
              }) || {}).log_total
            : state && state.active && state.active.log_total,
        ],
      );

      function openDetail(taskId) {
        if (taskId === selectedId) return;
        setDetail(null);
        setLogFiles([]);
        setLogText("");
        setNotifyInfo(null);
        setSelectedId(taskId);
      }

      // 后台验收返回「已启动」时任务还未落盘；保持抽屉与实际任务状态同步。
      useEffect(function () {
        if (!selectedId) return;
        var closed = false;
        var loading = false;
        var logRevision = null;
        var taskPath = "/api/tasks/" + q(selectedId);

        function refreshDetail() {
          if (loading) return;
          loading = true;
          Promise.all([
            apiGet(taskPath),
            apiGet(taskPath + "/notify-status").catch(function () { return null; }),
          ]).then(function (results) {
            if (closed) return;
            var body = results[0];
            setDetail(body);
            if (results[1]) setNotifyInfo(results[1]);
            var revision = body.task.revision;
            if (revision === logRevision) return;
            return apiGet("/api/logs?task=" + q(selectedId)).then(function (logs) {
              if (closed) return;
              logRevision = revision;
              setLogFiles(logs.files || []);
            });
          }).catch(function (error) {
            if (!closed) fail(error);
          }).finally(function () {
            loading = false;
          });
        }

        refreshDetail();
        var timer = setInterval(refreshDetail, 3000);
        return function () {
          closed = true;
          clearInterval(timer);
        };
      }, [selectedId, fail]);

      var refreshAll = useCallback(
        function () {
          return Promise.all([loadState(), loadTasks()]).then(function () {
            if (aliveRef.current) setBusy("");
          });
        },
        [loadState, loadTasks],
      );

      var postAction = useCallback(
        function (method, path, payload, done) {
          setBusy("action");
          return apiPost(path, payload)
            .then(function () {
              notify(done, false);
              return refreshAll();
            })
            .catch(fail)
            .then(function () {
              if (aliveRef.current) setBusy("");
            });
        },
        [fail, notify, refreshAll],
      );

      var setMode = useCallback(
        function (mode) {
          setBusy("mode");
          apiPost("/api/mode", { mode: mode })
            .then(function () {
              notify(mode === "auto" ? "已切到全自动" : "已切到手动", false);
              return refreshAll();
            })
            .catch(fail)
            .then(function () {
              if (aliveRef.current) setBusy("");
            });
        },
        [fail, notify, refreshAll],
      );

      var cancelRun = useCallback(
        function (taskId) {
          // 并发时「停止」必须指到具体一单：不带 task_id 会取消最近那单，
          // 人想停的是横幅上写着的那个任务。
          postAction(
            "POST",
            "/api/runs/cancel",
            taskId ? { task_id: taskId } : {},
            "已请求中断",
          );
        },
        [postAction],
      );

      var steer = useCallback(
        function (taskId, draft) {
          var text = draft && draft.text.trim();
          if (!taskId || !text || busy || steerRequest.current) return;
          steerRequest.current = true;
          setBusy("steer");
          return apiPost("/api/runs/steer", { task_id: taskId, text: text })
            .then(function () {
              if (!aliveRef.current) return;
              // 用户可能已切到另一单或修改文案：仅清除这次发送的草稿。
              setSteerDrafts(function (current) {
                if (current.get(taskId) !== draft) return current;
                var next = new Map(current);
                next.delete(taskId);
                return next;
              });
              notify("已将纠偏指令交给 " + taskId + " 的执行器", false);
              return Promise.all([loadState(), loadTasks()]);
            })
            .catch(fail)
            .finally(function () {
              steerRequest.current = false;
              if (aliveRef.current) setBusy(function (current) { return current === "steer" ? "" : current; });
            });
        },
        [busy, fail, loadState, loadTasks, notify],
      );

      var loadLog = useCallback(
        function (attempt) {
          if (!selectedId) return;
          var query = "?task=" + q(selectedId) + "&tail=800";
          if (attempt !== undefined && attempt !== null && String(attempt).match(/^\d+$/)) {
            query += "&attempt=" + attempt;
          }
          setBusy("log");
          apiGet("/api/logs" + query)
            .then(function (body) {
              if (!aliveRef.current) return;
              setLogFiles(body.files || []);
              var files = body.files || [];
              setLogText(files.length ? files[0].content || "" : "");
            })
            .catch(fail)
            .then(function () {
              if (aliveRef.current) setBusy("");
            });
        },
        [fail, selectedId],
      );

      var resumeLast = useCallback(
        function (taskId) {
          setBusy("resume");
          apiPost("/api/tasks/" + q(taskId) + "/run", {
            executor: state && state.default_executor ? state.default_executor : "dsh",
            resume_session_id: "last",
          })
            .then(function () {
              notify("已用上次会话继续执行", false);
              setBannerShown(true);
              return refreshAll();
            })
            .catch(fail)
            .then(function () {
              if (aliveRef.current) setBusy("");
            });
        },
        [fail, notify, refreshAll, state],
      );

      // 跳到某个 DSH 会话（已知 session id 时用，比如抽屉里的按钮）。
      var jumpToSession = useCallback(
        function (sessionId) {
          if (!openSessionInHost) {
            notify("当前 DSH 界面没有 uiWorkspace 服务，无法打开会话", true);
            return Promise.resolve();
          }
          return openSessionInHost(sessionId)
            .then(function () {
              notify("已跳到任务会话（工作台侧边栏可随时切回）", false);
            })
            .catch(function (error) {
              notify((error && error.message) || String(error), true);
            });
        },
        [notify, openSessionInHost],
      );

      // 列表行内「打开会话」：brief 里没有会话 id，点击时先查这个任务的会话
      // 列表（含被打断、只有索引里有的那轮），解析出最新的 session-… 再跳。
      var openRowSession = useCallback(
        function (taskId) {
          apiGet("/api/tasks/" + q(taskId) + "/sessions?executor=dsh")
            .then(function (body) {
              var sessionId = latestDshSession(body.sessions || [], null);
              if (!sessionId) {
                notify("这个任务还没有可打开的 DSH 会话（还没在 dsh 执行器上跑过一轮）", true);
                return null;
              }
              return jumpToSession(sessionId);
            })
            .catch(function (error) {
              notify((error && error.message) || String(error), true);
            });
        },
        [jumpToSession, notify],
      );

      // 通知补发：让投递线程立刻扫一轮 outbox（相当于原面板的 `handoffctl notifier --once`）。
      var flushPump = useCallback(
        function () {
          setBusy("notify");
          apiPost("/api/notify/flush", {})
            .then(function (body) {
              var sent = (body.flush && body.flush.sent) || 0;
              notify(sent ? "补发完成通知：" + sent + " 条已送达" : "补发完成通知：没有可发的事件", false);
              return refreshAll();
            })
            .catch(fail)
            .then(function () {
              if (aliveRef.current) setBusy("");
            });
        },
        [fail, notify, refreshAll],
      );

      var activeRun = state && state.active;
      // 并发执行时不止一单：`runs` 是在跑的全部记录，`active` 只是最近一单。
      // 单并发下两者指向同一单，所以老界面照旧读 active 也不会漏。
      var runningRuns = (state && state.runs) || (activeRun ? [activeRun] : []);
      // 横幅盯哪一单：钉住了就盯它，否则跟随最近一单。
      //
      // 钉住的 id 已经不在 runs 里（那一单跑完/被清理）时退回 active：否则人会
      // 盯着一条永远不再更新的日志，以为任务卡住了。这里不做「自动清空 state」
      // 的 effect——渲染期直接算出来，避免多一次重渲染。
      var run = activeRun;
      if (watchedTaskId) {
        for (var wi = 0; wi < runningRuns.length; wi += 1) {
          if (runningRuns[wi] && runningRuns[wi].task_id === watchedTaskId) {
            run = runningRuns[wi];
            break;
          }
        }
      }
      var steerTaskId = run && run.task_id;
      var steerDraft = steerDrafts.get(steerTaskId);
      var steerText = steerDraft ? steerDraft.text : "";
      var concurrency = (state && state.concurrency) || null;
      var mode = (state && state.mode) || "manual";
      var auto = (state && state.auto) || {};
      var engineOk = state && state.executors && state.executors.dsh && state.executors.dsh.ok;
      var deliverInfo = state && state.deliver;
      var advanceInfo = state && state.advance;
      var pumpInfo = state && state.notify_pump;
      var pumpTitle = pumpInfo
        ? (pumpInfo.running ? "完成通知投递线程在跑" : "完成通知投递线程没在跑") +
          "；每 " +
          pumpInfo.interval_seconds +
          "s 扫一次本机 outbox" +
          (pumpInfo.last_error ? "；最近错误：" + pumpInfo.last_error : "；点一下立刻发一轮")
        : "完成通知投递状态未知";

      var progress = acceptanceProgress(deliverInfo, advanceInfo, pumpInfo);
      // 并发状态：只在真的配了多单时显示，免得单并发下多一行噪音。
      if (concurrency && concurrency.effective > 1) {
        var busyCount = runningRuns.filter(function (item) {
          return item && item.phase === "running";
        }).length;
        var concurrencyLabel = "并行 " + busyCount + "/" + concurrency.effective;
        progress = progress ? progress + "；" + concurrencyLabel : concurrencyLabel;
      }

      var execInfo = state && state.executors ? state.executors : {};

      return h(
        "div",
        { className: "hs-root" },
        h(Styles),

        // 顶栏：模式 + 健康 + 执行器状态
        h(
          "div",
          { className: "hs-bar" },
          h("span", { className: "hs-title" }, "Handoff 工作台"),
          h("span", {
            className: "hs-dot " + (engineOk ? "on" : "off"),
            title: engineOk ? "DSH 执行器在线" : (state && state.executors && state.executors.dsh && state.executors.dsh.error) || "DSH 执行器不可用",
          }),
          h(
            "div",
            { className: "hs-mode" },
            h(
              "button",
              {
                type: "button",
                className: mode === "manual" ? "active" : "",
                disabled: Boolean(busy),
                onClick: function () {
                  setMode("manual");
                },
              },
              "手动",
            ),
            h(
              "button",
              {
                type: "button",
                className: mode === "auto" ? "active" : "",
                disabled: Boolean(busy),
                onClick: function () {
                  setMode("auto");
                },
              },
              "全自动",
            ),
          ),
          h(
            "button",
            {
              type: "button",
              className: "hs-btn",
              title: "全自动模式配置",
              onClick: function () {
                setAutoModal(true);
              },
            },
            "⚙ 自动配置",
          ),
          // 完成通知的投递线程状态。以前这块完全不可见：任务 verified 了，
          // 前端却收不到事件，只能去 outbox 里数 pending 才知道。
          pumpInfo
            ? h(
                "button",
                {
                  type: "button",
                  className: "hs-btn",
                  title: pumpTitle,
                  disabled: Boolean(busy),
                  onClick: flushPump,
                },
                pumpLabel(pumpInfo),
              )
            : null,
          h("span", { className: "hs-spacer" }),
          h(
            "span",
            { className: "hs-muted", style: { fontSize: 11.5 } },
            Object.keys(execInfo)
              .map(function (key) {
                return key + (execInfo[key] && execInfo[key].ok ? "✓" : "✗");
              })
              .join("  "),
          ),
          progress ? h("span", { className: "hs-muted", style: { fontSize: 11.5 } }, progress) : null,
        ),

        toast
          ? h(
              "div",
              { className: "hs-toast" + (toast.err ? " err" : "") },
              toast.text,
              h(
                "button",
                {
                  type: "button",
                  className: "hs-btn sm",
                  style: { marginLeft: 10 },
                  onClick: function () {
                    setToast(null);
                  },
                },
                "知道了",
              ),
            )
          : null,

        // 并发执行的「谁在跑」：横幅的日志只跟一单（active），另外几单在这里
        // 列出来，各自可单独停止。单并发时这一条不渲染，界面与以前一致。
        runningRuns.length > 1
          ? h(
              "div",
              { className: "hs-run-head", style: { padding: "6px 10px" } },
              h("strong", null, "并行执行中"),
              h(
                "span",
                { className: "hs-muted" },
                runningRuns.length + "/" + ((concurrency && concurrency.effective) || runningRuns.length),
              ),
              runningRuns.map(function (item) {
                var watching = Boolean(run && run.task_id === item.task_id);
                return h(
                  "span",
                  {
                    key: item.task_id,
                    className: "hs-muted",
                    style: { display: "inline-flex", gap: 6, alignItems: "center", marginLeft: 8 },
                  },
                  h("span", {
                    className: "hs-dot " + (item.phase === "running" ? "on" : "off"),
                  }),
                  // 点任务 id 把横幅切到这一单的日志。并行时这是「看另一单」的入口：
                  // 横幅只有一个，但人得能在几单之间来回看。
                  h(
                    "button",
                    {
                      type: "button",
                      className: "hs-btn sm" + (watching ? " primary" : ""),
                      title: watching ? "正在看这一单的日志" : "切到这一单的日志",
                      onClick: function () {
                        setWatchedTaskId(item.task_id);
                        setBannerShown(true);
                        setFollow(true);
                      },
                    },
                    item.task_id,
                  ),
                  executorChip(item.executor),
                  item.phase === "running"
                    ? h(
                        "button",
                        {
                          type: "button",
                          className: "hs-btn sm danger",
                          disabled: Boolean(busy),
                          onClick: function () {
                            cancelRun(item.task_id);
                          },
                        },
                        "停",
                      )
                    : null,
                );
              }),
            )
          : null,

        // 执行横幅
        run && bannerShown
          ? h(
              "div",
              { className: "hs-run" },
              h(
                "div",
                { className: "hs-run-head" },
                h("span", {
                  className: "hs-dot " + (run.phase === "running" ? "on" : "off"),
                }),
                h("strong", null, run.phase === "running" ? "执行中" : "本轮已结束"),
                h("span", { className: "hs-muted" }, run.task_id),
                executorChip(run.executor),
                run.error ? h("span", { className: "hs-err" }, run.error) : null,
                h("span", { className: "hs-spacer" }),
                // 钉住了某一单时给出「回到最近一单」的出口：并行时人常常只想
                // 看其中一单，看完还得能回到默认跟随状态。
                watchedTaskId && run && run.task_id === watchedTaskId && runningRuns.length > 1
                  ? h(
                      "button",
                      {
                        type: "button",
                        className: "hs-btn",
                        title: "回到跟随最近开始的那一单",
                        onClick: function () {
                          setWatchedTaskId(null);
                        },
                      },
                      "跟随最近",
                    )
                  : null,
                h(
                  "button",
                  {
                    type: "button",
                    className: "hs-btn",
                    title: "关闭后手动滚动查看历史，不会被自动拉到底",
                    onClick: function () {
                      setFollow(!follow);
                    },
                  },
                  follow ? "跟随最新" : "已暂停跟随",
                ),
                run.phase === "running"
                  ? h(
                      "button",
                      {
                        type: "button",
                        className: "hs-btn danger",
                        disabled: Boolean(busy),
                        onClick: function () {
                          cancelRun(run.task_id);
                        },
                      },
                      "停止",
                    )
                  : null,
                h(
                  "button",
                  {
                    type: "button",
                    className: "hs-btn",
                    onClick: function () {
                      setBannerShown(false);
                    },
                  },
                  "收起",
                ),
              ),
              h(
                "div",
                { className: "hs-log", ref: logRef },
                (run.logs || []).map(function (line, index) {
                  return h(LogLine, { key: index, text: line });
                }),
              ),
              h(
                "div",
                { className: "hs-steer" },
                h("input", {
                  className: "hs-input",
                  placeholder:
                    "要纠偏就写一句——会打断当前执行，然后带着这句话续跑同一会话（上下文不丢）",
                  value: steerText,
                  onChange: function (event) {
                    if (!steerTaskId) return;
                    var text = event.target.value;
                    setSteerDrafts(function (current) {
                      var next = new Map(current);
                      if (text) next.set(steerTaskId, { text: text });
                      else next.delete(steerTaskId);
                      return next;
                    });
                  },
                  onKeyDown: function (event) {
                    if (event.key === "Enter" && !event.nativeEvent?.isComposing) return steer(steerTaskId, steerDraft);
                  },
                }),
                h(
                  "button",
                  {
                    type: "button",
                    className: "hs-btn primary",
                    disabled: Boolean(busy) || !steerTaskId || !steerText.trim(),
                    onClick: function () { return steer(steerTaskId, steerDraft); },
                  },
                  "⏸ 打断并补一句",
                ),
              ),
            )
          : null,

        // 工具栏
        h(
          "div",
          { className: "hs-bar", style: { borderBottom: "none" } },
          h(
            "select",
            {
              className: "hs-select",
              value: filter,
              onChange: function (event) {
                setFilter(event.target.value);
                setPage(1);
              },
            },
            h("option", { value: "" }, "全部状态"),
            STATUSES.map(function (name) {
              return h("option", { key: name, value: name }, name);
            }),
          ),
          h("input", {
            className: "hs-input",
            style: { width: 220 },
            placeholder: "搜索任务 ID / 标题…",
            title: "按任务 ID（片段也行）或标题过滤任务列表",
            value: search,
            onChange: function (event) {
              setSearch(event.target.value);
              setPage(1);
            },
          }),
          search
            ? h(
                "button",
                {
                  type: "button",
                  className: "hs-btn sm",
                  title: "清空搜索，恢复完整列表",
                  onClick: function () {
                    setSearch("");
                    setPage(1);
                  },
                },
                "✕",
              )
            : null,
          h("span", { className: "hs-muted" }, "共 " + count + " 单"),
          h("span", { className: "hs-spacer" }),
          h(
            "button",
            {
              type: "button",
              className: "hs-btn",
              title: "从交接仓远端拉最新任务单（本地轮询只读快照，不会自动发现新单）",
              disabled: Boolean(busy),
              onClick: function () {
                setBusy("sync");
                apiPost("/api/sync", {})
                  .then(function (body) {
                    notify("已拉取最新：新增 " + (body.added || 0) + " 单", false);
                    return refreshAll();
                  })
                  .catch(fail)
                  .then(function () {
                    if (aliveRef.current) setBusy("");
                  });
              },
            },
            busy === "sync" ? "拉取中…" : "⟳ 拉取最新",
          ),
          h(
            "button",
            {
              type: "button",
              className: "hs-btn primary",
              disabled: Boolean(busy),
              onClick: function () {
                setNewModal(true);
              },
            },
            "+ 新建任务",
          ),
        ),

        // 表格 + 抽屉
        h(
          "div",
          { className: "hs-wrap" },
          h(
            "div",
            { className: "hs-scroll" },
            tasks.length
              ? h(
                  "table",
                  { className: "hs-table" },
                  h(
                    "thead",
                    null,
                    h(
                      "tr",
                      null,
                      h("th", { style: { width: 90 } }, "状态"),
                      h("th", null, "标题"),
                      h("th", { style: { width: 310 } }, "任务 ID / 会话"),
                      h("th", { style: { width: 80 } }, "执行器"),
                      h("th", { style: { width: 64 } }, "尝试"),
                      h("th", { style: { width: 110 } }, "部署"),
                      h("th", { style: { width: 110 } }, "更新时间"),
                    ),
                  ),
                  h(
                    "tbody",
                    null,
                    groupTasks(tasks).map(function (group) {
                    return [
                      // 分组标题行：按目标仓库折叠，一眼看出这批活落在哪个项目
                      h(
                        "tr",
                        { key: "g-" + group.repo, className: "hs-grouprow" },
                        h(
                          "td",
                          { colSpan: 7 },
                          h(
                            "span",
                            { className: "hs-groupname" },
                            group.repo || "（未登记仓库）",
                          ),
                          h("span", { className: "hs-groupcount" }, group.tasks.length + " 单"),
                        ),
                      ),
                    ].concat(
                      group.tasks.map(function (task) {
                        return h(
                          "tr",
                          {
                            key: task.id,
                            className: selectedId === task.id ? "sel" : "",
                            onClick: function () {
                              openDetail(task.id);
                            },
                          },
                          h("td", null, statusChip(task.status, task.verification_outcome)),
                          h(
                            "td",
                            null,
                            h("div", null, task.title || "（无标题）"),
                            task.failure
                              ? h("div", { className: "hs-fail" }, task.failure.message || task.failure.stage || "")
                              : null,
                          ),
                          h(TaskIdCell, {
                            task: task,
                            canJump: Boolean(openSessionInHost),
                            onJump: openRowSession,
                          }),
                          h(
                            "td",
                            null,
                            executorChip(task.executor),
                            task.frontend_executor ? executorChip("fe-" + task.frontend_executor) : null,
                          ),
                          h(
                            "td",
                            null,
                            task.attempt === null || task.attempt === undefined ? "—" : task.attempt,
                          ),
                          h("td", { className: "hs-muted" }, task.deployment || "—"),
                          h("td", { className: "hs-muted" }, fmtTime(task.updated_at)),
                        );
                      }),
                    );
                  }),
                  ),
                )
              : h("div", { className: "hs-empty" }, "没有任务"),
          ),

          // 分页
          h(
            "div",
            { className: "hs-pager" },
            h(
              "button",
              {
                type: "button",
                className: "hs-btn sm",
                disabled: page <= 1 || Boolean(busy),
                onClick: function () {
                  setPage(Math.max(1, page - 1));
                },
              },
              "‹ 上一页",
            ),
            h("span", null, "第 " + page + " / " + pages + " 页"),
            h(
              "button",
              {
                type: "button",
                className: "hs-btn sm",
                disabled: page >= pages || Boolean(busy),
                onClick: function () {
                  setPage(Math.min(pages, page + 1));
                },
              },
              "下一页 ›",
            ),
            h("span", { className: "hs-spacer" }),
            h(
              "select",
              {
                className: "hs-select",
                value: String(pageSize),
                onChange: function (event) {
                  setPageSize(Number(event.target.value));
                  setPage(1);
                },
              },
              [10, 20, 50, 100].map(function (size) {
                return h("option", { key: size, value: String(size) }, size + " 条/页");
              }),
            ),
            h(
              "button",
              {
                type: "button",
                className: "hs-btn sm",
                disabled: Boolean(busy),
                onClick: function () {
                  setBusy("reload");
                  refreshAll();
                },
              },
              busy === "reload" ? "刷新中…" : "刷新",
            ),
          ),

          detail
            ? h(Drawer, {
                detail: detail,
                run: run,
                notifyInfo: notifyInfo,
                logFiles: logFiles,
                logText: logText,
                progress: acceptanceProgress(deliverInfo, advanceInfo, pumpInfo, detail.task.id),
                onBlocked: function (reason) {
                  notify(reason, true);
                },
                onLog: loadLog,
                onOpenRun: function (taskId) {
                  loadOptions();
                  setRunModal(taskId);
                },
                onOpenEvidence: function (task) {
                  // 每次打开都重拉选项：模型目录会随宿主变化，缓存旧的
                  // 可能让人选到一条已经不可路由的模型。
                  setEvidenceOptions(null);
                  setEvidenceModal(task);
                  apiPost("/api/studio/evidence-options", {})
                    .then(function (body) {
                      setEvidenceOptions(body);
                    })
                    .catch(function (exc) {
                      notify((exc && exc.message) || String(exc), true);
                      setEvidenceOptions({ models: [] });
                    });
                },
                // 宿主没有 uiWorkspace 服务时传 null：抽屉里按钮直接禁用并说明
                // 原因，而不是点下去才报错。
                onOpenSession: openSessionInHost ? jumpToSession : null,
                onResumeLast: resumeLast,
                onAction: postAction,
                onClose: function () {
                  setDetail(null);
                  setSelectedId(null);
                },
              })
            : null,
        ),

        runModal
          ? h(RunModal, {
              taskId: runModal,
              options: options || (state && state.executor_options) || { executors: [] },
              onClose: function () {
                setRunModal(null);
              },
              onDone: function () {
                setRunModal(null);
                notify("已开始执行", false);
                setBannerShown(true);
                refreshAll();
              },
            })
          : null,

        evidenceModal && evidenceOptions
          ? h(EvidenceModal, {
              task: evidenceModal,
              options: evidenceOptions,
              onClose: function () {
                setEvidenceModal(null);
                setEvidenceOptions(null);
              },
              onDone: function () {
                // 不自动关窗：人可能还要看返回的 revision 或改完再提交一次；
                // 但列表/详情要立刻刷新，让状态变化可见。
                refreshAll();
              },
            })
          : null,

        newModal
          ? h(NewTaskModal, {
              options: options || {},
              onClose: function () {
                setNewModal(false);
              },
              onDone: function (body) {
                setNewModal(false);
                notify("已创建：" + (body.id || "任务"), false);
                refreshAll().then(function () {
                  if (body.id) openDetail(body.id);
                });
              },
            })
          : null,

        autoModal
          ? h(AutoConfigModal, {
              options: options || {},
              auto: auto,
              mode: mode,
              onClose: function () {
                setAutoModal(false);
              },
              onDone: function () {
                setAutoModal(false);
                notify("自动配置已保存", false);
                refreshAll();
              },
            })
          : null,

        sessionModal
          ? h(SessionModal, {
              executor: sessionModal.executor,
              sessions: sessionModal.sessions,
              selected: sessionModal.selected,
              onPick: function (id) {
                var callback = sessionModal.onPick;
                setSessionModal(null);
                if (callback) callback(id);
              },
              onClose: function () {
                setSessionModal(null);
              },
            })
          : null,
      );
    }

    // -- 侧边栏图标 ----------------------------------------------------------
    function StudioIcon(props) {
      var size = (props && props.size) || 16;
      return h(
        "svg",
        {
          width: size,
          height: size,
          viewBox: "0 0 24 24",
          fill: "none",
          stroke: "currentColor",
          strokeWidth: 1.8,
          strokeLinecap: "round",
          strokeLinejoin: "round",
          "aria-hidden": "true",
          focusable: "false",
        },
        h("rect", { x: 2.75, y: 4, width: 18.5, height: 16, rx: 2.75 }),
        h("path", { d: "M6.4 9.2h5.1" }),
        h("path", { d: "M9.6 6.6l2.7 2.6-2.7 2.6" }),
        h("path", { d: "M6.4 15.4h8.2" }),
      );
    }

    // -- 注册 ----------------------------------------------------------------
    function step(label, run) {
      try {
        return run();
      } catch (error) {
        console.error("[handoff-studio] " + label + " failed", error);
        return undefined;
      }
    }

    function apply(ctx) {
      // 跳到宿主里的那个 DSH 会话：主区域直接切到它的对话视图（相当于在侧边栏
      // 点了那条会话）。uiWorkspace 是 DSH 界面自带的服务（dsh-client-ui-workspace
      // 提供，见宿主同款插件），这里用 `ctx.get` **软依赖**取——不写进 inject：
      // 服务缺席时（异常裁剪的部署）只是按钮点不了、界面说明原因，而不是整个
      // 工作台因为等不到服务而永远加载不出来。
      function openSessionInHost(sessionId) {
        var id = String(sessionId || "").trim();
        if (!id) return Promise.reject(new Error("会话 id 为空"));
        var service = null;
        try {
          service = typeof ctx.get === "function" ? ctx.get("uiWorkspace") : null;
        } catch (error) {
          service = null;
        }
        if (!service || typeof service.openSession !== "function") {
          return Promise.reject(new Error("当前 DSH 界面没有 uiWorkspace 服务，无法打开会话"));
        }
        // 会话被归档时会从侧边栏消失（见 README「任务会话不会从侧边栏消失」）。
        // 宿主的 unarchiveSession 对没被归档的 id 是**无写入的空操作**（dsh-workspace
        // 文档明说），顺手调一次保证列表可见；失败不拦路——主区域跳转不依赖它。
        var restore =
          typeof service.unarchiveSession === "function"
            ? Promise.resolve()
                .then(function () {
                  return service.unarchiveSession(id);
                })
                .catch(function () {})
            : Promise.resolve();
        return restore.then(function () {
          service.openSession(id);
        });
      }
      step("sidebar entry", function () {
        return ctx.slots.inject("sidebar.panellist", function () {
          return ctx.slots.register(
            { name: "sidebar.panellist", id: PANEL_ID, order: 26, label: LABEL },
            StudioIcon,
          );
        });
      });
      step("main panel", function () {
        return ctx.slots.inject("main", function () {
          return ctx.slots.register(
            {
              name: "main",
              key: PANEL_ID,
              // 与官方插件同一条路：注册声明 inject，宿主把返回值并进组件 props。
              inject: function () {
                return { openSession: openSessionInHost };
              },
            },
            Panel,
          );
        });
      });
    }

    exports.apply = apply;
    exports.inject = ["slots"];
    exports.name = "dsh-handoff-studio-client";
    // 仅供测试的出口：弹窗平时要靠人点开才挂载，测试没法从 Panel 里摸到它们。
    // 导出组件及可单测的留言订阅，不改变宿主侧的加载行为。
    exports.__test = {
      AutoConfigModal: AutoConfigModal,
      RunModal: RunModal,
      EvidenceModal: EvidenceModal,
      NewTaskModal: NewTaskModal,
      Drawer: Drawer,
      ConversationHistory: ConversationHistory,
      AgentQuestionHistory: AgentQuestionHistory,
      watchTaskConversation: watchTaskConversation,
      TaskIdCell: TaskIdCell,
      ActionButton: ActionButton,
      latestDshSession: latestDshSession,
      acceptanceProgress: acceptanceProgress,
      IsolationPicker: IsolationPicker,
      SandboxPicker: SandboxPicker,
      FallbackPicker: FallbackPicker,
      effortsFor: effortsFor,
      modelRow: modelRow,
      pumpLabel: pumpLabel,
      // 真实样式表文本，供渲染验证用（页面里是 <style>{CSS}</style>）。
      // CSS 在声明处就已经 join 成字符串了，这里不要再 join。
      css: CSS,
    };

    return module.exports;
  },
});
