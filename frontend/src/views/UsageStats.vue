<template>
  <div class="usage-stats page-shell">
    <div class="page-header">
      <div class="page-header-main">
        <div class="page-kicker">Analytics</div>
        <h2 class="page-title">用量统计</h2>
      </div>
    </div>

    <el-card class="filter-card" shadow="never">
      <template #header>
        <div class="card-header-simple">
          <div>
            <div class="panel-title">筛选条件</div>
          </div>
          <el-button v-if="isMobile" link type="primary" @click="filtersCollapsed = !filtersCollapsed">
            {{ filtersCollapsed ? '展开' : '折叠' }}
          </el-button>
        </div>
      </template>
      <el-row v-show="!isMobile || !filtersCollapsed" :gutter="20">
        <el-col :xs="24" :sm="12" :lg="4">
          <el-select v-model="filterDays" placeholder="时间范围" @change="handleQuickRangeChange">
            <el-option :value="7" label="最近 7 天" />
            <el-option :value="14" label="最近 14 天" />
            <el-option :value="30" label="最近 30 天" />
            <el-option :value="90" label="最近 90 天" />
          </el-select>
        </el-col>
        <!-- 窄屏区间选择器的双面板弹层放不下，拆成起止两个单面板输入 -->
        <template v-if="isMobile">
          <el-col :xs="12">
            <el-date-picker
              v-model="customStartTime"
              type="datetime"
              placeholder="开始时间"
              value-format="YYYY-MM-DDTHH:mm:ss"
              clearable
            />
          </el-col>
          <el-col :xs="12">
            <el-date-picker
              v-model="customEndTime"
              type="datetime"
              placeholder="结束时间"
              value-format="YYYY-MM-DDTHH:mm:ss"
              clearable
            />
          </el-col>
        </template>
        <el-col v-else :xs="24" :sm="12" :lg="8">
          <el-date-picker
            v-model="filterDateRange"
            type="datetimerange"
            range-separator="至"
            start-placeholder="开始时间"
            end-placeholder="结束时间"
            value-format="YYYY-MM-DDTHH:mm:ss"
            clearable
            @change="handleDateRangeChange"
          />
        </el-col>
        <el-col :xs="12" :sm="12" :lg="4">
          <el-select
            v-model="filterKeyId"
            :placeholder="isMobile ? '筛选 Key' : '筛选 Key / 输入 Key ID'"
            filterable
            allow-create
            default-first-option
            clearable
            @change="() => loadData({ resetLogsPage: true })"
          >
            <el-option
              v-for="k in keyOptions"
              :key="k.id"
              :value="k.id"
              :label="`${k.name} (ID: ${k.id})`"
            />
          </el-select>
        </el-col>
        <el-col :xs="12" :sm="12" :lg="4">
          <el-select
            v-model="filterProviders"
            placeholder="筛选提供商"
            multiple
            filterable
            allow-create
            default-first-option
            clearable
            collapse-tags
            collapse-tags-tooltip
            @change="() => loadData({ resetLogsPage: true })"
          >
            <el-option
              v-for="provider in providerOptions"
              :key="provider"
              :value="provider"
              :label="provider"
            />
          </el-select>
        </el-col>
        <el-col :xs="12" :sm="12" :lg="4">
          <el-select
            v-model="filterModels"
            placeholder="筛选模型"
            multiple
            filterable
            allow-create
            default-first-option
            clearable
            collapse-tags
            collapse-tags-tooltip
            @change="() => loadData({ resetLogsPage: true })"
          >
            <el-option
              v-for="model in modelOptions"
              :key="model.value"
              :value="model.value"
              :label="model.label"
            />
          </el-select>
        </el-col>
        <el-col :xs="12" :sm="12" :lg="4">
          <el-select v-model="filterStatus" placeholder="筛选状态" clearable @change="() => { resetToFirstPage(); loadLogs() }">
            <el-option value="success" label="成功" />
            <el-option value="error" label="失败" />
            <el-option value="in_progress" label="进行中" />
          </el-select>
        </el-col>
        <el-col v-if="showUserFilter" :xs="12" :sm="12" :lg="4">
          <el-select v-model="userIdFilter" placeholder="筛选用户" clearable filterable @change="() => loadData({ resetLogsPage: true })">
            <el-option
              v-for="item in userOptions"
              :key="item.id"
              :label="item.username"
              :value="item.id"
            />
          </el-select>
        </el-col>
      </el-row>
    </el-card>

    <!-- 窄屏：概览卡片压成一行 5 个的紧凑格子，并可整块折叠 -->
    <el-card v-if="isMobile" class="summary-card-wrap" shadow="never">
      <template #header>
        <div class="card-header-simple">
          <div class="panel-title">请求概览</div>
          <el-button link type="primary" @click="summaryCollapsed = !summaryCollapsed">
            {{ summaryCollapsed ? '展开' : '折叠' }}
          </el-button>
        </div>
      </template>
      <div v-show="!summaryCollapsed" class="summary-grid summary-grid--mobile">
        <div v-for="item in summaryCards" :key="item.label" class="summary-card">
          <span class="summary-card__label">{{ item.label }}</span>
          <strong class="summary-card__value">{{ item.value }}</strong>
        </div>
      </div>
    </el-card>

    <div v-else class="summary-grid">
      <div v-for="item in summaryCards" :key="item.label" class="summary-card">
        <span class="summary-card__label">{{ item.label }}</span>
        <strong class="summary-card__value">{{ item.value }}</strong>
        <span class="summary-card__hint">{{ item.hint }}</span>
      </div>
    </div>

    <el-card class="chart-card" shadow="never">
      <template #header>
        <div class="card-header-simple">
          <div>
            <div class="panel-title">用量趋势</div>
          </div>
          <el-button v-if="isMobile" link type="primary" @click="chartCollapsed = !chartCollapsed">
            {{ chartCollapsed ? '展开' : '折叠' }}
          </el-button>
        </div>
      </template>
      <v-chart
        v-show="!isMobile || !chartCollapsed"
        :option="chartOption"
        class="chart-view"
        :class="{ 'chart-view--mobile': isMobile }"
        autoresize
      />
    </el-card>

    <el-card class="logs-card" shadow="never">
      <template #header>
        <div class="logs-header">
          <div>
            <div class="panel-title">请求记录</div>
            <div class="panel-subtitle">仅保留最近 7 天实时明细，历史区间统计基于按天汇总</div>
          </div>
        </div>
      </template>
      <el-tabs v-model="activeTab" class="logs-tabs" @tab-change="handleTabChange">
        <el-tab-pane label="文本模型调用" name="text">
      <!-- 窄屏：15 列表格改为卡片流，详细字段折叠在「详情」里 -->
      <div v-if="isMobile" class="log-card-list" v-loading="loadingLogs">
        <div v-if="!logs.length" class="log-card-empty">暂无数据</div>
        <div v-for="row in logs" :key="row.id" class="log-card">
          <div class="log-card__head">
            <span class="log-card__model">{{ row.model || '-' }}</span>
            <span class="log-card__time">{{ formatTableTime(row.request_time) }}</span>
          </div>
          <div class="log-card__meta">
            <el-button v-if="showUserFilter" link type="primary" class="log-card__key" @click="openKeyDetail(row.api_key_id)">
              {{ getLogKeyName(row) || `#${row.api_key_id}` }}
            </el-button>
            <span v-else class="log-card__key log-card__key--static">
              {{ getLogKeyName(row) || `#${row.api_key_id}` }}
            </span>
            <el-tag :type="getStatusTagType(row.status)" size="small">{{ getStatusLabel(row.status) }}</el-tag>
          </div>
          <div class="log-card__foot">
            <span class="log-card__latency">{{ formatCompactLatency(row.latency_ms) }}</span>
            <span class="log-card__tokens">{{ formatCompactTokenValue(row.total_tokens) }} Tokens</span>
            <button type="button" class="log-card__toggle" @click="toggleLogExpand(row.id)">
              <span>{{ isLogExpanded(row.id) ? '收起' : '详情' }}</span>
              <el-icon :class="{ 'is-open': isLogExpanded(row.id) }"><ArrowDown /></el-icon>
            </button>
          </div>
          <div v-show="isLogExpanded(row.id)" class="log-card__rows">
            <div class="log-card__row">
              <span class="log-card__label">ID</span>
              <span class="log-card__value">{{ row.id }}</span>
            </div>
            <div v-if="row.actual_model" class="log-card__row">
              <span class="log-card__label">实际模型</span>
              <span class="log-card__value">{{ row.actual_model }}</span>
            </div>
            <div class="log-card__row">
              <span class="log-card__label">Token</span>
              <span class="log-card__value">
                入 {{ formatCompactTokenValue(row.prompt_tokens) }} /
                实 {{ formatCompactTokenValue(getActualInputTokens(row)) }} /
                出 {{ formatCompactTokenValue(row.completion_tokens) }}
                <template v-if="row.cache_tokens"> / 缓存 {{ formatCompactTokenValue(row.cache_tokens) }}</template>
              </span>
            </div>
            <div class="log-card__row">
              <span class="log-card__label">耗时</span>
              <span class="log-card__value">
                上游 {{ formatCompactLatency(row.upstream_latency_ms) }} /
                CPA {{ formatCompactLatency(row.cpa_overhead_ms) }}
              </span>
            </div>
            <div v-if="row.error_message" class="log-card__row">
              <span class="log-card__label">错误</span>
              <span class="log-card__value log-card__value--error">{{ row.error_message }}</span>
            </div>
          </div>
        </div>
      </div>

      <el-table v-else :data="logs" stripe border v-loading="loadingLogs" height="600" class="logs-table" size="small">
        <el-table-column prop="id" label="ID" width="64" />
        <el-table-column prop="api_key_id" label="Key ID" width="60">
          <template #default="{ row }">
            <el-button v-if="showUserFilter" link type="primary" class="key-id-link" @click="openKeyDetail(row.api_key_id)">
              {{ row.api_key_id }}
            </el-button>
            <span v-else class="key-id-static">{{ row.api_key_id }}</span>
          </template>
        </el-table-column>
        <el-table-column prop="api_key_name" label="Key 名称" width="90">
          <template #default="{ row }">
            <el-tooltip
              v-if="getLogKeyName(row)"
              effect="dark"
              placement="top"
              :show-after="80"
              :content="getLogKeyName(row)"
            >
              <div class="model-cell">{{ getLogKeyName(row) }}</div>
            </el-tooltip>
            <span v-else>-</span>
          </template>
        </el-table-column>
        <el-table-column prop="model" label="模型" width="90">
          <template #default="{ row }">
            <el-tooltip
              v-if="row.model"
              effect="dark"
              placement="top"
              popper-class="model-tooltip"
              :show-after="80"
              :offset="4"
              :teleported="true"
              :popper-options="modelTooltipPopperOptions"
            >
              <template #content>
                <div class="model-tooltip__content">
                  {{ row.actual_model ? `${row.model} / ${row.actual_model}` : row.model }}
                </div>
              </template>
              <div class="model-cell">
                <span>{{ row.model }}</span>
                <span v-if="row.actual_model" style="color: #909399; font-size: 10px"> /{{ row.actual_model }}</span>
              </div>
            </el-tooltip>
            <span v-else>-</span>
          </template>
        </el-table-column>
        <el-table-column prop="prompt_tokens" label="输入 Token" width="80" align="right">
          <template #default="{ row }">
            {{ formatCompactTokenValue(row.prompt_tokens) }}
          </template>
        </el-table-column>
        <el-table-column label="实际 Token" width="75" align="right">
          <template #default="{ row }">
            {{ formatCompactTokenValue(getActualInputTokens(row)) }}
          </template>
        </el-table-column>
        <el-table-column prop="completion_tokens" label="输出 Token" width="75" align="right">
          <template #default="{ row }">
            {{ formatCompactTokenValue(row.completion_tokens) }}
          </template>
        </el-table-column>
        <el-table-column prop="cache_tokens" label="缓存 Token" width="80" align="right">
          <template #default="{ row }">
            {{ row.cache_tokens ? formatCompactTokenValue(row.cache_tokens) : '-' }}
          </template>
        </el-table-column>
        <el-table-column prop="total_tokens" label="总 Token" width="67" align="right">
          <template #default="{ row }">
            {{ formatCompactTokenValue(row.total_tokens) }}
          </template>
        </el-table-column>
        <el-table-column prop="latency_ms" label="总耗时" width="88" align="right">
          <template #default="{ row }">
            {{ formatCompactLatency(row.latency_ms) }}
          </template>
        </el-table-column>
        <el-table-column prop="upstream_latency_ms" label="上游耗时" width="88" align="right">
          <template #default="{ row }">
            {{ formatCompactLatency(row.upstream_latency_ms) }}
          </template>
        </el-table-column>
        <el-table-column prop="cpa_overhead_ms" label="CPA 耗时" width="75" align="right">
          <template #default="{ row }">
            {{ formatCompactLatency(row.cpa_overhead_ms) }}
          </template>
        </el-table-column>
        <el-table-column prop="status" label="状态" width="64" align="center">
          <template #default="{ row }">
            <el-tag :type="getStatusTagType(row.status)" size="small">
              {{ getStatusLabel(row.status) }}
            </el-tag>
          </template>
        </el-table-column>
        <el-table-column prop="request_time" label="请求时间" width="108">
          <template #default="{ row }">
            {{ formatTableTime(row.request_time) }}
          </template>
        </el-table-column>
        <el-table-column prop="error_message" label="错误信息" width="120">
          <template #default="{ row }">
            <el-tooltip
              v-if="row.error_message"
              effect="dark"
              placement="top"
              popper-class="error-message-tooltip"
              :show-after="150"
            >
              <template #content>
                <div class="error-message-tooltip__content">{{ row.error_message }}</div>
              </template>
              <div class="error-message-cell">{{ row.error_message }}</div>
            </el-tooltip>
            <span v-else>-</span>
          </template>
        </el-table-column>
      </el-table>

      <div class="pagination">
        <el-pagination
          v-model:current-page="currentPage"
          v-model:page-size="pageSize"
          :page-sizes="pageSizeOptions"
          :total="totalLogs"
          :small="isMobile"
          :pager-count="isMobile ? 5 : 7"
          :layout="isMobile ? 'prev, pager, next, sizes, total' : 'total, sizes, prev, pager, next'"
          @current-change="handlePageChange"
          @size-change="handlePageSizeChange"
        />
      </div>
      </el-tab-pane>
      <el-tab-pane label="图片模型调用" name="image">
        <div v-loading="imageLoading">
          <div v-if="!imageTasks.length" class="log-card-empty">暂无图片调用记录（外部 API 调用与面板生成的图片任务均在此显示）</div>
          <template v-else>
            <!-- 窄屏：表格改为卡片流，与文本 tab 同款交互 -->
            <div v-if="isMobile" class="log-card-list">
              <div v-for="row in imageTasks" :key="row.id" class="log-card">
                <div class="log-card__head">
                  <span class="log-card__model">{{ row.model || '-' }}</span>
                  <span class="log-card__time">{{ formatTableTime(row.created_at) }}</span>
                </div>
                <div class="log-card__meta">
                  <el-tag :type="row.source === 'api' ? 'warning' : 'success'" size="small">
                    {{ row.source === 'api' ? 'API' : '面板' }}
                  </el-tag>
                  <el-tag :type="row.status === 'success' ? 'success' : 'danger'" size="small">
                    {{ row.status === 'success' ? '成功' : '失败' }}
                  </el-tag>
                  <el-button
                    v-if="showUserFilter && row.api_key_id"
                    link
                    type="primary"
                    class="log-card__key"
                    @click="openImageKeyDetail(row.api_key_id)"
                  >
                    {{ row.api_key_name || `#${row.api_key_id}` }}
                  </el-button>
                  <span v-else class="log-card__key log-card__key--static">{{ row.api_key_name || '-' }}</span>
                </div>
                <div class="log-card__foot">
                  <span class="log-card__latency">{{ row.duration_ms ? row.duration_ms + 'ms' : '-' }}</span>
                  <span class="log-card__tokens">{{ (row.results || []).filter((r) => r.image_url).length }} 张图片</span>
                  <button type="button" class="log-card__toggle" @click="toggleLogExpand(`img-${row.id}`)">
                    <span>{{ isLogExpanded(`img-${row.id}`) ? '收起' : '详情' }}</span>
                    <el-icon :class="{ 'is-open': isLogExpanded(`img-${row.id}`) }"><ArrowDown /></el-icon>
                  </button>
                </div>
                <div v-show="isLogExpanded(`img-${row.id}`)" class="log-card__rows">
                  <div class="log-card__row">
                    <span class="log-card__label">ID</span>
                    <span class="log-card__value">{{ row.id }}</span>
                  </div>
                  <div class="log-card__row">
                    <span class="log-card__label">提示词</span>
                    <span class="log-card__value">{{ row.prompt || '-' }}</span>
                  </div>
                  <div v-if="(row.results || []).some((r) => r.image_url)" class="log-card__row">
                    <span class="log-card__label">生成图片</span>
                    <span class="log-card__value">
                      <a
                        v-for="(result, index) in (row.results || []).filter((r) => r.image_url)"
                        :key="index"
                        :href="result.image_url"
                        target="_blank"
                        rel="noopener noreferrer"
                        style="color: var(--el-color-primary); margin-right: 10px; white-space: nowrap;"
                      >查看图片{{ (row.results || []).filter((r) => r.image_url).length > 1 ? index + 1 : '' }}</a>
                    </span>
                  </div>
                  <div v-if="row.error_summary" class="log-card__row">
                    <span class="log-card__label">错误</span>
                    <span class="log-card__value log-card__value--error">{{ row.error_summary }}</span>
                  </div>
                </div>
              </div>
            </div>
            <el-table v-else :data="imageTasks" stripe border size="small" height="600">
            <el-table-column prop="id" label="ID" width="64" />
            <el-table-column prop="created_at" label="时间" width="108">
              <template #default="{ row }">
                {{ formatTableTime(row.created_at) }}
              </template>
            </el-table-column>
            <el-table-column prop="source" label="来源" width="70" align="center">
              <template #default="{ row }">
                <el-tag :type="row.source === 'api' ? 'warning' : 'success'" size="small">
                  {{ row.source === 'api' ? 'API' : '面板' }}
                </el-tag>
              </template>
            </el-table-column>
            <el-table-column prop="api_key_name" label="命中 Key" width="110" show-overflow-tooltip>
              <template #default="{ row }">
                <el-button
                  v-if="showUserFilter && row.api_key_id"
                  link
                  type="primary"
                  @click="openImageKeyDetail(row.api_key_id)"
                >
                  {{ row.api_key_name || `Key #${row.api_key_id}` }}
                </el-button>
                <span v-else>{{ row.api_key_name || '-' }}</span>
              </template>
            </el-table-column>
            <el-table-column prop="model" label="模型" width="150" show-overflow-tooltip>
              <template #default="{ row }">{{ row.model || '-' }}</template>
            </el-table-column>
            <el-table-column prop="prompt" label="提示词" min-width="200">
              <template #default="{ row }">
                <el-tooltip
                  v-if="row.prompt"
                  effect="dark"
                  placement="top"
                  popper-class="error-message-tooltip"
                  :show-after="150"
                >
                  <template #content>
                    <div class="error-message-tooltip__content">{{ row.prompt }}</div>
                  </template>
                  <div class="error-message-cell">{{ row.prompt }}</div>
                </el-tooltip>
                <span v-else>-</span>
              </template>
            </el-table-column>
            <el-table-column prop="status" label="状态" width="70" align="center">
              <template #default="{ row }">
                <el-tag :type="row.status === 'success' ? 'success' : 'danger'" size="small">
                  {{ row.status === 'success' ? '成功' : '失败' }}
                </el-tag>
              </template>
            </el-table-column>
            <el-table-column prop="duration_ms" label="耗时" width="88" align="right">
              <template #default="{ row }">
                {{ row.duration_ms ? row.duration_ms + 'ms' : '-' }}
              </template>
            </el-table-column>
            <el-table-column label="生成图片" width="150">
              <template #default="{ row }">
                <template v-if="(row.results || []).some((r) => r.image_url)">
                  <a
                    v-for="(result, index) in (row.results || []).filter((r) => r.image_url)"
                    :key="index"
                    :href="result.image_url"
                    target="_blank"
                    rel="noopener noreferrer"
                    style="color: var(--el-color-primary); margin-right: 8px; white-space: nowrap;"
                  >查看图片{{ (row.results || []).filter((r) => r.image_url).length > 1 ? index + 1 : '' }}</a>
                </template>
                <span v-else>-</span>
              </template>
            </el-table-column>
          </el-table>
          </template>
          <div class="pagination">
            <el-pagination
              v-model:current-page="imagePage"
              v-model:page-size="imagePageSize"
              :page-sizes="pageSizeOptions"
              :total="imageTotal"
              :small="isMobile"
              :pager-count="isMobile ? 5 : 7"
              :layout="isMobile ? 'prev, pager, next, sizes, total' : 'total, sizes, prev, pager, next'"
              @current-change="handleImagePageChange"
              @size-change="handleImagePageSizeChange"
            />
          </div>
        </div>
      </el-tab-pane>
    </el-tabs>
    </el-card>

    <el-dialog
      v-model="keyDetailDialogVisible"
      title="Key 详情"
      width="960px"
      @closed="handleKeyDetailDialogClosed"
    >
      <div v-loading="keyDetailLoading" class="key-detail-dialog">
        <el-descriptions :column="isMobile ? 1 : 2" border>
          <el-descriptions-item label="Key ID">{{ keyDetail.id || '-' }}</el-descriptions-item>
          <el-descriptions-item label="名称">
            <span>{{ keyDetail.name || '-' }}</span>
            <el-button
              v-if="keyDetail.password"
              link
              size="small"
              style="margin-left: 6px; padding: 0"
              title="复制登录密码"
              @click="copyKeyPassword(keyDetail.password)"
            ><el-icon><View /></el-icon></el-button>
          </el-descriptions-item>
          <el-descriptions-item label="提供商">{{ keyDetail.provider || '-' }}</el-descriptions-item>
          <el-descriptions-item label="API Key">{{ keyDetail.api_key_masked || '-' }}</el-descriptions-item>
          <el-descriptions-item label="请求地址">
            <a v-if="keyDetail.base_url" :href="keyDetail.base_url" target="_blank" rel="noopener noreferrer" style="color:var(--el-color-primary);word-break:break-all;">{{ keyDetail.base_url }}</a>
            <span v-else>-</span>
          </el-descriptions-item>
          <el-descriptions-item label="启用状态">
            <el-button
              :type="keyDetail.is_active ? 'success' : 'danger'"
              size="small"
              :loading="keyDetailToggling"
              @click="toggleKeyDetailActive"
            >
              {{ keyDetail.is_active ? '已启用' : '已关闭' }}
            </el-button>
          </el-descriptions-item>
          <el-descriptions-item label="权重">{{ keyDetail.weight ?? '-' }}</el-descriptions-item>
          <el-descriptions-item label="区间请求数">{{ Number(keyDetailSummary.total_requests || 0).toLocaleString('zh-CN') }}</el-descriptions-item>
          <el-descriptions-item label="区间成功率">{{ getSuccessRate(keyDetailSummary) }}%</el-descriptions-item>
          <el-descriptions-item label="区间总 Token">{{ formatTokenValue(keyDetailSummary.total_tokens) }}</el-descriptions-item>
          <el-descriptions-item label="区间输入 Token">{{ formatTokenValue(keyDetailSummary.prompt_tokens) }}</el-descriptions-item>
          <el-descriptions-item label="区间缓存 Token">{{ formatTokenValue(keyDetailSummary.cache_tokens) }}</el-descriptions-item>
          <el-descriptions-item label="区间输出 Token">{{ formatTokenValue(keyDetailSummary.completion_tokens) }}</el-descriptions-item>
          <el-descriptions-item label="累计请求数">{{ Number(keyDetail.request_count || 0).toLocaleString('zh-CN') }}</el-descriptions-item>
          <el-descriptions-item label="累计总 Token">{{ formatTokenValue(keyDetail.total_tokens) }}</el-descriptions-item>
          <el-descriptions-item label="累计输入 Token">{{ formatTokenValue(keyDetail.prompt_tokens) }}</el-descriptions-item>
          <el-descriptions-item label="累计缓存 Token">{{ formatTokenValue(keyDetail.cache_tokens) }}</el-descriptions-item>
          <el-descriptions-item label="累计输出 Token">{{ formatTokenValue(keyDetail.completion_tokens) }}</el-descriptions-item>
          <el-descriptions-item label="平均上游耗时">{{ formatLatency(keyDetailSummary.avg_upstream_latency_ms) }}</el-descriptions-item>
          <el-descriptions-item label="CPA 额外耗时">{{ formatLatency(keyDetailSummary.avg_cpa_overhead_ms) }}</el-descriptions-item>
          <el-descriptions-item label="账户余额" :span="isMobile ? 1 : 2">
            <span v-if="keyDetailBalanceLoading" style="color: #909399; font-size: 13px">查询中...</span>
            <span v-else-if="keyDetailBalance">
              <span style="color: #10b981; font-weight: 600">${{ keyDetailBalance.balance_usd.toFixed(4) }}</span>
              <span style="color: #909399; font-size: 12px; margin-left: 8px">已用 ${{ keyDetailBalance.used_usd.toFixed(4) }}</span>
            </span>
            <span v-else style="color: #909399; font-size: 13px">-</span>
          </el-descriptions-item>
        </el-descriptions>

        <el-card shadow="never" class="key-detail-logs-card">
          <template #header>
            <div class="card-header-simple">
              <div>
                <div class="panel-title">最近请求记录</div>
                <div class="panel-subtitle">查看该 Key 最近命中的请求明细</div>
              </div>
            </div>
          </template>

          <el-table :data="keyDetailLogs" stripe border size="small" v-loading="keyDetailLogsLoading" max-height="360" class="usage-key-detail-table">
            <el-table-column prop="id" label="ID" width="72" />
            <el-table-column prop="model" label="模型" min-width="140">
              <template #default="{ row }">
                <el-tooltip v-if="row.model" effect="dark" placement="top" :show-after="80">
                  <template #content>{{ row.actual_model ? `${row.model} / ${row.actual_model}` : row.model }}</template>
                  <div class="model-cell">
                    <span>{{ row.model }}</span>
                    <span v-if="row.actual_model" style="color: #909399; font-size: 10px"> /{{ row.actual_model }}</span>
                  </div>
                </el-tooltip>
                <span v-else>-</span>
              </template>
            </el-table-column>
            <el-table-column prop="prompt_tokens" label="输入 Token" width="90" align="right">
              <template #default="{ row }">
                {{ formatCompactTokenValue(row.prompt_tokens) }}
              </template>
            </el-table-column>
            <el-table-column label="实际 Token" width="75" align="right">
              <template #default="{ row }">
                {{ formatCompactTokenValue(getActualInputTokens(row)) }}
              </template>
            </el-table-column>
            <el-table-column prop="completion_tokens" label="输出 Token" width="90" align="right">
              <template #default="{ row }">
                {{ formatCompactTokenValue(row.completion_tokens) }}
              </template>
            </el-table-column>
            <el-table-column prop="cache_tokens" label="缓存 Token" width="90" align="right">
              <template #default="{ row }">
                {{ row.cache_tokens ? formatCompactTokenValue(row.cache_tokens) : '-' }}
              </template>
            </el-table-column>
            <el-table-column prop="total_tokens" label="总 Token" width="90" align="right">
              <template #default="{ row }">
                {{ formatCompactTokenValue(row.total_tokens) }}
              </template>
            </el-table-column>
            <el-table-column prop="latency_ms" label="总耗时" width="90" align="right">
              <template #default="{ row }">
                {{ formatCompactLatency(row.latency_ms) }}
              </template>
            </el-table-column>
            <el-table-column prop="status" label="状态" width="72" align="center">
              <template #default="{ row }">
                <el-tag :type="getKeyDetailStatusType(row.status)" size="small">
                  {{ getKeyDetailStatusLabel(row.status) }}
                </el-tag>
              </template>
            </el-table-column>
            <el-table-column prop="request_time" label="请求时间" width="118">
              <template #default="{ row }">
                {{ formatTime(row.request_time) }}
              </template>
            </el-table-column>
          </el-table>

          <div class="pagination">
            <el-pagination
              v-model:current-page="keyDetailLogsPage"
              v-model:page-size="keyDetailLogsPageSize"
              :page-sizes="[10, 20, 50, 100]"
              :total="keyDetailLogsTotal"
              layout="total, sizes, prev, pager, next"
              @current-change="handleKeyDetailLogsPageChange"
              @size-change="handleKeyDetailLogsPageSizeChange"
            />
          </div>
        </el-card>
      </div>
      <template #footer>
        <el-button @click="closeKeyDetailDialog">关闭</el-button>
      </template>
    </el-dialog>
    <ImageKeyDetailDialog ref="imageKeyDetailDialogRef" :show-view-action="false" />
  </div>
</template>

<script setup>
import { ref, computed, onMounted, onBeforeUnmount, watch } from 'vue'
import { useRoute } from 'vue-router'
import { use } from 'echarts/core'
import { CanvasRenderer } from 'echarts/renderers'
import { LineChart, BarChart } from 'echarts/charts'
import { GridComponent, TooltipComponent, LegendComponent } from 'echarts/components'
import VChart from 'vue-echarts'
import { ElMessage } from 'element-plus'
import { View, ArrowDown } from '@element-plus/icons-vue'
import { statsApi, adminApi, authApi, copyText } from '../api'
import { withPasswordDecryption } from '../passwordEncryption'
import { useDisplaySettings } from '../stores/displaySettings'
import ImageKeyDetailDialog from '../components/ImageKeyDetailDialog.vue'

const { formatToken, formatTokenCompact } = useDisplaySettings()

use([CanvasRenderer, LineChart, BarChart, GridComponent, TooltipComponent, LegendComponent])

const USAGE_STATS_STATE_STORAGE_KEY = 'usageStatsViewState'

const restoreUsageStatsState = () => {
  try {
    const raw = localStorage.getItem(USAGE_STATS_STATE_STORAGE_KEY)
    if (!raw) return {}
    const parsed = JSON.parse(raw)
    return typeof parsed === 'object' && parsed ? parsed : {}
  } catch {
    return {}
  }
}

const savedState = restoreUsageStatsState()
const route = useRoute()

// 手机竖屏改用卡片流与折叠面板，桌面端保持原表格与栅格
const MOBILE_QUERY = '(max-width: 768px)'
const isMobile = ref(false)
let mobileMediaQuery = null
const syncMobile = (event) => {
  isMobile.value = event.matches
}

// 窄屏首屏空间紧张：筛选与概览默认折叠，趋势图和记录保持展开
const filtersCollapsed = ref(true)
const summaryCollapsed = ref(true)
const chartCollapsed = ref(false)

// 请求记录卡片的详细信息按需展开，避免每条都铺开十几个字段
const expandedLogIds = ref(new Set())
const isLogExpanded = (id) => expandedLogIds.value.has(id)
const toggleLogExpand = (id) => {
  const next = new Set(expandedLogIds.value)
  if (next.has(id)) next.delete(id)
  else next.add(id)
  expandedLogIds.value = next
}

const filterDays = ref([7, 14, 30, 90].includes(Number(savedState.filterDays)) ? Number(savedState.filterDays) : 7)
const filterDateRange = ref([])
const isCustomDateRange = ref(savedState.dateRangeMode === 'custom' && Array.isArray(savedState.filterDateRange) && savedState.filterDateRange.length === 2)
if (isCustomDateRange.value) {
  filterDateRange.value = savedState.filterDateRange
}
const filterKeyId = ref(savedState.filterKeyId || null)
const filterProviders = ref(Array.isArray(savedState.filterProviders) ? savedState.filterProviders.filter(Boolean) : [])
const filterModels = ref(Array.isArray(savedState.filterModels) ? savedState.filterModels.filter(Boolean) : [])
const filterStatus = ref(typeof savedState.filterStatus === 'string' ? savedState.filterStatus : '')
const keyOptions = ref([])
const providerOptions = ref([])
const modelOptions = ref([])

const keyNameMap = computed(() => {
  const map = {}
  keyOptions.value.forEach((k) => { map[k.id] = k.name })
  return map
})
const getLogKeyName = (row) => row?.api_key_name || keyNameMap.value[row?.api_key_id] || ''
const getLogModelName = (row) => row?.actual_model || row?.model || ''
const userIdFilter = ref(null)
const userOptions = ref([])
const showUserFilter = computed(() => authApi.isAdmin() && authApi.isLoggedIn())

// 图片 tab 命中 Key -> 光影世界同款 Key 详情卡片
const imageKeyDetailDialogRef = ref(null)
const openImageKeyDetail = (apiKeyId) => {
  imageKeyDetailDialogRef.value?.open?.(apiKeyId)
}
const modelTooltipPopperOptions = {
  modifiers: [
    {
      name: 'offset',
      options: {
        offset: [0, 4],
      },
    },
    {
      name: 'preventOverflow',
      options: {
        boundary: 'viewport',
        padding: 8,
      },
    },
    {
      name: 'flip',
      options: {
        fallbackPlacements: ['top-start', 'top-end', 'bottom'],
      },
    },
  ],
}
const keyDetailDialogVisible = ref(false)
const keyDetailLoading = ref(false)
const keyDetail = ref({})
const keyDetailSummary = ref({})
const keyDetailLogs = ref([])
const keyDetailLogsLoading = ref(false)
const keyDetailLogsPage = ref(1)
const keyDetailLogsPageSize = ref(20)
const keyDetailLogsTotal = ref(0)
const keyDetailBalance = ref(null)
const keyDetailBalanceLoading = ref(false)
const keyDetailToggling = ref(false)

const normalizeKeyId = (value) => {
  if (value === null || value === undefined || value === '') return null
  const parsed = Number(value)
  return Number.isInteger(parsed) && parsed > 0 ? parsed : null
}

const formatDateTimeParam = (date) => {
  if (!(date instanceof Date) || Number.isNaN(date.getTime())) return null
  const pad = (value) => String(value).padStart(2, '0')
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}T${pad(date.getHours())}:${pad(date.getMinutes())}:${pad(date.getSeconds())}`
}

const buildQuickDateRange = (days) => {
  const end = new Date()
  const start = new Date(end)
  start.setDate(start.getDate() - Number(days || 7))
  return [formatDateTimeParam(start), formatDateTimeParam(end)]
}

const buildStatsParams = () => {
  const params = {}
  const normalizedKeyId = normalizeKeyId(filterKeyId.value)
  const [startTime, endTime] = filterDateRange.value || []

  if (normalizedKeyId) params.api_key_id = normalizedKeyId
  if (filterProviders.value.length) params.providers = filterProviders.value
  if (filterModels.value.length) params.models = filterModels.value
  if (filterDays.value) params.days = filterDays.value
  if (isCustomDateRange.value) {
    if (startTime) params.start_time = startTime
    if (endTime) params.end_time = endTime
  }
  if (userIdFilter.value) params.user_id = userIdFilter.value

  return params
}

const formatTokenValue = (value) => formatToken.value(value)

const formatCompactTokenValue = (value) => formatTokenCompact.value(value)

const getActualInputTokens = (row) => {
  const promptTokens = Number(row?.prompt_tokens || 0)
  const cacheTokens = Number(row?.cache_tokens || 0)
  return Math.max(promptTokens - cacheTokens, 0)
}

const formatLatencyValue = (value) => {
  const ms = Number(value || 0)
  return `${ms.toLocaleString('zh-CN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })} ms`
}

const formatCompactLatency = (value) => {
  const ms = Math.round(Number(value || 0))
  return `${ms.toLocaleString('zh-CN')}ms`
}
const formatLatency = (value) => {
  const ms = Math.round(Number(value || 0))
  return `${ms.toLocaleString('zh-CN')} ms`
}

const getSuccessRate = (row) => {
  const totalRequests = Number(row?.total_requests || 0)
  const successRequests = Number(row?.success_requests || 0)
  if (!totalRequests) return 0
  return Math.round((successRequests / totalRequests) * 100)
}

const openKeyDetail = async (apiKeyId) => {
  const keyId = normalizeKeyId(apiKeyId)
  if (!keyId) return

  keyDetailDialogVisible.value = true
  keyDetailLoading.value = true
  keyDetailBalance.value = null
  try {
    const [keyData, summaryData] = await Promise.all([
      adminApi.getKey(keyId),
      statsApi.getSummary({ api_key_id: keyId, days: filterDays.value }),
    ])
    keyDetail.value = keyData || {}
    keyDetailSummary.value = summaryData || {}
    keyDetailLogsPage.value = 1
    await loadKeyDetailLogs(keyId)
    loadKeyDetailBalance(keyId)
  } catch (e) {
    ElMessage.error(e.message || '加载 Key 详情失败')
  } finally {
    keyDetailLoading.value = false
  }
}

const loadKeyDetailBalance = async (keyId) => {
  keyDetailBalanceLoading.value = true
  try {
    const data = await withPasswordDecryption(() => adminApi.getProviderBalance(keyId))
    keyDetailBalance.value = data
  } catch {
    keyDetailBalance.value = null
  } finally {
    keyDetailBalanceLoading.value = false
  }
}

const toggleKeyDetailActive = async () => {
  const keyId = normalizeKeyId(keyDetail.value?.id)
  if (!keyId || keyDetailToggling.value) return
  keyDetailToggling.value = true
  try {
    const updated = await adminApi.toggleKey(keyId)
    keyDetail.value = { ...keyDetail.value, is_active: updated.is_active }
    ElMessage.success(updated.is_active ? 'Key 已启用' : 'Key 已关闭')
  } catch (e) {
    ElMessage.error(e.message || '操作失败')
  } finally {
    keyDetailToggling.value = false
  }
}

const copyKeyPassword = async (password) => {
  if (!password) return
  try {
    await copyText(password)
    ElMessage.success('密码已复制')
  } catch {
    ElMessage.error('复制失败')
  }
}

const loadKeyDetailLogs = async (keyId = normalizeKeyId(keyDetail.value?.id)) => {
  if (!keyId) return
  keyDetailLogsLoading.value = true
  try {
    const result = await statsApi.getLogs({
      api_key_id: keyId,
      days: filterDays.value,
      page: keyDetailLogsPage.value,
      limit: keyDetailLogsPageSize.value,
    })
    keyDetailLogs.value = Array.isArray(result) ? result : (result.items || [])
    keyDetailLogsTotal.value = Array.isArray(result) ? result.length : (result.total || 0)
  } catch (e) {
    ElMessage.error(e.message || '加载 Key 用量明细失败')
  } finally {
    keyDetailLogsLoading.value = false
  }
}

const handleKeyDetailLogsPageChange = (page) => {
  keyDetailLogsPage.value = page
  loadKeyDetailLogs()
}

const handleKeyDetailLogsPageSizeChange = (size) => {
  keyDetailLogsPageSize.value = size
  keyDetailLogsPage.value = 1
  loadKeyDetailLogs()
}

const getKeyDetailStatusType = (status) => {
  if (status === 'success') return 'success'
  if (status === 'error') return 'danger'
  if (status === 'in_progress') return 'warning'
  return 'info'
}

const getKeyDetailStatusLabel = (status) => {
  if (status === 'success') return '成功'
  if (status === 'error') return '失败'
  if (status === 'in_progress') return '进行中'
  return status || '-'
}

const closeKeyDetailDialog = () => {
  keyDetailDialogVisible.value = false
}

const handleKeyDetailDialogClosed = () => {
  keyDetail.value = {}
  keyDetailSummary.value = {}
  keyDetailLogs.value = []
  keyDetailLogsTotal.value = 0
  keyDetailLogsPage.value = 1
  keyDetailBalance.value = null
}

const getStatusLabel = (status) => {
  if (status === 'success') return '成功'
  if (status === 'error') return '失败'
  if (status === 'in_progress') return '进行中'
  return status || '-'
}

const getStatusTagType = (status) => {
  if (status === 'success') return 'success'
  if (status === 'error') return 'danger'
  if (status === 'in_progress') return 'warning'
  return 'info'
}

const summary = ref({
  total_requests: 0,
  success_requests: 0,
  error_requests: 0,
  in_progress_requests: 0,
  total_tokens: 0,
  prompt_tokens: 0,
  completion_tokens: 0,
  cache_tokens: 0,
  avg_latency_ms: 0,
  avg_upstream_latency_ms: 0,
  avg_cpa_overhead_ms: 0,
})

const summaryCards = computed(() => [
  {
    label: '总请求数',
    value: Number(summary.value.total_requests || 0).toLocaleString('zh-CN'),
    hint: '选定时间窗内累计请求次数',
  },
  {
    label: '成功请求',
    value: Number(summary.value.success_requests || 0).toLocaleString('zh-CN'),
    hint: '返回成功响应的请求数量',
  },
  {
    label: '失败请求',
    value: Number(summary.value.error_requests || 0).toLocaleString('zh-CN'),
    hint: '命中错误状态的请求数量',
  },
  {
    label: '进行请求',
    value: Number(summary.value.in_progress_requests || 0).toLocaleString('zh-CN'),
    hint: '仍在处理或尚未完成的请求',
  },
  {
    label: '总 Token',
    value: Number(summary.value.total_tokens || 0).toLocaleString('zh-CN'),
    hint: '输入与输出 Token 总和',
  },
  {
    label: '输入 Token',
    value: Number(summary.value.prompt_tokens || 0).toLocaleString('zh-CN'),
    hint: '请求侧累计输入 Token',
  },
  {
    label: '输出 Token',
    value: Number(summary.value.completion_tokens || 0).toLocaleString('zh-CN'),
    hint: '响应侧累计输出 Token',
  },
  {
    label: '缓存 Token',
    value: Number(summary.value.cache_tokens || 0).toLocaleString('zh-CN'),
    hint: '命中缓存的输入 Token 数',
  },
  {
    label: '上游耗时',
    value: formatLatencyValue(summary.value.avg_upstream_latency_ms),
    hint: '请求在上游处理的平均耗时',
  },
  {
    label: 'CPA 耗时',
    value: formatLatencyValue(summary.value.avg_cpa_overhead_ms),
    hint: '系统内部额外处理耗时',
  },
])

const dailyUsage = ref([])
const logs = ref([])
const loadingLogs = ref(false)
const currentPage = ref(Number(savedState.currentPage) > 0 ? Number(savedState.currentPage) : 1)
const pageSize = ref([10, 20, 50, 100].includes(Number(savedState.pageSize)) ? Number(savedState.pageSize) : 50)
const totalLogs = ref(0)
const pageSizeOptions = [10, 20, 50, 100]
const activeTab = ref('text')
const imageTasks = ref([])
const imageTotal = ref(0)
const imagePage = ref(1)
const imagePageSize = ref(20)
const imageLoading = ref(false)
let imageLoadedOnce = false
const AUTO_REFRESH_INTERVAL = 20000
let refreshTimer = null
let summaryAndDailyRequest = null

const parseServerTime = (time) => {
  if (!time) return null
  if (time instanceof Date) return time
  if (typeof time !== 'string') return new Date(time)

  const normalized = /[zZ]|[+\-]\d{2}:\d{2}$/.test(time) ? time : `${time}Z`
  return new Date(normalized)
}

const formatTime = (time) => {
  const date = parseServerTime(time)
  if (!date || Number.isNaN(date.getTime())) {
    return String(time)
  }
  return date.toLocaleString('zh-CN', { hour12: false })
}

const formatTableTime = (time) => {
  const date = parseServerTime(time)
  if (!date || Number.isNaN(date.getTime())) {
    return String(time)
  }
  const pad = (value) => String(value).padStart(2, '0')
  return `${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${pad(date.getHours())}:${pad(date.getMinutes())}`
}

// 窄屏图表可用宽度只有 300 出头：轴名挪到轴顶、数值改紧凑写法、日期只留月日，
// 否则「请求数 / Token 数」和坐标标签会互相挤掉
const formatAxisNumber = (value) => {
  const num = Number(value) || 0
  if (num >= 10000) return `${(num / 10000).toFixed(num >= 100000 ? 0 : 1)}万`
  if (num >= 1000) return `${(num / 1000).toFixed(1)}k`
  return String(num)
}

const chartOption = computed(() => {
  const mobile = isMobile.value
  const labelColor = '#6b7f99'
  return {
    color: ['#3b82f6', '#06b6d4'],
    tooltip: {
      trigger: 'axis',
      backgroundColor: 'rgba(15, 23, 42, 0.84)',
      borderWidth: 0,
      textStyle: { color: '#f8fafc', fontSize: mobile ? 11 : 12 },
      confine: mobile,
    },
    legend: {
      data: ['请求数', 'Token 数'],
      top: 0,
      itemWidth: mobile ? 12 : 25,
      itemHeight: mobile ? 8 : 14,
      itemGap: mobile ? 10 : 16,
      textStyle: { color: '#59708f', fontSize: mobile ? 10 : 12 },
    },
    grid: {
      left: mobile ? 2 : 10,
      right: mobile ? 2 : 10,
      top: mobile ? 46 : 56,
      bottom: mobile ? 2 : 8,
      containLabel: true,
    },
    xAxis: {
      type: 'category',
      data: dailyUsage.value.map((d) => d.date),
      axisLine: { lineStyle: { color: 'rgba(148, 163, 184, 0.22)' } },
      axisLabel: {
        color: labelColor,
        fontSize: mobile ? 9 : 12,
        // 日期只保留 MM-DD，并按可用宽度自动抽稀
        formatter: mobile ? (value) => String(value).slice(5) : undefined,
        hideOverlap: mobile,
      },
    },
    yAxis: [
      {
        type: 'value',
        name: '请求数',
        nameTextStyle: { color: labelColor, fontSize: mobile ? 9 : 12, align: 'left' },
        nameGap: mobile ? 8 : 15,
        axisLabel: {
          color: labelColor,
          fontSize: mobile ? 9 : 12,
          formatter: mobile ? formatAxisNumber : undefined,
        },
        splitLine: { lineStyle: { color: 'rgba(148, 163, 184, 0.14)' } },
      },
      {
        type: 'value',
        name: 'Token 数',
        nameTextStyle: { color: labelColor, fontSize: mobile ? 9 : 12, align: 'right' },
        nameGap: mobile ? 8 : 15,
        axisLabel: {
          color: labelColor,
          fontSize: mobile ? 9 : 12,
          formatter: mobile ? formatAxisNumber : undefined,
        },
        splitLine: { show: false },
      },
    ],
    series: [
      {
        name: '请求数',
        type: 'bar',
        barMaxWidth: mobile ? 16 : 28,
        itemStyle: {
          borderRadius: [10, 10, 0, 0],
        },
        data: dailyUsage.value.map((d) => d.total_requests),
      },
      {
        name: 'Token 数',
        type: 'line',
        yAxisIndex: 1,
        smooth: true,
        symbol: 'circle',
        symbolSize: mobile ? 4 : 7,
        lineStyle: { width: mobile ? 2 : 3 },
        areaStyle: {
          color: 'rgba(6, 182, 212, 0.10)',
        },
        data: dailyUsage.value.map((d) => d.total_tokens),
      },
    ],
  }
})

const loadSummaryAndDaily = async () => {
  if (summaryAndDailyRequest) return summaryAndDailyRequest
  const params = buildStatsParams()
  summaryAndDailyRequest = Promise.all([
    statsApi.getSummary(params),
    statsApi.getDaily(params),
  ]).then(([summaryData, dailyData]) => {
    summary.value = summaryData
    dailyUsage.value = dailyData
  }).finally(() => {
    summaryAndDailyRequest = null
  })
  return summaryAndDailyRequest
}

const loadData = async ({ resetLogsPage = false } = {}) => {
  if (resetLogsPage) {
    resetToFirstPage()
  }
  try {
    await Promise.all([loadSummaryAndDaily(), loadLogs()])
  } catch (e) {
    ElMessage.error(e.message || '加载统计数据失败')
  }
}

const loadLogs = async ({ silent = false } = {}) => {
  loadingLogs.value = true
  try {
    const params = {
      ...buildStatsParams(),
      page: currentPage.value,
      limit: pageSize.value,
    }
    if (filterStatus.value) params.status = filterStatus.value

    const result = await statsApi.getLogs(params)

    if (Array.isArray(result)) {
      logs.value = result
      totalLogs.value = result.length
    } else {
      logs.value = result.items || []
      totalLogs.value = result.total || 0
    }
  } catch (e) {
    if (!silent) ElMessage.error(e.message || '加载日志失败')
  } finally {
    loadingLogs.value = false
  }
}

const loadImageTasks = async ({ silent = false } = {}) => {
  imageLoading.value = true
  try {
    const result = await adminApi.listImageTasks({
      page: imagePage.value,
      limit: imagePageSize.value,
    })
    const data = Array.isArray(result) ? { items: result, total: result.length } : result
    imageTasks.value = data.items || []
    imageTotal.value = data.total || 0
    imageLoadedOnce = true
  } catch (e) {
    if (!silent) ElMessage.error(e.message || '加载图片调用记录失败')
  } finally {
    imageLoading.value = false
  }
}

const handleTabChange = (tab) => {
  if (tab === 'image' && !imageLoadedOnce) loadImageTasks()
}

const handleImagePageChange = (page) => {
  imagePage.value = page
  loadImageTasks()
}

const handleImagePageSizeChange = (size) => {
  imagePageSize.value = size
  imagePage.value = 1
  loadImageTasks()
}

const loadKeyOptions = async () => {
  try {
    const result = await adminApi.listKeys({ page: 1, limit: 200 })
    const items = Array.isArray(result) ? result : (result.items || [])
    keyOptions.value = items.map((item) => ({
      id: item.id,
      name: item.name || `Key ${item.id}`,
      provider: item.provider || '',
    }))
  } catch (e) {
    ElMessage.error(e.message || '加载 Key 列表失败')
  }
}

const loadModelOptions = async () => {
  try {
    const result = await adminApi.listModels()
    const items = Array.isArray(result) ? result : (result.items || [])
    const normalized = items
      .map((item) => {
        const value = item?.model_id || item?.value || item?.name || ''
        const label = item?.display_name ? `${item.display_name} (${value})` : value
        return value ? { value, label } : null
      })
      .filter(Boolean)
    modelOptions.value = Array.from(new Map(normalized.map((item) => [item.value, item])).values())
  } catch (e) {
    ElMessage.error(e.message || '加载模型列表失败')
  }
}

const loadProviderOptions = async () => {
  try {
    const result = await adminApi.getKeyProviders()
    const items = Array.isArray(result) ? result : (result.items || [])
    providerOptions.value = Array.from(new Set(items.filter(Boolean))).sort()
  } catch (e) {
    ElMessage.error(e.message || '加载提供商列表失败')
  }
}

const loadUserOptions = async () => {
  if (!showUserFilter.value) return
  try {
    const users = await authApi.listUsers()
    userOptions.value = Array.isArray(users) ? users : []
  } catch {
    // 忽略
  }
}

const handleQuickRangeChange = (days) => {
  isCustomDateRange.value = false
  filterDateRange.value = []
  loadData({ resetLogsPage: true })
}

const handleDateRangeChange = (value) => {
  isCustomDateRange.value = Boolean(value && value.length)
  if (!isCustomDateRange.value) {
    filterDateRange.value = []
  }
  loadData({ resetLogsPage: true })
}

// 窄屏把区间选择器拆成两个单值输入，这里桥接回同一个 filterDateRange
const makeRangeEndpoint = (index) => computed({
  get: () => filterDateRange.value?.[index] || '',
  set: (value) => {
    const next = [filterDateRange.value?.[0] || '', filterDateRange.value?.[1] || '']
    next[index] = value || ''
    // 半填状态先留住输入，等起止都齐了再触发查询；两端都清空则退回快捷天数
    filterDateRange.value = next
    if (next[0] && next[1]) {
      handleDateRangeChange(next)
    } else if (!next[0] && !next[1]) {
      handleDateRangeChange([])
    }
  },
})
const customStartTime = makeRangeEndpoint(0)
const customEndTime = makeRangeEndpoint(1)

const handlePageChange = (page) => {
  currentPage.value = page
  loadLogs()
}

const handlePageSizeChange = (size) => {
  pageSize.value = size
  currentPage.value = 1
  loadLogs()
}

const stopAutoRefresh = () => {
  if (!refreshTimer) return
  clearInterval(refreshTimer)
  refreshTimer = null
}

const refreshDataSilently = async () => {
  if (document.hidden || loadingLogs.value || summaryAndDailyRequest) return
  try {
    await Promise.all([loadSummaryAndDaily(), loadLogs({ silent: true })])
  } catch {
    // ignore background refresh errors
  }
}

const startAutoRefresh = () => {
  stopAutoRefresh()
  refreshTimer = window.setInterval(refreshDataSilently, AUTO_REFRESH_INTERVAL)
}

const handleVisibilityChange = () => {
  if (document.hidden) {
    stopAutoRefresh()
    return
  }
  refreshDataSilently()
  startAutoRefresh()
}

const resetToFirstPage = () => {
  currentPage.value = 1
}

const saveUsageStatsState = () => {
  localStorage.setItem(USAGE_STATS_STATE_STORAGE_KEY, JSON.stringify({
    filterDays: filterDays.value,
    filterDateRange: isCustomDateRange.value ? filterDateRange.value : [],
    dateRangeMode: isCustomDateRange.value ? 'custom' : 'quick',
    filterKeyId: filterKeyId.value,
    filterProviders: filterProviders.value,
    filterModels: filterModels.value,
    filterStatus: filterStatus.value,
    currentPage: currentPage.value,
    pageSize: pageSize.value,
  }))
}

watch([filterDays, filterDateRange, isCustomDateRange, filterKeyId, filterProviders, filterModels, filterStatus, currentPage, pageSize], saveUsageStatsState, { deep: true })
watch(
  () => route.path,
  (path) => {
    if (path === '/usage') {
      saveUsageStatsState()
    }
  }
)

onMounted(async () => {
  mobileMediaQuery = window.matchMedia(MOBILE_QUERY)
  isMobile.value = mobileMediaQuery.matches
  mobileMediaQuery.addEventListener('change', syncMobile)
  // 过滤选项与统计数据并发加载：远程访问时省一整轮往返
  const tasks = [loadData()]
  if (showUserFilter.value) {
    tasks.push(loadKeyOptions(), loadProviderOptions(), loadModelOptions(), loadUserOptions())
  }
  await Promise.all(tasks)
  document.addEventListener('visibilitychange', handleVisibilityChange)
  startAutoRefresh()
})

onBeforeUnmount(() => {
  stopAutoRefresh()
  mobileMediaQuery?.removeEventListener('change', syncMobile)
  document.removeEventListener('visibilitychange', handleVisibilityChange)
})
</script>

<style scoped>
.card-header-simple {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
}

.panel-title {
  font-size: 17px;
  font-weight: 700;
  color: #10233f;
}

.panel-subtitle {
  margin-top: 12px;
  font-size: 13px;
  line-height: 1.6;
  color: #7f93ad;
}

.summary-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(200px, 1fr));
  gap: 12px;
}

.summary-card {
  display: flex;
  flex-direction: column;
  gap: 8px;
  padding: 12px;
}

.summary-card__label {
  font-size: 13px;
  font-weight: 700;
  color: #6b7f99;
}

.summary-card__value {
  font-size: 26px;
  line-height: 1.2;
  color: #10233f;
}

.summary-card__hint {
  font-size: 12px;
  line-height: 1.6;
  color: #8ba0ba;
}

.chart-view {
  height: 340px;
}

.logs-card {
  min-height: 0;
}

.logs-table :deep(.el-table__cell),
.usage-key-detail-table :deep(.el-table__cell) {
  padding: 8px 0;
}

.logs-table :deep(th.el-table__cell > .cell),
.logs-table :deep(td.el-table__cell > .cell),
.usage-key-detail-table :deep(th.el-table__cell > .cell),
.usage-key-detail-table :deep(td.el-table__cell > .cell) {
  padding: 0 6px;
}

.model-cell {
  display: inline-block;
  max-width: 100%;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

:deep(.model-tooltip) {
  max-width: min(720px, calc(100vw - 48px));
}

.model-tooltip__content {
  max-width: min(720px, calc(100vw - 48px));
  white-space: pre-wrap;
  word-break: break-word;
  line-height: 1.5;
  user-select: text;
}

.error-message-cell {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

:deep(.error-message-tooltip) {
  max-width: min(720px, calc(100vw - 48px));
}

.error-message-tooltip__content {
  max-width: min(720px, calc(100vw - 48px));
  max-height: 60vh;
  overflow: auto;
  white-space: pre-wrap;
  word-break: break-word;
  line-height: 1.6;
}

.pagination {
  margin-top: 12px;
  display: flex;
  justify-content: flex-end;
}

.logs-header {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 10px;
}

.logs-table :deep(.el-table__column-resize-proxy),
.usage-key-detail-table :deep(.el-table__column-resize-proxy) {
  background-color: #409eff;
}

/* ── 移动端：概览格子 / 趋势图 / 请求记录卡片 ── */
.summary-grid--mobile {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: 6px;
}

.summary-grid--mobile .summary-card:nth-child(9),
.summary-grid--mobile .summary-card:nth-child(10) {
  grid-column: span 2;
}

.summary-grid--mobile .summary-card {
  gap: 1px;
  padding: 5px 2px;
  border: 1px solid var(--cpa-border-soft, rgba(148, 163, 184, 0.24));
  border-radius: 10px;
  text-align: center;
}

.summary-grid--mobile .summary-card__label {
  font-size: 9px;
  line-height: 1.25;
  font-weight: 600;
}

/* 前两行每行 4 格，最后两个耗时指标各占 2 格，兼顾信息密度和完整显示 */
.summary-grid--mobile .summary-card__value {
  font-size: clamp(10px, 2.9vw, 12px);
  line-height: 1.2;
  letter-spacing: -0.2px;
  /* 超长数值收省略号，不撑破格子 */
  overflow: hidden;
  white-space: nowrap;
  text-overflow: ellipsis;
}

.chart-view--mobile {
  height: 240px;
}

.log-card-list {
  display: flex;
  flex-direction: column;
  gap: 8px;
  min-height: 120px;
}

.log-card-empty {
  padding: 28px 0;
  text-align: center;
  font-size: 12px;
  color: var(--cpa-text-tertiary, #8ba0ba);
}

.log-card {
  padding: 10px;
  border: 1px solid var(--cpa-border-soft, rgba(148, 163, 184, 0.24));
  border-radius: 12px;
  background: var(--cpa-surface, #fff);
}

.log-card__head {
  display: flex;
  align-items: center;
  gap: 8px;
}

.log-card__model {
  flex: 1;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  font-size: 13px;
  font-weight: 600;
  color: var(--cpa-text-primary, #10233f);
}

.log-card__time {
  flex-shrink: 0;
  font-size: 11px;
  color: var(--cpa-text-tertiary, #8ba0ba);
}

.log-card__meta {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-top: 4px;
}

.log-card__key {
  max-width: 60%;
  padding: 0;
  font-size: 11px;
  overflow: hidden;
}

.log-card__foot {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-top: 6px;
  font-size: 11px;
  color: var(--cpa-text-secondary, #6b7f99);
}

.log-card__tokens {
  margin-right: auto;
}

.log-card__toggle {
  display: inline-flex;
  align-items: center;
  gap: 2px;
  flex-shrink: 0;
  padding: 2px 4px;
  border: none;
  background: none;
  font-size: 11px;
  color: var(--cpa-text-tertiary, #8ba0ba);
  cursor: pointer;
}

.log-card__toggle .el-icon {
  transition: transform 0.2s;
}

.log-card__toggle .el-icon.is-open {
  transform: rotate(180deg);
}

.log-card__rows {
  display: flex;
  flex-direction: column;
  gap: 4px;
  margin-top: 8px;
  padding-top: 8px;
  border-top: 1px dashed var(--cpa-border-soft, rgba(148, 163, 184, 0.24));
}

.log-card__row {
  display: grid;
  grid-template-columns: 52px minmax(0, 1fr);
  gap: 6px;
  font-size: 11px;
}

.log-card__label {
  color: var(--cpa-text-tertiary, #8ba0ba);
}

.log-card__value {
  color: var(--cpa-text-secondary, #6b7f99);
  word-break: break-all;
}

.log-card__value--error {
  color: var(--el-color-danger, #f56c6c);
}

@media (max-width: 768px) {
  /* 桌面端一行一个的自适应格子在窄屏会拉成长条，这里交给上面的 5 列布局 */
  .summary-grid:not(.summary-grid--mobile) {
    grid-template-columns: 1fr;
  }

  .page-title {
    white-space: normal;
  }

  .panel-title {
    font-size: 13px;
  }

  .panel-subtitle {
    margin-top: 4px;
    font-size: 11px;
  }

  .filter-card :deep(.el-card__header),
  .summary-card-wrap :deep(.el-card__header),
  .chart-card :deep(.el-card__header),
  .logs-card :deep(.el-card__header) {
    padding: 8px 12px;
  }

  .filter-card :deep(.el-card__body),
  .summary-card-wrap :deep(.el-card__body),
  .chart-card :deep(.el-card__body),
  .logs-card :deep(.el-card__body) {
    padding: 10px 12px;
  }

  /* 栅格在窄屏由 xs 跨度控制，这里补上纵向间距 */
  .filter-card :deep(.el-col) {
    margin-bottom: 8px;
  }

  .filter-card :deep(.el-input__inner),
  .filter-card :deep(.el-select__placeholder) {
    font-size: 12px;
  }

  /* 日期选择器默认最小宽度会超出半列，压到容器宽度 */
  .filter-card :deep(.el-date-editor.el-input) {
    width: 100%;
  }

  .filter-card :deep(.el-date-editor .el-input__wrapper) {
    padding-left: 6px;
    padding-right: 6px;
  }

  .filter-card :deep(.el-date-editor .el-input__prefix) {
    display: none;
  }

  .pagination {
    justify-content: space-between;
    gap: 8px;
    margin-top: 10px;
  }
}
</style>
