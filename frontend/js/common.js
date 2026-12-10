window.SM = {
  tokenKey: "sparsemap_token",
  sectorKeys: { capacity_lba: 1, start_lba: 1, length_sec: 1, hole_lba: 1, hole_len: 1, pin_lba: 1 },
  user: null,
  _revertBoard: null,
  getToken() { try { return sessionStorage.getItem(this.tokenKey) || ""; } catch (e) { return ""; } },
  setToken(token) {
    try {
      if (token) sessionStorage.setItem(this.tokenKey, token);
      else sessionStorage.removeItem(this.tokenKey);
    } catch (e) {}
  },
  headers(extra) {
    const h = Object.assign({}, extra || {});
    const token = this.getToken();
    if (token) h["X-Sparsemap-Token"] = token;
    return h;
  },
  canWrite() {
    return !this.user || this.user.role === "mapper";
  },
  esc(s) {
    return String(s == null ? "" : s).replace(/[&<>"']/g, (c) => ({
      "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"
    }[c]));
  },
  fmtTime(v) {
    if (!v) return "—";
    return String(v).replace("T", " ").replace(/\+.*$/, "").slice(0, 19);
  },
  wireChrome() {
    const btn = document.getElementById("btn-logout");
    if (btn && !btn.dataset.bound) {
      btn.dataset.bound = "1";
      btn.onclick = async () => {
        try { await this.post("/api/logout", {}); } catch (e) {}
        this.setToken("");
        location.href = "/login";
      };
    }
    document.querySelectorAll("nav.sm-rail a").forEach((a) => {
      const href = a.getAttribute("href") || "";
      if (location.pathname.endsWith(href)) a.classList.add("active");
    });
  },
  chipForStatus(st) {
    const s = String(st || "");
    const bad = ["未对齐", "越界", "重叠", "校验不符", "阻断", "失败"];
    const good = ["已登记", "已分配", "已打洞", "已提交", "校验通过", "已钉住", "已升正"];
    if (bad.some((x) => s.indexOf(x) >= 0)) return "<span class='chip warn'>" + this.esc(s) + "</span>";
    if (good.some((x) => s.indexOf(x) >= 0)) return "<span class='chip ok'>" + this.esc(s) + "</span>";
    return "<span class='chip'>" + this.esc(s) + "</span>";
  },
  cell(key, value) {
    if (key === "status") return this.chipForStatus(value);
    if (this.sectorKeys[key] && value !== "" && value !== null && value !== undefined && !isNaN(Number(value))) {
      const n = Number(value);
      return n + " 扇区（" + (n * 512) + " 字节）";
    }
    if (value === null || value === undefined) return "";
    return this.esc(String(value));
  },
  async boot(title) {
    this.wireChrome();
    let me = null;
    try { me = await this.get("/api/me"); } catch (e) { me = null; }
    if (!me || !me.user) { location.href = "/login"; return; }
    this.user = me.user;
    const banner = document.getElementById("session-banner");
    if (banner) banner.textContent = me.user.username + " · " + me.user.role + (title ? " · " + title : "");
    if (me.user.role !== "mapper") {
      document.querySelectorAll("[data-write-only]").forEach((el) => {
        el.style.opacity = "0.55";
        el.querySelectorAll("input,button,select,textarea").forEach((node) => { node.disabled = true; });
      });
    }
    this.renderChainHint();
  },
  renderChainHint() {
    const box = document.getElementById("triage-hint");
    if (!box) return;
    this.get("/api/gate/triage").then((data) => {
      if (!data.items || !data.items.length) {
        box.innerHTML = "<span class='chip ok'>当前没有阻断</span>";
        return;
      }
      box.innerHTML = "<p class='muted'>共 " + data.count + " 条</p><ul>" +
        data.items.slice(0, 12).map((item) => "<li>" + this.chipForStatus(item.kind) + " " + this.esc(item.ref) + " · " + this.esc(item.text) + "</li>").join("") +
        "</ul>";
    }).catch((e) => { box.textContent = e.message || String(e); });
  },
  renderReadiness(el, readiness) {
    if (!el || !readiness) return;
    const checks = readiness.checks || [];
    el.innerHTML = "<p>" + this.esc(readiness.summary_zh || "") + "</p>" + checks.map((c) =>
      "<div class='chip " + (c.ok ? "ok" : "warn") + "'>" + this.esc(c.title) + "：" + (c.ok ? "可继续" : "挡住") + "</div> <span class='muted'>" + this.esc(c.detail) + "</span><br/>"
    ).join("");
  },
  async get(url) {
    const r = await fetch(url, { credentials: "same-origin", headers: this.headers() });
    if (r.status === 401) { this.setToken(""); location.href = "/login"; throw new Error("未登录"); }
    return r.json();
  },
  async post(url, body) {
    const r = await fetch(url, {
      method: "POST",
      credentials: "same-origin",
      headers: this.headers({ "Content-Type": "application/json" }),
      body: JSON.stringify(body || {})
    });
    const data = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(data.error || data.reason || ("HTTP " + r.status));
    return data;
  },
  async api(method, url, body) {
    const data = await this.post(url, body);
    if (data.token) this.setToken(data.token);
    return data;
  },
  renderTable(el, rows, prefer) {
    if (!el) return;
    if (!rows || !rows.length) { el.innerHTML = "<p class='muted'>暂无数据</p>"; return; }
    const keys = prefer && prefer.length ? Array.from(new Set(prefer.concat(Object.keys(rows[0])))) : Object.keys(rows[0]);
    el.innerHTML = "<table><thead><tr>" + keys.map((k) => "<th>" + k + "</th>").join("") + "</tr></thead><tbody>" +
      rows.map((row) => "<tr>" + keys.map((k) => "<td>" + SM.cell(k, row[k]) + "</td>").join("") + "</tr>").join("") +
      "</tbody></table>";
  },
  // ---- sparsemap-13：退回禁令看板与灯态（三页共读同一契约） ----
  async revertBoard(force) {
    if (force || !this._revertBoard) this._revertBoard = await this.get("/api/revert/board");
    return this._revertBoard;
  },
  resetRevertBoard() { this._revertBoard = null; },
  lightDotsHtml(g) {
    if (!g || !g.lights) return "";
    const cur = g.lights.current || {};
    const trial = g.lights.trial || {};
    const curOn = cur.on ? "on ok" : "off";
    let trialCls = "off";
    if (trial.on) trialCls = "on " + (trial.tone === "warn" ? "warn" : "ok");
    else if (trial.tone === "warn" && trial.stale_count) trialCls = "on warn";
    return "<div class='lane-lights' data-testid='lane-lights'>" +
      "<span class='lane-light'><span class='light-dot " + curOn + "'></span>现行灯·" + this.esc(cur.label || "正式现行") +
      (g.promoted ? "（已升印）" : "") + "</span>" +
      "<span class='lane-light'><span class='light-dot " + trialCls + "'></span>试分配灯·" + this.esc(trial.label || "试分配/沙盒") +
      (trial.stale_count ? "（影子 " + trial.stale_count + "，不得当现行）" : "（未点亮）") + "</span>" +
      "</div>";
  },
  banBannerHtml(g, pageKind) {
    if (!g) return "<p class='muted'>暂无链锚状态。</p>";
    if (g.ban) {
      return "<div class='revert-ban-banner locked' data-testid='revert-ban-locked' role='alert'>" +
        "<div class='ban-line'><strong class='ban-badge'>退回禁令</strong>" +
        "<span class='ban-title'>" + this.esc(g.anchor_label || g.promo_code || "正式升印链") +
        " 已正式升印（" + this.esc(this.fmtTime(g.promoted_at)) + "），试分配写口已关闭</span></div>" +
        "<p class='ban-reason'>" + this.esc(g.reason) + "</p>" +
        (pageKind === "punches" ? "<p class='ban-risk'>⚠ " + this.esc(g.risk_text || "试洞跳回风险：非法退回不得标成可再洞假绿。") + "</p>" : "") +
        this.lightDotsHtml(g) + "</div>";
    }
    return "<div class='revert-ban-banner open' data-testid='revert-ban-open'>" +
      "<div class='ban-line'><strong class='ban-badge open-badge'>退回流程</strong>" +
      "<span class='ban-title'>该链尚未正式升印：退回试分配只在沙盒开影子试档，升正落定后本入口立即关闭</span></div>" +
      "<p class='ban-reason muted'>" + this.esc(g.banner_text || "") + "</p>" + this.lightDotsHtml(g) + "</div>";
  },
  flash(msg, isErr) {
    const bar = document.getElementById("flash-bar");
    const text = String(msg && msg.message ? msg.message : msg);
    if (!bar) { alert(text); return; }
    bar.classList.remove("hidden");
    bar.classList.toggle("err", !!isErr);
    bar.textContent = text;
  }
};
SM.wireChrome();
