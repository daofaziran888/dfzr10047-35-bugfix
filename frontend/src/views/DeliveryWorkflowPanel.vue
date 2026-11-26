<template>
  <section class="delivery-panel" data-testid="delivery-workflow-panel">
    <header class="panel-head">
      <h3>投递确认 · 实际产物轮次与校验回执</h3>
      <p class="panel-desc">
        服务端只对实际解析产物签发实际列校验回执；投递确认显示将被校验的产物轮次、
        缺少的列与实际行数，写入结果未知时先走查收入口，不从失效预览直接重发。
      </p>
    </header>

    <div class="panel-error" v-if="errorMessage" data-testid="workflow-error">
      {{ errorMessage }}
    </div>

    <!-- 1. 登记实际解析产物（交付候选） -->
    <form class="workflow-form" @submit.prevent="onRegister">
      <h4>1. 登记交付候选（实际解析产物）</h4>
      <div class="form-grid">
        <label>
          <span>契约编号</span>
          <input v-model="form.contractNo" data-testid="wf-contract" required placeholder="如 OC-001" />
        </label>
        <label>
          <span>实际列（逗号分隔）</span>
          <input v-model="form.columns" data-testid="wf-columns" required placeholder="如 id,country" />
        </label>
        <label>
          <span>实际行数</span>
          <input v-model.number="form.rowCount" data-testid="wf-rows" type="number" min="0" required />
        </label>
        <label>
          <span>登记时间</span>
          <input v-model="form.createdAt" data-testid="wf-time" required placeholder="2026-09-05T10:00:00" />
        </label>
      </div>
      <div class="form-actions">
        <button class="btn primary" data-testid="wf-register" type="submit">登记产物并分配轮次</button>
        <button class="btn ghost" type="button" @click="reload">刷新</button>
      </div>
    </form>

    <!-- 2. 产物轮次与实际列校验回执 -->
    <div class="rounds-block">
      <h4>2. 将被校验的产物轮次、缺少的列与实际行数</h4>
      <table class="data-table" v-if="artifacts.length">
        <thead>
          <tr>
            <th>轮次</th>
            <th>产物编号</th>
            <th>实际列</th>
            <th>实际行数</th>
            <th>缺少的列</th>
            <th>隔离阻断</th>
            <th>状态</th>
            <th>操作</th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="artifact in artifacts" :key="artifact.artifact_id" :data-testid="`artifact-${artifact.round_no}`">
            <td>R{{ artifact.round_no }}</td>
            <td>{{ artifact.artifact_id }}</td>
            <td>{{ artifact.columns.join(', ') || '—' }}</td>
            <td>{{ artifact.row_count }}</td>
            <td :class="{ 'cell-danger': missingOf(artifact).length }">
              {{ missingOf(artifact).join(', ') || '无缺失' }}
            </td>
            <td :class="{ 'cell-danger': artifact.has_unreviewed_quarantine }">
              {{ artifact.has_unreviewed_quarantine ? '未复核隔离阻断' : '无' }}
            </td>
            <td>
              <span :class="badgeClass(artifact)">{{ receiptStatus(artifact) }}</span>
              <em v-if="artifact.superseded" class="muted">（已被新轮次取代，按原轮次保留）</em>
            </td>
            <td>
              <button
                class="link"
                type="button"
                :data-testid="`validate-${artifact.artifact_id}`"
                @click="onValidate(artifact)"
              >
                签发实际列回执
              </button>
            </td>
          </tr>
        </tbody>
      </table>
      <p v-else class="empty-state">该契约下暂无解析产物，请先登记交付候选。</p>
    </div>

    <!-- 3. 投递申请与送达确认 -->
    <div class="requests-block">
      <h4>3. 投递申请、送达确认与查收</h4>
      <form class="workflow-form inline" @submit.prevent="onRequest">
        <label>
          <span>目标位置</span>
          <input v-model="deliverForm.targetPath" data-testid="wf-target" required placeholder="/data/cooked/..." />
        </label>
        <label>
          <span>输出格式</span>
          <input v-model="deliverForm.outputFormat" data-testid="wf-format" required placeholder="parquet" />
        </label>
        <button class="btn primary" data-testid="wf-request" type="submit">凭回执申请投递</button>
      </form>

      <table class="data-table" v-if="requests.length">
        <thead>
          <tr>
            <th>申请编号</th>
            <th>依据轮次</th>
            <th>校验回执</th>
            <th>验证列 / 行数</th>
            <th>目标位置</th>
            <th>状态</th>
            <th>实际送达列 / 行数</th>
            <th>操作</th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="req in requests" :key="req.request_id" :data-testid="`request-${req.request_id}`">
            <td>{{ req.request_id }}</td>
            <td>R{{ req.round_no }}</td>
            <td>{{ req.receipt_id }}</td>
            <td>{{ req.actual_columns.join(', ') }} / {{ req.row_count }}</td>
            <td>{{ req.target_path }}</td>
            <td>
              <span :class="reqBadgeClass(req)">{{ req.status }}</span>
              <small v-if="req.reject_reason" class="cell-danger block">{{ req.reject_reason }}</small>
            </td>
            <td>
              <template v-if="req.written_rows">
                {{ req.written_columns.join(', ') }} / {{ req.written_rows }}
              </template>
              <em v-else class="muted">尚未写入</em>
            </td>
            <td class="row-actions">
              <button
                v-if="canSend(req)"
                class="link"
                type="button"
                :data-testid="`send-${req.request_id}`"
                @click="onSend(req, false)"
              >
                确认送达
              </button>
              <button
                v-if="canSend(req)"
                class="link"
                type="button"
                :data-testid="`interrupt-${req.request_id}`"
                @click="onSend(req, true)"
              >
                模拟响应中断
              </button>
              <template v-if="req.write_unknown || req.status === '写入未知'">
                <button
                  class="link"
                  type="button"
                  :data-testid="`reconcile-yes-${req.request_id}`"
                  @click="onReconcile(req, true)"
                >
                  查收：已实际写入
                </button>
                <button
                  class="link"
                  type="button"
                  :data-testid="`reconcile-no-${req.request_id}`"
                  @click="onReconcile(req, false)"
                >
                  查收：未写入
                </button>
              </template>
              <button
                class="link"
                type="button"
                :data-testid="`resume-${req.request_id}`"
                @click="onResume(req)"
              >
                接班人核对
              </button>
            </td>
          </tr>
        </tbody>
      </table>
      <p v-else class="empty-state">暂无投递申请。</p>
    </div>

    <!-- 4. 接班人续做核对结论 -->
    <div v-if="resumeDetail" class="resume-block" data-testid="resume-detail">
      <h4>4. 接班人凭原回执核对结论</h4>
      <p :class="resumeDetail.eligible ? 'cell-ok' : 'cell-danger'">
        {{ resumeMessage }}
      </p>
      <ul class="resume-facts">
        <li>原申请轮次：R{{ resumeDetail.request.round_no }}（回执 {{ resumeDetail.request.receipt_id }}）</li>
        <li>
          最新产物轮次：
          <template v-if="resumeDetail.latest_artifact">R{{ resumeDetail.latest_artifact.round_no }}</template>
          <em v-else class="muted">无</em>
        </li>
        <li>
          最新回执结论：
          <template v-if="resumeDetail.latest_receipt">
            {{ resumeDetail.latest_receipt.passed ? '通过' : '未通过' }}
            <span v-if="resumeDetail.latest_receipt.missing_columns.length" class="cell-danger">
              （缺列：{{ resumeDetail.latest_receipt.missing_columns.join(', ') }}）
            </span>
          </template>
          <em v-else class="muted">回执未到，重发前须先核对是否已有实际送达</em>
        </li>
        <li>目标是否已有送达：{{ resumeDetail.target_already_delivered ? '是' : '否' }}</li>
      </ul>
    </div>
  </section>
</template>

<script setup lang="ts">
import { onMounted, reactive, ref } from 'vue'

import {
  listArtifacts,
  listRequests,
  reconcileDelivery,
  registerArtifact,
  requestDelivery,
  resumeRequest,
  sendDelivery,
  validateArtifact,
} from '@/api/delivery-workflow'
import type {
  DeliverRequestRow,
  ParseArtifact,
  ResumeDetail,
  ValidationReceipt,
} from '@/api/delivery-workflow'

const props = defineProps<{ contractNo: string }>()

const artifacts = ref<ParseArtifact[]>([])
const requests = ref<DeliverRequestRow[]>([])
const receipts = ref<Record<string, ValidationReceipt>>({})
const errorMessage = ref('')
const resumeDetail = ref<ResumeDetail | null>(null)
const resumeMessage = ref('')

const form = reactive({
  contractNo: props.contractNo,
  columns: 'id',
  rowCount: 1,
  createdAt: '2026-09-05T10:00:00',
})

const deliverForm = reactive({
  targetPath: '/data/cooked/default/',
  outputFormat: 'parquet',
})

function nowIso(): string {
  return new Date().toISOString().replace(/\.\d+Z$/, '')
}

function receiptOf(artifact: ParseArtifact): ValidationReceipt | undefined {
  return receipts.value[`VR-${artifact.artifact_id}`]
}

function missingOf(artifact: ParseArtifact): string[] {
  return receiptOf(artifact)?.missing_columns ?? []
}

function receiptStatus(artifact: ParseArtifact): string {
  const receipt = receiptOf(artifact)
  if (!receipt) return '待校验'
  return receipt.passed ? '回执通过' : '回执未通过'
}

function badgeClass(artifact: ParseArtifact): string {
  const receipt = receiptOf(artifact)
  if (!receipt) return 'badge badge-muted'
  return receipt.passed ? 'badge badge-ok' : 'badge badge-danger'
}

function reqBadgeClass(req: DeliverRequestRow): string {
  if (req.status === '已送达') return 'badge badge-ok'
  if (req.write_unknown || req.status === '写入未知') return 'badge badge-warn'
  if (req.reject_reason) return 'badge badge-danger'
  return 'badge badge-muted'
}

function canSend(req: DeliverRequestRow): boolean {
  return !req.write_unknown && req.status !== '已送达'
}

async function reload() {
  errorMessage.value = ''
  try {
    const contractNo = form.contractNo || props.contractNo
    artifacts.value = await listArtifacts(contractNo)
    requests.value = await listRequests(contractNo)
  } catch (error) {
    errorMessage.value = error instanceof Error ? error.message : '工作流数据读取失败'
  }
}

async function onRegister() {
  errorMessage.value = ''
  try {
    const columns = form.columns.split(',').map((c) => c.trim()).filter(Boolean)
    const rows = Array.from({ length: form.rowCount }, (_, index) => {
      const row: Record<string, string> = {}
      for (const column of columns) row[column] = column === 'country' ? 'CN' : `${index + 1}`
      return row
    })
    const result = await registerArtifact(form.contractNo, columns, rows, form.createdAt)
    if (!result.ok) throw new Error(result.message)
    await reload()
  } catch (error) {
    errorMessage.value = error instanceof Error ? error.message : '产物登记失败'
  }
}

async function onValidate(artifact: ParseArtifact) {
  errorMessage.value = ''
  try {
    const result = await validateArtifact(artifact.artifact_id, nowIso())
    if (!result.ok) throw new Error(result.message)
    receipts.value[result.data.receipt_id] = result.data
    await reload()
  } catch (error) {
    errorMessage.value = error instanceof Error ? error.message : '回执签发失败'
  }
}

async function onRequest() {
  errorMessage.value = ''
  try {
    const result = await requestDelivery(
      form.contractNo, deliverForm.targetPath, deliverForm.outputFormat, nowIso(),
    )
    if (!result.ok) throw new Error(result.message)
    await reload()
  } catch (error) {
    errorMessage.value = error instanceof Error ? error.message : '投递申请失败'
  }
}

async function onSend(req: DeliverRequestRow, interrupt: boolean) {
  errorMessage.value = ''
  try {
    const result = await sendDelivery(req.request_id, nowIso(), interrupt)
    if (!result.ok && !interrupt) throw new Error(result.message)
    if (!result.ok) errorMessage.value = result.message
    await reload()
  } catch (error) {
    errorMessage.value = error instanceof Error ? error.message : '送达确认失败'
  }
}

async function onReconcile(req: DeliverRequestRow, actuallyWritten: boolean) {
  errorMessage.value = ''
  try {
    const result = await reconcileDelivery(req.request_id, actuallyWritten, nowIso())
    if (!result.ok) throw new Error(result.message)
    await reload()
  } catch (error) {
    errorMessage.value = error instanceof Error ? error.message : '查收核对失败'
  }
}

async function onResume(req: DeliverRequestRow) {
  errorMessage.value = ''
  try {
    const result = await resumeRequest(req.request_id)
    if (!result.ok) throw new Error(result.message)
    resumeDetail.value = result.data
    resumeMessage.value = result.message
  } catch (error) {
    errorMessage.value = error instanceof Error ? error.message : '接班人核对失败'
  }
}

onMounted(reload)
</script>

<style scoped>
.delivery-panel {
  border: 1px solid var(--border-color, #d8dee6);
  border-radius: 10px;
  padding: 18px;
  margin: 18px 0;
  background: var(--panel-bg, #fbfcfe);
}
.panel-head h3 {
  margin: 0 0 6px;
}
.panel-desc {
  color: #5b6470;
  font-size: 13px;
  margin: 0 0 12px;
}
.workflow-form {
  border-top: 1px dashed #d8dee6;
  padding-top: 12px;
  margin-top: 12px;
}
.workflow-form.inline {
  display: flex;
  gap: 12px;
  align-items: flex-end;
  flex-wrap: wrap;
}
.form-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(220px, 1fr));
  gap: 10px;
  margin-bottom: 10px;
}
.form-grid label,
.workflow-form.inline label {
  display: flex;
  flex-direction: column;
  gap: 4px;
  font-size: 13px;
}
.form-actions {
  display: flex;
  gap: 8px;
}
.rounds-block,
.requests-block,
.resume-block {
  margin-top: 18px;
}
.badge {
  padding: 2px 8px;
  border-radius: 999px;
  font-size: 12px;
}
.badge-ok {
  background: #e3f6e8;
  color: #1d7a37;
}
.badge-danger {
  background: #fde7e7;
  color: #b42318;
}
.badge-warn {
  background: #fdf3dc;
  color: #9a6700;
}
.badge-muted {
  background: #eef1f5;
  color: #5b6470;
}
.cell-danger {
  color: #b42318;
}
.cell-ok {
  color: #1d7a37;
}
.muted {
  color: #88919c;
}
.block {
  display: block;
  margin-top: 2px;
}
.resume-facts {
  margin: 8px 0 0;
  padding-left: 18px;
  font-size: 13px;
  line-height: 1.8;
}
.panel-error {
  background: #fde7e7;
  color: #b42318;
  padding: 8px 12px;
  border-radius: 6px;
  margin-bottom: 10px;
}
</style>
