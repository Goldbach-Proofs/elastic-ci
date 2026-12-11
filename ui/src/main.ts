import { createApp } from "vue";
import { QueryClient, VueQueryPlugin } from "@tanstack/vue-query";
import App from "./App.vue";
import "./style.css";

const queryClient = new QueryClient({
  defaultOptions: {
    queries: {
      staleTime: 2500,
      refetchOnWindowFocus: true,
      refetchIntervalInBackground: false,
      retry: (failureCount, err) => {
        if (err instanceof Error && (err.message.includes("HTTP 401") || err.message.includes("HTTP 403"))) {
          return false;
        }
        return failureCount < 1;
      },
    },
  },
});

createApp(App).use(VueQueryPlugin, { queryClient }).mount("#app");
