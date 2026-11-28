window.VSHistory = {
  data() { return { rows: [], err: "" }; },
  async mounted(){ await this.load(); },
  methods: {
    async load(){ try{ this.rows = await VSApi.timeline(); this.err=""; } catch(e){ this.err=e.message; } },
    fmt(ts){ return ts ? new Date(ts*1000).toLocaleString() : "-"; },
    isLateReject(r){ return r.kind === "audit" && r.action === "ballot.rejected"; },
  },
  template: `
  <div>
    <div class="msg err" v-if="err">{{ err }}</div>
    <div class="panel">
      <h2>议决时间线</h2>
      <div class="timeline">
        <div class="tl-item" v-for="(r,i) in rows" :key="i">
          <div class="tl-dot"></div>
          <div class="tl-body">
            <div class="t">
              {{ fmt(r.created_at) }} · {{ r.kind }} · {{ r.actor }}
              <span class="tag bad" v-if="isLateReject(r)">截止禁票·迟到拒写</span>
              <span class="tag ok" v-else-if="r.kind === 'audit' && r.action === 'ballot.cast'">正式投票</span>
            </div>
            <div>{{ r.action }} → {{ r.target }}</div>
            <div :class="isLateReject(r) ? 'msg err' : ''">{{ r.detail }}</div>
          </div>
        </div>
      </div>
    </div>
  </div>`
};
