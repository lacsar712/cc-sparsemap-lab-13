(function () {
  const api = "/api/promotes";
  const title = "升正放行";
  let board = null;

  function guardOf(code) {
    return (board && board.promos && board.promos[code]) || null;
  }

  function renderTable(rows) {
    const el = document.getElementById("data-table");
    if (!el) return;
    if (!rows.length) { el.innerHTML = "<p class='muted'>暂无数据</p>"; return; }
    const canWrite = SM.canWrite();
    const head = ["ID", "放行编号", "快照编号", "状态", "正式升印时间戳", "放行人", "退回禁令 / 操作"];
    const body = rows.map((row) => {
      const code = row.promo_code;
      const g = guardOf(code);
      const promoted = String(row.status || "") === "已升正" || !!(g && g.promoted);
      // 正式升印时间戳只认真实 promoted_at；未升正/阻断行一律显“未升印”，
      // 不得用 updated_at/种子时间冒充升印戳，避免录屏对读误判。
      const stamped = row.promoted_at || (promoted && g && g.promo && g.promo.promoted_at) || "";
      let guardCell;
      if (promoted) {
        guardCell = "<span class='chip lock-chip' data-testid='promo-ban-chip'>退回禁令</span>" +
          "<div class='cell-sub'>定稿唯一现行，不许反悔 / 不许退回试分配</div>";
      } else if (String(row.status || "") === "阻断") {
        guardCell = "<span class='chip warn'>阻断</span><div class='cell-sub'>升正门未过，暂不可升正</div>";
      } else {
        guardCell = "<span class='chip'>待升正</span><div class='cell-sub'>六项齐后可执行正式升印</div>";
      }
      let actions = "";
      if (promoted) {
        const reason = (g && g.reason) || "正式升印已定稿，禁止退回试分配";
        actions = "<div class='cell-actions'>" +
          "<button type='button' class='btn-revert is-blocked' disabled data-testid='promo-revert-blocked' " +
          "data-promo-code='" + SM.esc(code) + "' title='" + SM.esc(reason) + "'>退回试分配·已禁</button>" +
          "</div>";
      } else {
        const promoteBtn = (String(row.status || "") === "草稿" || String(row.status || "") === "待放行") && canWrite
          ? "<button type='button' class='btn-promote' data-testid='promo-promote' data-promo-id='" + row.id +
            "' data-promo-code='" + SM.esc(code) + "'>正式升印</button>" : "";
        const revertBtn = canWrite
          ? "<button type='button' class='btn-revert' data-testid='promo-revert' data-promo-id='" + row.id +
            "' data-promo-code='" + SM.esc(code) + "'>退回试分配</button>" : "";
        actions = "<div class='cell-actions'>" + promoteBtn + revertBtn + "</div>";
      }
      return "<tr>" +
        "<td>" + SM.cell("id", row.id) + "</td>" +
        "<td><strong>" + SM.cell("promo_code", code) + "</strong></td>" +
        "<td>" + SM.cell("snap_code", row.snap_code) + "</td>" +
        "<td>" + SM.cell("status", row.status) + "</td>" +
        "<td><span class='time-stamp' data-testid='promoted-at'>" + SM.esc(stamped ? SM.fmtTime(stamped) : "未升印") + "</span></td>" +
        "<td>" + SM.cell("signer", row.signer) + "</td>" +
        "<td class='guard-cell'>" + guardCell + actions + "</td>" +
        "</tr>";
    }).join("");
    el.innerHTML = "<table class='guard-table promo-table'><thead><tr>" +
      head.map((h) => "<th>" + h + "</th>").join("") + "</tr></thead><tbody>" + body + "</tbody></table>";
  }

  function renderGuardPanels(rows) {
    const banner = document.getElementById("revert-ban-banner");
    const refuse = document.getElementById("revert-refuse");
    const tagged = document.getElementById("revert-ban-tag");
    const guards = (rows || []).map((r) => guardOf(r.promo_code)).filter(Boolean);
    const locked = guards.filter((g) => g.ban);
    const primary = locked[0] || guards[0] || (board && board.bans[0]) || null;
    if (banner) banner.innerHTML = SM.banBannerHtml(primary, "promotes");
    if (tagged) {
      if (locked.length) {
        tagged.classList.add("locked");
        tagged.innerHTML = "<span class='tag-dot'></span>升正列表同挂退回禁：" + locked.length +
          " 条正式升印已读出升印时间戳，主行退回入口关闭";
      } else {
        tagged.classList.remove("locked");
        tagged.innerHTML = "<span class='tag-dot'></span>升正放行列表同挂退回禁：正式升印落定后，主行不得退回试分配";
      }
    }
    if (refuse) {
      if (locked.length) {
        const items = locked.map((g) =>
          "<li><strong>" + SM.esc(g.anchor_label) + "</strong> · 正式升印时间戳 <span class='time-stamp'>" +
          SM.esc(SM.fmtTime(g.promoted_at)) + "</span>，可与区段分配详情对读：" + SM.esc(g.reason) + "</li>").join("");
        refuse.innerHTML = "<h2>升正主行退回拒因 / 时间戳对读</h2><ul class='refuse-list' data-testid='promo-refuse-list'>" + items + "</ul>";
      } else {
        refuse.innerHTML = "<h2>升正主行退回拒因 / 时间戳对读</h2><p class='muted'>还没有已落定的正式升印。对 PRM-A 执行「正式升印」后，这里会显示升印时间戳与退回禁令拒因，供与区段分配详情对读。</p>";
      }
    }
  }

  async function refresh() {
    const rows = await SM.get(api);
    const sum = await SM.get(api + "/summary");
    const bundle = await SM.get(api + "/bundle");
    const page = await SM.get(api + "/page");
    board = await SM.revertBoard(true);
    renderTable(rows.items || []);
    renderGuardPanels(rows.items || []);
    document.getElementById("summary-box").textContent = JSON.stringify({
      summary: sum,
      page: page,
      bundle_head: (bundle.lines || []).slice(0, 2),
      revert_board: { ban_count: board.ban_count, generated_at: board.generated_at }
    }, null, 2);
  }

  async function promoteRow(btn) {
    const id = btn.getAttribute("data-promo-id");
    const code = btn.getAttribute("data-promo-code") || "";
    btn.disabled = true;
    try {
      const out = await SM.post(api + "/" + encodeURIComponent(id) + "/status", { status: "已升正" });
      SM.resetRevertBoard();
      SM.flash("正式升印完成：" + code + "，升印时间戳 " + SM.fmtTime(out.item && out.item.promoted_at) +
        "；试分配写口已关闭，三页同挂退回禁令", false);
      await refresh();
    } catch (ex) {
      SM.flash(ex.message || String(ex), true);
      btn.disabled = false;
    }
  }

  async function revertPromo(btn) {
    const id = btn.getAttribute("data-promo-id");
    const code = btn.getAttribute("data-promo-code") || "";
    const g = guardOf(code);
    if (g && g.ban) { SM.flash(g.reason || "退回禁令：正式升印后禁止退回试分配", true); await refresh(); return; }
    if (!window.confirm("确认对升正主行 " + code + " 执行「退回试分配」？\n仅在沙盒开影子试档；若该行已正式升印将被后端拒绝。")) return;
    btn.disabled = true;
    try {
      const out = await SM.post(api + "/" + encodeURIComponent(id) + "/revert", { promo_code: code });
      SM.resetRevertBoard();
      SM.flash("退回试分配已受理（沙盒批次 " + (out.batch_id || "") + "）；正式升正主行保持唯一现行", false);
      await refresh();
    } catch (ex) {
      SM.flash(ex.message || String(ex), true);
      await refresh();
    }
  }

  function bind() {
    SM.wireChrome();
    document.getElementById("btn-refresh").onclick = () => refresh().catch((e) => SM.flash(e, true));
    const guardRefresh = document.getElementById("btn-guard-refresh");
    if (guardRefresh) guardRefresh.onclick = () => refresh().catch((e) => SM.flash(e, true));
    document.getElementById("action-form").onsubmit = async (e) => {
      e.preventDefault();
      try {
        const fd = new FormData(e.target);
        const body = {};
        fd.forEach((v, k) => { body[k] = v; });
        await SM.post(api, body);
        SM.flash(title + "已写入", false);
        e.target.reset();
        await refresh();
      } catch (ex) { SM.flash(ex, true); }
    };
    document.getElementById("btn-cross").onclick = async () => {
      try {
        const ref = document.getElementById("cross-ref").value.trim();
        const out = await SM.get("/api/gate/snapshot?ref=" + encodeURIComponent(ref));
        document.getElementById("cross-out").textContent = JSON.stringify(out, null, 2);
        SM.renderReadiness(document.getElementById("readiness-box"), out.readiness);
      } catch (ex) { SM.flash(ex, true); }
    };

    const table = document.getElementById("data-table");
    if (table) {
      table.addEventListener("click", (ev) => {
        const promoteBtn = ev.target.closest("button.btn-promote");
        if (promoteBtn && !promoteBtn.disabled) { promoteRow(promoteBtn).catch((e) => SM.flash(e, true)); return; }
        const revertBtn = ev.target.closest("button.btn-revert");
        if (revertBtn && !revertBtn.disabled) { revertPromo(revertBtn).catch((e) => SM.flash(e, true)); }
      });
    }
  }
  function start() {
    bind();
    setTimeout(async () => {
      try { await SM.boot(title); await refresh(); }
      catch (e) { SM.flash(e, true); }
    }, 50);
  }
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", start);
  else start();
})();
