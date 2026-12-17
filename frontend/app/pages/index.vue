<script setup lang="ts">
import type { PipelineStatus } from '../types'
import { useRecommendationsStore } from '../stores/recommendations'
import { useFiltersStore } from '../stores/filters'

const recommendations = useRecommendationsStore()
const filters = useFiltersStore()
const api = useApi()
const operator = useOperator()

const gridDense = ref(false)
onMounted(() => {
  gridDense.value = localStorage.getItem('grid-dense') === 'true'
})
watch(gridDense, (v) => localStorage.setItem('grid-dense', String(v)))

const sortOptions = [
  { label: 'Best Match', value: 'score' },
  { label: 'IMDB Rating', value: 'imdb_rating' },
  { label: 'Newest', value: 'year_desc' },
  { label: 'Oldest', value: 'year_asc' },
  { label: 'Most Voted', value: 'votes' },
  { label: 'A–Z', value: 'title' },
]

function handleExcludeGenre(genre: string) {
  filters.addExcludedGenre(genre)
  recommendations.applyFilters()
}

function handleIncludeLanguage(language: string) {
  filters.addSelectedLanguage(language)
  recommendations.applyFilters()
}

function removeExcludedGenreAndApply(genre: string) {
  filters.removeExcludedGenre(genre)
  recommendations.applyFilters()
}

function removeExcludedLanguageAndApply(language: string) {
  filters.removeExcludedLanguage(language)
  recommendations.applyFilters()
}

async function handleCsvUpload(file: File) {
  try {
    await api.uploadWatchlist(file)
    await recommendations.generate()
  } catch (e: unknown) {
    const err = e as { data?: { detail?: string }; message?: string }
    recommendations.error = err.data?.detail || err.message || 'Failed to upload watchlist'
  }
}

const contentEl = useTemplateRef<HTMLElement>('contentArea')
const showScrollTop = ref(false)

function onScroll() {
  showScrollTop.value = (contentEl.value?.scrollTop ?? 0) > 300
}

function scrollToTop() {
  contentEl.value?.scrollTo({ top: 0, behavior: 'smooth' })
}

// The setup wizard only matters to the operator: visitors cannot start a run, so for
// them an empty deployment reads "Recommendations are being prepared" instead.
const needsSetup = ref(false)
const showSetupWizard = computed(() => needsSetup.value && operator.isOperator.value)
const setupStatus = ref<PipelineStatus | null>(null)
let statusPollInterval: ReturnType<typeof setInterval> | null = null
let statusRetryTimer: ReturnType<typeof setTimeout> | null = null
let unmounted = false

function applyStatus(status: PipelineStatus) {
  setupStatus.value = status
  if (status.pipeline_running) {
    // A pipeline run is already in progress (different tab, prior session, or
    // a page refresh mid-run). Attach to it so the page shows progress and gets
    // the results when it finishes — don't start a new run.
    needsSetup.value = !status.watchlist_ready || !status.scored_db_ready
    recommendations.attachToRunningPipeline()
    return
  }
  // Fresh install: the operator gets the wizard (polling starts when it shows).
  needsSetup.value = !status.watchlist_ready
}

// Status and results load in parallel: the results read (the slow one) must not wait
// for /status. Neither ever starts a run.
async function initializeApp() {
  const statusRead = operator.fetchStatus()
  // Back on this page while a run started earlier is still being followed: let that
  // finish and fetch the results instead of racing it with a second read.
  const resultsRead = recommendations.loading && recommendations.initialized
    ? Promise.resolve()
    : recommendations.loadOrGenerate()
  let status: PipelineStatus | null = null
  try {
    status = await statusRead
  } catch {
    // Backend still starting up: retry the status read below.
  }
  await resultsRead
  if (unmounted) return
  if (status) applyStatus(status)
  else scheduleStatusRetry()
}

function scheduleStatusRetry() {
  if (statusRetryTimer || unmounted) return
  statusRetryTimer = setTimeout(async () => {
    statusRetryTimer = null
    try {
      const status = await operator.fetchStatus()
      if (unmounted) return
      // The first results read probably failed with the backend down: read again.
      if (!recommendations.data && !recommendations.loading) await recommendations.loadOrGenerate()
      applyStatus(status)
    } catch {
      scheduleStatusRetry()
    }
  }, 2000)
}

function startStatusPolling() {
  if (statusPollInterval) return
  statusPollInterval = setInterval(async () => {
    try {
      setupStatus.value = await api.getStatus()
      operator.recordStatus(setupStatus.value)
      if (setupStatus.value.datasets_ready && !setupStatus.value.datasets_downloading) {
        clearInterval(statusPollInterval!)
        statusPollInterval = null
      }
    } catch { /* ignore transient poll errors */ }
  }, 3000)
}

watch(showSetupWizard, (show) => {
  if (show) startStatusPolling()
})

async function handleSetupStart(imdbUrl: string | undefined, file: File | undefined) {
  if (file) {
    try {
      await api.uploadWatchlist(file)
      await recommendations.generate()
    } catch (e: unknown) {
      const err = e as { data?: { detail?: string }; message?: string }
      recommendations.error = err.data?.detail || err.message || 'Failed to upload watchlist'
    }
  } else {
    await recommendations.generate(false, imdbUrl)
  }
  if (!recommendations.error) {
    needsSetup.value = false
  }
}

onMounted(() => {
  initializeApp()
  contentEl.value?.addEventListener('scroll', onScroll)
})

onUnmounted(() => {
  unmounted = true
  if (statusRetryTimer) {
    clearTimeout(statusRetryTimer)
    statusRetryTimer = null
  }
  contentEl.value?.removeEventListener('scroll', onScroll)
  if (statusPollInterval) {
    clearInterval(statusPollInterval)
    statusPollInterval = null
  }
})
</script>

<template>
  <div data-e2e="index-page" class="index-root">
    <SetupWizard
      v-if="showSetupWizard"
      :status="setupStatus"
      :generate-running="recommendations.loading"
      :generate-progress="recommendations.generateProgress"
      :generate-error="recommendations.error"
      @started="handleSetupStart"
    />
    <div class="d-flex page-root">
    <!-- Persistent filter sidebar -->
    <FilterDrawer />

    <!-- Main content area -->
    <div ref="contentArea" data-e2e="index-content" class="flex-grow-1 page-content overflow-auto content-area">
      <ActionsBar
        :loading="recommendations.loading"
        :last-operation="recommendations.lastOperation"
        :model-accuracy="recommendations.data?.model_accuracy ?? null"
        @generate="(retrain, url) => recommendations.generate(retrain, url)"
        @rescrape="recommendations.rescrape()"
        @csv-uploaded="handleCsvUpload"
      />

      <!-- Inline progress banner while the pipeline is running from the main page -->
      <v-alert
        v-if="recommendations.loading && recommendations.generateProgress"
        data-e2e="generate-progress-banner"
        type="info"
        variant="tonal"
        density="compact"
        class="mb-4"
      >
        <div class="d-flex align-center ga-2">
          <v-progress-circular indeterminate size="18" width="2" />
          <span>
            <strong v-if="recommendations.generateProgress.step">
              Step {{ recommendations.generateProgress.step }}/4:
            </strong>
            {{ recommendations.generateProgress.label || 'Starting…' }}
          </span>
        </div>
      </v-alert>

      <ActiveFilterSummary
        @remove-excluded-genre="removeExcludedGenreAndApply"
        @remove-excluded-language="removeExcludedLanguageAndApply"
      />

      <!-- Error -->
      <v-alert v-if="recommendations.error" data-e2e="alert-error" type="error" closable class="mb-4" @click:close="recommendations.clearError()">
        {{ recommendations.error }}
      </v-alert>

      <!-- First load (and SSR): no count, no empty state until the first read settles -->
      <div v-if="!recommendations.initialized" data-e2e="initial-loading" class="py-2" aria-busy="true">
        <div class="d-flex align-center ga-2 mb-4 text-medium-emphasis">
          <v-progress-circular indeterminate size="18" width="2" color="primary" />
          <span class="text-body-2">Loading recommendations…</span>
        </div>
        <div class="card-grid">
          <v-skeleton-loader v-for="i in 6" :key="i" type="card" />
        </div>
      </div>

      <template v-else>
        <!-- Sort bar -->
        <div data-e2e="sort-bar" class="d-flex align-center ga-2 mb-2">
          <span data-e2e="recommendations-result-count" class="text-caption text-medium-emphasis">Showing {{ recommendations.currentList.length }}</span>
          <v-spacer />
          <v-select
            v-model="recommendations.sortBy[recommendations.tab]"
            :items="sortOptions"
            data-e2e="recommendations-sort-select"
            item-title="label"
            item-value="value"
            density="compact"
            hide-details
            variant="outlined"
            class="sort-select"
            prepend-inner-icon="mdi-sort"
          />
          <v-btn-toggle v-model="gridDense" data-e2e="grid-density-toggle" density="compact" variant="outlined" mandatory>
            <v-btn data-e2e="grid-density-comfortable" :value="false" icon="mdi-view-grid-outline" size="small" />
            <v-btn data-e2e="grid-density-dense" :value="true" icon="mdi-view-grid" size="small" />
          </v-btn-toggle>
        </div>

        <CategoryTabs
          v-model="recommendations.tab"
          :movie-count="recommendations.data?.movies.length ?? 0"
          :series-count="recommendations.data?.series.length ?? 0"
          :anime-count="recommendations.data?.anime.length ?? 0"
        />

        <RecommendationGrid
          :items="recommendations.currentList"
          :loading="recommendations.loading"
          :has-data="!!recommendations.data"
          :grid-dense="gridDense"
          :is-operator="operator.isOperator.value"
          :not-generated="recommendations.notGenerated"
          :has-error="!!recommendations.error"
          @generate="recommendations.generate(false)"
          @dismissed="recommendations.handleDismissed"
          @exclude-genre="handleExcludeGenre"
          @include-language="handleIncludeLanguage"
        />
      </template>

      <!-- Scroll-to-top FAB -->
      <v-btn
        v-if="showScrollTop"
        data-e2e="btn-scroll-top"
        icon="mdi-chevron-double-up"
        color="primary"
        variant="tonal"
        size="small"
        style="position: fixed; bottom: 24px; right: 24px; z-index: 10"
        @click="scrollToTop"
      />
    </div>
    </div>
  </div>
</template>

<style scoped>
.index-root {
  position: relative;
}

.page-root {
  min-height: calc(100vh - 48px);
}

.page-content {
  padding: 16px;
}

.sort-select {
  max-width: 180px;
}

.card-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(min(100%, 360px), 1fr));
  gap: 16px;
}

.content-area {
  background:
    radial-gradient(ellipse at top left, rgba(var(--v-theme-primary), 0.06) 0%, transparent 55%),
    radial-gradient(ellipse at bottom right, rgba(var(--v-theme-secondary), 0.05) 0%, transparent 55%);
}

@media (max-width: 600px) {
  .page-content {
    padding: 12px;
  }
  .sort-select {
    max-width: 100%;
    min-width: 140px;
  }
}
</style>
