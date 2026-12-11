<script setup lang="ts">
import { onMounted, onUnmounted, ref, watch } from "vue";
import * as echarts from "echarts/core";
import { BarChart, LineChart, ScatterChart } from "echarts/charts";
import {
  GridComponent,
  LegendComponent,
  MarkLineComponent,
  TooltipComponent,
} from "echarts/components";
import { CanvasRenderer } from "echarts/renderers";
import type { EChartsCoreOption } from "echarts/core";

echarts.use([
  BarChart,
  LineChart,
  ScatterChart,
  GridComponent,
  TooltipComponent,
  LegendComponent,
  MarkLineComponent,
  CanvasRenderer,
]);

const props = defineProps<{
  option: EChartsCoreOption;
  height?: string;
}>();

const emit = defineEmits<{
  (e: "chart-click", params: unknown): void;
}>();

const el = ref<HTMLDivElement | null>(null);
let chart: echarts.ECharts | null = null;
let ro: ResizeObserver | null = null;
let lastJson = "";

function applyOption(opt: EChartsCoreOption, initial = false) {
  if (!chart) return;
  const serialized = JSON.stringify(opt);
  if (!initial && serialized === lastJson) return;
  lastJson = serialized;
  chart.setOption(opt, { notMerge: initial });
}

onMounted(() => {
  if (!el.value) return;
  chart = echarts.init(el.value, undefined, { renderer: "canvas" });
  chart.on("click", (params) => {
    emit("chart-click", params);
  });
  applyOption(props.option, true);
  ro = new ResizeObserver(() => {
    chart?.resize();
  });
  ro.observe(el.value);
});

watch(
  () => props.option,
  (opt) => {
    applyOption(opt, false);
  },
  { deep: true },
);

onUnmounted(() => {
  ro?.disconnect();
  ro = null;
  chart?.dispose();
  chart = null;
});
</script>

<template>
  <div ref="el" class="echart-box" :style="{ height: height || '210px' }"></div>
</template>
