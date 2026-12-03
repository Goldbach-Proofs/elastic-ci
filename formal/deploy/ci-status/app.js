const $ = (id) => document.getElementById(id);
const buttons = Array.from(document.querySelectorAll("[data-filter]"));
const fmt = new Intl.DateTimeFormat("zh-CN", {
  timeZone: "America/New_York", month: "numeric", day: "numeric", hour: "2-digit", minute: "2-digit", hourCycle: "h23",
});
let snapshot;
let selected = "all";

function element(tag, className, content) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (content !== undefined) node.textContent = content;
  return node;
}

function effectiveStatus(node) {
  if (node.state === "running" && node.releaseAt && Date.now() >= Date.parse(node.releaseAt)) return "check";
  if (snapshot?.jit && Date.now() - Date.parse(node.observedAt) > 150000) return "check";
  return node.state;
}

function render() {
  const rows = snapshot.nodes;
  const labels = { running: "运行中（上次核实）", pending: "待核实", check: "待复核", stopped: "已停机", released: "已释放" };
  const running = rows.filter((node) => effectiveStatus(node) === "running").length;
  const pending = rows.filter((node) => ["pending", "check"].includes(effectiveStatus(node))).length;
  $("node-count").textContent = rows.length;
  $("running-count").textContent = running;
  $("pending-count").textContent = pending;
  const total = (key) => rows.reduce((acc, node) => acc + node[key], 0);
  $("fleet-size").textContent = `${total("cpu")} 核 / ${total("memory")} GiB`;
  const filtered = rows.filter((node) => {
    if (selected === "all") return true;
    const unverified = ["pending", "check"].includes(effectiveStatus(node));
    return selected === "pending" ? unverified : !unverified;
  });
  const content = filtered.map((node) => {
    const state = effectiveStatus(node);
    const detail = element("details");
    const summary = element("summary");
    const identity = element("span", "identity");
    identity.append(element("strong", "", node.name), element("small", "", node.region));
    summary.append(identity, element("span", "spec", `${node.cpu} 核 / ${node.memory} GiB`),
      element("span", "chip " + state, labels[state]));
    const body = element("div", "node-detail");
    body.append(element("p", "", node.note));
    if (snapshot.jit) {
      body.append(element("p", "", `L0：${node.l0 || "未知"} · 近 24 小时正式接单：${node.jobs24 ?? "未知"} · 验收接单：${node.shadow24 ?? "未知"}`));
      if (node.multi_mib_s) body.append(element("p", "", `5 秒 SHA-256 单核 / 四核：${node.single_mib_s} / ${node.multi_mib_s} MiB/s`));
      if (node.alarm) body.append(element("p", "", node.alarm));
    }
    if (node.observedAt) {
      body.append(element("p", "", `状态核对于 ${fmt.format(new Date(node.observedAt))}（美东时间）`));
    }
    if (node.releaseAt) {
      body.append(element("p", "", `计划释放 ${fmt.format(new Date(node.releaseAt))}（美东时间）`));
    }
    if (state === "check") body.append(element("p", "", "节点状态等待下一次心跳复核。"));
    detail.append(summary, body);
    return detail;
  });
  $("rows").replaceChildren(...(content.length ? content : [element("p", "empty", "这个分类暂无节点。")]));
  if (snapshot.jit) {
    const stale = Date.now() - Date.parse(snapshot.observedAt) > 150000;
    $("capacity-title").textContent = "同步与实际接单";
    $("capacity-description").textContent = stale ? "心跳已过期，接单数仅供历史查询。" :
      (snapshot.oss === "publish_failed" ? "OSS 发布异常，小增量可经受控直连补齐。" : "OSS 发布服务正常。");
    if (!snapshot.routed) $("capacity-description").append(" 当前为影子验收。");
    if (snapshot.idleAlarm) $("capacity-description").append(" 近 15 分钟标准队列有任务，子节点实际接单为零。");
    const counts = rows.map(node => node.jobs24);
    $("quota").textContent = counts.every(Number.isInteger) ? counts.reduce((a,b) => a+b,0) + " 单 / 24 小时" : "部分节点未回传";
    $("scale").hidden = true;
    $("quota-labels").replaceChildren();
    return;
  }
  const { used, limit } = snapshot.quota;
  $("quota").textContent = `${used} / ${limit} 核`;
  $("scale").firstElementChild.style.width = Math.min(100, 100 * used / limit) + "%";
  $("scale").setAttribute("aria-label", `上次核实已用 ${used} 核，配额 ${limit} 核`);
  $("quota-labels").replaceChildren(element("span", "", "上次核实已用"), element("span", "", "配额上限"));
}

async function refresh() {
  const action = $("refresh");
  action.disabled = true;
  $("freshness").textContent = "正在读取状态快照…";
  try {
    const response = await fetch("./status.json", { cache: "no-store" });
    if (!response.ok) throw new Error("Status unavailable");
    const data = await response.json();
    if (!Array.isArray(data.nodes) || !data.quota || !Number.isFinite(Date.parse(data.observedAt))) {
      throw new Error("Invalid snapshot");
    }
    snapshot = data;
    render();
    $("freshness").textContent = `最近一次核对 ${fmt.format(new Date(data.observedAt))}（美东时间）`;
  } catch {
    $("freshness").textContent = snapshot ? "刷新失败，当前显示上次读取的快照。" : "未能读取状态快照，请重试。";
    if (!snapshot) $("rows").replaceChildren(element("p", "empty", "节点快照暂不可用。"));
  } finally {
    action.disabled = false;
  }
}

buttons.forEach((button) => button.addEventListener("click", () => {
  selected = button.dataset.filter;
  buttons.forEach((item) => item.setAttribute("aria-pressed", String(item === button)));
  if (snapshot) render();
}));
$("refresh").addEventListener("click", refresh);
refresh();

window.setInterval(() => {
  if (!document.hidden && !$("refresh").disabled) refresh();
}, 30000);
