/**
 * ha-git-files-card.js
 * Custom Lovelace card for Home Assistant Git Sync:
 *  - Real multi-select checkboxes for every changed file
 *  - Folder-level tri-state checkboxes + collapsible folders
 *  - Instant 0ms local selection + Search filter + Select All / Clear
 *  - Internally scrollable compact box (Mobile & Desktop friendly)
 *  - Direct "Commit & Push (N)" and "Stage Only" buttons
 *  - Full-screen dimmed Check Config modal popup (auto-triggers when
 *    homeassistant.check_config is called on the Git Sync page, or via button)
 *  - Also registers `custom:ha-git-branch-card`: searchable/filterable branch
 *    combobox that accepts both dropdown selection and free-typed branch names
 *    with integrated Pull Branch & Switch Branch buttons.
 *
 * Install:
 *   1. Copy to /config/www/ha-git-files-card.js
 *   2. Settings -> Dashboards -> ⋮ -> Resources -> Add Resource:
 *        URL: /local/ha-git-files-card.js?v=2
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
    this._unsubCallService = null;
    this._subscribedConn = null;
    this._subscribing = false;
    this._overlayHost = null;
    this._overlayShadow = null;
    this._checkModal = null; // { phase: 'checking'|'valid'|'invalid'|'error', errors, warnings, checkedAt, confirmAction, copied, actionMsg }
    this._lastCheckTs = 0;
    this._confirmImportDashboards = false;
    this._onKeyDown = (e) => {
      if (e.key === "Escape" && this._checkModal && this._checkModal.phase !== "checking") {
        this._closeCheckModal();
      }
    };
    this._onViewportChange = () => {
      if (this._checkModal && this._overlayShadow) {
        this._syncBackdropBounds();
      }
    };
  }

  connectedCallback() {
    window.addEventListener("keydown", this._onKeyDown);
    window.addEventListener("resize", this._onViewportChange);
    this._ensureCallServiceSubscription();
  }

  disconnectedCallback() {
    window.removeEventListener("keydown", this._onKeyDown);
    window.removeEventListener("resize", this._onViewportChange);
    this._teardownCallServiceSubscription();
    this._destroyOverlay();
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
    this._ensureCallServiceSubscription();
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

  _ensureCallServiceSubscription() {
    const conn = this._hass && this._hass.connection;
    if (!conn || !this.isConnected) return;
    if (this._subscribedConn === conn || this._subscribing) return;

    this._teardownCallServiceSubscription();
    this._subscribing = true;
    conn
      .subscribeEvents((ev) => {
        const d = ev && ev.data;
        if (!d) return;
        if (d.domain === "homeassistant" && d.service === "check_config") {
          this._runCheckConfig();
        }
      }, "call_service")
      .then((unsub) => {
        this._subscribing = false;
        if (!this.isConnected) {
          if (typeof unsub === "function") unsub();
          return;
        }
        this._unsubCallService = unsub;
        this._subscribedConn = conn;
      })
      .catch(() => {
        this._subscribing = false;
      });
  }

  _teardownCallServiceSubscription() {
    if (typeof this._unsubCallService === "function") {
      try {
        this._unsubCallService();
      } catch (_e) {
        // Ignore teardown errors
      }
    }
    this._unsubCallService = null;
    this._subscribedConn = null;
    this._subscribing = false;
  }

  async _runCheckConfig() {
    if (!this._hass) return;
    const now = Date.now();
    if (this._checkModal && this._checkModal.phase === "checking") return;
    if (now - this._lastCheckTs < 2000 && this._checkModal) return;
    this._lastCheckTs = now;

    this._checkModal = {
      phase: "checking",
      errors: "",
      warnings: "",
      checkedAt: "",
      confirmAction: "",
      copied: false,
      actionMsg: "",
    };
    this._renderOverlay();

    try {
      const res = await this._hass.callApi("POST", "config/core/check_config");
      const valid = res && res.result === "valid";
      const errors = res && res.errors ? String(res.errors).trim() : "";
      const warnings = res && res.warnings ? String(res.warnings).trim() : "";
      const checkedAt = new Date().toLocaleTimeString([], {
        hour: "2-digit",
        minute: "2-digit",
        second: "2-digit",
      });
      this._checkModal = {
        phase: valid ? "valid" : "invalid",
        errors,
        warnings,
        checkedAt,
        confirmAction: "",
        copied: false,
        actionMsg: "",
      };
    } catch (err) {
      const msg =
        (err && (err.message || err.body?.message)) ||
        "Could not reach /api/config/core/check_config (admin permissions required).";
      this._checkModal = {
        phase: "error",
        errors: String(msg),
        warnings: "",
        checkedAt: new Date().toLocaleTimeString(),
        confirmAction: "",
        copied: false,
        actionMsg: "",
      };
    }
    this._renderOverlay();
  }

  _closeCheckModal() {
    this._checkModal = null;
    this._destroyOverlay();
  }

  _destroyOverlay() {
    if (this._overlayHost && this._overlayHost.parentNode) {
      this._overlayHost.parentNode.removeChild(this._overlayHost);
    }
    this._overlayHost = null;
    this._overlayShadow = null;
  }

  _getViewAreaRect() {
    const vw = window.innerWidth || document.documentElement.clientWidth || 1024;
    const vh = window.innerHeight || document.documentElement.clientHeight || 768;
    const fallback = { top: 0, left: 0, width: vw, height: vh };

    // Walk up across Shadow DOM boundaries to find the Lovelace Git Sync view container
    // (excludes HA sidebar and top header bar so only the Git Sync window area is veiled).
    let preferred = null;
    let secondary = null;
    let node = this;
    for (let i = 0; i < 30 && node; i += 1) {
      const tag = node.tagName ? node.tagName.toUpperCase() : "";
      if (node.id === "view" || tag === "HUI-VIEW-CONTAINER") {
        preferred = node;
        break;
      }
      if (
        !secondary &&
        (tag === "HUI-SECTIONS-VIEW" || tag === "HUI-VIEW" || tag === "HUI-PANEL-VIEW")
      ) {
        secondary = node;
      }
      const root = node.getRootNode ? node.getRootNode() : null;
      node = node.parentElement || (root && root.host ? root.host : null);
    }

    const target = preferred || secondary;
    if (!target || !target.getBoundingClientRect) return fallback;
    const r = target.getBoundingClientRect();
    const top = Math.max(0, Math.round(r.top));
    const left = Math.max(0, Math.round(r.left));
    const right = Math.min(vw, Math.round(r.right));
    const bottom = Math.min(vh, Math.round(r.bottom));
    const width = right - left;
    const height = bottom - top;
    if (width < 200 || height < 200) return fallback;
    return { top, left, width, height };
  }

  _syncBackdropBounds() {
    const backdrop = this._overlayShadow && this._overlayShadow.getElementById("backdrop");
    if (!backdrop) return;
    const rect = this._getViewAreaRect();
    backdrop.style.top = `${rect.top}px`;
    backdrop.style.left = `${rect.left}px`;
    backdrop.style.width = `${rect.width}px`;
    backdrop.style.height = `${rect.height}px`;
  }

  _renderOverlay() {
    if (!this._checkModal) {
      this._destroyOverlay();
      return;
    }
    if (!this._overlayHost) {
      this._overlayHost = document.createElement("div");
      this._overlayHost.setAttribute("data-ha-git-check-overlay", "true");
      this._overlayShadow = this._overlayHost.attachShadow({ mode: "open" });
      document.body.appendChild(this._overlayHost);
    }

    const m = this._checkModal;
    const isChecking = m.phase === "checking";
    const isValid = m.phase === "valid";
    const isInvalid = m.phase === "invalid";
    const hasWarnings = Boolean(m.warnings);

    const toneClass = isChecking
      ? "tone-checking"
      : isValid
      ? hasWarnings
        ? "tone-warn"
        : "tone-valid"
      : "tone-invalid";

    const badgeText = isChecking
      ? "VALIDATING"
      : isValid
      ? hasWarnings
        ? "VALID WITH WARNINGS"
        : "PASSED"
      : isInvalid
      ? "FAILED"
      : "CHECK ERROR";

    const iconHtml = isChecking
      ? `<div class="spinner" aria-hidden="true"></div>`
      : isValid
      ? `<div class="status-icon valid">&#10003;</div>`
      : `<div class="status-icon invalid">&#10005;</div>`;

    const titleText = isChecking
      ? "Checking Configuration..."
      : isValid
      ? hasWarnings
        ? "Configuration Valid (Warnings)"
        : "Configuration Valid!"
      : isInvalid
      ? "Configuration Invalid!"
      : "Config Check Failed";

    const subtitleText = isChecking
      ? "Validating your Home Assistant YAML files, packages, automations, and scripts."
      : isValid
      ? "All Home Assistant configuration checks passed. Safe to reload YAML or restart."
      : isInvalid
      ? "Do NOT restart Home Assistant until these errors are fixed."
      : "Could not complete the configuration check via Home Assistant API.";

    const warningsBlock = hasWarnings
      ? `
        <div class="detail-section">
          <div class="detail-head">
            <span class="detail-label warn">Warnings</span>
          </div>
          <pre class="detail-pre warn-pre">${this._escape(m.warnings)}</pre>
        </div>
      `
      : "";

    const errorsBlock =
      (isInvalid || m.phase === "error") && m.errors
        ? `
        <div class="detail-section">
          <div class="detail-head">
            <span class="detail-label err">Error Details</span>
            <button type="button" class="copy-btn" id="btnCopyError">${m.copied ? "Copied!" : "Copy Error"}</button>
          </div>
          <pre class="detail-pre err-pre">${this._escape(m.errors)}</pre>
        </div>
      `
        : "";

    const actionBanner = m.actionMsg
      ? `<div class="action-toast">${this._escape(m.actionMsg)}</div>`
      : "";

    let footerHtml = "";
    if (isChecking) {
      footerHtml = `<div class="checking-note">Please wait a moment&hellip;</div>`;
    } else if (isValid) {
      const restartConfirm = m.confirmAction === "restart";
      footerHtml = `
        <button type="button" class="modal-btn btn-secondary" id="btnReloadYaml">Reload YAML</button>
        <button type="button" class="modal-btn ${restartConfirm ? "btn-danger" : "btn-amber"}" id="btnRestartHa">
          ${restartConfirm ? "Confirm Restart HA?" : "Restart HA"}
        </button>
        <button type="button" class="modal-btn btn-success" id="btnCloseModal">Done</button>
      `;
    } else {
      const rollbackConfirm = m.confirmAction === "rollback";
      footerHtml = `
        <button type="button" class="modal-btn ${rollbackConfirm ? "btn-danger" : "btn-amber"}" id="btnRollbackPull">
          ${rollbackConfirm ? "Confirm Rollback?" : "Rollback Pull"}
        </button>
        <button type="button" class="modal-btn btn-secondary" id="btnRecheck">Re-check</button>
        <button type="button" class="modal-btn btn-close-err" id="btnCloseModal">Close</button>
      `;
    }

    const rect = this._getViewAreaRect();

    this._overlayShadow.innerHTML = `
      <style>
        * { box-sizing: border-box; }
        .backdrop {
          position: fixed;
          top: ${rect.top}px;
          left: ${rect.left}px;
          width: ${rect.width}px;
          height: ${rect.height}px;
          z-index: 500;
          background: rgba(255, 255, 255, 0.14);
          backdrop-filter: blur(7px) saturate(115%);
          -webkit-backdrop-filter: blur(7px) saturate(115%);
          display: flex;
          align-items: center;
          justify-content: center;
          padding: 20px;
          font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Inter, sans-serif;
          animation: fadeIn 0.16s ease-out;
        }
        @keyframes fadeIn {
          from { opacity: 0; }
          to { opacity: 1; }
        }
        @keyframes popIn {
          from { opacity: 0; transform: scale(0.95) translateY(8px); }
          to { opacity: 1; transform: scale(1) translateY(0); }
        }
        @keyframes spin {
          to { transform: rotate(360deg); }
        }
        .dialog {
          width: 100%;
          max-width: 540px;
          background: rgba(20, 27, 42, 0.9);
          backdrop-filter: blur(16px);
          -webkit-backdrop-filter: blur(16px);
          color: #f1f5f9;
          border-radius: 20px;
          padding: 24px;
          border: 2px solid rgba(148, 163, 184, 0.28);
          box-shadow: 0 22px 54px rgba(15, 23, 42, 0.42);
          animation: popIn 0.18s ease-out;
          max-height: calc(100% - 24px);
          display: flex;
          flex-direction: column;
        }
        .dialog.tone-valid {
          border-color: rgba(34, 197, 94, 0.7);
          box-shadow: 0 22px 54px rgba(15, 23, 42, 0.42), 0 0 32px rgba(34, 197, 94, 0.24);
        }
        .dialog.tone-warn {
          border-color: rgba(251, 191, 36, 0.7);
          box-shadow: 0 22px 54px rgba(15, 23, 42, 0.42), 0 0 32px rgba(251, 191, 36, 0.22);
        }
        .dialog.tone-invalid {
          border-color: rgba(239, 68, 68, 0.8);
          box-shadow: 0 22px 54px rgba(15, 23, 42, 0.42), 0 0 36px rgba(239, 68, 68, 0.28);
        }
        .dialog.tone-checking {
          border-color: rgba(56, 189, 248, 0.6);
          box-shadow: 0 22px 54px rgba(15, 23, 42, 0.42), 0 0 30px rgba(56, 189, 248, 0.2);
        }
        .hero {
          display: flex;
          flex-direction: column;
          align-items: center;
          text-align: center;
        }
        .status-icon {
          width: 68px;
          height: 68px;
          border-radius: 50%;
          display: grid;
          place-items: center;
          font-size: 36px;
          font-weight: 900;
          margin-bottom: 14px;
        }
        .status-icon.valid {
          background: rgba(34, 197, 94, 0.18);
          color: #4ade80;
          border: 2px solid rgba(74, 222, 128, 0.65);
          box-shadow: 0 0 28px rgba(34, 197, 94, 0.35);
        }
        .status-icon.invalid {
          background: rgba(239, 68, 68, 0.18);
          color: #f87171;
          border: 2px solid rgba(248, 113, 113, 0.7);
          box-shadow: 0 0 28px rgba(239, 68, 68, 0.35);
        }
        .spinner {
          width: 60px;
          height: 60px;
          border-radius: 50%;
          border: 4px solid rgba(56, 189, 248, 0.2);
          border-top-color: #38bdf8;
          animation: spin 0.8s linear infinite;
          margin-bottom: 16px;
        }
        .badge {
          font-size: 11px;
          font-weight: 800;
          letter-spacing: 0.12em;
          padding: 4px 11px;
          border-radius: 999px;
          margin-bottom: 10px;
        }
        .tone-valid .badge {
          background: rgba(34, 197, 94, 0.18);
          color: #86efac;
          border: 1px solid rgba(74, 222, 128, 0.45);
        }
        .tone-warn .badge {
          background: rgba(251, 191, 36, 0.18);
          color: #fde68a;
          border: 1px solid rgba(251, 191, 36, 0.45);
        }
        .tone-invalid .badge {
          background: rgba(239, 68, 68, 0.2);
          color: #fecaca;
          border: 1px solid rgba(248, 113, 113, 0.5);
        }
        .tone-checking .badge {
          background: rgba(56, 189, 248, 0.16);
          color: #7dd3fc;
          border: 1px solid rgba(56, 189, 248, 0.4);
        }
        h2 {
          margin: 0 0 6px 0;
          font-size: 23px;
          font-weight: 800;
          letter-spacing: -0.02em;
        }
        .subtitle {
          margin: 0;
          font-size: 14px;
          color: #cbd5e1;
          line-height: 1.45;
          max-width: 440px;
        }
        .checked-at {
          margin-top: 8px;
          font-size: 11.5px;
          color: #64748b;
        }
        .detail-section {
          margin-top: 16px;
          display: flex;
          flex-direction: column;
          min-height: 0;
        }
        .detail-head {
          display: flex;
          align-items: center;
          justify-content: space-between;
          margin-bottom: 6px;
        }
        .detail-label {
          font-size: 11.5px;
          font-weight: 700;
          text-transform: uppercase;
          letter-spacing: 0.08em;
        }
        .detail-label.err { color: #fca5a5; }
        .detail-label.warn { color: #fde68a; }
        .copy-btn {
          border: 1px solid rgba(255, 255, 255, 0.16);
          background: rgba(255, 255, 255, 0.06);
          color: #e2e8f0;
          border-radius: 8px;
          padding: 4px 10px;
          font-size: 11.5px;
          font-weight: 600;
          cursor: pointer;
        }
        .copy-btn:hover { background: rgba(255, 255, 255, 0.14); }
        .detail-pre {
          margin: 0;
          padding: 12px;
          border-radius: 12px;
          font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
          font-size: 12px;
          line-height: 1.5;
          white-space: pre-wrap;
          word-break: break-word;
          overflow-y: auto;
          max-height: 240px;
        }
        .err-pre {
          background: rgba(127, 29, 29, 0.28);
          border: 1px solid rgba(248, 113, 113, 0.4);
          color: #fee2e2;
        }
        .warn-pre {
          background: rgba(120, 53, 15, 0.28);
          border: 1px solid rgba(251, 191, 36, 0.35);
          color: #fef3c7;
        }
        .action-toast {
          margin-top: 12px;
          padding: 9px 12px;
          border-radius: 10px;
          background: rgba(56, 189, 248, 0.15);
          border: 1px solid rgba(56, 189, 248, 0.35);
          color: #bae6fd;
          font-size: 12.5px;
          font-weight: 600;
          text-align: center;
        }
        .footer {
          margin-top: 20px;
          display: flex;
          gap: 10px;
          justify-content: center;
          flex-wrap: wrap;
        }
        .checking-note {
          font-size: 12.5px;
          color: #94a3b8;
        }
        .modal-btn {
          flex: 1;
          min-width: 110px;
          border: none;
          border-radius: 12px;
          padding: 11px 14px;
          font-size: 13.5px;
          font-weight: 700;
          cursor: pointer;
          transition: transform 0.12s ease, opacity 0.12s ease;
        }
        .modal-btn:active { transform: scale(0.98); }
        .btn-success {
          background: linear-gradient(135deg, #22c55e, #16a34a);
          color: #052e16;
        }
        .btn-secondary {
          background: rgba(255, 255, 255, 0.08);
          color: #f1f5f9;
          border: 1px solid rgba(255, 255, 255, 0.16);
        }
        .btn-amber {
          background: rgba(251, 191, 36, 0.18);
          color: #fde68a;
          border: 1px solid rgba(251, 191, 36, 0.45);
        }
        .btn-danger {
          background: linear-gradient(135deg, #ef4444, #dc2626);
          color: #ffffff;
        }
        .btn-close-err {
          background: rgba(239, 68, 68, 0.18);
          color: #fecaca;
          border: 1px solid rgba(248, 113, 113, 0.45);
        }
      </style>
      <div class="backdrop" id="backdrop">
        <div class="dialog ${toneClass}" role="dialog" aria-modal="true" aria-label="${this._escape(titleText)}">
          <div class="hero">
            ${iconHtml}
            <div class="badge">${badgeText}</div>
            <h2>${this._escape(titleText)}</h2>
            <p class="subtitle">${this._escape(subtitleText)}</p>
            ${m.checkedAt ? `<div class="checked-at">Checked at ${this._escape(m.checkedAt)}</div>` : ""}
          </div>
          ${warningsBlock}
          ${errorsBlock}
          ${actionBanner}
          <div class="footer">${footerHtml}</div>
        </div>
      </div>
    `;

    const root = this._overlayShadow;
    const backdrop = root.getElementById("backdrop");
    if (backdrop && !isChecking) {
      backdrop.addEventListener("click", (e) => {
        if (e.target === backdrop) this._closeCheckModal();
      });
    }

    const closeBtn = root.getElementById("btnCloseModal");
    if (closeBtn) {
      closeBtn.addEventListener("click", () => this._closeCheckModal());
    }

    const copyBtn = root.getElementById("btnCopyError");
    if (copyBtn) {
      copyBtn.addEventListener("click", () => {
        if (navigator.clipboard && navigator.clipboard.writeText) {
          navigator.clipboard.writeText(m.errors).catch(() => {});
        }
        this._checkModal = { ...this._checkModal, copied: true };
        this._renderOverlay();
      });
    }

    const reloadBtn = root.getElementById("btnReloadYaml");
    if (reloadBtn) {
      reloadBtn.addEventListener("click", () => {
        this._hass.callService("script", "ha_git_reload_yaml");
        this._checkModal = {
          ...this._checkModal,
          confirmAction: "",
          actionMsg: "Reloaded YAML automations, scripts, scenes & themes.",
        };
        this._renderOverlay();
      });
    }

    const restartBtn = root.getElementById("btnRestartHa");
    if (restartBtn) {
      restartBtn.addEventListener("click", () => {
        if (this._checkModal.confirmAction !== "restart") {
          this._checkModal = { ...this._checkModal, confirmAction: "restart" };
          this._renderOverlay();
          return;
        }
        this._hass.callService("homeassistant", "restart");
        this._checkModal = {
          ...this._checkModal,
          confirmAction: "",
          actionMsg: "Restarting Home Assistant Core...",
        };
        this._renderOverlay();
      });
    }

    const rollbackBtn = root.getElementById("btnRollbackPull");
    if (rollbackBtn) {
      rollbackBtn.addEventListener("click", () => {
        if (this._checkModal.confirmAction !== "rollback") {
          this._checkModal = { ...this._checkModal, confirmAction: "rollback" };
          this._renderOverlay();
          return;
        }
        this._hass.callService("script", "ha_git_rollback");
        this._closeCheckModal();
      });
    }

    const recheckBtn = root.getElementById("btnRecheck");
    if (recheckBtn) {
      recheckBtn.addEventListener("click", () => {
        this._lastCheckTs = 0;
        this._runCheckConfig();
      });
    }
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
          <div style="display:flex;gap:6px;flex-wrap:wrap;">
            <button class="mini-btn" id="btnCheckConfig" title="Run Home Assistant Check Config with result popup">&#10003; Check Config</button>
            <button class="mini-btn" id="btnImportDashboards" ${running ? "disabled" : ""} title="Import dashboards/dashboard_*.json from Git HEAD into .storage/ (backups saved; restart HA to apply)">${this._confirmImportDashboards ? "Confirm Import?" : "&#8681; Import Dashboards"}</button>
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

    const btnCheck = this.shadowRoot.getElementById("btnCheckConfig");
    if (btnCheck) {
      btnCheck.addEventListener("click", () => {
        this._lastCheckTs = 0;
        this._runCheckConfig();
      });
    }

    const btnImportDash = this.shadowRoot.getElementById("btnImportDashboards");
    if (btnImportDash) {
      btnImportDash.addEventListener("click", () => {
        if (!this._hass) return;
        if (!this._confirmImportDashboards) {
          this._confirmImportDashboards = true;
          this._render();
          setTimeout(() => {
            if (this._confirmImportDashboards) {
              this._confirmImportDashboards = false;
              this._render();
            }
          }, 5000);
          return;
        }
        this._confirmImportDashboards = false;
        this._hass.callService("script", "ha_git_import_dashboards", {});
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

if (!customElements.get("ha-git-files-card")) {
  customElements.define("ha-git-files-card", HaGitFilesCard);
}

class HaGitBranchCard extends HTMLElement {
  constructor() {
    super();
    this.attachShadow({ mode: "open" });
    this._config = {};
    this._hass = null;
    this._built = false;
    this._value = "";
    this._isOpen = false;
    this._isFiltering = false;
    this._activeIndex = -1;
    this._lastCurrentBranch = "";
    this._lastSig = "";
  }

  setConfig(config) {
    this._config = {
      entity: "sensor.ha_git_status",
      activity_entity: "sensor.ha_git_activity",
      title: "Target Branch",
      max_height: 220,
      ...(config || {}),
    };
    this._ensureBuilt();
    this._syncUI();
  }

  getCardSize() {
    return 3;
  }

  getGridOptions() {
    return { columns: 12, min_columns: 6 };
  }

  set hass(hass) {
    this._hass = hass;
    this._ensureBuilt();
    const { branch, branches, running } = this._getState();
    // If the repo switched branches (e.g., after pull/checkout/create), clear
    // the typed selection if it matched the newly active branch.
    if (branch && branch !== this._lastCurrentBranch) {
      if (this._normalize(this._value) === branch) {
        this._value = "";
        this._isFiltering = false;
        const inp = this.shadowRoot.getElementById("branchInput");
        if (inp && this.shadowRoot.activeElement !== inp) {
          inp.value = "";
        }
      }
      this._lastCurrentBranch = branch;
    }
    const sig = `${branch}|${branches.join("\n")}|${running}`;
    if (sig !== this._lastSig) {
      this._lastSig = sig;
      this._syncUI();
    }
  }

  _getState() {
    const st = this._hass?.states?.[this._config.entity];
    const act = this._hass?.states?.[this._config.activity_entity];
    const attrs = st ? st.attributes || {} : {};
    const branch = String(attrs.branch || "main");
    const rawBranches = Array.isArray(attrs.branches) ? attrs.branches : [branch];
    const branches = rawBranches.map((b) => String(b)).filter(Boolean);
    const running = Boolean(act && act.attributes && act.attributes.running);
    return { branch, branches, running };
  }

  _normalize(name) {
    let cleaned = String(name || "").trim();
    for (const prefix of ["refs/remotes/origin/", "refs/heads/", "origin/"]) {
      if (cleaned.startsWith(prefix)) {
        cleaned = cleaned.slice(prefix.length);
        break;
      }
    }
    return cleaned.trim();
  }

  _getFilteredBranches() {
    const { branches } = this._getState();
    const q = this._isFiltering ? this._normalize(this._value).toLowerCase() : "";
    if (!q) return branches;
    return branches.filter((b) => b.toLowerCase().includes(q));
  }

  _ensureBuilt() {
    if (this._built) return;
    this._built = true;
    const maxH = Number(this._config.max_height) || 220;
    this.shadowRoot.innerHTML = `
      <style>
        :host { display: block; }
        ha-card {
          padding: 12px 14px;
          display: flex;
          flex-direction: column;
          gap: 10px;
          box-sizing: border-box;
        }
        .header {
          display: flex;
          align-items: center;
          justify-content: space-between;
          gap: 8px;
          flex-wrap: wrap;
        }
        .title {
          font-size: 14px;
          font-weight: 600;
          color: var(--primary-text-color);
          display: flex;
          align-items: center;
          gap: 6px;
        }
        .cur-badge {
          font-family: var(--code-font-family, monospace);
          font-size: 11px;
          font-weight: 600;
          padding: 2px 8px;
          border-radius: 999px;
          background: rgba(3, 169, 244, 0.16);
          color: var(--info-color, #29b6f6);
          max-width: 100%;
          overflow: hidden;
          text-overflow: ellipsis;
          white-space: nowrap;
        }
        .combo-wrap {
          display: flex;
          align-items: center;
          gap: 4px;
          border: 1px solid var(--divider-color, rgba(255,255,255,0.18));
          border-radius: 10px;
          background: var(--secondary-background-color, rgba(255,255,255,0.04));
          padding: 2px 4px 2px 10px;
          transition: border-color 0.15s ease;
        }
        .combo-wrap:focus-within {
          border-color: var(--primary-color, #03a9f4);
        }
        .combo-input {
          flex: 1;
          min-width: 0;
          border: none;
          outline: none;
          background: transparent;
          color: var(--primary-text-color);
          font-size: 13px;
          font-family: var(--code-font-family, monospace);
          padding: 8px 4px;
        }
        .combo-input::placeholder {
          font-family: inherit;
          color: var(--secondary-text-color);
          opacity: 0.85;
        }
        .icon-btn {
          appearance: none;
          border: none;
          background: transparent;
          color: var(--secondary-text-color);
          cursor: pointer;
          width: 32px;
          height: 32px;
          border-radius: 8px;
          display: inline-flex;
          align-items: center;
          justify-content: center;
          font-size: 14px;
          line-height: 1;
          padding: 0;
          flex-shrink: 0;
        }
        .icon-btn:hover {
          background: rgba(127, 127, 127, 0.18);
          color: var(--primary-text-color);
        }
        .icon-btn.hidden { display: none; }
        .branch-menu {
          display: none;
          flex-direction: column;
          max-height: ${maxH}px;
          overflow-y: auto;
          -webkit-overflow-scrolling: touch;
          border: 1px solid var(--divider-color, rgba(255,255,255,0.14));
          border-radius: 10px;
          background: var(--card-background-color, #1c1c1c);
          padding: 4px;
          gap: 2px;
        }
        .branch-menu.open { display: flex; }
        .branch-meta {
          font-size: 11px;
          color: var(--secondary-text-color);
          padding: 4px 8px;
          border-bottom: 1px solid var(--divider-color, rgba(255,255,255,0.08));
          margin-bottom: 2px;
        }
        .branch-item {
          display: flex;
          align-items: center;
          justify-content: space-between;
          gap: 8px;
          padding: 8px 10px;
          border-radius: 8px;
          cursor: pointer;
          font-family: var(--code-font-family, monospace);
          font-size: 12.5px;
          color: var(--primary-text-color);
          border: none;
          background: transparent;
          text-align: left;
          width: 100%;
          box-sizing: border-box;
        }
        .branch-item:hover,
        .branch-item.active {
          background: rgba(3, 169, 244, 0.16);
        }
        .branch-item.typed-item {
          color: var(--primary-color, #29b6f6);
          border-top: 1px dashed var(--divider-color, rgba(255,255,255,0.14));
          margin-top: 2px;
          padding-top: 9px;
        }
        .branch-name {
          overflow: hidden;
          text-overflow: ellipsis;
          white-space: nowrap;
        }
        .tag {
          font-family: inherit;
          font-size: 10px;
          font-weight: 700;
          padding: 2px 6px;
          border-radius: 999px;
          background: rgba(76, 175, 80, 0.2);
          color: #66bb6a;
          flex-shrink: 0;
        }
        .empty-msg {
          font-size: 12px;
          color: var(--secondary-text-color);
          padding: 8px 10px;
        }
        .actions {
          display: grid;
          grid-template-columns: 1fr 1fr;
          gap: 8px;
        }
        .act-btn {
          appearance: none;
          border: none;
          border-radius: 10px;
          padding: 10px 12px;
          font-size: 13px;
          font-weight: 600;
          cursor: pointer;
          color: #fff;
          width: 100%;
          transition: opacity 0.15s ease;
        }
        .act-btn:hover:not(:disabled) { opacity: 0.9; }
        .act-btn:disabled { opacity: 0.45; cursor: not-allowed; }
        .btn-pull { background: var(--success-color, #43a047); }
        .btn-switch { background: var(--info-color, #039be5); }
      </style>
      <ha-card>
        <div class="header">
          <div class="title" id="cardTitle"></div>
          <span class="cur-badge" id="curBadge"></span>
        </div>
        <div class="combo-wrap">
          <input
            class="combo-input"
            id="branchInput"
            type="text"
            autocomplete="off"
            autocorrect="off"
            autocapitalize="off"
            spellcheck="false"
            aria-label="Filter or type branch name"
          />
          <button type="button" class="icon-btn hidden" id="btnClear" title="Clear">&#10005;</button>
          <button type="button" class="icon-btn" id="btnToggle" title="Show branches">&#9662;</button>
        </div>
        <div class="branch-menu" id="branchMenu" role="listbox"></div>
        <div class="actions">
          <button type="button" class="act-btn btn-pull" id="btnPull">Pull Branch</button>
          <button type="button" class="act-btn btn-switch" id="btnSwitch">Switch Branch</button>
        </div>
      </ha-card>
    `;

    const input = this.shadowRoot.getElementById("branchInput");
    const btnClear = this.shadowRoot.getElementById("btnClear");
    const btnToggle = this.shadowRoot.getElementById("btnToggle");
    const menu = this.shadowRoot.getElementById("branchMenu");
    const btnPull = this.shadowRoot.getElementById("btnPull");
    const btnSwitch = this.shadowRoot.getElementById("btnSwitch");

    input.addEventListener("focus", () => {
      this._isOpen = true;
      this._activeIndex = -1;
      this._renderMenu();
    });

    input.addEventListener("input", (e) => {
      this._value = e.target.value;
      this._isOpen = true;
      this._isFiltering = this._value.trim().length > 0;
      this._activeIndex = -1;
      this._syncButtonsAndClear();
      this._renderMenu();
    });

    input.addEventListener("keydown", (e) => {
      const items = Array.from(menu.querySelectorAll(".branch-item"));
      if (e.key === "ArrowDown") {
        e.preventDefault();
        if (!this._isOpen) {
          this._isOpen = true;
          this._renderMenu();
          return;
        }
        if (items.length > 0) {
          this._activeIndex = (this._activeIndex + 1) % items.length;
          this._highlightActiveItem();
        }
      } else if (e.key === "ArrowUp") {
        e.preventDefault();
        if (items.length > 0) {
          this._activeIndex = this._activeIndex <= 0 ? items.length - 1 : this._activeIndex - 1;
          this._highlightActiveItem();
        }
      } else if (e.key === "Enter") {
        if (this._isOpen && this._activeIndex >= 0 && items[this._activeIndex]) {
          e.preventDefault();
          this._selectBranch(items[this._activeIndex].dataset.branch || "");
        } else if (this._isOpen) {
          e.preventDefault();
          this._isOpen = false;
          this._isFiltering = false;
          this._renderMenu();
        }
      } else if (e.key === "Escape") {
        this._isOpen = false;
        this._activeIndex = -1;
        this._renderMenu();
      }
    });

    input.addEventListener("blur", () => {
      setTimeout(() => {
        if (!this.shadowRoot.activeElement || !menu.contains(this.shadowRoot.activeElement)) {
          this._isOpen = false;
          this._activeIndex = -1;
          this._renderMenu();
        }
      }, 150);
    });

    btnClear.addEventListener("mousedown", (e) => e.preventDefault());
    btnClear.addEventListener("click", () => {
      this._value = "";
      this._isFiltering = false;
      this._isOpen = true;
      this._activeIndex = -1;
      input.value = "";
      input.focus();
      this._syncButtonsAndClear();
      this._renderMenu();
    });

    btnToggle.addEventListener("mousedown", (e) => e.preventDefault());
    btnToggle.addEventListener("click", () => {
      this._isOpen = !this._isOpen;
      if (this._isOpen) {
        this._isFiltering = false;
        this._activeIndex = -1;
      }
      this._renderMenu();
    });

    menu.addEventListener("mousedown", (e) => {
      // Keep input from blurring before click fires on mobile/desktop
      e.preventDefault();
    });

    menu.addEventListener("click", (e) => {
      const btn = e.target.closest(".branch-item");
      if (!btn) return;
      this._selectBranch(btn.dataset.branch || "");
    });

    btnPull.addEventListener("click", () => this._runBranchAction("ha_git_pull"));
    btnSwitch.addEventListener("click", () => this._runBranchAction("ha_git_checkout"));
  }

  _selectBranch(branchName) {
    const cleaned = this._normalize(branchName);
    const input = this.shadowRoot.getElementById("branchInput");
    this._value = cleaned;
    this._isFiltering = false;
    this._isOpen = false;
    this._activeIndex = -1;
    if (input) input.value = cleaned;
    this._syncButtonsAndClear();
    this._renderMenu();
  }

  _runBranchAction(scriptName) {
    if (!this._hass) return;
    const { branch, running } = this._getState();
    if (running) return;
    const target = this._normalize(this._value) || branch;
    if (!target || target === "unknown") return;
    this._isOpen = false;
    this._renderMenu();
    this._hass.callService("script", scriptName, { git_branch: target });
  }

  _syncUI() {
    if (!this._built) return;
    const { branch } = this._getState();
    const titleEl = this.shadowRoot.getElementById("cardTitle");
    const badgeEl = this.shadowRoot.getElementById("curBadge");
    const input = this.shadowRoot.getElementById("branchInput");
    if (titleEl) titleEl.textContent = this._config.title || "Target Branch";
    if (badgeEl) badgeEl.textContent = `current: ${branch}`;
    if (input) {
      input.placeholder = `Filter or type branch (default: ${branch})...`;
    }
    this._syncButtonsAndClear();
    this._renderMenu();
  }

  _syncButtonsAndClear() {
    const { branch, running } = this._getState();
    const btnClear = this.shadowRoot.getElementById("btnClear");
    const btnPull = this.shadowRoot.getElementById("btnPull");
    const btnSwitch = this.shadowRoot.getElementById("btnSwitch");
    const target = this._normalize(this._value) || branch;
    const disabled = running || !target || target === "unknown";
    if (btnClear) btnClear.classList.toggle("hidden", !this._value);
    if (btnPull) {
      btnPull.disabled = disabled;
      btnPull.textContent = running ? "Running..." : "Pull Branch";
    }
    if (btnSwitch) {
      btnSwitch.disabled = disabled;
      btnSwitch.textContent = running ? "Running..." : "Switch Branch";
    }
  }

  _renderMenu() {
    const menu = this.shadowRoot.getElementById("branchMenu");
    const btnToggle = this.shadowRoot.getElementById("btnToggle");
    if (!menu) return;
    menu.classList.toggle("open", this._isOpen);
    if (btnToggle) btnToggle.innerHTML = this._isOpen ? "&#9652;" : "&#9662;";
    if (!this._isOpen) return;

    const { branch, branches } = this._getState();
    const filtered = this._getFilteredBranches();
    const typed = this._normalize(this._value);
    const hasExact = typed ? branches.some((b) => b === typed) : true;

    let html = `<div class="branch-meta">${
      this._isFiltering
        ? `Showing ${filtered.length} of ${branches.length} branches`
        : `${branches.length} known branch${branches.length === 1 ? "" : "es"} — type to filter`
    }</div>`;

    if (filtered.length === 0 && !typed) {
      html += `<div class="empty-msg">No branches loaded yet. Tap Fetch &amp; Refresh.</div>`;
    } else {
      for (const b of filtered) {
        const isCurrent = b === branch;
        html += `
          <button type="button" class="branch-item" data-branch="${this._escape(b)}" role="option">
            <span class="branch-name">${this._escape(b)}</span>
            ${isCurrent ? `<span class="tag">current</span>` : ""}
          </button>
        `;
      }
    }

    if (typed && !hasExact) {
      html += `
        <button type="button" class="branch-item typed-item" data-branch="${this._escape(typed)}" role="option">
          <span class="branch-name">Use typed: ${this._escape(typed)}</span>
          <span class="tag">custom</span>
        </button>
      `;
    }

    menu.innerHTML = html;
    this._highlightActiveItem();
  }

  _highlightActiveItem() {
    const menu = this.shadowRoot.getElementById("branchMenu");
    if (!menu) return;
    const items = menu.querySelectorAll(".branch-item");
    items.forEach((el, idx) => {
      const active = idx === this._activeIndex;
      el.classList.toggle("active", active);
      if (active) el.scrollIntoView({ block: "nearest" });
    });
  }

  _escape(str) {
    return String(str ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }
}

if (!customElements.get("ha-git-branch-card")) {
  customElements.define("ha-git-branch-card", HaGitBranchCard);
}

window.customCards = window.customCards || [];
if (!window.customCards.some((c) => c.type === "ha-git-files-card")) {
  window.customCards.push({
    type: "ha-git-files-card",
    name: "HA Git Files Checkbox Card",
    description: "Multi-select checkbox file picker with Select All, folders, and Commit & Push.",
  });
}
if (!window.customCards.some((c) => c.type === "ha-git-branch-card")) {
  window.customCards.push({
    type: "ha-git-branch-card",
    name: "HA Git Branch Picker Card",
    description: "Searchable and typeable Git branch combobox with Pull and Switch actions.",
  });
}
