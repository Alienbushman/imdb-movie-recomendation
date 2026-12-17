<script setup lang="ts">
// The site is served under a prefix (/imdb/ in production) that is only known at
// runtime (NUXT_APP_BASE_URL), so the icons are built from it rather than hard-coded.
const base = useRuntimeConfig().app.baseURL || '/'
const prefix = base.endsWith('/') ? base : `${base}/`
useHead({
  // Same title as app.head.title in nuxt.config.ts, which only reaches the SSR HTML:
  // without this entry, client-side navigation from a page with its own title back
  // to the index would keep the previous page's title.
  title: 'Movie Recommendations',
  link: [
    { rel: 'icon', type: 'image/svg+xml', href: `${prefix}favicon.svg` },
    { rel: 'icon', type: 'image/x-icon', href: `${prefix}favicon.ico` },
  ],
})

// Operator mode is client-only: read and check the saved token once per page load.
const operator = useOperator()
onMounted(() => operator.init())
</script>

<template>
  <NuxtLayout>
    <NuxtPage />
  </NuxtLayout>
</template>
