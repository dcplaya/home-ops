/**
 * plex-media-card.js
 * Custom Home Assistant Lovelace card for Drew & Cara's Plex Media Hub:
 *  - Profile switcher (Both / Drew / Cara)
 *  - Live "Now Playing" hero (Tautulli + Home Assistant media_player.plex_* fallback & controls)
 *  - Living Room Media Mode lighting deck (turns off fan light + sets ceiling can lights to
 *    curated movie-watching color presets & brightness + Restore Normal)
 *  - One-tap "Turn Off All Other Indoor Lights" button with live active-room counter
 *  - Basic Plex watch stats (movies, shows/episodes, total hours, 30-day plays + Drew vs Cara split)
 *  - Searchable, filterable Movies & Shows Watch History (All / Movies / TV Shows)
 *
 * Install:
 *   1. File syncs to /config/www/plex-media-card.js
 *   2. Settings -> Dashboards -> ⋮ -> Resources -> Add Resource:
 *        URL: /local/plex-media-card.js?v=1
 *        Type: JavaScript Module
 */

const MEDIA_PRESETS = [
  {
    name: "Cinema Amber",
    short: "Amber",
    swatch: "#ff8a2b",
    glow: "rgba(255, 138, 43, 0.35)",
    desc: "Warm low-glare glow",
  },
  {
    name: "Midnight Indigo",
    short: "Indigo",
    swatch: "#3b5bdb",
    glow: "rgba(59, 91, 219, 0.35)",
    desc: "Deep cinema bias",
  },
  {
    name: "Sunset Violet",
    short: "Violet",
    swatch: "#a844d4",
    glow: "rgba(168, 68, 212, 0.35)",
    desc: "Cozy theater tint",
  },
  {
    name: "Warm Candlelight",
    short: "Candle",
    swatch: "#ffbe76",
    glow: "rgba(255, 190, 118, 0.35)",
    desc: "2200K warm dim",
  },
  {
    name: "Theater Dark",
    short: "Dark",
    swatch: "#1f2430",
    glow: "rgba(148, 163, 184, 0.25)",
    desc: "All lights off",
  },
];

const POSTER_PALETTES = [
  ["#2a1b3d", "#6c3483", "#e5a00d"],
  ["#0f2027", "#203a43", "#2c5364"],
  ["#1f1c2c", "#523a78", "#928dab"],
  ["#2c1618", "#7b2d26", "#e07a5f"],
  ["#102542", "#1d4e89", "#00b2ca"],
  ["#1b2a1e", "#2d6a4f", "#74c69d"],
];

class PlexMediaCard extends HTMLElement {
  constructor() {
    super();
    this.attachShadow({ mode: "open" });
    this._config = {};
    this._hass = null;
    this._profile = "both"; // both | drew | cara
    this._upNextFilter = "all"; // all | in_progress | next_up
    this._mediaFilter = "all"; // all | movie | episode
    this._search = "";
    this._lastSig = "";
    this._refreshing = false;
    this._pendingBrightness = null;
    this._playModalItem = null;
    this._playTargetId = "shield_plex";
    this._playResume = true;
    this._playMediaMode = false;
    this._playLaunching = false;
    this._renderedUpNext = [];
    this._renderedWatched = [];
    this._optimisticPlayback = {}; // sessionKey -> { state, ts }
    this._onKeyDown = (e) => {
      if (e.key === "Escape" && this._playModalItem) {
        this._playModalItem = null;
        this._playLaunching = false;
        this._render();
      }
    };
  }

  connectedCallback() {
    window.addEventListener("keydown", this._onKeyDown);
  }

  disconnectedCallback() {
    window.removeEventListener("keydown", this._onKeyDown);
  }

  setConfig(config) {
    const defaultTargets = [
      {
        id: "shield_plex",
        name: "NVIDIA Shield TV",
        room: "Living Room",
        method: "Plex App (Native • No Cast)",
        script: "plex_play_on_shield",
        plex_entity: "",
        remote_entity: "",
        device_entity: "media_player.shield_2",
      },
    ];
    this._config = {
      title: "Plex Media Hub",
      hub_entity: "sensor.plex_media_hub",
      media_mode_entity: "input_boolean.living_room_media_mode",
      preset_entity: "input_select.living_room_media_preset",
      brightness_entity: "input_number.living_room_media_brightness",
      fan_light_entity: "light.living_room_fan_light_light",
      ceiling_light_entity: "light.grouplivingroomcanlights",
      other_lights_sensor: "sensor.other_indoor_lights_on",
      play_targets: defaultTargets,
      ...config,
    };
    if (!Array.isArray(this._config.play_targets) || !this._config.play_targets.length) {
      this._config.play_targets = defaultTargets;
    }
    this._playTargetId = this._config.play_targets[0].id;
    this._lastSig = "";
    this._render();
  }

  set hass(hass) {
    this._hass = hass;
    const sig = this._computeSignature();
    if (sig !== this._lastSig) {
      this._lastSig = sig;
      this._render();
    }
  }

  getCardSize() {
    return 10;
  }

  _getState(entityId) {
    return this._hass?.states?.[entityId] || null;
  }

  _findShieldPlexClient(target) {
    if (!this._hass?.states) return "";
    if (target?.plex_entity) {
      const st = this._hass.states[target.plex_entity];
      if (st && st.state !== "unavailable" && st.state !== "unknown") {
        return target.plex_entity;
      }
    }
    for (const [eid, st] of Object.entries(this._hass.states)) {
      if (!eid.startsWith("media_player.plex_")) continue;
      if (st.state === "unavailable" || st.state === "unknown") continue;
      const hay = `${eid} ${st.attributes?.friendly_name || ""}`.toLowerCase();
      if (hay.includes("shield") || hay.includes("android")) {
        return eid;
      }
    }
    return "";
  }

  _openPlayModal(item) {
    if (!item) return;
    const pct = Number(item.progress_percent || 0);
    this._playModalItem = item;
    this._playTargetId = this._config.play_targets[0]?.id || "shield_plex";
    this._playResume = pct >= 5 && pct < 90;
    this._playMediaMode = false;
    this._playLaunching = false;
    this._lastSig = this._computeSignature();
    this._render();
  }

  _getLiveHaPlexPlayers() {
    if (!this._hass?.states) return [];
    const results = [];
    for (const [eid, st] of Object.entries(this._hass.states)) {
      if (!eid.startsWith("media_player.")) continue;
      const isPlex = eid.includes("plex") || eid === "media_player.shield_2";
      if (!isPlex) continue;
      if (st.state === "playing" || st.state === "paused" || st.state === "buffering") {
        const attr = st.attributes || {};
        const contentType = String(attr.media_content_type || "").toLowerCase();
        const isEpisode = contentType === "tvshow" || contentType === "episode" || Boolean(attr.media_series_title);
        const season = Number(attr.media_season || 0);
        const ep = Number(attr.media_episode || 0);
        const epCode =
          isEpisode && season && ep
            ? `S${String(season).padStart(2, "0")}E${String(ep).padStart(2, "0")}`
            : "";
        const durationSec = Number(attr.media_duration || 0);
        const posSec = Number(attr.media_position || 0);
        const pct = durationSec > 0 ? Math.min(100, Math.round((posSec / durationSec) * 100)) : 0;

        results.push({
          entity_id: eid,
          media_type: isEpisode ? "episode" : "movie",
          title: attr.media_title || attr.friendly_name || "Now Playing",
          show_title: isEpisode ? attr.media_series_title || "" : "",
          episode_code: epCode,
          year: attr.media_year || null,
          state: st.state,
          user: attr.username || "Living Room",
          profile: String(attr.username || "").toLowerCase().includes("cara") ? "cara" : "drew",
          player: attr.friendly_name || eid.replace("media_player.", ""),
          progress_percent: pct,
          elapsed_min: Math.round(posSec / 60),
          duration_min: Math.round(durationSec / 60),
          resolution: "",
          decision: "",
          entity_picture: attr.entity_picture || "",
        });
      }
    }
    return results;
  }

  _resolveSessionControl(sess, haSessions, totalSessions) {
    const sessTitle = String(sess.title || "").toLowerCase().trim();
    const sessShow = String(sess.show_title || "").toLowerCase().trim();
    const sessPlayer = String(sess.player || "").toLowerCase().trim();
    const isShieldSess =
      sessPlayer.includes("shield") || sessPlayer.includes("android") || sessPlayer.includes("living room");

    // 1. Exact/title match among active HA media_player sessions
    let matched = haSessions.find((hp) => {
      const ht = String(hp.title || "").toLowerCase().trim();
      const hs = String(hp.show_title || "").toLowerCase().trim();
      return (sessTitle && ht && ht === sessTitle) || (sessShow && hs && hs === sessShow);
    });

    // 2. Bidirectional player name match among active HA sessions
    if (!matched && sessPlayer) {
      matched = haSessions.find((hp) => {
        const hpName = `${hp.entity_id} ${hp.player || ""}`.toLowerCase();
        return (
          hpName.includes(sessPlayer) ||
          (hp.player && sessPlayer.includes(String(hp.player).toLowerCase())) ||
          (isShieldSess && (hpName.includes("shield") || hpName.includes("android")))
        );
      });
    }

    // 3. Single active stream + single active HA Plex player -> pair them
    if (!matched && totalSessions === 1 && haSessions.length === 1) {
      matched = haSessions[0];
    }

    if (matched) {
      return {
        entity_id: matched.entity_id,
        control_kind: "media_player",
        live_state: matched.state === "paused" ? "paused" : "playing",
        entity_picture: matched.entity_picture || "",
      };
    }

    if (!this._hass?.states) {
      return { entity_id: sess.entity_id || "", control_kind: sess.entity_id ? "media_player" : "", live_state: "", entity_picture: "" };
    }

    // 4. Online native media_player.plex_* matching player name (even if state is idle/on)
    const plexPlayers = Object.entries(this._hass.states).filter(
      ([eid, st]) =>
        eid.startsWith("media_player.plex_") &&
        st.state !== "unavailable" &&
        st.state !== "unknown"
    );
    const plexMatch = plexPlayers.find(([eid, st]) => {
      const hay = `${eid} ${st.attributes?.friendly_name || ""}`.toLowerCase();
      return (
        (sessPlayer && hay.includes(sessPlayer)) ||
        (isShieldSess && (hay.includes("shield") || hay.includes("android")))
      );
    });
    if (plexMatch) {
      const [eid, st] = plexMatch;
      return {
        entity_id: eid,
        control_kind: "media_player",
        live_state: st.state === "paused" || st.state === "playing" ? st.state : "",
        entity_picture: st.attributes?.entity_picture || "",
      };
    }

    // 5. Shield Android TV fallback: media_player.shield_2 / media_player.*shield* or remote.*shield*
    if (isShieldSess) {
      const shieldMp = Object.entries(this._hass.states).find(
        ([eid, st]) =>
          eid.startsWith("media_player.") &&
          !eid.startsWith("media_player.plex_") &&
          eid.toLowerCase().includes("shield") &&
          st.state !== "unavailable" &&
          st.state !== "unknown"
      );
      if (shieldMp) {
        const [eid, st] = shieldMp;
        return {
          entity_id: eid,
          control_kind: "media_player",
          live_state: st.state === "paused" || st.state === "playing" ? st.state : "",
          entity_picture: st.attributes?.entity_picture || "",
        };
      }
      const shieldRemote = Object.entries(this._hass.states).find(
        ([eid, st]) =>
          eid.startsWith("remote.") &&
          eid.toLowerCase().includes("shield") &&
          st.state !== "unavailable" &&
          st.state !== "unknown"
      );
      if (shieldRemote) {
        return {
          entity_id: shieldRemote[0],
          control_kind: "remote",
          live_state: "",
          entity_picture: "",
        };
      }
    }

    // 6. If only one online media_player.plex_* exists on HA, use it as fallback
    if (totalSessions === 1 && plexPlayers.length === 1) {
      const [eid, st] = plexPlayers[0];
      return {
        entity_id: eid,
        control_kind: "media_player",
        live_state: st.state === "paused" || st.state === "playing" ? st.state : "",
        entity_picture: st.attributes?.entity_picture || "",
      };
    }

    return {
      entity_id: sess.entity_id || "",
      control_kind: sess.entity_id ? "media_player" : "",
      live_state: "",
      entity_picture: "",
    };
  }

  _getNowPlaying() {
    const hub = this._getState(this._config.hub_entity);
    const tautulliSessions = Array.isArray(hub?.attributes?.now_playing)
      ? hub.attributes.now_playing
      : [];
    const haSessions = this._getLiveHaPlexPlayers();
    const nowMs = Date.now();

    if (tautulliSessions.length > 0) {
      return tautulliSessions.map((sess, idx) => {
        const ctrl = this._resolveSessionControl(sess, haSessions, tautulliSessions.length);
        const sKey = String(sess.session_key || ctrl.entity_id || idx);
        const opt = this._optimisticPlayback[sKey];
        const useOpt = opt && nowMs - opt.ts < 12000;
        const resolvedState = useOpt
          ? opt.state
          : ctrl.live_state || sess.state || "playing";
        return {
          ...sess,
          session_key: sKey,
          state: resolvedState,
          entity_id: ctrl.entity_id || sess.entity_id || "",
          control_kind: ctrl.control_kind || (sess.entity_id ? "media_player" : ""),
          poster_url: sess.poster_url || ctrl.entity_picture || sess.entity_picture || "",
          entity_picture: ctrl.entity_picture || sess.entity_picture || "",
        };
      });
    }
    return haSessions.map((hp) => ({
      ...hp,
      session_key: hp.entity_id,
      control_kind: "media_player",
    }));
  }

  _computeSignature() {
    const hub = this._getState(this._config.hub_entity);
    const mm = this._getState(this._config.media_mode_entity);
    const preset = this._getState(this._config.preset_entity);
    const bright = this._getState(this._config.brightness_entity);
    const fan = this._getState(this._config.fan_light_entity);
    const can = this._getState(this._config.ceiling_light_entity);
    const other = this._getState(this._config.other_lights_sensor);
    const haPlaying = this._getLiveHaPlexPlayers()
      .map((p) => `${p.entity_id}:${p.state}:${p.title}:${p.progress_percent}`)
      .join(",");

    const hubNow = Array.isArray(hub?.attributes?.now_playing) ? hub.attributes.now_playing : [];
    const hubUp = Array.isArray(hub?.attributes?.up_next) ? hub.attributes.up_next : [];
    const hubWatched = Array.isArray(hub?.attributes?.watched) ? hub.attributes.watched : [];
    const posterCount =
      hubNow.filter((x) => x.poster_url).length +
      hubUp.filter((x) => x.poster_url).length +
      hubWatched.filter((x) => x.poster_url).length;

    return JSON.stringify({
      h: hub?.state,
      hu: hub?.attributes?.updated,
      hc: hub?.attributes?.configured,
      hn: hubNow.length,
      hu_next: hubUp.length,
      hw: hubWatched.length,
      pc: posterCount,
      mm: mm?.state,
      pr: preset?.state,
      br: bright?.state,
      fn: fan?.state,
      cn: can?.state,
      cb: can?.attributes?.brightness,
      cr: can?.attributes?.rgb_color,
      ot: other?.state,
      or: other?.attributes?.active_rooms,
      hp: haPlaying,
      prof: this._profile,
      unf: this._upNextFilter,
      filt: this._mediaFilter,
      ref: this._refreshing,
      mdl: this._playModalItem ? this._playModalItem.id : "",
      pl: this._playLaunching,
    });
  }

  _esc(val) {
    return String(val ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  _paletteForTitle(title) {
    let hash = 0;
    const str = String(title || "Plex");
    for (let i = 0; i < str.length; i += 1) {
      hash = (hash * 31 + str.charCodeAt(i)) >>> 0;
    }
    return POSTER_PALETTES[hash % POSTER_PALETTES.length];
  }

  _initialsForTitle(title) {
    const words = String(title || "PX")
      .replace(/[^A-Za-z0-9\s]/g, "")
      .trim()
      .split(/\s+/)
      .filter(Boolean);
    if (!words.length) return "PX";
    if (words.length === 1) return words[0].slice(0, 2).toUpperCase();
    return (words[0][0] + words[1][0]).toUpperCase();
  }

  _call(domain, service, data = {}) {
    if (!this._hass) return;
    this._hass.callService(domain, service, data);
  }

  _formatTimeRemaining(elapsedMin, durationMin) {
    if (!durationMin || durationMin <= 0) return "";
    const left = Math.max(0, durationMin - (elapsedMin || 0));
    if (left >= 60) {
      const h = Math.floor(left / 60);
      const m = left % 60;
      return `${h}h ${m}m left`;
    }
    return `${left}m left`;
  }

  _renderPoster(item, large = false) {
    const labelTitle = item.show_title || item.title;
    const [c1, c2, c3] = this._paletteForTitle(labelTitle);
    const initials = this._initialsForTitle(labelTitle);
    const cls = large ? "poster-lg" : "poster-sm";
    const imgUrl = item.poster_url || item.entity_picture || "";
    const kindTag = item.media_type === "episode" ? "TV" : "FILM";
    const imgTag = imgUrl
      ? `<img class="poster-img" src="${this._esc(imgUrl)}" alt="" loading="lazy" onerror="this.remove()" />`
      : "";
    return `
      <div class="${cls} poster-art" style="background:linear-gradient(145deg, ${c1}, ${c2});">
        <span class="poster-accent" style="background:${c3};"></span>
        <span class="poster-initials">${this._esc(initials)}</span>
        <span class="poster-kind">${kindTag}</span>
        ${imgTag}
      </div>
    `;
  }

  _renderNowPlaying(sessions) {
    if (!sessions.length) {
      return `
        <div class="now-idle">
          <div class="idle-icon">🎬</div>
          <div class="idle-text">
            <div class="idle-title">Nothing Playing Right Now</div>
            <div class="idle-sub">Start a movie or show on Plex — tap <strong>Media Mode</strong> to dim the living room for movie night.</div>
          </div>
        </div>
      `;
    }

    return sessions
      .map((s) => {
        const isPaused = s.state === "paused";
        const heading = s.show_title ? s.show_title : s.title;
        const subtitle = s.show_title
          ? `${s.episode_code ? s.episode_code + " • " : ""}${s.title}`
          : s.year
            ? `Movie • ${s.year}`
            : "Movie";
        const qualityBits = [s.resolution, s.decision].filter(Boolean).join(" • ");
        const rem = this._formatTimeRemaining(s.elapsed_min, s.duration_min);
        const profileClass = s.profile === "cara" ? "badge-cara" : "badge-drew";
        const canControl = Boolean(s.entity_id);
        const disabledAttr = canControl ? "" : "disabled";
        const ctrlTip = canControl
          ? isPaused
            ? "Play / Resume"
            : "Pause"
          : "No controllable Home Assistant player found for this device";
        const controls = `
          <div class="transport">
            <button
              type="button"
              class="btn-icon btn-playpause ${isPaused ? "is-paused" : ""}"
              data-action="play-pause"
              data-entity="${this._esc(s.entity_id || "")}"
              data-kind="${this._esc(s.control_kind || "media_player")}"
              data-session="${this._esc(s.session_key || "")}"
              data-state="${this._esc(s.state || "playing")}"
              title="${this._esc(ctrlTip)}"
              aria-label="${isPaused ? "Play" : "Pause"}"
              ${disabledAttr}
            >
              ${isPaused ? "▶" : "❚❚"}
            </button>
            <button
              type="button"
              class="btn-icon btn-stop"
              data-action="stop"
              data-entity="${this._esc(s.entity_id || "")}"
              data-kind="${this._esc(s.control_kind || "media_player")}"
              data-session="${this._esc(s.session_key || "")}"
              title="${canControl ? "Stop" : "No controllable Home Assistant player found for this device"}"
              aria-label="Stop"
              ${disabledAttr}
            >■</button>
          </div>
        `;

        return `
          <div class="now-card">
            ${this._renderPoster(s, true)}
            <div class="now-body">
              <div class="now-top">
                <span class="pill-live ${isPaused ? "paused" : ""}">
                  <span class="dot"></span>${isPaused ? "Paused" : "Playing"}
                </span>
                <span class="badge-user ${profileClass}">${this._esc(s.user)}</span>
                ${qualityBits ? `<span class="badge-tech">${this._esc(qualityBits)}</span>` : ""}
              </div>
              <div class="now-title">${this._esc(heading)}</div>
              <div class="now-sub">${this._esc(subtitle)}</div>
              <div class="now-meta">
                <span>📺 ${this._esc(s.player)}</span>
                ${rem ? `<span>• ${this._esc(rem)}</span>` : ""}
              </div>
              <div class="progress-row">
                <div class="progress-track">
                  <div class="progress-fill" style="width:${Math.min(100, Math.max(0, Number(s.progress_percent || 0)))}%"></div>
                </div>
                <span class="progress-pct">${Math.round(Number(s.progress_percent || 0))}%</span>
              </div>
            </div>
            ${controls}
          </div>
        `;
      })
      .join("");
  }

  _renderLightingDeck() {
    const mmOn = this._getState(this._config.media_mode_entity)?.state === "on";
    const activePreset =
      this._getState(this._config.preset_entity)?.state || "Cinema Amber";
    const brightnessVal =
      this._pendingBrightness ??
      Math.round(Number(this._getState(this._config.brightness_entity)?.state || 18));

    const fanState = this._getState(this._config.fan_light_entity);
    const fanOn = fanState?.state === "on";

    const canState = this._getState(this._config.ceiling_light_entity);
    const canOn = canState?.state === "on";
    const canPct =
      canOn && canState?.attributes?.brightness != null
        ? Math.round((Number(canState.attributes.brightness) / 255) * 100)
        : 0;
    const canRgb = Array.isArray(canState?.attributes?.rgb_color)
      ? `rgb(${canState.attributes.rgb_color.join(",")})`
      : "#ff8a2b";

    const otherSensor = this._getState(this._config.other_lights_sensor);
    const otherCount = Number(otherSensor?.state || 0);
    const activeRooms = Array.isArray(otherSensor?.attributes?.active_rooms)
      ? otherSensor.attributes.active_rooms
      : [];

    const activePresetObj =
      MEDIA_PRESETS.find((p) => p.name === activePreset) || MEDIA_PRESETS[0];

    const presetButtons = MEDIA_PRESETS.map((p) => {
      const selected = p.name === activePreset;
      return `
        <button
          class="preset-chip ${selected ? "selected" : ""}"
          data-action="select-preset"
          data-preset="${this._esc(p.name)}"
          title="${this._esc(p.name)} — ${this._esc(p.desc)}"
          style="--swatch:${p.swatch};--glow:${p.glow};"
        >
          <span class="swatch"></span>
          <span class="preset-label">${this._esc(p.short)}</span>
        </button>
      `;
    }).join("");

    const roomTags = activeRooms.length
      ? `<div class="other-rooms">${activeRooms
          .slice(0, 5)
          .map((r) => `<span class="room-pill">${this._esc(r)}</span>`)
          .join("")}${activeRooms.length > 5 ? `<span class="room-pill">+${activeRooms.length - 5}</span>` : ""}</div>`
      : `<div class="other-rooms"><span class="room-pill all-clear">All other indoor rooms are off</span></div>`;

    return `
      <div class="lighting-deck">
        <div class="deck-actions">
          <button
            class="btn-media-mode ${mmOn ? "active" : ""}"
            data-action="media-mode"
            style="--mode-glow:${activePresetObj.glow};--mode-accent:${activePresetObj.swatch};"
          >
            <span class="btn-icon-lg">🍿</span>
            <span class="btn-copy">
              <span class="btn-title">${mmOn ? "Media Mode Active" : "Living Room Media Mode"}</span>
              <span class="btn-sub">Fan light off • Ceiling → ${this._esc(activePreset)} (${brightnessVal}%)</span>
            </span>
          </button>
          <button class="btn-normal" data-action="normal-mode" title="Restore normal warm white ceiling lighting">
            ☀️ Normal
          </button>
        </div>

        <div class="device-pills">
          <button class="dev-pill ${fanOn ? "is-on" : ""}" data-action="toggle-fan-light">
            <span class="dev-dot" style="background:${fanOn ? "#fbbf24" : "#475569"};"></span>
            <span>Fan Light</span>
            <strong>${fanOn ? "ON" : "OFF"}</strong>
          </button>
          <button class="dev-pill ${canOn ? "is-on" : ""}" data-action="toggle-can-lights">
            <span class="dev-dot" style="background:${canOn ? canRgb : "#475569"};"></span>
            <span>Ceiling Cans</span>
            <strong>${canOn ? `${canPct}%` : "OFF"}</strong>
          </button>
        </div>

        <div class="preset-section">
          <div class="sub-label">Movie Lighting Color</div>
          <div class="preset-grid">${presetButtons}</div>
        </div>

        <div class="slider-row">
          <span class="sub-label">Ceiling Dim</span>
          <input
            type="range"
            min="5"
            max="60"
            step="1"
            value="${brightnessVal}"
            class="bright-slider"
            data-action="brightness"
            aria-label="Media Mode Ceiling Brightness"
          />
          <span class="bright-val">${brightnessVal}%</span>
        </div>

        <div class="house-off-box">
          <button class="btn-house-off ${otherCount === 0 ? "all-off" : ""}" data-action="other-lights-off">
            <span class="house-left">
              <span>🏠</span>
              <span>Turn Off All Other Indoor Lights</span>
            </span>
            <span class="count-badge">${otherCount > 0 ? `${otherCount} on` : "All off"}</span>
          </button>
          ${roomTags}
        </div>
      </div>
    `;
  }

  _renderStats(statsObj, watchedList) {
    const empty = {
      total_plays: 0,
      total_hours: 0,
      plays_30d: 0,
      hours_30d: 0,
      plays_7d: 0,
      hours_7d: 0,
      recent_movies_count: 0,
      recent_episodes_count: 0,
      recent_shows_count: 0,
    };

    const current = statsObj?.[this._profile] || empty;
    const drewStats = statsObj?.drew || empty;
    const caraStats = statsObj?.cara || empty;

    // Fallback counts from watched list if stats object has zeros
    const filteredWatched =
      this._profile === "both"
        ? watchedList
        : watchedList.filter((w) => w.watched_by === this._profile);
    const moviesCount =
      current.recent_movies_count ||
      new Set(filteredWatched.filter((w) => w.media_type === "movie").map((w) => w.title)).size;
    const showsCount =
      current.recent_shows_count ||
      new Set(filteredWatched.filter((w) => w.media_type === "episode").map((w) => w.show_title)).size;
    const epCount =
      current.recent_episodes_count ||
      filteredWatched.filter((w) => w.media_type === "episode").length;

    const totalCombined = (drewStats.total_plays || 0) + (caraStats.total_plays || 0);
    const drewPct = totalCombined > 0 ? Math.round((drewStats.total_plays / totalCombined) * 100) : 50;
    const caraPct = 100 - drewPct;

    const splitBar =
      this._profile === "both"
        ? `
          <div class="split-card">
            <div class="split-labels">
              <span class="split-drew">Drew • <strong>${drewStats.total_plays}</strong> plays (${drewStats.total_hours}h)</span>
              <span class="split-cara">Cara • <strong>${caraStats.total_plays}</strong> plays (${caraStats.total_hours}h)</span>
            </div>
            <div class="split-bar">
              <div class="split-fill-drew" style="width:${drewPct}%"></div>
              <div class="split-fill-cara" style="width:${caraPct}%"></div>
            </div>
          </div>
        `
        : "";

    return `
      <div class="panel stats-panel">
        <div class="panel-header">
          <span class="panel-title">Watch Stats</span>
          <span class="badge-tech">${this._profile === "both" ? "Drew & Cara" : this._profile === "drew" ? "Drew" : "Cara"}</span>
        </div>
        <div class="stats-grid">
          <div class="stat-tile">
            <div class="stat-label">Total Plays</div>
            <div class="stat-val">${this._esc(current.total_plays)}</div>
            <div class="stat-foot">${this._esc(current.plays_7d)} this week</div>
          </div>
          <div class="stat-tile">
            <div class="stat-label">Watch Time</div>
            <div class="stat-val">${this._esc(current.total_hours)}<span class="unit">h</span></div>
            <div class="stat-foot">${this._esc(current.hours_30d)}h last 30d</div>
          </div>
          <div class="stat-tile">
            <div class="stat-label">Movies</div>
            <div class="stat-val">${this._esc(moviesCount)}</div>
            <div class="stat-foot">Recent watched</div>
          </div>
          <div class="stat-tile">
            <div class="stat-label">TV Shows</div>
            <div class="stat-val">${this._esc(showsCount)}</div>
            <div class="stat-foot">${this._esc(epCount)} episodes</div>
          </div>
        </div>
        ${splitBar}
      </div>
    `;
  }

  _renderUpNext(upNextList) {
    const filtered = upNextList.filter((item) => {
      if (this._profile !== "both" && item.profile !== this._profile) return false;
      if (this._upNextFilter !== "all" && item.kind !== this._upNextFilter) return false;
      return true;
    });
    this._renderedUpNext = filtered;

    if (!filtered.length) {
      return `
        <div class="empty-watched">
          No shows ${this._upNextFilter === "in_progress" ? "in progress" : this._upNextFilter === "next_up" ? "up next" : "currently watching or up next"} for this profile.
        </div>
      `;
    }

    return `
      <div class="upnext-grid">
        ${filtered
          .map((item, idx) => {
            const isInProg = item.kind === "in_progress";
            const userCls = item.profile === "cara" ? "badge-cara" : "badge-drew";
            const pct = Math.min(100, Math.max(0, Number(item.progress_percent || 0)));
            const epLine = `${item.episode_code ? item.episode_code + " • " : ""}${item.episode_title || ""}`;
            const posterItem = {
              media_type: "episode",
              title: item.episode_title || item.show_title,
              show_title: item.show_title,
              poster_url: item.poster_url || "",
            };
            const footer = isInProg
              ? `
                <div class="upnext-progress">
                  <div class="progress-track">
                    <div class="progress-fill" style="width:${pct}%"></div>
                  </div>
                  <span class="upnext-meta-txt">${pct}%${item.remaining_min ? ` • ${item.remaining_min}m left` : ""}</span>
                </div>
              `
              : `
                <div class="upnext-next-meta">
                  <span>${item.last_episode_code ? `Next after ${this._esc(item.last_episode_code)}` : "Ready to watch"}</span>
                  ${item.duration_min ? `<span>• ${this._esc(item.duration_min)}m</span>` : ""}
                </div>
              `;

            return `
              <div
                class="upnext-card clickable-media ${isInProg ? "is-progress" : "is-next"}"
                role="button"
                tabindex="0"
                data-play-source="up_next"
                data-play-index="${idx}"
                title="Click to play on NVIDIA Shield (Plex App)"
              >
                <div class="poster-wrap">
                  ${this._renderPoster(posterItem, false)}
                  <span class="poster-play-badge" aria-hidden="true">▶</span>
                </div>
                <div class="upnext-info">
                  <div class="upnext-badges">
                    <span class="pill-upnext ${isInProg ? "in-progress" : "next-up"}">
                      <span class="dot"></span>${isInProg ? "In Progress" : "Up Next"}
                    </span>
                    <span class="badge-user ${userCls}">${this._esc(item.profile_name || item.profile)}</span>
                  </div>
                  <div class="upnext-show" title="${this._esc(item.show_title)}">${this._esc(item.show_title)}</div>
                  <div class="upnext-ep" title="${this._esc(epLine)}">${this._esc(epLine)}</div>
                  ${footer}
                </div>
              </div>
            `;
          })
          .join("")}
      </div>
    `;
  }

  _renderWatched(watchedList) {
    const query = this._search.trim().toLowerCase();
    const filtered = watchedList.filter((item) => {
      if (this._profile !== "both" && item.watched_by !== this._profile) return false;
      if (this._mediaFilter !== "all" && item.media_type !== this._mediaFilter) return false;
      if (query) {
        const hay = `${item.title} ${item.show_title || ""} ${item.episode_code || ""} ${item.watched_by_name || ""}`.toLowerCase();
        if (!hay.includes(query)) return false;
      }
      return true;
    });
    this._renderedWatched = filtered;

    if (!filtered.length) {
      return `
        <div class="empty-watched">
          No watched ${this._mediaFilter === "movie" ? "movies" : this._mediaFilter === "episode" ? "TV episodes" : "titles"} match this filter yet.
        </div>
      `;
    }

    return `
      <div class="watched-grid">
        ${filtered
          .map((item, idx) => {
            const isEp = item.media_type === "episode";
            const primary = isEp ? item.show_title || item.title : item.title;
            const secondary = isEp
              ? `${item.episode_code ? item.episode_code + " • " : ""}${item.title}`
              : `${item.year || "Movie"} • ${item.duration_min || 0}m`;
            const userCls = item.watched_by === "cara" ? "badge-cara" : "badge-drew";
            const pct = Math.min(100, Math.max(0, Number(item.percent_complete || 0)));

            return `
              <div
                class="watched-item clickable-media"
                role="button"
                tabindex="0"
                data-play-source="watched"
                data-play-index="${idx}"
                title="Click to play on NVIDIA Shield (Plex App)"
              >
                <div class="poster-wrap">
                  ${this._renderPoster(item, false)}
                  <span class="poster-play-badge" aria-hidden="true">▶</span>
                </div>
                <div class="watched-info">
                  <div class="watched-head">
                    <span class="watched-title" title="${this._esc(primary)}">${this._esc(primary)}</span>
                    <span class="badge-user ${userCls}">${this._esc(item.watched_by_name || item.watched_by)}</span>
                  </div>
                  <div class="watched-sub" title="${this._esc(secondary)}">${this._esc(secondary)}</div>
                  <div class="watched-foot">
                    <span>${this._esc(item.watched_date || "")}</span>
                    <span>${pct >= 90 ? "✓ Watched" : `${pct}%`}</span>
                  </div>
                  <div class="mini-bar">
                    <div class="mini-fill" style="width:${pct}%"></div>
                  </div>
                </div>
              </div>
            `;
          })
          .join("")}
      </div>
    `;
  }

  _renderPlayModal() {
    const item = this._playModalItem;
    if (!item) return "";

    const isEp = item.media_type === "episode" || Boolean(item.show_title);
    const primary = isEp ? item.show_title || item.title : item.title;
    const epTitle = item.episode_title || item.title || "";
    const secondary = isEp
      ? `${item.episode_code ? item.episode_code + " • " : ""}${epTitle}`
      : `${item.year || "Movie"}${item.duration_min ? ` • ${item.duration_min}m` : ""}`;
    const pct = Number(item.progress_percent || 0);
    const hasResume = pct >= 5 && pct < 90;
    const mmOn = this._getState(this._config.media_mode_entity)?.state === "on";
    const activeTarget =
      this._config.play_targets.find((t) => t.id === this._playTargetId) ||
      this._config.play_targets[0];

    const targetsHtml = this._config.play_targets
      .map((t) => {
        const selected = t.id === activeTarget.id;
        const activeClient = this._findShieldPlexClient(t);
        const statusHtml = activeClient
          ? `<span class="target-status ready"><span class="dot"></span>Plex App Active</span>`
          : `<span class="target-status wake"><span class="dot"></span>Will Launch Plex App</span>`;
        return `
          <button
            type="button"
            class="target-option ${selected ? "selected" : ""}"
            data-select-target="${this._esc(t.id)}"
          >
            <div class="target-icon">📺</div>
            <div class="target-body">
              <div class="target-top">
                <span class="target-name">${this._esc(t.name)}</span>
                <span class="target-app-badge">Plex App</span>
              </div>
              <div class="target-sub">${this._esc(t.room)} • ${this._esc(t.method)}</div>
              <div class="target-meta">${statusHtml}</div>
            </div>
            <div class="target-check" aria-hidden="true">${selected ? "✓" : ""}</div>
          </button>
        `;
      })
      .join("");

    const resumeControls = hasResume
      ? `
        <div class="modal-section">
          <div class="sub-label">Playback Position</div>
          <div class="segmented modal-seg">
            <button type="button" class="seg-btn ${this._playResume ? "active" : ""}" data-resume="true">▶ Resume (${pct}%)</button>
            <button type="button" class="seg-btn ${!this._playResume ? "active" : ""}" data-resume="false">↺ Start Over</button>
          </div>
        </div>
      `
      : "";

    const lightingRow = mmOn
      ? `<div class="modal-hint">🍿 Living Room Media Mode is already active.</div>`
      : `
        <label class="modal-check">
          <input type="checkbox" data-action="modal-media-mode" ${this._playMediaMode ? "checked" : ""} />
          <span>🍿 Also turn on Living Room Media Mode</span>
        </label>
      `;

    const posterItem = {
      media_type: isEp ? "episode" : "movie",
      title: epTitle || primary,
      show_title: isEp ? primary : "",
      poster_url: item.poster_url || item.entity_picture || "",
    };

    return `
      <div class="play-modal-backdrop" data-action="close-modal">
        <div class="play-modal" role="dialog" aria-modal="true" aria-label="Choose where to play">
          <div class="modal-header">
            ${this._renderPoster(posterItem, false)}
            <div class="modal-title-wrap">
              <div class="modal-eyebrow">Play via Plex App (No Cast)</div>
              <div class="modal-title">${this._esc(primary)}</div>
              <div class="modal-sub">${this._esc(secondary)}</div>
            </div>
            <button type="button" class="modal-close" data-action="close-modal" aria-label="Close">✕</button>
          </div>

          <div class="modal-section">
            <div class="sub-label">Where do you want to play?</div>
            <div class="target-list">
              ${targetsHtml}
            </div>
          </div>

          ${resumeControls}
          ${lightingRow}

          <div class="modal-footer">
            <button type="button" class="btn-modal-cancel" data-action="close-modal">Cancel</button>
            <button
              type="button"
              class="btn-modal-play"
              data-action="confirm-play"
              ${this._playLaunching ? "disabled" : ""}
            >
              ${this._playLaunching ? "Launching Plex App…" : `▶ Play on ${this._esc(activeTarget.name)}`}
            </button>
          </div>
        </div>
      </div>
    `;
  }

  _bindEvents() {
    const root = this.shadowRoot;
    if (!root) return;

    root.querySelectorAll("[data-profile]").forEach((btn) => {
      btn.addEventListener("click", () => {
        this._profile = btn.getAttribute("data-profile") || "both";
        this._lastSig = this._computeSignature();
        this._render();
      });
    });

    root.querySelectorAll("[data-upnext-filter]").forEach((btn) => {
      btn.addEventListener("click", () => {
        this._upNextFilter = btn.getAttribute("data-upnext-filter") || "all";
        this._lastSig = this._computeSignature();
        this._render();
      });
    });

    root.querySelectorAll("[data-filter]").forEach((btn) => {
      btn.addEventListener("click", () => {
        this._mediaFilter = btn.getAttribute("data-filter") || "all";
        this._lastSig = this._computeSignature();
        this._render();
      });
    });

    const searchInput = root.querySelector(".search-input");
    if (searchInput) {
      searchInput.addEventListener("input", (e) => {
        this._search = e.target.value || "";
        const wrap = root.querySelector(".watched-wrap");
        const hub = this._getState(this._config.hub_entity);
        const watched = Array.isArray(hub?.attributes?.watched) ? hub.attributes.watched : [];
        if (wrap) {
          wrap.innerHTML = this._renderWatched(watched);
          this._bindPlayCards(wrap);
        }
      });
    }

    this._bindPlayCards(root);

    // Modal controls
    const backdrop = root.querySelector(".play-modal-backdrop");
    if (backdrop) {
      backdrop.addEventListener("click", (e) => {
        if (e.target === backdrop) {
          this._playModalItem = null;
          this._playLaunching = false;
          this._lastSig = this._computeSignature();
          this._render();
        }
      });
    }
    root.querySelectorAll('[data-action="close-modal"]').forEach((btn) => {
      if (btn.classList.contains("play-modal-backdrop")) return;
      btn.addEventListener("click", () => {
        this._playModalItem = null;
        this._playLaunching = false;
        this._lastSig = this._computeSignature();
        this._render();
      });
    });
    root.querySelectorAll("[data-select-target]").forEach((btn) => {
      btn.addEventListener("click", () => {
        this._playTargetId = btn.getAttribute("data-select-target") || this._playTargetId;
        this._render();
      });
    });
    root.querySelectorAll("[data-resume]").forEach((btn) => {
      btn.addEventListener("click", () => {
        this._playResume = btn.getAttribute("data-resume") === "true";
        this._render();
      });
    });
    const mmCheck = root.querySelector('[data-action="modal-media-mode"]');
    if (mmCheck) {
      mmCheck.addEventListener("change", (e) => {
        this._playMediaMode = Boolean(e.target.checked);
      });
    }
    const confirmPlayBtn = root.querySelector('[data-action="confirm-play"]');
    if (confirmPlayBtn) {
      confirmPlayBtn.addEventListener("click", () => {
        const item = this._playModalItem;
        if (!item || this._playLaunching) return;
        const target =
          this._config.play_targets.find((t) => t.id === this._playTargetId) ||
          this._config.play_targets[0];
        const isEp = item.media_type === "episode" || Boolean(item.show_title);

        this._playLaunching = true;
        this._lastSig = this._computeSignature();
        this._render();

        this._call("script", target.script || "plex_play_on_shield", {
          rating_key: String(item.rating_key || ""),
          media_type: isEp ? "episode" : "movie",
          show_title: isEp ? item.show_title || "" : "",
          title: isEp ? item.episode_title || item.title || "" : item.title || "",
          season: Number(item.season || 0),
          episode: Number(item.episode || 0),
          library_name: item.library_name || (isEp ? "TV - Shows" : "Movies"),
          resume: Boolean(this._playResume),
          enable_media_mode: Boolean(this._playMediaMode),
          shield_plex_entity: target.plex_entity || "",
          shield_remote_entity: target.remote_entity || "",
          shield_device_entity: target.device_entity || "",
        });

        window.setTimeout(() => {
          this._playLaunching = false;
          this._playModalItem = null;
          this._lastSig = this._computeSignature();
          this._render();
        }, 900);
      });
    }

    const refreshBtn = root.querySelector('[data-action="refresh"]');
    if (refreshBtn) {
      refreshBtn.addEventListener("click", () => {
        this._refreshing = true;
        this._render();
        this._call("script", "plex_media_refresh");
        window.setTimeout(() => {
          this._refreshing = false;
          this._render();
        }, 1800);
      });
    }

    const mmBtn = root.querySelector('[data-action="media-mode"]');
    if (mmBtn) {
      mmBtn.addEventListener("click", () => {
        const preset =
          this._getState(this._config.preset_entity)?.state || "Cinema Amber";
        const bright = Math.round(
          Number(this._getState(this._config.brightness_entity)?.state || 18)
        );
        this._call("script", "living_room_media_mode", {
          preset,
          brightness_pct: bright,
        });
      });
    }

    const normalBtn = root.querySelector('[data-action="normal-mode"]');
    if (normalBtn) {
      normalBtn.addEventListener("click", () => {
        this._call("script", "living_room_normal_mode");
      });
    }

    root.querySelectorAll('[data-action="select-preset"]').forEach((btn) => {
      btn.addEventListener("click", () => {
        const preset = btn.getAttribute("data-preset");
        if (!preset) return;
        const bright = Math.round(
          Number(this._getState(this._config.brightness_entity)?.state || 18)
        );
        this._call("script", "living_room_media_mode", {
          preset,
          brightness_pct: bright,
        });
      });
    });

    const slider = root.querySelector('[data-action="brightness"]');
    if (slider) {
      slider.addEventListener("input", (e) => {
        const val = Number(e.target.value);
        this._pendingBrightness = val;
        const label = root.querySelector(".bright-val");
        if (label) label.textContent = `${val}%`;
      });
      slider.addEventListener("change", (e) => {
        const val = Number(e.target.value);
        this._pendingBrightness = null;
        this._call("input_number", "set_value", {
          entity_id: this._config.brightness_entity,
          value: val,
        });
        const mmOn = this._getState(this._config.media_mode_entity)?.state === "on";
        if (mmOn) {
          this._call("script", "living_room_media_mode", { brightness_pct: val });
        }
      });
    }

    const fanBtn = root.querySelector('[data-action="toggle-fan-light"]');
    if (fanBtn) {
      fanBtn.addEventListener("click", () => {
        this._call("light", "toggle", { entity_id: this._config.fan_light_entity });
      });
    }

    const canBtn = root.querySelector('[data-action="toggle-can-lights"]');
    if (canBtn) {
      canBtn.addEventListener("click", () => {
        this._call("light", "toggle", { entity_id: this._config.ceiling_light_entity });
      });
    }

    const houseBtn = root.querySelector('[data-action="other-lights-off"]');
    if (houseBtn) {
      houseBtn.addEventListener("click", () => {
        this._call("script", "turn_off_other_indoor_lights");
      });
    }

    root.querySelectorAll('[data-action="play-pause"]').forEach((btn) => {
      btn.addEventListener("click", () => {
        const eid = btn.getAttribute("data-entity");
        const kind = btn.getAttribute("data-kind") || "media_player";
        const sKey = btn.getAttribute("data-session") || eid;
        const curState = btn.getAttribute("data-state") || "playing";
        if (!eid) return;
        const nextState = curState === "paused" ? "playing" : "paused";
        if (sKey) {
          this._optimisticPlayback[sKey] = { state: nextState, ts: Date.now() };
        }
        if (kind === "remote") {
          this._call("remote", "send_command", {
            entity_id: eid,
            command: "MEDIA_PLAY_PAUSE",
          });
        } else {
          this._call("media_player", "media_play_pause", { entity_id: eid });
        }
        this._render();
      });
    });

    root.querySelectorAll('[data-action="stop"]').forEach((btn) => {
      btn.addEventListener("click", () => {
        const eid = btn.getAttribute("data-entity");
        const kind = btn.getAttribute("data-kind") || "media_player";
        if (!eid) return;
        if (kind === "remote") {
          this._call("remote", "send_command", {
            entity_id: eid,
            command: "MEDIA_STOP",
          });
        } else {
          this._call("media_player", "media_stop", { entity_id: eid });
        }
        window.setTimeout(() => {
          this._call("script", "plex_media_refresh");
        }, 1500);
      });
    });
  }

  _bindPlayCards(container) {
    container.querySelectorAll("[data-play-source]").forEach((el) => {
      const open = () => {
        const src = el.getAttribute("data-play-source");
        const idx = Number(el.getAttribute("data-play-index"));
        const list = src === "up_next" ? this._renderedUpNext : this._renderedWatched;
        if (Number.isInteger(idx) && list[idx]) {
          this._openPlayModal(list[idx]);
        }
      };
      el.addEventListener("click", open);
      el.addEventListener("keydown", (e) => {
        if (e.key === "Enter" || e.key === " ") {
          e.preventDefault();
          open();
        }
      });
    });
  }

  _render() {
    if (!this.shadowRoot) return;

    const hub = this._getState(this._config.hub_entity);
    const configured = hub ? hub.attributes?.configured !== false : true;
    const message = hub?.attributes?.message || "";
    const updated = hub?.attributes?.updated || "";
    const stats = hub?.attributes?.stats || {};
    const upNext = Array.isArray(hub?.attributes?.up_next) ? hub.attributes.up_next : [];
    const excludedPlaylists = Array.isArray(hub?.attributes?.excluded_playlists)
      ? hub.attributes.excluded_playlists
      : ["Shuffie Favies"];
    const excludedLabel = excludedPlaylists.length
      ? `Excludes ${excludedPlaylists.join(", ")}`
      : "";
    const watched = Array.isArray(hub?.attributes?.watched) ? hub.attributes.watched : [];
    const nowPlaying = this._getNowPlaying();

    const setupBanner =
      hub && !configured
        ? `<div class="setup-banner">⚙️ <strong>Finish Tautulli Setup:</strong> ${this._esc(message)}</div>`
        : "";

    this.shadowRoot.innerHTML = `
      <style>
        :host {
          display: block;
          container-type: inline-size;
          container-name: plex-card;
          font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Inter, sans-serif;
          color: #f1f5f9;
        }
        * { box-sizing: border-box; }
        .shell {
          background: radial-gradient(circle at top right, rgba(229, 160, 13, 0.12), transparent 38%),
                      radial-gradient(circle at bottom left, rgba(59, 91, 219, 0.12), transparent 42%),
                      #0d1117;
          border: 1px solid rgba(255, 255, 255, 0.08);
          border-radius: 20px;
          padding: 20px;
          box-shadow: 0 20px 50px rgba(0, 0, 0, 0.45);
        }
        .topbar {
          display: flex;
          flex-wrap: wrap;
          align-items: center;
          justify-content: space-between;
          gap: 12px;
          margin-bottom: 18px;
        }
        .brand {
          display: flex;
          align-items: center;
          gap: 12px;
        }
        .brand-mark {
          width: 40px;
          height: 40px;
          border-radius: 12px;
          background: linear-gradient(135deg, #e5a00d, #f97316);
          display: grid;
          place-items: center;
          font-weight: 800;
          color: #111827;
          font-size: 18px;
          box-shadow: 0 6px 20px rgba(229, 160, 13, 0.35);
        }
        .brand h2 {
          margin: 0;
          font-size: 20px;
          font-weight: 700;
          letter-spacing: -0.02em;
        }
        .brand-sub {
          font-size: 12px;
          color: #94a3b8;
          margin-top: 2px;
        }
        .topbar-right {
          display: flex;
          align-items: center;
          gap: 10px;
          flex-wrap: wrap;
        }
        .segmented {
          display: inline-flex;
          background: rgba(255, 255, 255, 0.05);
          border: 1px solid rgba(255, 255, 255, 0.08);
          border-radius: 12px;
          padding: 3px;
          gap: 3px;
        }
        .seg-btn {
          border: none;
          background: transparent;
          color: #cbd5e1;
          padding: 6px 13px;
          border-radius: 9px;
          font-size: 13px;
          font-weight: 600;
          cursor: pointer;
          transition: all 0.16s ease;
        }
        .seg-btn:hover { color: #ffffff; background: rgba(255, 255, 255, 0.06); }
        .seg-btn.active {
          background: linear-gradient(135deg, #e5a00d, #d97706);
          color: #0f172a;
          box-shadow: 0 2px 10px rgba(229, 160, 13, 0.35);
        }
        .btn-refresh {
          border: 1px solid rgba(255, 255, 255, 0.1);
          background: rgba(255, 255, 255, 0.05);
          color: #e2e8f0;
          border-radius: 10px;
          padding: 7px 12px;
          font-size: 12px;
          font-weight: 600;
          cursor: pointer;
        }
        .btn-refresh:hover { background: rgba(255, 255, 255, 0.1); }
        .setup-banner {
          background: rgba(229, 160, 13, 0.12);
          border: 1px solid rgba(229, 160, 13, 0.35);
          color: #fde68a;
          border-radius: 12px;
          padding: 10px 14px;
          font-size: 12.5px;
          margin-bottom: 16px;
        }
        .top-grid {
          display: grid;
          grid-template-columns: 1.25fr 1fr;
          gap: 16px;
          margin-bottom: 18px;
        }
        @media (max-width: 900px) {
          .top-grid { grid-template-columns: 1fr; }
        }
        @container plex-card (max-width: 860px) {
          .top-grid { grid-template-columns: 1fr; }
        }
        .panel {
          background: rgba(255, 255, 255, 0.035);
          border: 1px solid rgba(255, 255, 255, 0.07);
          border-radius: 16px;
          padding: 16px;
        }
        .panel-header {
          display: flex;
          align-items: center;
          justify-content: space-between;
          margin-bottom: 12px;
          gap: 8px;
        }
        .panel-title {
          font-size: 13px;
          font-weight: 700;
          text-transform: uppercase;
          letter-spacing: 0.07em;
          color: #94a3b8;
        }
        .now-card {
          display: flex;
          align-items: center;
          gap: 14px;
          background: rgba(15, 23, 42, 0.72);
          border: 1px solid rgba(229, 160, 13, 0.25);
          border-radius: 14px;
          padding: 12px;
        }
        .now-card + .now-card { margin-top: 10px; }
        .poster-lg {
          width: 72px;
          height: 104px;
          border-radius: 10px;
          flex-shrink: 0;
          position: relative;
          overflow: hidden;
          display: flex;
          flex-direction: column;
          align-items: center;
          justify-content: center;
          box-shadow: 0 8px 20px rgba(0, 0, 0, 0.45);
        }
        .poster-sm {
          width: 46px;
          height: 66px;
          border-radius: 8px;
          flex-shrink: 0;
          position: relative;
          overflow: hidden;
          display: flex;
          flex-direction: column;
          align-items: center;
          justify-content: center;
        }
        .poster-accent {
          position: absolute;
          top: 0;
          left: 0;
          right: 0;
          height: 3px;
        }
        .poster-initials {
          font-weight: 800;
          font-size: 16px;
          letter-spacing: 0.04em;
          color: rgba(255, 255, 255, 0.92);
        }
        .poster-lg .poster-initials { font-size: 22px; }
        .poster-kind {
          font-size: 9px;
          font-weight: 700;
          letter-spacing: 0.1em;
          color: rgba(255, 255, 255, 0.65);
          margin-top: 2px;
        }
        .poster-img {
          position: absolute;
          inset: 0;
          width: 100%;
          height: 100%;
          object-fit: cover;
          display: block;
          border-radius: inherit;
        }
        .now-body { flex: 1; min-width: 0; }
        .now-top {
          display: flex;
          align-items: center;
          gap: 6px;
          flex-wrap: wrap;
          margin-bottom: 6px;
        }
        .pill-live {
          display: inline-flex;
          align-items: center;
          gap: 5px;
          font-size: 11px;
          font-weight: 700;
          color: #4ade80;
          background: rgba(74, 222, 128, 0.14);
          border: 1px solid rgba(74, 222, 128, 0.35);
          padding: 2px 8px;
          border-radius: 999px;
        }
        .pill-live .dot {
          width: 6px;
          height: 6px;
          border-radius: 50%;
          background: #4ade80;
        }
        .pill-live.paused {
          color: #fbbf24;
          background: rgba(251, 191, 36, 0.14);
          border-color: rgba(251, 191, 36, 0.35);
        }
        .pill-live.paused .dot { background: #fbbf24; }
        .badge-user {
          font-size: 11px;
          font-weight: 700;
          padding: 2px 8px;
          border-radius: 999px;
          white-space: nowrap;
        }
        .badge-drew {
          background: rgba(56, 189, 248, 0.16);
          color: #7dd3fc;
          border: 1px solid rgba(56, 189, 248, 0.35);
        }
        .badge-cara {
          background: rgba(244, 114, 182, 0.16);
          color: #f9a8d4;
          border: 1px solid rgba(244, 114, 182, 0.35);
        }
        .badge-tech {
          font-size: 10.5px;
          color: #cbd5e1;
          background: rgba(255, 255, 255, 0.08);
          padding: 2px 7px;
          border-radius: 6px;
        }
        .now-title {
          font-size: 17px;
          font-weight: 700;
          white-space: nowrap;
          overflow: hidden;
          text-overflow: ellipsis;
        }
        .now-sub {
          font-size: 13px;
          color: #cbd5e1;
          margin-top: 2px;
          white-space: nowrap;
          overflow: hidden;
          text-overflow: ellipsis;
        }
        .now-meta {
          font-size: 12px;
          color: #94a3b8;
          margin-top: 6px;
          display: flex;
          gap: 6px;
          flex-wrap: wrap;
        }
        .progress-row {
          display: flex;
          align-items: center;
          gap: 8px;
          margin-top: 9px;
        }
        .progress-track {
          flex: 1;
          height: 6px;
          border-radius: 999px;
          background: rgba(255, 255, 255, 0.1);
          overflow: hidden;
        }
        .progress-fill {
          height: 100%;
          background: linear-gradient(90deg, #e5a00d, #fb923c);
          border-radius: 999px;
        }
        .progress-pct { font-size: 11px; color: #cbd5e1; font-weight: 600; }
        .transport { display: flex; flex-direction: column; gap: 6px; flex-shrink: 0; }
        .btn-icon {
          width: 38px;
          height: 36px;
          border-radius: 10px;
          border: 1px solid rgba(255, 255, 255, 0.14);
          background: rgba(255, 255, 255, 0.07);
          color: #f8fafc;
          cursor: pointer;
          font-size: 14px;
          display: grid;
          place-items: center;
          transition: all 0.15s ease;
        }
        .btn-icon:hover:not(:disabled) {
          background: rgba(229, 160, 13, 0.24);
          border-color: rgba(229, 160, 13, 0.55);
        }
        .btn-playpause.is-paused {
          background: rgba(229, 160, 13, 0.22);
          border-color: rgba(229, 160, 13, 0.6);
          color: #fbbf24;
        }
        .btn-icon:disabled {
          opacity: 0.35;
          cursor: not-allowed;
        }
        .now-idle {
          display: flex;
          align-items: center;
          gap: 14px;
          padding: 20px 14px;
          border-radius: 14px;
          background: rgba(15, 23, 42, 0.55);
          border: 1px dashed rgba(255, 255, 255, 0.12);
        }
        .idle-icon { font-size: 32px; }
        .idle-title { font-size: 15px; font-weight: 700; }
        .idle-sub { font-size: 12.5px; color: #94a3b8; margin-top: 3px; line-height: 1.4; }

        /* Lighting Deck */
        .lighting-deck { display: flex; flex-direction: column; gap: 12px; }
        .deck-actions { display: flex; gap: 8px; }
        .btn-media-mode {
          flex: 1;
          display: flex;
          align-items: center;
          gap: 12px;
          text-align: left;
          padding: 12px 14px;
          border-radius: 14px;
          border: 1px solid rgba(255, 255, 255, 0.12);
          background: rgba(255, 255, 255, 0.05);
          color: #f8fafc;
          cursor: pointer;
          transition: all 0.18s ease;
        }
        .btn-media-mode:hover {
          background: rgba(255, 255, 255, 0.09);
          border-color: var(--mode-accent, #ff8a2b);
        }
        .btn-media-mode.active {
          background: linear-gradient(135deg, rgba(255, 138, 43, 0.22), rgba(15, 23, 42, 0.85));
          border-color: var(--mode-accent, #ff8a2b);
          box-shadow: 0 0 22px var(--mode-glow, rgba(255, 138, 43, 0.35));
        }
        .btn-icon-lg { font-size: 24px; }
        .btn-copy { display: flex; flex-direction: column; min-width: 0; }
        .btn-title { font-size: 14px; font-weight: 700; }
        .btn-sub { font-size: 11.5px; color: #cbd5e1; margin-top: 2px; }
        .btn-normal {
          border: 1px solid rgba(255, 255, 255, 0.1);
          background: rgba(255, 255, 255, 0.05);
          color: #e2e8f0;
          border-radius: 14px;
          padding: 0 14px;
          font-size: 12.5px;
          font-weight: 600;
          cursor: pointer;
          white-space: nowrap;
        }
        .btn-normal:hover { background: rgba(255, 255, 255, 0.11); }
        .device-pills { display: grid; grid-template-columns: 1fr 1fr; gap: 8px; }
        .dev-pill {
          display: flex;
          align-items: center;
          gap: 8px;
          padding: 8px 11px;
          border-radius: 10px;
          border: 1px solid rgba(255, 255, 255, 0.08);
          background: rgba(15, 23, 42, 0.6);
          color: #cbd5e1;
          font-size: 12px;
          cursor: pointer;
        }
        .dev-pill strong { margin-left: auto; color: #f8fafc; }
        .dev-pill:hover { border-color: rgba(255, 255, 255, 0.2); }
        .dev-dot { width: 9px; height: 9px; border-radius: 50%; flex-shrink: 0; }
        .sub-label {
          font-size: 11px;
          font-weight: 600;
          color: #94a3b8;
          text-transform: uppercase;
          letter-spacing: 0.05em;
          margin-bottom: 6px;
        }
        .preset-grid {
          display: grid;
          grid-template-columns: repeat(5, 1fr);
          gap: 6px;
        }
        @media (max-width: 340px) {
          .preset-grid { grid-template-columns: repeat(3, 1fr); }
        }
        @container plex-card (max-width: 340px) {
          .preset-grid { grid-template-columns: repeat(3, 1fr); }
        }
        .preset-chip {
          display: flex;
          flex-direction: column;
          align-items: center;
          gap: 5px;
          padding: 8px 4px;
          border-radius: 10px;
          border: 1px solid rgba(255, 255, 255, 0.08);
          background: rgba(15, 23, 42, 0.55);
          color: #cbd5e1;
          cursor: pointer;
          font-size: 11px;
          font-weight: 600;
          transition: all 0.15s ease;
        }
        .preset-chip:hover { border-color: var(--swatch); color: #fff; }
        .preset-chip.selected {
          border-color: var(--swatch);
          background: rgba(255, 255, 255, 0.08);
          color: #ffffff;
          box-shadow: 0 0 14px var(--glow);
        }
        .swatch {
          width: 18px;
          height: 18px;
          border-radius: 50%;
          background: var(--swatch);
          border: 2px solid rgba(255, 255, 255, 0.25);
        }
        .slider-row {
          display: flex;
          align-items: center;
          gap: 10px;
        }
        .slider-row .sub-label { margin-bottom: 0; white-space: nowrap; }
        .bright-slider {
          flex: 1;
          accent-color: #e5a00d;
          cursor: pointer;
        }
        .bright-val { font-size: 12px; font-weight: 700; width: 34px; text-align: right; }
        .house-off-box {
          padding-top: 8px;
          border-top: 1px solid rgba(255, 255, 255, 0.07);
        }
        .btn-house-off {
          width: 100%;
          display: flex;
          align-items: center;
          justify-content: space-between;
          gap: 10px;
          padding: 11px 14px;
          border-radius: 12px;
          border: 1px solid rgba(248, 113, 113, 0.35);
          background: rgba(239, 68, 68, 0.14);
          color: #fecaca;
          font-size: 13px;
          font-weight: 700;
          cursor: pointer;
          transition: all 0.16s ease;
        }
        .btn-house-off:hover { background: rgba(239, 68, 68, 0.24); }
        .btn-house-off.all-off {
          border-color: rgba(74, 222, 128, 0.3);
          background: rgba(34, 197, 94, 0.1);
          color: #bbf7d0;
        }
        .house-left { display: flex; align-items: center; gap: 8px; }
        .count-badge {
          font-size: 11px;
          padding: 2px 8px;
          border-radius: 999px;
          background: rgba(0, 0, 0, 0.3);
        }
        .other-rooms {
          display: flex;
          flex-wrap: wrap;
          gap: 5px;
          margin-top: 7px;
        }
        .room-pill {
          font-size: 11px;
          padding: 2px 8px;
          border-radius: 999px;
          background: rgba(255, 255, 255, 0.06);
          color: #cbd5e1;
        }
        .room-pill.all-clear { color: #86efac; background: rgba(34, 197, 94, 0.1); }

        /* Currently Watching & Up Next */
        .upnext-panel {
          margin-bottom: 18px;
        }
        .upnext-controls {
          display: flex;
          align-items: center;
          justify-content: space-between;
          flex-wrap: wrap;
          gap: 10px;
          margin-bottom: 14px;
        }
        .upnext-left {
          display: flex;
          align-items: center;
          gap: 10px;
          flex-wrap: wrap;
        }
        .badge-excluded {
          font-size: 11px;
          font-weight: 600;
          color: #94a3b8;
          background: rgba(255, 255, 255, 0.05);
          border: 1px dashed rgba(148, 163, 184, 0.3);
          padding: 3px 9px;
          border-radius: 999px;
          white-space: nowrap;
        }
        .upnext-grid {
          display: grid;
          grid-template-columns: repeat(auto-fill, minmax(280px, 1fr));
          gap: 10px;
        }
        .upnext-card {
          display: flex;
          gap: 12px;
          padding: 11px 12px;
          border-radius: 13px;
          background: rgba(15, 23, 42, 0.72);
          border: 1px solid rgba(255, 255, 255, 0.08);
          transition: border-color 0.15s ease, transform 0.15s ease;
        }
        .upnext-card:hover { transform: translateY(-1px); }
        .upnext-card.is-progress {
          border-color: rgba(229, 160, 13, 0.32);
          background: linear-gradient(135deg, rgba(229, 160, 13, 0.08), rgba(15, 23, 42, 0.78));
        }
        .upnext-card.is-next {
          border-color: rgba(45, 212, 191, 0.28);
          background: linear-gradient(135deg, rgba(20, 184, 166, 0.08), rgba(15, 23, 42, 0.78));
        }
        .upnext-info {
          flex: 1;
          min-width: 0;
          display: flex;
          flex-direction: column;
          justify-content: center;
        }
        .upnext-badges {
          display: flex;
          align-items: center;
          gap: 6px;
          flex-wrap: wrap;
          margin-bottom: 5px;
        }
        .pill-upnext {
          display: inline-flex;
          align-items: center;
          gap: 5px;
          font-size: 10.5px;
          font-weight: 700;
          padding: 2px 7px;
          border-radius: 999px;
        }
        .pill-upnext .dot {
          width: 5px;
          height: 5px;
          border-radius: 50%;
        }
        .pill-upnext.in-progress {
          color: #fbbf24;
          background: rgba(251, 191, 36, 0.15);
          border: 1px solid rgba(251, 191, 36, 0.35);
        }
        .pill-upnext.in-progress .dot { background: #fbbf24; }
        .pill-upnext.next-up {
          color: #5eead4;
          background: rgba(20, 184, 166, 0.15);
          border: 1px solid rgba(45, 212, 191, 0.35);
        }
        .pill-upnext.next-up .dot { background: #2dd4bf; }
        .upnext-show {
          font-size: 14.5px;
          font-weight: 700;
          white-space: nowrap;
          overflow: hidden;
          text-overflow: ellipsis;
        }
        .upnext-ep {
          font-size: 12px;
          color: #cbd5e1;
          margin-top: 2px;
          white-space: nowrap;
          overflow: hidden;
          text-overflow: ellipsis;
        }
        .upnext-progress {
          display: flex;
          align-items: center;
          gap: 8px;
          margin-top: 7px;
        }
        .upnext-meta-txt {
          font-size: 11px;
          color: #fde68a;
          font-weight: 600;
          white-space: nowrap;
        }
        .upnext-next-meta {
          display: flex;
          gap: 6px;
          flex-wrap: wrap;
          font-size: 11px;
          color: #94a3b8;
          margin-top: 6px;
        }

        /* Stats (positioned below Watched History) */
        .stats-panel {
          margin-top: 18px;
        }
        .stats-panel .split-card {
          margin-bottom: 0;
        }
        .stats-grid {
          display: grid;
          grid-template-columns: repeat(4, 1fr);
          gap: 12px;
          margin-bottom: 12px;
        }
        @media (max-width: 720px) {
          .stats-grid { grid-template-columns: repeat(2, 1fr); }
        }
        @container plex-card (max-width: 680px) {
          .stats-grid { grid-template-columns: repeat(2, 1fr); }
        }
        .stat-tile {
          background: rgba(255, 255, 255, 0.035);
          border: 1px solid rgba(255, 255, 255, 0.07);
          border-radius: 14px;
          padding: 14px 16px;
        }
        .stat-label { font-size: 11.5px; color: #94a3b8; font-weight: 600; text-transform: uppercase; letter-spacing: 0.05em; }
        .stat-val { font-size: 26px; font-weight: 800; margin-top: 4px; letter-spacing: -0.02em; }
        .stat-val .unit { font-size: 15px; color: #94a3b8; margin-left: 2px; }
        .stat-foot { font-size: 11.5px; color: #cbd5e1; margin-top: 3px; }
        .split-card {
          background: rgba(255, 255, 255, 0.03);
          border: 1px solid rgba(255, 255, 255, 0.07);
          border-radius: 12px;
          padding: 10px 14px;
          margin-bottom: 18px;
        }
        .split-labels {
          display: flex;
          justify-content: space-between;
          font-size: 12px;
          margin-bottom: 7px;
          flex-wrap: wrap;
          gap: 6px;
        }
        .split-drew { color: #7dd3fc; }
        .split-cara { color: #f9a8d4; }
        .split-bar {
          display: flex;
          height: 7px;
          border-radius: 999px;
          overflow: hidden;
          background: rgba(255, 255, 255, 0.08);
        }
        .split-fill-drew { background: linear-gradient(90deg, #0ea5e9, #38bdf8); }
        .split-fill-cara { background: linear-gradient(90deg, #ec4899, #f472b6); }

        /* Watched History */
        .watched-controls {
          display: flex;
          align-items: center;
          justify-content: space-between;
          flex-wrap: wrap;
          gap: 10px;
          margin-bottom: 14px;
        }
        .search-input {
          background: rgba(15, 23, 42, 0.75);
          border: 1px solid rgba(255, 255, 255, 0.1);
          color: #f1f5f9;
          border-radius: 10px;
          padding: 7px 12px;
          font-size: 13px;
          min-width: 210px;
          outline: none;
        }
        .search-input:focus { border-color: #e5a00d; }
        .watched-grid {
          display: grid;
          grid-template-columns: repeat(auto-fill, minmax(260px, 1fr));
          gap: 10px;
        }
        .watched-item {
          display: flex;
          gap: 11px;
          padding: 10px;
          border-radius: 12px;
          background: rgba(15, 23, 42, 0.65);
          border: 1px solid rgba(255, 255, 255, 0.06);
          transition: border-color 0.15s ease;
        }
        .watched-item:hover { border-color: rgba(229, 160, 13, 0.35); }
        .watched-info { flex: 1; min-width: 0; display: flex; flex-direction: column; justify-content: center; }
        .watched-head { display: flex; align-items: center; justify-content: space-between; gap: 6px; }
        .watched-title {
          font-size: 13.5px;
          font-weight: 700;
          white-space: nowrap;
          overflow: hidden;
          text-overflow: ellipsis;
        }
        .watched-sub {
          font-size: 12px;
          color: #94a3b8;
          margin-top: 2px;
          white-space: nowrap;
          overflow: hidden;
          text-overflow: ellipsis;
        }
        .watched-foot {
          display: flex;
          justify-content: space-between;
          font-size: 11px;
          color: #64748b;
          margin-top: 6px;
        }
        .mini-bar {
          height: 3px;
          border-radius: 999px;
          background: rgba(255, 255, 255, 0.08);
          margin-top: 4px;
          overflow: hidden;
        }
        .mini-fill {
          height: 100%;
          background: #e5a00d;
        }
        .empty-watched {
          text-align: center;
          padding: 24px;
          color: #94a3b8;
          font-size: 13px;
        }
        .footer-meta {
          margin-top: 14px;
          text-align: right;
          font-size: 11px;
          color: #64748b;
        }

        /* Click-to-Play Cards & Target Modal */
        .clickable-media {
          cursor: pointer;
          position: relative;
        }
        .clickable-media:focus-visible {
          outline: 2px solid #e5a00d;
          outline-offset: 2px;
        }
        .poster-wrap {
          position: relative;
          flex-shrink: 0;
        }
        .poster-play-badge {
          position: absolute;
          inset: 0;
          border-radius: 8px;
          background: rgba(7, 10, 15, 0.56);
          display: grid;
          place-items: center;
          color: #fbbf24;
          font-size: 16px;
          opacity: 0;
          transition: opacity 0.16s ease;
        }
        .clickable-media:hover .poster-play-badge,
        .clickable-media:focus-visible .poster-play-badge {
          opacity: 1;
        }
        .play-modal-backdrop {
          position: fixed;
          inset: 0;
          z-index: 9999;
          background: rgba(4, 7, 13, 0.72);
          backdrop-filter: blur(8px);
          -webkit-backdrop-filter: blur(8px);
          display: flex;
          align-items: center;
          justify-content: center;
          padding: 16px;
        }
        .play-modal {
          width: 100%;
          max-width: 440px;
          background: linear-gradient(160deg, #131a27, #0d1117);
          border: 1px solid rgba(229, 160, 13, 0.34);
          border-radius: 18px;
          padding: 18px;
          box-shadow: 0 28px 70px rgba(0, 0, 0, 0.65);
          color: #f1f5f9;
        }
        .modal-header {
          display: flex;
          align-items: center;
          gap: 12px;
          margin-bottom: 16px;
        }
        .modal-title-wrap {
          flex: 1;
          min-width: 0;
        }
        .modal-eyebrow {
          font-size: 10.5px;
          font-weight: 700;
          text-transform: uppercase;
          letter-spacing: 0.08em;
          color: #fbbf24;
          margin-bottom: 2px;
        }
        .modal-title {
          font-size: 17px;
          font-weight: 700;
          white-space: nowrap;
          overflow: hidden;
          text-overflow: ellipsis;
        }
        .modal-sub {
          font-size: 12.5px;
          color: #94a3b8;
          margin-top: 2px;
          white-space: nowrap;
          overflow: hidden;
          text-overflow: ellipsis;
        }
        .modal-close {
          width: 32px;
          height: 32px;
          border-radius: 10px;
          border: 1px solid rgba(255, 255, 255, 0.1);
          background: rgba(255, 255, 255, 0.05);
          color: #cbd5e1;
          cursor: pointer;
          font-size: 14px;
          flex-shrink: 0;
        }
        .modal-close:hover { background: rgba(255, 255, 255, 0.12); color: #fff; }
        .modal-section {
          margin-bottom: 14px;
        }
        .target-list {
          display: flex;
          flex-direction: column;
          gap: 8px;
        }
        .target-option {
          width: 100%;
          display: flex;
          align-items: center;
          gap: 12px;
          text-align: left;
          padding: 12px;
          border-radius: 13px;
          border: 1px solid rgba(255, 255, 255, 0.1);
          background: rgba(15, 23, 42, 0.72);
          color: #f1f5f9;
          cursor: pointer;
          transition: all 0.15s ease;
        }
        .target-option.selected {
          border-color: #e5a00d;
          background: linear-gradient(135deg, rgba(229, 160, 13, 0.16), rgba(15, 23, 42, 0.85));
          box-shadow: 0 0 18px rgba(229, 160, 13, 0.2);
        }
        .target-icon {
          width: 38px;
          height: 38px;
          border-radius: 10px;
          background: rgba(255, 255, 255, 0.06);
          display: grid;
          place-items: center;
          font-size: 19px;
          flex-shrink: 0;
        }
        .target-body { flex: 1; min-width: 0; }
        .target-top {
          display: flex;
          align-items: center;
          gap: 7px;
          flex-wrap: wrap;
        }
        .target-name { font-size: 14px; font-weight: 700; }
        .target-app-badge {
          font-size: 10px;
          font-weight: 700;
          padding: 2px 7px;
          border-radius: 999px;
          background: rgba(229, 160, 13, 0.2);
          color: #fde68a;
          border: 1px solid rgba(229, 160, 13, 0.4);
        }
        .target-sub {
          font-size: 11.5px;
          color: #94a3b8;
          margin-top: 2px;
        }
        .target-meta { margin-top: 5px; }
        .target-status {
          display: inline-flex;
          align-items: center;
          gap: 5px;
          font-size: 11px;
          font-weight: 600;
        }
        .target-status .dot {
          width: 6px;
          height: 6px;
          border-radius: 50%;
        }
        .target-status.ready { color: #4ade80; }
        .target-status.ready .dot { background: #4ade80; }
        .target-status.wake { color: #fbbf24; }
        .target-status.wake .dot { background: #fbbf24; }
        .target-check {
          width: 22px;
          height: 22px;
          border-radius: 50%;
          border: 1px solid rgba(229, 160, 13, 0.5);
          background: rgba(229, 160, 13, 0.18);
          color: #fbbf24;
          display: grid;
          place-items: center;
          font-size: 12px;
          font-weight: 800;
          flex-shrink: 0;
        }
        .modal-seg {
          width: 100%;
        }
        .modal-seg .seg-btn {
          flex: 1;
          text-align: center;
        }
        .modal-check {
          display: flex;
          align-items: center;
          gap: 9px;
          padding: 10px 12px;
          border-radius: 11px;
          background: rgba(255, 255, 255, 0.04);
          border: 1px solid rgba(255, 255, 255, 0.07);
          font-size: 12.5px;
          color: #e2e8f0;
          cursor: pointer;
          margin-bottom: 16px;
        }
        .modal-check input {
          accent-color: #e5a00d;
          width: 15px;
          height: 15px;
          cursor: pointer;
        }
        .modal-hint {
          font-size: 12px;
          color: #86efac;
          padding: 8px 11px;
          border-radius: 10px;
          background: rgba(34, 197, 94, 0.1);
          border: 1px solid rgba(74, 222, 128, 0.25);
          margin-bottom: 16px;
        }
        .modal-footer {
          display: flex;
          justify-content: flex-end;
          gap: 8px;
        }
        .btn-modal-cancel {
          border: 1px solid rgba(255, 255, 255, 0.12);
          background: rgba(255, 255, 255, 0.05);
          color: #cbd5e1;
          border-radius: 11px;
          padding: 10px 14px;
          font-size: 13px;
          font-weight: 600;
          cursor: pointer;
        }
        .btn-modal-cancel:hover { background: rgba(255, 255, 255, 0.1); }
        .btn-modal-play {
          flex: 1;
          border: none;
          background: linear-gradient(135deg, #e5a00d, #f97316);
          color: #0f172a;
          border-radius: 11px;
          padding: 10px 16px;
          font-size: 13px;
          font-weight: 800;
          cursor: pointer;
          box-shadow: 0 6px 20px rgba(229, 160, 13, 0.35);
          transition: opacity 0.15s ease;
        }
        .btn-modal-play:hover { opacity: 0.94; }
        .btn-modal-play:disabled { opacity: 0.65; cursor: wait; }

        /* Mobile / Narrow Container Polish */
        @container plex-card (max-width: 520px) {
          .shell {
            padding: 14px;
            border-radius: 16px;
          }
          .topbar {
            gap: 10px;
            margin-bottom: 14px;
          }
          .brand-mark {
            width: 36px;
            height: 36px;
            border-radius: 10px;
            font-size: 16px;
          }
          .brand h2 { font-size: 18px; }
          .topbar-right {
            width: 100%;
            justify-content: space-between;
          }
          .topbar-right .segmented {
            flex: 1;
          }
          .topbar-right .seg-btn {
            flex: 1;
            padding: 8px 10px;
            text-align: center;
          }
          .btn-refresh {
            padding: 8px 11px;
          }
          .top-grid {
            gap: 12px;
            margin-bottom: 14px;
          }
          .panel {
            padding: 13px;
            border-radius: 14px;
          }
          .now-card {
            flex-wrap: wrap;
            align-items: flex-start;
            gap: 11px;
            padding: 11px;
          }
          .poster-lg {
            width: 60px;
            height: 88px;
          }
          .now-title { font-size: 15.5px; }
          .now-sub { font-size: 12.5px; }
          .transport {
            width: 100%;
            flex-direction: row;
            justify-content: flex-end;
            padding-top: 8px;
            border-top: 1px solid rgba(255, 255, 255, 0.06);
          }
          .btn-icon {
            flex: 1;
            height: 38px;
            font-size: 14px;
          }
          .deck-actions {
            flex-direction: column;
          }
          .btn-media-mode {
            padding: 12px;
          }
          .btn-normal {
            padding: 10px 14px;
            text-align: center;
          }
          .device-pills {
            grid-template-columns: 1fr 1fr;
            gap: 6px;
          }
          .dev-pill {
            padding: 9px 9px;
            font-size: 11.5px;
          }
          .preset-grid {
            grid-template-columns: repeat(5, 1fr);
            gap: 5px;
          }
          .preset-chip {
            padding: 7px 2px;
            font-size: 10px;
          }
          .swatch {
            width: 16px;
            height: 16px;
          }
          .btn-house-off {
            padding: 12px;
            font-size: 12.5px;
          }
          .stats-grid {
            grid-template-columns: repeat(2, 1fr);
            gap: 8px;
            margin-bottom: 10px;
          }
          .stat-tile {
            padding: 11px 12px;
          }
          .stat-val { font-size: 22px; }
          .split-card {
            margin-bottom: 14px;
          }
          .watched-controls {
            flex-direction: column;
            align-items: stretch;
          }
          .watched-controls > div {
            justify-content: space-between;
          }
          .search-input {
            width: 100%;
            min-width: 0;
            padding: 9px 12px;
          }
          .watched-grid {
            grid-template-columns: 1fr;
          }
          .upnext-panel {
            margin-bottom: 14px;
          }
          .upnext-controls {
            flex-direction: column;
            align-items: stretch;
          }
          .upnext-left {
            justify-content: space-between;
          }
          .upnext-grid {
            grid-template-columns: 1fr;
          }
          .stats-panel {
            margin-top: 14px;
          }
          .footer-meta {
            text-align: center;
          }
        }
      </style>

      <div class="shell">
        <div class="topbar">
          <div class="brand">
            <div class="brand-mark">▶</div>
            <div>
              <h2>${this._esc(this._config.title)}</h2>
              <div class="brand-sub">Drew &amp; Cara • Living Room Theater</div>
            </div>
          </div>

          <div class="topbar-right">
            <div class="segmented" role="tablist" aria-label="Profile Filter">
              <button class="seg-btn ${this._profile === "both" ? "active" : ""}" data-profile="both">Both</button>
              <button class="seg-btn ${this._profile === "drew" ? "active" : ""}" data-profile="drew">Drew</button>
              <button class="seg-btn ${this._profile === "cara" ? "active" : ""}" data-profile="cara">Cara</button>
            </div>
            <button class="btn-refresh" data-action="refresh">
              ${this._refreshing ? "Syncing…" : "↻ Sync"}
            </button>
          </div>
        </div>

        ${setupBanner}

        <div class="top-grid">
          <div class="panel">
            <div class="panel-header">
              <span class="panel-title">Now Playing</span>
              <span class="badge-tech">${nowPlaying.length ? `${nowPlaying.length} active` : "Standby"}</span>
            </div>
            ${this._renderNowPlaying(nowPlaying)}
          </div>

          <div class="panel">
            <div class="panel-header">
              <span class="panel-title">Living Room &amp; House Lights</span>
              <span class="badge-tech">Theater Controls</span>
            </div>
            ${this._renderLightingDeck()}
          </div>
        </div>

        <div class="panel upnext-panel">
          <div class="upnext-controls">
            <div class="upnext-left">
              <span class="panel-title">Currently Watching &amp; Up Next</span>
              <div class="segmented" role="tablist" aria-label="Up Next Filter">
                <button class="seg-btn ${this._upNextFilter === "all" ? "active" : ""}" data-upnext-filter="all">All</button>
                <button class="seg-btn ${this._upNextFilter === "in_progress" ? "active" : ""}" data-upnext-filter="in_progress">In Progress</button>
                <button class="seg-btn ${this._upNextFilter === "next_up" ? "active" : ""}" data-upnext-filter="next_up">Up Next</button>
              </div>
            </div>
            ${excludedLabel ? `<span class="badge-excluded">🚫 ${this._esc(excludedLabel)}</span>` : ""}
          </div>
          ${this._renderUpNext(upNext)}
        </div>

        <div class="panel">
          <div class="watched-controls">
            <div style="display:flex;align-items:center;gap:10px;flex-wrap:wrap;">
              <span class="panel-title">Movies &amp; Shows Watched</span>
              <div class="segmented" role="tablist" aria-label="Media Type Filter">
                <button class="seg-btn ${this._mediaFilter === "all" ? "active" : ""}" data-filter="all">All</button>
                <button class="seg-btn ${this._mediaFilter === "movie" ? "active" : ""}" data-filter="movie">Movies</button>
                <button class="seg-btn ${this._mediaFilter === "episode" ? "active" : ""}" data-filter="episode">TV Shows</button>
              </div>
            </div>
            <input
              type="search"
              class="search-input"
              placeholder="Search watched titles…"
              value="${this._esc(this._search)}"
            />
          </div>
          <div class="watched-wrap">
            ${this._renderWatched(watched)}
          </div>
        </div>

        ${this._renderStats(stats, watched)}

        ${updated ? `<div class="footer-meta">Last synced: ${this._esc(updated)}</div>` : ""}
      </div>
      ${this._renderPlayModal()}
    `;

    this._bindEvents();
  }
}

if (!customElements.get("plex-media-card")) {
  customElements.define("plex-media-card", PlexMediaCard);
}

window.customCards = window.customCards || [];
if (!window.customCards.some((c) => c.type === "plex-media-card")) {
  window.customCards.push({
    type: "plex-media-card",
    name: "Plex Media Hub Card",
    description: "Plex Now Playing, Drew & Cara watch stats/history, and Living Room Media Mode lights.",
  });
}
