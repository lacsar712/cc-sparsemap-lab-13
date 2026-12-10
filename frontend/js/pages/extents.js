(function () {
  const api = "/api/extents";
  const title = "区段分配";
  let board = null;
  let rowsCache = [];

  function guardOf(code) {
    return (board && board.extents && board.extents[code]) || null;
  }

  function renderTable(rows) {
    const el = document.getElementById("data-table");
    if (!el) return;
    rowsCache = rows || [];
    if (!rows.length) { el.innerHTML = "<p class='muted'>暂无数据</p>"; return; }
    const canWrite = SM.canWrite();
    const head = ["ID", "区段编号", "卷册", "起点LBA", "区段长度", "状态", "退回禁令 / 链态", "操作"];
    const body = rows.map((row) => {
      const g = guardOf(row.ext_code);
      const ban = !!(g && g.ban);
      let guardCell;
      if (ban) {
        guardCell = "<span class='chip lock-chip' data-testid='ext-ban-chip'>退回禁令</span>" +
          "<div class='cell-sub'>" + SM.esc(g.promo_code || "") + " · 正式升印 " + SM.esc(SM.fmtTime(g.promoted_at)) + "</div>" +
          "<div class='cell-sub'>禁止退回试分配，试分配写口已关闭</div>";
      } else {
        const trialN = g && g.trial ? (g.trial.alloc + g.trial.punch) : 0;
        guardCell = "<span class='chip ok'>可推进</span>" +
          (trialN ? "<div class='cell-sub'>沙盒影子试档 " + trialN + " 条（非现行）</div>"
                  : "<div class='cell-sub'>未挂正式升印，退回仅走沙盒</div>");
      }
      let action;
      if (ban || !canWrite) {
        const reason = ban ? (g.reason || "正式升印后禁止退回试分配") : "只读账号不可写";
        action = "<button type='button' class='btn-revert is-blocked' disabled " +
          "data-testid='ext-revert-blocked' data-ext-code='" + SM.esc(row.ext_code) + "' " +
          "title='" + SM.esc(reason) + "'>退回试分配·已禁</button>";
      } else {
        action = "<button type='button' class='btn-revert' data-testid='ext-revert' " +
          "data-ext-id='" + row.id + "' data-ext-code='" + SM.esc(row.ext_code) + "'>退回试分配</button>";
      }
      return "<tr>" +
        "<td>" + SM.cell("id", row.id) + "</td>" +
        "<td><strong>" + SM.cell("ext_code", row.ext_code) + "</strong></td>" +
        "<td>" + SM.cell("vol_code", row.vol_code) + "</td>" +
        "<td>" + SM.cell("start_lba", row.start_lba) + "</td>" +
        "<td>" + SM.cell("length_sec", row.length_sec) + "</td>" +
        "<td>" + SM.cell("status", row.status) + "</td>" +
        "<td class='guard-cell'>" + guardCell + "</td>" +
        "<td class='cell-actions'>" + action + "</td>" +
        "</tr>";
    }).join("");
    el.innerHTML = "<table class='guard-table'><thead><tr>" +
      head.map((h) => "<th>" + h + "</th>").join("") + "</tr></thead><tbody>" + body + "</tbody></table>";
  }

  function renderGuardPanels(rows) {
    const banner = document.getElementById("revert-ban-banner");
    const refuse = document.getElementById("revert-refuse");
    const tagged = document.getElementById("revert-ban-tag");
    // 以本页在册区段对应的守卫为准，优先展示被禁令锁住的链。
    const guards = (rows || []).map((r) => guardOf(r.ext_code)).filter(Boolean);
    const locked = guards.filter((g) => g.ban);
    const primary = locked[0] || guards[0] || (board && board.bans[0]) || null;
    if (banner) banner.innerHTML = SM.banBannerHtml(primary, "extents");
    if (tagged) {
      if (locked.length) {
        tagged.classList.add("locked");
        tagged.innerHTML = "<span class='tag-dot'></span>退回禁令常驻：" +
          locked.length + " 条区段所属正式升印已落定，标题旁禁止退回试分配";
      } else {
        tagged.classList.remove("locked");
        tagged.innerHTML = "<span class='tag-dot'></span>退回禁令常驻：正式升印完成后，试分配写口必须关闭，禁止退回试分配";
      }
    }
    if (refuse) {
      if (locked.length) {
        const seen = {};
        const items = locked.map((g) => {
          const key = g.anchor_key;
          if (seen[key]) return "";
          seen[key] = 1;
          return "<li><strong>" + SM.esc(g.anchor_label) + "</strong>（升印时间戳 " + SM.esc(SM.fmtTime(g.promoted_at)) + "）：" +
            SM.esc(g.reason) + "</li>";
        }).join("");
        refuse.innerHTML = "<h2>区段详情共读拒因</h2><ul class='refuse-list' data-testid='ext-refuse-list'>" + items + "</ul>";
      } else {
        refuse.innerHTML = "<h2>区段详情共读拒因</h2><p class='muted'>当前在册区段没有已落定的正式升印，暂无退回拒因；升正后此处与打洞进度列表会同时读出拒因。</p>";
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

  async function revertExtent(btn) {
    const id = btn.getAttribute("data-ext-id");
    const code = btn.getAttribute("data-ext-code") || "";
    const g = guardOf(code);
    if (g && g.ban) { SM.flash(g.reason || "退回禁令：正式升印后禁止退回试分配", true); await refresh(); return; }
    if (!window.confirm("确认对区段 " + code + " 执行「退回试分配」？\n将只在沙盒开出影子试档，不改动正式映射账。")) return;
    btn.disabled = true;
    try {
      const out = await SM.post(api + "/" + encodeURIComponent(id) + "/revert", { ext_code: code });
      SM.resetRevertBoard();
      SM.flash("已退回试分配：沙盒批次 " + (out.batch_id || "") + "（试分配边 " + ((out.counts || {}).alloc ?? 0) +
        " / 试洞 " + ((out.counts || {}).punch ?? 0) + "）；正式账未动", false);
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

    const bp = document.getElementById("btn-probe");
    if (bp) bp.onclick = async () => {
      try {
        const out = await SM.post("/api/map/probe", { text: document.getElementById("probe-text").value });
        document.getElementById("probe-out").textContent = JSON.stringify(out, null, 2);
      } catch (ex) { SM.flash(ex, true); }
    };

    const table = document.getElementById("data-table");
    if (table) {
      table.addEventListener("click", (ev) => {
        const btn = ev.target.closest("button.btn-revert");
        if (!btn || btn.disabled) return;
        revertExtent(btn).catch((e) => SM.flash(e, true));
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
