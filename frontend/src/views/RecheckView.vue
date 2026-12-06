<template>
  <section class="recheck-page" data-testid="recheck-page">
    <header class="page-head">
      <div>
        <h2>在线验证 · 批量续查</h2>
        <p class="page-desc">
          多选快失效凭证一次提交多条复查；无有效结论的证书自动移交异常告警，
          值班员按续查受理单回查颁发方并以原受理号续办。本轮截点
          <strong>{{ snap?.本轮截点 ?? '2026-12-06 14:00' }}</strong>，
          V1 / V2（14:00 到期）在本轮，V3（16:00 到期）不在本轮。
        </p>
      </div>
      <div class="page-actions">
        <button class="btn primary" data-testid="run-full-scenario" type="button" :disabled="busy !== ''" @click="runScript">
          {{ busy === 'script' ? '演练中…' : '一键演练完整场景' }}
        </button>
        <button class="btn" data-testid="refresh-scenario" type="button" @click="reload">刷新状态</button>
        <button class="btn ghost" data-testid="recheck-reset" type="button" :disabled="busy !== ''" @click="resetAll">
          重置演示场景
        </button>
      </div>
    </header>

    <p v-if="errorMessage" class="error-text banner" role="alert" data-testid="recheck-error">{{ errorMessage }}</p>
    <p v-else-if="loading" class="hint">正在读取续查场景…</p>

    <template v-if="snap">
      <!-- 不变量校验清单 -->
      <div class="check-strip" data-testid="check-strip">
        <article
          v-for="check in snap.checks"
          :key="check.key"
          class="check-chip"
          :class="{ pass: check.pass, fail: !check.pass }"
          :data-testid="`check-${check.key}`"
          :data-pass="String(check.pass)"
          :title="check.detail || check.label"
        >
          <span class="check-mark">{{ check.pass ? '✓' : '•' }}</span>
          <span class="check-label">{{ check.label }}</span>
          <span v-if="check.detail" class="check-detail">{{ check.detail }}</span>
        </article>
      </div>

      <div class="stat-row">
        <article class="stat-card">
          <span class="stat-label">本轮选证</span>
          <strong class="stat-value">{{ selected.length }} / {{ snap.targets.filter((t) => t.纳入本轮).length }}</strong>
        </article>
        <article class="stat-card">
          <span class="stat-label">续查取证事实</span>
          <strong class="stat-value">{{ snap.evidences.length }}</strong>
        </article>
        <article class="stat-card">
          <span class="stat-label">缺回复告警</span>
          <strong class="stat-value warn">{{ openAlerts.length }}</strong>
        </article>
        <article class="stat-card">
          <span class="stat-label">已办结告警</span>
          <strong class="stat-value ok">{{ closedAlerts.length }}</strong>
        </article>
      </div>

      <!-- ① 多选凭证 -->
      <section class="panel" data-testid="target-panel">
        <h3>① 多选快失效凭证，一次提交多条复查</h3>
        <div class="table-scroll">
          <table class="data-table">
            <thead>
              <tr>
                <th class="col-check">选择</th>
                <th>凭证</th>
                <th>证书编号</th>
                <th>颁发方</th>
                <th>原验证编号</th>
                <th>原结论生效时刻</th>
                <th>有效期至</th>
                <th>本轮范围</th>
              </tr>
            </thead>
            <tbody>
              <tr
                v-for="target in snap.targets"
                :key="target.key"
                :data-testid="`cert-row-${target.key}`"
                :data-cert="target.key"
                :class="{ 'out-of-round': !target.纳入本轮 }"
              >
                <td class="col-check">
                  <input
                    type="checkbox"
                    :data-testid="`cert-checkbox-${target.key}`"
                    :checked="isSelected(target.key)"
                    :disabled="!target.纳入本轮 || busy !== ''"
                    :aria-label="`选择凭证 ${target.key}`"
                    @change="toggleSelect(target.key)"
                  />
                </td>
                <td><strong>{{ target.key }}</strong></td>
                <td>{{ target.证书编号 }}</td>
                <td>{{ target.颁发方 }}</td>
                <td class="mono">{{ target.原验证编号 }}</td>
                <td>{{ target.结论生效时刻 }}</td>
                <td :class="{ deadline: target.key === 'V1' || target.key === 'V2' }">{{ target.有效期至 }}</td>
                <td>
                  <span v-if="target.纳入本轮" class="badge in-round">纳入本轮（14:00 截点）</span>
                  <span v-else class="badge out-round" :title="target.不可选原因 ?? ''">不在本轮 · 16:00 到期</span>
                </td>
              </tr>
            </tbody>
          </table>
        </div>
        <div class="panel-foot">
          <span class="hint">已选：{{ selected.length ? selected.join('、') : '无' }}；V3 为 16:00 到期凭证，已确认不在 14:00 本轮。</span>
          <button
            class="btn primary"
            data-testid="batch-recheck-submit"
            type="button"
            :disabled="selected.length === 0 || busy !== ''"
            @click="submit"
          >
            {{ busy === 'submit' ? '提交中…' : `一次提交 ${selected.length} 条批量续查` }}
          </button>
        </div>
      </section>

      <!-- ② 批次与受理单 -->
      <section class="panel" data-testid="batch-panel">
        <h3>② 续查批次与续查受理单（原受理号贯穿回查 / 续办）</h3>
        <p v-if="!snap.batches.length" class="hint">尚未提交批次，请先在上方勾选 V1、V2 并提交。</p>
        <div v-for="batch in snap.batches" :key="batch['批次编号']" class="batch-block" :data-testid="`batch-${batch['批次编号']}`">
          <div class="batch-head">
            <strong class="mono">{{ batch['批次编号'] }}</strong>
            <span class="badge" :class="batch.closed ? 'ok' : 'warn'">{{ batch['状态'] }}</span>
            <span class="hint">提交时刻 {{ batch['提交时刻'] }} · 提交人 {{ batch['提交人'] }} · 凭证 {{ (batch['证书标签'] as string[]).join('、') }}</span>
            <span class="hint">取证 {{ batch['办结数'] }}/{{ batch['证书数'] }} · 缺回复 {{ batch['缺回复数'] }}</span>
          </div>
          <div class="table-scroll">
            <table class="data-table">
              <thead>
                <tr>
                  <th>续查受理号（原受理号）</th>
                  <th>凭证</th>
                  <th>原验证编号</th>
                  <th>请求轮次链</th>
                  <th>受理单状态</th>
                  <th>取证事实</th>
                </tr>
              </thead>
              <tbody>
                <tr v-for="ticket in ticketsOf(batch['批次编号'])" :key="ticket.id" :data-testid="`ticket-${ticket['证书标签']}`">
                  <td class="mono">{{ ticket['受理号'] }}</td>
                  <td><strong>{{ ticket['证书标签'] }}</strong>（{{ ticket['证书编号'] }}）</td>
                  <td class="mono">{{ ticket['原验证编号'] }}</td>
                  <td>
                    <span v-for="chain in ticket['请求链']" :key="chain['轮次'] + chain['动作']" class="chain-chip">
                      第{{ chain['轮次'] }}轮 · {{ chain['动作'] }}<em>{{ chain['时刻'] }}</em>
                    </span>
                  </td>
                  <td><span class="badge" :class="ticketStateClass(ticket['状态'])">{{ ticket['状态'] }}</span></td>
                  <td class="mono">{{ ticket['取证事实编号'] || '—' }}</td>
                </tr>
              </tbody>
            </table>
          </div>
        </div>
      </section>

      <!-- ③ 异常告警待办 -->
      <section class="panel" data-testid="alert-panel">
        <div class="panel-title-row">
          <h3>③ 异常告警待办 · 缺回复接办与续办重试</h3>
          <div class="issuer-controls">
            <button class="btn" data-testid="issuer-v2-late" type="button" :disabled="busy !== ''" @click="lateProof">
              模拟颁发方晚到 V2 可用结论
            </button>
            <button class="btn" data-testid="issuer-v2-recover" type="button" :disabled="busy !== ''" @click="recover">
              模拟颁发方 V2 链路恢复
            </button>
          </div>
        </div>
        <p v-if="!snap.alerts.length" class="hint">暂无缺回复告警；提交 V1、V2 批次且 V2 回执被截住后，这里会出现 V2 告警。</p>
        <article
          v-for="alert in snap.alerts"
          :key="alert['告警编号']"
          class="alert-card"
          :class="{ closed: alert.closed }"
          :data-testid="`alert-card-${alert['证书标签']}`"
        >
          <div class="alert-head">
            <span class="mono strong">{{ alert['告警编号'] }}</span>
            <span class="badge" :class="alert.closed ? 'ok' : 'warn'">{{ alert['处置状态'] }}</span>
            <span class="hint">{{ alert['告警类型'] }} · {{ alert['告警时间'] }} · 负责人 {{ alert['负责人'] }}</span>
          </div>
          <dl class="alert-todo">
            <div><dt>等待回应证书</dt><dd data-testid="alert-waiting-cert">{{ alert['等待回应证书'] }}</dd></div>
            <div><dt>按受理单回查</dt><dd class="mono">{{ alert['续查受理号'] }}</dd></div>
            <div><dt>待办事项</dt><dd>{{ alert['待办事项'] }}</dd></div>
          </dl>
          <div class="prior-proofs" data-testid="alert-prior-proofs">
            <p class="sub-title">之前已收到的证明及其有效期（受理时提供原证明）：</p>
            <table class="mini-table">
              <thead>
                <tr><th>证明 / 编号</th><th>颁发方</th><th>结论</th><th>生效时刻</th><th>有效期至</th><th>来源</th></tr>
              </thead>
              <tbody>
                <tr v-for="(proof, idx) in alert['之前已收到的证明']" :key="idx">
                  <td class="mono">{{ proof['证明名称'] || proof['原验证编号'] }}</td>
                  <td>{{ proof['颁发方'] }}</td>
                  <td>{{ proof['验证结果'] }}</td>
                  <td>{{ proof['生效时刻'] }}</td>
                  <td class="deadline">{{ proof['有效期至'] }}</td>
                  <td>{{ proof['来源'] }}</td>
                </tr>
              </tbody>
            </table>
          </div>
          <div class="alert-actions">
            <button
              class="btn"
              :data-testid="`alert-accept-${alert['证书标签']}`"
              type="button"
              :disabled="alert.closed || busy !== ''"
              @click="accept(alert)"
            >
              受理告警（提供原证明）
            </button>
            <button
              class="btn primary"
              :data-testid="`alert-handle-${alert['证书标签']}`"
              type="button"
              :disabled="alert.closed || busy !== ''"
              @click="handle(alert)"
            >
              回查受理单并以原受理号续办
            </button>
            <span v-if="alert.closed" class="ok-text" data-testid="alert-closed-tag">
              已办结：{{ alert['取证事实编号'] }}（处置结果已同步告警待办与异常告警模块）
            </span>
          </div>
        </article>
      </section>

      <!-- ④ 取证事实 -->
      <section class="panel" data-testid="evidence-panel">
        <h3>④ 采用的验证结果 · 取证事实（标明颁发方 / 原验证编号 / 生效时刻）</h3>
        <p v-if="!snap.evidences.length" class="hint">尚无取证事实。</p>
        <div class="table-scroll">
          <table class="data-table">
            <thead>
              <tr>
                <th>取证事实编号</th>
                <th>凭证</th>
                <th>颁发方</th>
                <th>原验证编号</th>
                <th>验证结果</th>
                <th>生效时刻</th>
                <th>有效期至</th>
                <th>续查受理号</th>
                <th>轮次 / 来源 / 办结方</th>
                <th>更正</th>
              </tr>
            </thead>
            <tbody>
              <tr
                v-for="ev in snap.evidences"
                :key="ev['取证事实编号']"
                :data-testid="`evidence-row-${ev['证书标签']}`"
                :data-evidence="ev['取证事实编号']"
              >
                <td class="mono strong">{{ ev['取证事实编号'] }}</td>
                <td><strong>{{ ev['证书标签'] }}</strong></td>
                <td>{{ ev['颁发方'] }}</td>
                <td class="mono">{{ ev['原验证编号'] }}</td>
                <td>{{ ev['验证结果'] }}（{{ ev['结论状态'] }}）</td>
                <td>{{ ev['生效时刻'] }}</td>
                <td class="deadline">{{ ev['有效期至'] }}</td>
                <td class="mono">{{ ev['续查受理号'] }}</td>
                <td>
                  <span class="chain-chip">第{{ ev['取证轮次'] }}轮</span>
                  <span class="hint">{{ ev['来源'] }} · {{ ev['办结方'] }}</span>
                </td>
                <td>
                  <span v-if="ev['更正引用'].length" class="badge in-round">{{ ev['更正引用'].join('、') }}</span>
                  <span v-else class="hint">—</span>
                </td>
              </tr>
            </tbody>
          </table>
        </div>
      </section>

      <!-- ⑤ 颁发方更正 -->
      <section class="panel" data-testid="correction-panel">
        <div class="panel-title-row">
          <h3>⑤ 颁发方更正送达（核对原请求是否接上、第几轮生效）</h3>
          <button class="btn primary" data-testid="v1-correction-deliver" type="button" :disabled="busy !== ''" @click="deliverCorrection">
            同时向 V1 送达颁发方更正
          </button>
        </div>
        <p v-if="!snap.corrections.length" class="hint">
          提交批次并受理 V2 告警后，可向 V1 送达颁发方更正；更正沿 V1 首轮原受理号回挂原颁发请求，并记录生效轮次。
        </p>
        <article v-for="corr in snap.corrections" :key="corr['更正编号']" class="correction-card" data-testid="correction-card-V1">
          <div class="alert-head">
            <span class="mono strong">{{ corr['更正编号'] }}</span>
            <span class="badge in-round" data-testid="correction-round">第 {{ corr['生效轮次'] }} 轮生效</span>
            <span class="badge ok" v-if="corr['原请求已接上']">原颁发请求已接上</span>
            <span class="hint">{{ corr['标题'] }} · 送达 {{ corr['送达时刻'] }}</span>
          </div>
          <dl class="alert-todo">
            <div><dt>挂接原受理号</dt><dd class="mono" data-testid="correction-request">{{ corr['请求键'] }}</dd></div>
            <div><dt>原验证编号</dt><dd class="mono">{{ corr['原验证编号'] }}</dd></div>
            <div><dt>关联取证事实</dt><dd class="mono">{{ corr['关联取证事实编号'] || '—' }}</dd></div>
          </dl>
          <table class="mini-table">
            <thead><tr><th>更正字段</th><th>更正前</th><th>更正后</th></tr></thead>
            <tbody>
              <tr v-for="change in corr['更正内容']" :key="change['字段']">
                <td>{{ change['字段'] }}</td>
                <td class="muted-text">{{ change['更正前'] }}</td>
                <td>{{ change['更正后'] }}</td>
              </tr>
            </tbody>
          </table>
          <p class="hint">{{ corr['说明'] }}</p>
        </article>
      </section>

      <!-- ⑥ 流转时间线 -->
      <section class="panel" data-testid="event-panel">
        <h3>⑥ 处置流转记录</h3>
        <div class="timeline-list">
          <div v-for="event in [...snap.events].reverse()" :key="event['事件编号']" class="timeline-item" :data-testid="`event-${event['事件编号']}`">
            <span class="timeline-time mono">{{ event['时刻'] }}</span>
            <span class="timeline-phase">{{ event['阶段'] }}</span>
            <span class="timeline-summary">{{ event['摘要'] }}</span>
          </div>
        </div>
      </section>
    </template>
  </section>
</template>

<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'

import {
  acceptAlert,
  deliverCorrection as apiDeliverCorrection,
  fetchScenario,
  handleAlert,
  recoverIssuer,
  resetScenario,
  runFullScript,
  simulateLateProof,
  submitBatch,
  type ActionEnvelope,
  type RecheckSnapshot,
} from '@/api/recheck'

const snap = ref<RecheckSnapshot | null>(null)
const loading = ref(true)
const errorMessage = ref('')
const selected = ref<string[]>(['V1', 'V2'])
const busy = ref('')

const openAlerts = computed(() => snap.value?.alerts.filter((a) => !a.closed) ?? [])
const closedAlerts = computed(() => snap.value?.alerts.filter((a) => a.closed) ?? [])

async function reload() {
  loading.value = true
  errorMessage.value = ''
  try {
    snap.value = await fetchScenario()
    // 场景重置后勾选状态回到默认的 V1/V2。
    if (!snap.value.batches.length) selected.value = ['V1', 'V2']
  } catch (error) {
    errorMessage.value = error instanceof Error ? error.message : '场景读取失败'
  } finally {
    loading.value = false
  }
}

function isSelected(key: string): boolean {
  return selected.value.includes(key)
}

function toggleSelect(key: string) {
  const index = selected.value.indexOf(key)
  if (index >= 0) selected.value = selected.value.filter((item) => item !== key)
  else selected.value = [...selected.value, key]
}

function ticketsOf(batchNo: string): Record<string, any>[] {
  return snap.value?.tickets.filter((ticket) => ticket['批次编号'] === batchNo) ?? []
}

function ticketStateClass(status: string): string {
  if (status.includes('办结')) return 'ok'
  if (status.includes('中断') || status.includes('缺回复') || status.includes('等待')) return 'warn'
  return 'info'
}

async function applyEnvelope(task: string, call: () => Promise<ActionEnvelope>, successHint?: string) {
  busy.value = task
  errorMessage.value = ''
  try {
    const result = await call()
    if (!result.ok) throw new Error(result.message)
    if (result.snapshot) snap.value = result.snapshot
    else await reload()
    if (successHint && result.message) errorMessage.value = ''
  } catch (error) {
    errorMessage.value = error instanceof Error ? error.message : '操作失败'
  } finally {
    busy.value = ''
  }
}

function submit() {
  return applyEnvelope('submit', () => submitBatch([...selected.value], '验证员·林岚'))
}

function resetAll() {
  return applyEnvelope('reset', resetScenario).then(() => {
    selected.value = ['V1', 'V2']
  })
}

function runScript() {
  return applyEnvelope('script', runFullScript).then(() => {
    selected.value = ['V1', 'V2']
  })
}

function lateProof() {
  return applyEnvelope('late', () => simulateLateProof('V2'))
}

function recover() {
  return applyEnvelope('recover', () => recoverIssuer('V2'))
}

function deliverCorrection() {
  return applyEnvelope('correction', () => apiDeliverCorrection('V1'))
}

function accept(alert: Record<string, any>) {
  return applyEnvelope(`accept-${alert['证书标签']}`, () => acceptAlert(alert['告警编号']))
}

function handle(alert: Record<string, any>) {
  return applyEnvelope(`handle-${alert['证书标签']}`, () => handleAlert(alert['告警编号']))
}

onMounted(reload)
</script>

<style scoped>
.recheck-page { display: block; }
.banner { margin: 8px 0 12px; padding: 10px 14px; background: #fef3f2; border: 1px solid #fecdca; border-radius: 8px; }
.hint { color: var(--muted); font-size: 12.5px; }
.mono { font-family: 'IBM Plex Mono', ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 12.5px; white-space: nowrap; }
.strong { font-weight: 700; }
.deadline { font-weight: 700; color: #b42318; white-space: nowrap; }
.muted-text { color: var(--muted); }
.ok-text { color: #175849; font-size: 12.5px; font-weight: 600; }

.check-strip { display: grid; grid-template-columns: repeat(auto-fit, minmax(280px, 1fr)); gap: 8px; margin: 14px 0; }
.check-chip { display: flex; align-items: flex-start; gap: 8px; background: #fff; border: 1px solid var(--border); border-left-width: 4px; border-radius: 8px; padding: 8px 10px; font-size: 12.5px; }
.check-chip.pass { border-left-color: #22c55e; }
.check-chip.fail { border-left-color: #ef4444; background: #fff7f6; }
.check-mark { font-weight: 800; line-height: 1.5; }
.check-chip.pass .check-mark { color: #16a34a; }
.check-chip.fail .check-mark { color: #dc2626; }
.check-label { flex: 1; line-height: 1.5; }
.check-detail { color: var(--muted); font-size: 11.5px; white-space: nowrap; }

.stat-value.warn { color: #b42318; }
.stat-value.ok { color: #175849; }

.panel { background: #fff; border: 1px solid var(--border); border-radius: 12px; padding: 16px 18px; margin: 14px 0; }
.panel h3 { margin: 0 0 12px; font-size: 16px; color: #1f2937; }
.panel-title-row { display: flex; align-items: center; justify-content: space-between; gap: 12px; flex-wrap: wrap; margin-bottom: 12px; }
.panel-title-row h3 { margin: 0; }
.panel-foot { display: flex; align-items: center; justify-content: space-between; gap: 12px; margin-top: 12px; flex-wrap: wrap; }
.issuer-controls { display: flex; gap: 8px; flex-wrap: wrap; }

.col-check { width: 44px; text-align: center; }
.col-check input { width: 18px; height: 18px; accent-color: var(--brand); cursor: pointer; }
tr.out-of-round { opacity: 0.72; background: #f8faf8; }

.badge { display: inline-block; padding: 2px 9px; border-radius: 999px; font-size: 12px; font-weight: 600; white-space: nowrap; }
.badge.in-round, .badge.ok { background: #e7f4ec; color: #175849; }
.badge.out-round, .badge.warn { background: #fdf0e6; color: #b54708; }
.badge.info { background: #e8eefc; color: #1d4ed8; }

.chain-chip { display: inline-flex; flex-direction: column; gap: 2px; background: #eef3ef; border: 1px solid #d5e0d8; border-radius: 6px; padding: 3px 8px; margin: 2px 6px 2px 0; font-size: 12px; color: #344e40; }
.chain-chip em { font-style: normal; color: var(--muted); font-size: 11px; }

.batch-block { border: 1px solid #e3eae5; border-radius: 10px; padding: 12px; margin-bottom: 12px; background: #fcfdfc; }
.batch-head { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; margin-bottom: 10px; }

.alert-card { border: 1px solid #f0d4cf; border-left: 5px solid #dc2626; border-radius: 10px; padding: 14px; margin-bottom: 14px; background: #fffafa; }
.alert-card.closed { border-color: #cfe3d6; border-left-color: #16a34a; background: #f8fdf9; }
.alert-head { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; margin-bottom: 10px; }
.alert-todo { display: grid; grid-template-columns: repeat(auto-fit, minmax(220px, 1fr)); gap: 8px 18px; margin: 0 0 10px; }
.alert-todo dt { font-size: 12px; color: var(--muted); margin-bottom: 2px; }
.alert-todo dd { margin: 0; font-size: 13px; line-height: 1.5; }
.prior-proofs { margin: 8px 0 12px; }
.sub-title { font-size: 12.5px; font-weight: 700; color: #344e40; margin: 0 0 6px; }
.mini-table { width: 100%; border-collapse: collapse; background: #fff; border: 1px solid var(--border); border-radius: 8px; overflow: hidden; }
.mini-table th, .mini-table td { border-bottom: 1px solid #eef1ef; padding: 7px 9px; font-size: 12.5px; text-align: left; }
.mini-table th { background: #eef3ef; color: #344e40; white-space: nowrap; }
.alert-actions { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; }

.correction-card { border: 1px solid #d8e2f5; border-left: 5px solid #1d4ed8; border-radius: 10px; padding: 14px; margin-bottom: 14px; background: #fbfcff; }

.timeline-list { display: flex; flex-direction: column; gap: 0; }
.timeline-item { display: grid; grid-template-columns: 132px 150px 1fr; gap: 10px; padding: 9px 4px; border-bottom: 1px dashed #e3eae5; font-size: 13px; align-items: baseline; }
.timeline-time { color: var(--muted); }
.timeline-phase { color: #175849; font-weight: 700; font-size: 12.5px; white-space: nowrap; }
.timeline-summary { line-height: 1.55; }

@media (max-width: 720px) {
  .timeline-item { grid-template-columns: 1fr; gap: 2px; }
  .panel { padding: 12px; }
}
</style>
