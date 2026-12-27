<script setup lang="ts">
import { storeToRefs } from 'pinia'
import { useRecommendationsStore, type LastOperation } from '../stores/recommendations'

defineProps<{
  loading: boolean
  lastOperation: LastOperation | null
  modelAccuracy: number | null
}>()

const emit = defineEmits<{
  generate: [retrain: boolean, imdbUrl?: string]
  rescrape: []
  csvUploaded: [file: File]
}>()

const recommendations = useRecommendationsStore()
const { savedImdbUrl } = storeToRefs(recommendations)
// Every control here starts a run or changes the data: operator only, or everyone where the
// deployment is open. There, the API refuses ratings that are not the ones it already keeps.
const { isOperator, openToEveryone } = useOperator()

// Bind the URL input to the persisted store value so the field stays populated
// across refreshes and after partial/failed scrapes.
const imdbUrl = computed({
  get: () => savedImdbUrl.value,
  set: (v: string | null) => { savedImdbUrl.value = v ?? '' },
})
const showDataSource = ref(false)

const operationLabels: Record<LastOperation, string> = {
  filter: '⚡ from cache',
  generate: '🔄 lists recalculated',
  train: '🔄 model retrained',
}

// Empty the field if the file was not taken: when the same one is chosen again, a browser that
// still holds it does not react.
const csvFile = ref<File | null>(null)
watch(() => recommendations.error, (error) => {
  if (error) csvFile.value = null
})

function handleCsvUpload(files: File | File[] | null) {
  const file = Array.isArray(files) ? files[0] : files
  if (!file) return
  emit('csvUploaded', file)
}
</script>

<template>
  <!-- Actions bar -->
  <div data-e2e="actions-bar" class="d-flex align-center ga-3 mb-4 flex-wrap">
    <template v-if="isOperator">
      <v-btn
        data-e2e="btn-generate"
        color="primary"
        prepend-icon="mdi-play"
        :loading="loading"
        @click="emit('generate', false, imdbUrl || undefined)"
      >
        Generate
      </v-btn>
      <v-btn
        data-e2e="btn-retrain"
        variant="outlined"
        prepend-icon="mdi-refresh"
        :loading="loading"
        @click="emit('generate', true, imdbUrl || undefined)"
      >
        Retrain Model
      </v-btn>
      <v-btn
        v-if="savedImdbUrl"
        data-e2e="btn-rescrape"
        variant="outlined"
        prepend-icon="mdi-cloud-download"
        :loading="loading"
        @click="emit('rescrape')"
      >
        Rescrape from IMDB
      </v-btn>
      <v-btn
        data-e2e="btn-data-source"
        variant="text"
        size="small"
        :prepend-icon="showDataSource ? 'mdi-chevron-up' : 'mdi-database-import-outline'"
        @click="showDataSource = !showDataSource"
      >
        Data Source
      </v-btn>
    </template>
    <v-spacer />
    <v-chip v-if="lastOperation" data-e2e="chip-last-operation" :color="lastOperation === 'filter' ? 'success' : 'info'" variant="tonal" size="small">
      {{ operationLabels[lastOperation] }}
    </v-chip>
    <v-chip v-if="modelAccuracy" data-e2e="chip-model-accuracy" variant="outlined" size="small">
      MAE: {{ modelAccuracy }}
    </v-chip>
  </div>

  <!-- Collapsible data source inputs -->
  <v-expand-transition>
    <div v-if="isOperator && showDataSource" data-e2e="data-source-panel" class="mb-4">
      <v-card variant="outlined" class="pa-4">
        <v-text-field
          v-model="imdbUrl"
          label="IMDB Ratings URL"
          placeholder="https://www.imdb.com/user/ur.../ratings/"
          hint="Your IMDB ratings must be set to public"
          persistent-hint
          persistent-placeholder
          clearable
          variant="outlined"
          prepend-inner-icon="mdi-link"
          density="compact"
          class="mb-2"
        />
        <v-file-input
          v-model="csvFile"
          label="Or upload CSV manually"
          accept=".csv"
          hint="Export from IMDB → Your ratings → Export"
          persistent-hint
          variant="outlined"
          prepend-icon="mdi-upload"
          density="compact"
          :disabled="loading"
          @update:model-value="handleCsvUpload"
        />
        <div v-if="openToEveryone" data-e2e="one-person-note" class="text-caption text-medium-emphasis mt-3">
          This site keeps the ratings of one person, so a list from somebody else is refused.
        </div>
      </v-card>
    </div>
  </v-expand-transition>
</template>
