<script setup>
import { computed, ref } from 'vue'

const props = defineProps({
  modelValue: { type: String, default: '[]' },
  source: { type: String, default: 'deriv' },
})
const emit = defineEmits(['update:modelValue'])

const PRESETS = {
  deriv: [
    ['frxXAUUSD', 'COMMODITIES', 'Gold/USD'],
    ['frxUSDZAR', 'FOREX', 'USD/ZAR'],
    ['frxEURUSD', 'FOREX', 'EUR/USD'],
    ['frxGBPUSD', 'FOREX', 'GBP/USD'],
    ['frxUSDJPY', 'FOREX', 'USD/JPY'],
    ['frxAUDUSD', 'FOREX', 'AUD/USD'],
    ['frxNZDUSD', 'FOREX', 'NZD/USD'],
    ['cryBTCUSD', 'CRYPTO', 'BTC/USD'],
  ],
  binance: [
    ['BTCUSDT', 'CRYPTO', 'Bitcoin'],
    ['ETHUSDT', 'CRYPTO', 'Ethereum'],
    ['SOLUSDT', 'CRYPTO', 'Solana'],
    ['BNBUSDT', 'CRYPTO', 'BNB'],
    ['XRPUSDT', 'CRYPTO', 'XRP'],
    ['ADAUSDT', 'CRYPTO', 'Cardano'],
  ],
  replay: [['frxEURUSD', 'FOREX', 'EUR/USD (demo)']],
}

const draft = ref('')
const draftClass = ref('FOREX')
const draftAutoTrade = ref(false)

const current = computed(() => {
  try {
    const parsed = JSON.parse(props.modelValue || '[]')
    return Array.isArray(parsed) ? parsed : []
  } catch {
    return null
  }
})
const presets = computed(() => (PRESETS[props.source] || PRESETS.deriv).filter(
  ([symbol]) => !(current.value || []).some((item) => item.symbol === symbol),
))

function write(list) {
  emit('update:modelValue', JSON.stringify(list, null, 2))
}

function add(symbol, assetClass, label, autoTrade = true) {
  const clean = String(symbol || '').trim()
  if (!clean || current.value === null || current.value.some((item) => item.symbol === clean)) return
  write([
    ...current.value,
    { symbol: clean, asset_class: assetClass, auto_trade: Boolean(autoTrade), ...(label ? { label } : {}) },
  ])
  draft.value = ''
}

function toggleAutoTrade(symbol) {
  if (!current.value) return
  write(
    current.value.map((item) =>
      item.symbol === symbol ? { ...item, auto_trade: item.auto_trade === false } : item,
    ),
  )
}

function remove(symbol) {
  write((current.value || []).filter((item) => item.symbol !== symbol))
}
</script>

<template>
  <div class="field field-wide symbol-picker">
    <label>Markets &amp; Watchlist</label>
    <small class="field-help">
      Click the badge on any market to toggle <strong>Auto-Trade</strong> (bot trades it) vs
      <strong>Watch Only</strong> (scans for /suggestions &amp; MT5 only — bot never touches it).
    </small>
    <div v-if="current === null" class="note">The raw JSON below is invalid; fix it to use the picker.</div>
    <div v-else class="chip-row">
      <span
        v-for="item in current"
        :key="item.symbol"
        class="chip"
        :class="item.auto_trade === false ? 'chip-watch' : 'chip-auto'"
      >
        <span>{{ item.label || item.display_name || item.symbol }}</span>
        <small>{{ item.asset_class }}</small>
        <button
          type="button"
          class="chip-mode-btn"
          :title="item.auto_trade === false ? 'Click to enable Auto-Trade' : 'Click to make Watch Only'"
          @click="toggleAutoTrade(item.symbol)"
        >
          {{ item.auto_trade === false ? 'Watch Only' : 'Auto-Trade' }}
        </button>
        <button type="button" :aria-label="`Remove ${item.symbol}`" @click="remove(item.symbol)">×</button>
      </span>
      <span v-if="!current.length" class="muted">No markets added yet. Pick one below.</span>
    </div>
    <div class="chip-row">
      <button v-for="[symbol, assetClass, label] in presets" :key="symbol" class="chip chip-add" type="button" @click="add(symbol, assetClass, label, symbol === 'frxXAUUSD')">
        + {{ label }}
      </button>
    </div>
    <div class="picker-custom">
      <input v-model="draft" class="input" type="text" placeholder="Custom symbol, e.g. frxUSDZAR or frxEURJPY" aria-label="Custom symbol" @keydown.enter.prevent="add(draft, draftClass, '', draftAutoTrade)" />
      <select v-model="draftClass" class="select" aria-label="Asset class">
        <option>FOREX</option>
        <option>CRYPTO</option>
        <option>COMMODITIES</option>
        <option>INDICES</option>
        <option>SYNTHETICS</option>
        <option>STOCKS</option>
      </select>
      <label class="checkbox-row" style="white-space: nowrap; font-size: 12px;">
        <input v-model="draftAutoTrade" type="checkbox" />
        <span>Auto-Trade</span>
      </label>
      <button class="button secondary" type="button" @click="add(draft, draftClass, '', draftAutoTrade)">Add</button>
    </div>
  </div>
</template>
