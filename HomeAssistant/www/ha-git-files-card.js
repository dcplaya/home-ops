/**
 * ha-git-files-card.js
 * Custom Lovelace card for Home Assistant Git Sync:
 *  - Real multi-select checkboxes for every changed file
 *  - Folder-level tri-state checkboxes + collapsible folders
 *  - Instant 0ms local selection + Search filter + Select All / Clear
 *  - Internally scrollable compact box (Mobile & Desktop friendly)
 *  - Direct "Commit & Push (N)" and "Stage Only" buttons
 *
 * Install:
 *   1. Copy to /config/www/ha-git-files-card.js
 *   2. Settings -> Dashboards -> ⋮ -> Resources -> Add Resource:
 *        URL: /local/ha-git-files-card.js?v=1
 *        Type: JavaScript Module
 */

class HaGitFilesCard extends HTMLElement {
  constructor() {
    super();
    this.attachShadow({ mode: "open" });
    this._config = {};
    this._hass = null;
    this._selected = new Set();
    this._collapsed = new Set();
    this._filter = "";
    this._lastSig = "";
    this._rendered = false;
  }

  setConfig(config) {
    this._config = {
      entity: "sensor.ha_git_status",
      activity_entity: "sensor.ha_git_activity",
      title: "Changed Files",
      max_height: 260,
      ...config,
    };
    this._render();
  }

  getCardSize() {
    return 5;
  }

  getGridOptions() {
    return { columns: 12, min_columns: 6 };
  }

  set hass(hass) {
    this._hass = hass;
    const st = hass.states[this._config.entity];
    const act = hass.states[this._config.activity_entity];
    const attrs = st ? st.attributes || {} : {};
    const changed = Array.isArray(attrs.changed_files) ? attrs.changed_files : [];
    const staged = Array.isArray(attrs.staged_files) ? attrs.staged_files : [];
    const lastUpd = attrs.last_updated || "";
    const running = !!(act && act.attributes && act.attributes.running);
    const actLabel = act ? act.state : "";

    const filesKey = lastUpd + "|" + changed.length + "|" + staged.length;
    const renderSig = filesKey + "|" + running + "|" + actLabel;

    if (filesKey !== this._lastFilesKey) {
      this._lastFilesKey = filesKey;
      const items = this._parseFiles(changed);
      const validPaths = new Set(items.map((x) => x.path));
      // Sync checkboxes from Git's staged list on refresh; keep valid local selections if nothing staged
      if (staged.length > 0) {
        this._selected = new Set(staged.filter((p) => validPaths.has(p)));
      } else {
        this._selected = new Set([...this._selected].filter((p) => validPaths.has(p)));
      }
      // Auto-collapse big folders (>10 files) on first load so card stays tidy
      if (!this._initializedFolders && items.length > 15) {
        this._initializedFolders = true;
        const counts = {};
        items.forEach((it) => {
          if (it.folder) counts[it.folder] = (counts[it.folder] || 0) + 1;
        });
        Object.entries(counts).forEach(([f, c]) => {
          if (c > 8) this._collapsed.add(f);
        });
      }
    }

    if (renderSig !== this._lastSig || !this._rendered) {
      this._lastSig = renderSig;
      this._render();
    }
  }

  _parseFiles(changedLines) {
    const out = [];
    const seen = new Set();
    for (const raw of changedLines) {
      if (!raw || raw.length < 4) continue;
      const code = raw.slice(0, 2).trim() || "M";
      let p = raw.slice(3).trim();
      if (p.includes(" -> ")) p = p.split(" -> ")[1].trim();
      p = p.replace(/^"|"$/g, "");
      if (p.startsWith("HomeAssistant/")) p = p.slice("HomeAssistant/".length);
      if (!p || seen.has(p)) continue;
      seen.add(p);
      const slash = p.indexOf("/");
      const folder = slash > 0 ? p.slice(0, slash) : "";
      const name = slash > 0 ? p.slice(slash + 1) : p;
      out.push({ code, path: p, folder, name });
    }
    return out.sort((a, b) => a.path.localeCompare(b.path));
  }

  _buildSelectionPayload(allFiles) {
    if (this._selected.size === 0) return "";
    if (this._selected.size === allFiles.length && allFiles.length > 0) {
      return "__ALL__";
    }
    return JSON.stringify([...this._selected].sort());
  }

  _callCommitPush(allFiles) {
    if (!this._hass || this._selected.size === 0) return;
    const payload = this._buildSelectionPayload(allFiles);
    this._hass.callService("script", "ha_git_commit_and_push", {
      git_file_path: payload,
    });
  }

  _callStageBatch(allFiles) {
    if (!this._hass) return;
    const payload =
      this._selected.size === 0
        ? "[]"
        : this._buildSelectionPayload(allFiles);
    this._hass.callService("script", "ha_git_run", {
      git_action: "stage_batch",
      git_file_path: payload,
    });
  }

  _render() {
    this._rendered = true;
    const st = this._hass && this._hass.states[this._config.entity];
    const act = this._hass && this._hass.states[this._config.activity_entity];
    const attrs = st ? st.attributes || {} : {};
    const totalCount = Number(attrs.changed_count || 0);
    const branch = String(attrs.branch || "");
    const isProtected = branch === "main" || branch === "master";
    const allFiles = this._parseFiles(Array.isArray(attrs.changed_files) ? attrs.changed_files : []);
    const running = !!(act && act.attributes && act.attributes.running);
    const actLabel = act ? act.state : "";

    const q = this._filter.trim().toLowerCase();
    const visibleFiles = q
      ? allFiles.filter((f) => f.path.toLowerCase().includes(q))
      : allFiles;

    // Group visible files by top-level folder
    const rootFiles = [];
    const groups = new Map();
    for (const f of visibleFiles) {
      if (!f.folder) {
        rootFiles.push(f);
      } else {
        if (!groups.has(f.folder)) groups.set(f.folder, []);
        groups.get(f.folder).push(f);
      }
    }

    const selCount = this._selected.size;
    const maxH = Number(this._config.max_height) || 260;

    // Preserve focus/caret if user is typing in filter input
    const activeEl = this.shadowRoot.activeElement;
    const hadFilterFocus = activeEl && activeEl.id === "filterInput";
    const selStart = hadFilterFocus ? activeEl.selectionStart : null;

    this.shadowRoot.innerHTML = `
      <style>
        :host { display: block; }
        ha-card {
          padding: 14px 16px 14px;
          color: var(--primary-text-color);
          box-sizing: border-box;
        }
        .header {
          display: flex;
          align-items: center;
          justify-content: space-between;
          gap: 8px;
          margin-bottom: 10px;
          flex-wrap: wrap;
        }
        .title {
          font-size: 1.05rem;
          font-weight: 600;
          display: flex;
          align-items: center;
          gap: 8px;
        }
        .count-pill {
          font-size: 0.76rem;
          font-weight: 700;
          padding: 2px 8px;
          border-radius: 999px;
          background: rgba(var(--rgb-primary-color, 3, 169, 244), 0.18);
          color: var(--primary-color);
        }
        .toolbar {
          display: flex;
          gap: 6px;
          align-items: center;
          margin-bottom: 8px;
          flex-wrap: wrap;
        }
        .filter-input {
          flex: 1;
          min-width: 120px;
          background: rgba(127, 127, 127, 0.14);
          border: 1px solid var(--divider-color, rgba(255,255,255,0.14));
          color: var(--primary-text-color);
          border-radius: 8px;
          padding: 6px 10px;
          font-size: 0.85rem;
          outline: none;
        }
        .filter-input:focus { border-color: var(--primary-color); }
        .mini-btn {
          border: 1px solid var(--divider-color, rgba(255,255,255,0.18));
          background: rgba(127, 127, 127, 0.15);
          color: var(--primary-text-color);
          border-radius: 8px;
          padding: 6px 10px;
          font-size: 0.78rem;
          font-weight: 600;
          cursor: pointer;
          white-space: nowrap;
        }
        .mini-btn:hover { border-color: var(--primary-color); color: var(--primary-color); }
        .running-banner {
          display: flex;
          align-items: center;
          gap: 8px;
          font-size: 0.82rem;
          font-weight: 600;
          padding: 6px 10px;
          border-radius: 8px;
          margin-bottom: 8px;
          background: rgba(251, 191, 36, 0.16);
          color: var(--warning-color, #fbbf24);
          border: 1px solid rgba(251, 191, 36, 0.4);
        }
        .list-box {
          max-height: ${maxH}px;
          overflow-y: auto;
          border: 1px solid var(--divider-color, rgba(255,255,255,0.12));
          border-radius: 10px;
          background: rgba(0, 0, 0, 0.16);
          padding: 4px;
        }
        .empty {
          padding: 18px 10px;
          text-align: center;
          color: var(--secondary-text-color);
          font-size: 0.88rem;
        }
        .folder-head {
          display: flex;
          align-items: center;
          gap: 8px;
          padding: 6px 8px;
          border-radius: 7px;
          font-size: 0.84rem;
          font-weight: 700;
          cursor: pointer;
          user-select: none;
          background: rgba(127, 127, 127, 0.1);
          margin: 3px 0 2px;
        }
        .folder-head:hover { background: rgba(127, 127, 127, 0.2); }
        .folder-toggle {
          font-size: 0.72rem;
          color: var(--secondary-text-color);
          width: 14px;
          text-align: center;
        }
        .folder-count {
          margin-left: auto;
          font-size: 0.74rem;
          color: var(--secondary-text-color);
          font-weight: 600;
        }
        .file-row {
          display: flex;
          align-items: center;
          gap: 8px;
          padding: 6px 8px;
          min-height: 36px;
          border-radius: 7px;
          cursor: pointer;
          user-select: none;
          font-size: 0.83rem;
        }
        .file-row.indented { padding-left: 26px; }
        .file-row:hover { background: rgba(127, 127, 127, 0.14); }
        input[type="checkbox"] {
          width: 18px;
          height: 18px;
          accent-color: var(--primary-color, #03a9f4);
          cursor: pointer;
          flex-shrink: 0;
          margin: 0;
        }
        .code {
          font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
          font-size: 0.72rem;
          font-weight: 800;
          padding: 1px 5px;
          border-radius: 4px;
          flex-shrink: 0;
        }
        .code-M { background: rgba(251, 191, 36, 0.2); color: #fbbf24; }
        .code-A, .code-U { background: rgba(52, 211, 153, 0.2); color: #34d399; }
        .code-D { background: rgba(248, 113, 113, 0.2); color: #f87171; }
        .fname {
          overflow: hidden;
          text-overflow: ellipsis;
          white-space: nowrap;
          font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
          font-size: 0.8rem;
        }
        .actions {
          display: flex;
          gap: 8px;
          margin-top: 10px;
        }
        .act-btn {
          flex: 1;
          border: none;
          border-radius: 10px;
          padding: 10px 12px;
          font-size: 0.86rem;
          font-weight: 700;
          cursor: pointer;
          min-height: 42px;
          transition: opacity 0.15s ease;
        }
        .act-btn:disabled { opacity: 0.45; cursor: not-allowed; }
        .act-primary {
          background: var(--success-color, #22c55e);
          color: #052e16;
          flex: 1.5;
        }
        .act-secondary {
          background: rgba(127, 127, 127, 0.2);
          color: var(--primary-text-color);
          border: 1px solid var(--divider-color, rgba(255,255,255,0.18));
        }
      </style>
      <ha-card>
        <div class="header">
          <div class="title">
            <span>${this._escape(this._config.title)}</span>
            <span class="count-pill">${selCount} / ${totalCount || allFiles.length} selected</span>
          </div>
          <div style="display:flex;gap:6px;">
            <button class="mini-btn" id="btnSelectAll">${q ? "Select Shown" : "Select All"}</button>
            <button class="mini-btn" id="btnClear">Clear</button>
          </div>
        </div>

        ${running ? `<div class="running-banner">&#9203; ${this._escape(actLabel || "Running Git command...")}</div>` : ""}

        ${
          allFiles.length > 0
            ? `<div class="toolbar">
                <input class="filter-input" id="filterInput" type="search" placeholder="Filter files (e.g. automations, esphome)..." value="${this._escape(this._filter)}" />
              </div>`
            : ""
        }

        <div class="list-box" id="listBox">
          ${
            allFiles.length === 0
              ? `<div class="empty">&#10003; Working tree clean &mdash; no uncommitted changes.</div>`
              : visibleFiles.length === 0
              ? `<div class="empty">No changed files match "${this._escape(this._filter)}".</div>`
              : this._renderRowsHtml(rootFiles, groups)
          }
        </div>

        <div class="actions">
          <button class="act-btn act-primary" id="btnCommitPush" ${selCount === 0 || running || isProtected ? "disabled" : ""}>
            ${running ? "Running..." : isProtected ? `Switch off ${this._escape(branch)} to Push` : `Commit & Push (${selCount})`}
          </button>
          <button class="act-btn act-secondary" id="btnStageOnly" ${allFiles.length === 0 || running ? "disabled" : ""}>
            Stage Only
          </button>
        </div>
      </ha-card>
    `;

    // Wire events
    const filterEl = this.shadowRoot.getElementById("filterInput");
    if (filterEl) {
      if (hadFilterFocus) {
        filterEl.focus();
        if (selStart !== null) filterEl.setSelectionRange(selStart, selStart);
      }
      filterEl.addEventListener("input", (e) => {
        this._filter = e.target.value;
        this._render();
      });
    }

    const btnAll = this.shadowRoot.getElementById("btnSelectAll");
    if (btnAll) {
      btnAll.addEventListener("click", () => {
        visibleFiles.forEach((f) => this._selected.add(f.path));
        this._render();
      });
    }

    const btnClear = this.shadowRoot.getElementById("btnClear");
    if (btnClear) {
      btnClear.addEventListener("click", () => {
        if (q) {
          visibleFiles.forEach((f) => this._selected.delete(f.path));
        } else {
          this._selected.clear();
        }
        this._render();
      });
    }

    // Set indeterminate state on folder checkboxes & wire folder toggle/check
    this.shadowRoot.querySelectorAll(".folder-cb").forEach((cb) => {
      const folder = cb.dataset.folder;
      const items = groups.get(folder) || [];
      const checkedCount = items.filter((it) => this._selected.has(it.path)).length;
      cb.checked = checkedCount === items.length && items.length > 0;
      cb.indeterminate = checkedCount > 0 && checkedCount < items.length;
      cb.addEventListener("click", (e) => e.stopPropagation());
      cb.addEventListener("change", () => {
        if (cb.checked) {
          items.forEach((it) => this._selected.add(it.path));
        } else {
          items.forEach((it) => this._selected.delete(it.path));
        }
        this._render();
      });
    });

    this.shadowRoot.querySelectorAll(".folder-head").forEach((hdr) => {
      hdr.addEventListener("click", () => {
        const folder = hdr.dataset.folder;
        if (this._collapsed.has(folder)) this._collapsed.delete(folder);
        else this._collapsed.add(folder);
        this._render();
      });
    });

    this.shadowRoot.querySelectorAll(".file-cb").forEach((cb) => {
      cb.addEventListener("change", () => {
        const p = cb.dataset.path;
        if (cb.checked) this._selected.add(p);
        else this._selected.delete(p);
        this._render();
      });
    });

    const btnCP = this.shadowRoot.getElementById("btnCommitPush");
    if (btnCP) {
      btnCP.addEventListener("click", () => this._callCommitPush(allFiles));
    }

    const btnStage = this.shadowRoot.getElementById("btnStageOnly");
    if (btnStage) {
      btnStage.addEventListener("click", () => this._callStageBatch(allFiles));
    }
  }

  _renderRowsHtml(rootFiles, groups) {
    let html = "";
    for (const f of rootFiles) {
      html += this._renderFileRow(f, false);
    }
    for (const [folder, items] of groups.entries()) {
      const collapsed = this._collapsed.has(folder) && !this._filter.trim();
      const selInFolder = items.filter((it) => this._selected.has(it.path)).length;
      html += `
        <div class="folder-head" data-folder="${this._escape(folder)}">
          <span class="folder-toggle">${collapsed ? "&#9654;" : "&#9660;"}</span>
          <input type="checkbox" class="folder-cb" data-folder="${this._escape(folder)}" />
          <span>${this._escape(folder)}/</span>
          <span class="folder-count">${selInFolder}/${items.length}</span>
        </div>
      `;
      if (!collapsed) {
        for (const f of items) {
          html += this._renderFileRow(f, true);
        }
      }
    }
    return html;
  }

  _renderFileRow(f, indented) {
    const checked = this._selected.has(f.path) ? "checked" : "";
    const cls = f.code === "??" ? "U" : f.code[0] || "M";
    return `
      <label class="file-row ${indented ? "indented" : ""}" title="${this._escape(f.path)}">
        <input type="checkbox" class="file-cb" data-path="${this._escape(f.path)}" ${checked} />
        <span class="code code-${cls}">${this._escape(f.code)}</span>
        <span class="fname">${this._escape(indented ? f.name : f.path)}</span>
      </label>
    `;
  }

  _escape(str) {
    return String(str ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }
}

customElements.define("ha-git-files-card", HaGitFilesCard);

window.customCards = window.customCards || [];
window.customCards.push({
  type: "ha-git-files-card",
  name: "HA Git Files Checkbox Card",
  description: "Multi-select checkbox file picker with Select All, folders, and Commit & Push.",
});
