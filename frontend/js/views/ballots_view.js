window.VSBallots = {
  data() {
    return {
      rows: [], err: "", lateRegister: [],
      form: { code: "", proposal_id: 1, voter: "0xBBB2", choice: "yes", note: "" },
      proposals: [], closedMap: {},
    };
  },
  async mounted(){ await this.load(); },
  computed: {
    formClosed() { return this.closedMap[this.form.proposal_id] === true; },
    lateRows() { return this.rows.filter(r => r.late); },
  },
  methods: {
    fmt(ts){ return ts ? new Date(ts*1000).toLocaleString() : "-"; },
    async load(){
      try {
        const [ballots, props, reg] = await Promise.all([
          VSApi.ballots(), VSApi.proposals(), VSApi.lateBallots(),
        ]);
        this.rows = ballots;
        this.proposals = props;
        this.closedMap = {};
        for (const p of props) {
          const ends = p.voting_ends_at ? Number(p.voting_ends_at) : null;
          this.closedMap[p.id] = !!ends && Date.now() / 1000 >= ends;
        }
        this.lateRegister = reg.register || [];
        this.err = "";
      } catch(e){ this.err = e.message; }
    },
    async cast(){
      if (this.formClosed) { this.err = "投票窗已截止，禁止再落正式选票"; return; }
      try{
        await VSApi.castBallot(this.form);
        this.err = "";
        await this.load();
      } catch(e){ this.err = e.message; }
    },
  },
  template: `
  <div>
    <div class="msg err" v-if="err">{{ err }}</div>
    <div class="panel">
      <h2>投票</h2>
      <div class="msg warn" v-if="formClosed">
        提案 {{ form.proposal_id }} 投票窗已截止（截止时刻 {{
          fmt((proposals.find(p => p.id === Number(form.proposal_id)) || {}).voting_ends_at)
        }}），禁止再落正式选票，迟到提交将整笔拒写并记入迟到清册。
      </div>
      <div class="form-row">
        <div class="field"><label>票号</label><input v-model="form.code" :disabled="formClosed" /></div>
        <div class="field"><label>提案 ID</label><input type="number" v-model.number="form.proposal_id" :disabled="formClosed" /></div>
        <div class="field"><label>投票地址</label><input v-model="form.voter" :disabled="formClosed" /></div>
        <div class="field"><label>选择</label>
          <select v-model="form.choice" :disabled="formClosed"><option>yes</option><option>no</option><option>abstain</option></select>
        </div>
      </div>
      <button class="btn" @click="cast" :disabled="formClosed">
        {{ formClosed ? "投票已截止·禁投" : "提交选票" }}
      </button>
    </div>
    <div class="panel">
      <h2>选票（迟到票红标，不进出席测算）</h2>
      <div class="table-wrap">
        <table>
          <thead><tr><th>票号</th><th>提案</th><th>地址</th><th>选择</th><th>算力</th><th>状态</th></tr></thead>
          <tbody>
            <tr v-for="r in rows" :key="r.id">
              <td>{{ r.code }}</td><td>{{ r.proposal_id }}</td><td>{{ r.voter }}</td>
              <td>{{ r.choice }}</td><td>{{ r.power }}</td>
              <td><span class="tag" :class="r.late ? 'bad' : 'ok'">{{ r.late ? '迟到·不计票' : '有效' }}</span></td>
            </tr>
          </tbody>
        </table>
      </div>
    </div>
    <div class="panel">
      <h2>迟到清册（截止后整笔拒写，正式选票零增）· {{ lateRegister.length }} 条</h2>
      <div class="table-wrap">
        <table>
          <thead><tr><th>审计码</th><th>迟到票号</th><th>截止时刻</th><th>提交时刻</th><th>提交人</th></tr></thead>
          <tbody>
            <tr v-for="r in lateRegister" :key="r.code">
              <td>{{ r.code }}</td><td>{{ r.ballot_code }}</td>
              <td>{{ fmt(r.voting_ends_at) }}</td><td>{{ fmt(r.created_at) }}</td><td>{{ r.actor }}</td>
            </tr>
          </tbody>
        </table>
      </div>
    </div>
  </div>`
};
