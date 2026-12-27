<script setup lang="ts">
// Operator unlock. Visiting any page with ?operator shows a small token prompt;
// the token is checked with GET /operator/check before it is kept. Client-only
// (operator.ready is set after mount), so SSR never renders any of this. Where the
// deployment is open to everyone there is nothing to unlock, and nothing to show.
const route = useRoute()
const operator = useOperator()
const { isOperator, openToEveryone, ready, checking, message, enabled } = operator

const input = ref('')
const wantsPrompt = computed(() => 'operator' in route.query)

async function submit() {
  if (checking.value) return
  if (await operator.verify(input.value)) input.value = ''
}

function lock() {
  operator.lock()
}

function dismissMessage() {
  message.value = null
}
</script>

<template>
  <template v-if="ready && !openToEveryone">
    <!-- Unlocked: say so, and offer to lock again -->
    <div v-if="isOperator" data-e2e="operator-status" class="d-flex align-center ga-2 px-4 pt-3">
      <v-chip color="warning" variant="tonal" size="small" prepend-icon="mdi-shield-key">
        Operator mode
      </v-chip>
      <v-btn data-e2e="btn-operator-lock" variant="text" size="small" prepend-icon="mdi-lock" @click="lock">
        Lock
      </v-btn>
    </div>

    <!-- ?operator: the token prompt -->
    <v-card
      v-else-if="wantsPrompt"
      data-e2e="operator-prompt"
      variant="outlined"
      class="ma-4 pa-3 operator-prompt"
    >
      <form class="d-flex align-center ga-2 flex-wrap" @submit.prevent="submit">
        <v-text-field
          v-model="input"
          data-e2e="operator-token-input"
          type="password"
          label="Operator token"
          autocomplete="off"
          density="compact"
          variant="outlined"
          hide-details
          class="operator-input"
        />
        <v-btn
          data-e2e="operator-token-submit"
          type="submit"
          color="primary"
          :loading="checking"
          prepend-icon="mdi-lock-open-variant"
        >
          Unlock
        </v-btn>
      </form>
      <div v-if="message" data-e2e="operator-message" class="text-caption text-error mt-2">
        {{ message }}
      </div>
      <div
        v-else-if="enabled === false"
        data-e2e="operator-disabled"
        class="text-caption text-medium-emphasis mt-2"
      >
        Operator actions are disabled on this deployment
      </div>
    </v-card>

    <!-- A saved token stopped working (rotated, or the gate was switched off) -->
    <v-alert
      v-else-if="message"
      data-e2e="operator-message"
      type="warning"
      variant="tonal"
      density="compact"
      closable
      class="ma-4"
      @click:close="dismissMessage"
    >
      {{ message }}
    </v-alert>
  </template>
</template>

<style scoped>
.operator-prompt {
  max-width: 560px;
}

.operator-input {
  min-width: 240px;
  flex: 1 1 240px;
}
</style>
