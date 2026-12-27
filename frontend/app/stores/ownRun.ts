import { ref } from 'vue'
import { defineStore } from 'pinia'

/**
 * The run this page started last, until somebody has read what became of it.
 *
 * Each store is one cookie, and a click in another tab writes what that tab remembers of
 * `recommendations`. In a store of its own this is not wiped out by that.
 */
export const useOwnRunStore = defineStore('ownRun', () => {
  // The start time, by which /status names the run, until its end has arrived here.
  const startedAt = ref<string | null>(null)
  // The IMDb address it was started with, for as long.
  const address = ref('')
  // Why a press on a button brought nothing, until it has been read.
  const untold = ref<string | null>(null)

  return { startedAt, address, untold }
}, {
  persist: true,
})
