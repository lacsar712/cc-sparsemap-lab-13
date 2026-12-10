(function () {
  const api = "/api/punches";
  const title = "打洞回收";
  let board = null;

  function guardOf(code) {
    return (board && board.punches && board.punches[code]) || null;
  }

  function renderTable(rows) {
    const el = document.getElementById("data-table");
    if (!el) return;
    if (!rows.length) { el.innerHTML = "<p class='muted'>暂无数据</p>"; return; }
    const canWrite = SM.canWrite();
    const head = ["ID", "打洞编号", "所属区段", "打洞起点", "打洞长度", "状态", "回收进度判定", "操作"];
    const body = rows.map((row) => {
      const g = guardOf(row.punch_code);
      const ban = !!(g && g.ban);
      let progressCell;
      if (ban) {
        // 乙面红线：非法退回/跳回试洞一律标风险，禁止涂成“可再洞”假绿。
        progressCell = "<span class='chip risk-chip' data-testid='punch-risk-chip'>试洞跳回风险</span>" +
          "<div class='cell-sub'>链锚 " + SM.esc(g.promo_code || g.anchor_label || "") +
          " 已升印 " + SM.esc(SM.fmtTime(g.promoted_at)) + "</div>" +
          "<div class='cell-sub'>退回拦截：不得跳回试洞，不得标为可再洞</div>";
      } else {
        progressCell = "<span class='chip ok' data-testid='punch-progress-ok'>可推进</span>" +
          "<div class='cell-sub'>正式打洞进度正常，无试洞跳回</div>";
      }
      let action;
      if (ban || !canWrite) {
        const reason = ban ? (g.reason || "正式升印后禁止退回试分配") : "只读账号不可写";
        action = "<button type='button' class='btn-revert is-blocked' disabled " +
          "data-testid='punch-revert-blocked' data-punch-code='" + SM.esc(row.punch_code) + "' " +
          "title='" + SM.esc(reason) + "'>退回试分配·已禁</button>";
      } else {
        action = "<button type='button' class='btn-revert' data-testid='punch-revert' " +
          "data-punch-id='" + row.id + "' data-punch-code='" + SM.esc(row.punch_code) + "'>退回试分配</button>";
      }
      return "<tr>" +
        "<td>" + SM.cell("id", row.id) + "</td>" +
        "<td><strong>" + SM.cell("punch_code", row.punch_code) + "</strong></td>" +
        "<td>" + SM.cell("ext_code", row.ext_code) + "</td>" +
        "<td>" + SM.cell("hole_lba", row.hole_lba) + "</td>" +
        "<td>" + SM.cell("hole_len", row.hole_len) + "</td>" +
        "<td>" + SM.cell("status", row.status) + "</td>" +
        "<td class='guard-cell'>" + progressCell + "</td>" +
        "<td class='cell-actions'>" + action + "</td>" +
        "</tr>";
    }).join("");
    el.innerHTML = "<table class='guard-table punch-progress-table'><thead><tr>" +
      head.map((h) => "<th>" + h + "</th>").join("") + "</tr></thead><tbody>" + body + "</tbody></table>";
  }

  function renderGuardPanels(rows) {
    const banner = document.getElementById("revert-ban-banner");
    const refuse = document.getElementById("revert-refuse");
    const tagged = document.getElementById("revert-ban-tag");
    const guards = (rows || []).map((r) => guardOf(r.punch_code)).filter(Boolean);
    const locked = guards.filter((g) => g.ban);
    const primary = locked[0] || guards[0] || (board && board.bans[0]) || null;
    if (banner) banner.innerHTML = SM.banBannerHtml(primary, "punches");
    if (tagged) {
      if (locked.length) {
        tagged.classList.add("locked");
        tagged.innerHTML = "<span class='tag-dot'></span>试洞跳回风险已同步标出：" +
          locked.length + " 条打洞所属正式升印已落定，进度列表不得跳回试洞";
      } else {
        tagged.classList.remove("locked");
        tagged.innerHTML = "<span class='tag-dot'></span>打洞回收进度同步标注试洞跳回风险：升印后非法退回不得显示为可再洞";
      }
    }
    if (refuse) {
      if (locked.length) {
        const seen = {};
        const items = locked.map((g) => {
          const key = g.anchor_key;
          if (seen[key]) return "";
          seen[key] = 1;
          return "<li><strong>" + SM.esc(g.anchor_label) + "</strong>：" + SM.esc(g.risk_text || g.reason) +
            " <span class='muted'>（拒因：" + SM.esc(g.reason) + "）</span></li>";
        }).join("");
        refuse.innerHTML = "<h2>打洞进度共读拒因</h2><ul class='refuse-list' data-testid='punch-refuse-list'>" + items + "</ul>";
      } else {
        refuse.innerHTML = "<h2>打洞进度共读拒因</h2><p class='muted'>当前打洞没有挂在已落定的正式升印链上，暂无试洞跳回拒因；升正后本列表会与区段详情共读同一拒因。</p>";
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

  async function revertPunch(btn) {
    const id = btn.getAttribute("data-punch-id");
    const code = btn.getAttribute("data-punch-code") || "";
    const g = guardOf(code);
    if (g && g.ban) { SM.flash(g.reason || "退回禁令：正式升印后禁止退回试分配", true); await refresh(); return; }
    if (!window.confirm("确认对打洞 " + code + " 执行「退回试分配」？\n将只在沙盒生成试洞影子，不改动正式打洞账。")) return;
    btn.disabled = true;
    try {
      const out = await SM.post(api + "/" + encodeURIComponent(id) + "/revert", { punch_code: code });
      SM.resetRevertBoard();
      SM.flash("已退回试分配：沙盒批次 " + (out.batch_id || "") + "（试分配边 " + ((out.counts || {}).alloc ?? 0) +
        " / 试洞 " + ((out.counts || {}).punch ?? 0) + "）；正式打洞进度未跳回", false);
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
        const out = await SM.post("/api/map/punch", {
          ext_start: document.getElementById("ext-start").value,
          ext_len: document.getElementById("ext-len").value,
          hole_start: document.getElementById("hole-start").value,
          hole_len: document.getElementById("hole-len").value
        });
        document.getElementById("probe-out").textContent = JSON.stringify(out, null, 2);
      } catch (ex) { SM.flash(ex, true); }
    };

    const table = document.getElementById("data-table");
    if (table) {
      table.addEventListener("click", (ev) => {
        const btn = ev.target.closest("button.btn-revert");
        if (!btn || btn.disabled) return;
        revertPunch(btn).catch((e) => SM.flash(e, true));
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
