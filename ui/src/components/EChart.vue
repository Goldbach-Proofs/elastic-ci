<script setup lang="ts">
import { onMounted, onUnmounted, ref, watch } from "vue";
import * as echarts from "echarts/core";
import { BarChart, LineChart } from "echarts/charts";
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

const el = ref<HTMLDivElement | null>(null);
let chart: echarts.ECharts | null = null;
let ro: ResizeObserver | null = null;

onMounted(() => {
  if (!el.value) return;
  chart = echarts.init(el.value, undefined, { renderer: "canvas" });
  chart.setOption(props.option, { notMerge: true });
  ro = new ResizeObserver(() => {
    chart?.resize();
  });
  ro.observe(el.value);
});

watch(
  () => props.option,
  (opt) => {
    chart?.setOption(opt, { notMerge: true });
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
