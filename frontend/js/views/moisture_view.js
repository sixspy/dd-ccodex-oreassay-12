window.OAMoisture = {
  props: ["refreshKey"],
  data() {
    return {
      rows: [], err: "", ok: "", loading: false, filter: "",
      rebuild: null,
      form: { id: null, code: "", cut_pct: "", reason: "" },
    };
  },
  computed: {
    filtered() {
      const q = this.filter.trim().toLowerCase();
      if (!q) return this.rows;
      return this.rows.filter((r) => JSON.stringify(r).toLowerCase().includes(q));
    },
  },
  watch: { refreshKey() { this.load(); } },
  async mounted() { await this.load(); },
  methods: {
    async load() {
      this.loading = true;
      try { this.rows = await OAApi.moisture(); this.err = ""; }
      catch (e) { this.err = e.message; }
      finally { this.loading = false; }
    },
    rowClass(row) {
      const s = row.status;
      if (s === "sealed" || s === "locked" || s === "posted" || s === "released") return "row-ok";
      if (s === "draft" || s === "open" || s === "running") return "row-warn";
      if (s === "rejected" || s === "voided") return "row-bad";
      return "";
    },
    beginRevise(row) {
      this.ok = ""; this.err = ""; this.rebuild = null;
      this.form = { id: row.id, code: row.code, cut_pct: row.cut_pct, reason: "" };
    },
    cancelRevise() { this.form = { id: null, code: "", cut_pct: "", reason: "" }; },
    async submitRevise() {
      if (!this.form.id) return;
      try {
        const res = await OAApi.reviseMoisture(this.form.id, {
          cut_pct: Number(this.form.cut_pct),
          reason: this.form.reason,
        });
        this.rebuild = res;
        this.ok = `改口落账：${res.receipt.from_cut_pct}% → ${res.receipt.to_cut_pct}%，`
          + `同事务回滚交割吨 ${res.rollback.count} 笔（互斥 ${res.receipt.lock_key}）`;
        this.form = { id: null, code: "", cut_pct: "", reason: "" };
        await this.load();
      } catch (e) {
        this.ok = ""; this.err = e.message;
      }
    },
  },
  template: `
  <div class="view-moisture">
    <div class="view-head">
      <h2 class="section-title">扣湿台账</h2>
      <input class="filter-input" v-model="filter" placeholder="筛选关键字…" />
    </div>
    <div class="msg err" v-if="err">{{ err }}</div>
    <div class="msg ok" v-if="ok">{{ ok }}</div>
    <div class="panel revise-card" v-if="form.id">
      <h3>扣湿改口 · {{ form.code }}</h3>
      <p class="muted">改口须先回滚该扣湿单已交割吨；已发运放行则整笔拒写。改口与吨回滚同事务。</p>
      <div class="field"><label>新扣湿系数 %</label><input v-model="form.cut_pct" /></div>
      <div class="field"><label>改口缘由</label><input v-model="form.reason" placeholder="复检全水 / 红外复测…" /></div>
      <div class="actions">
        <button type="button" class="btn primary" @click="submitRevise">改口并回滚交割吨</button>
        <button type="button" class="btn ghost" @click="cancelRevise">取消</button>
      </div>
    </div>
    <p class="hint" v-if="loading">加载中…</p>
    <div class="table-wrap" v-else>
      <table class="data-table">
        <thead><tr><th>code</th><th>lot_code</th><th>cut_pct</th><th>status</th><th>locked_at</th><th>revised_at</th><th>操作</th></tr></thead>
        <tbody>
          <tr v-for="row in filtered" :key="row.id" :class="rowClass(row)">
            <td>{{ row.code }}</td><td>{{ row.lot_code }}</td><td>{{ row.cut_pct }}</td>
            <td>{{ row.status }}</td><td>{{ row.locked_at }}</td><td>{{ row.revised_at || "—" }}</td>
            <td><button type="button" class="btn ghost" v-if="row.status==='locked'" @click="beginRevise(row)">改口</button></td>
          </tr>
        </tbody>
      </table>
      <p class="foot" v-if="!filtered.length">暂无记录。</p>
      <p class="foot">共 {{ filtered.length }} 条 · 接口 /api/moisture</p>
    </div>
    <section class="panel help">
      <h3>业务提示</h3>
      <p>扣湿锁定后方可交割；扣湿改口前须回滚已 posted 交割吨，再写新系数。</p>
      <p>改口回滚同事务、互斥占位键「改口回滚互斥」，传输失败整笔拒写。</p>
    </section>
  </div>`,
};
