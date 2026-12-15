const bridge = window.AstrBotPluginPage;
const state = {
  config: null,
  configSchema: null,
  status: null,
  savedProfiles: [],
  loginTimer: null,
  loginRefreshTimer: null,
  sseId: null,
  sseConnecting: false,
  reconnectTimer: null,
  logRenderId: null,
  logs: [],
  eventPage: 1,
  eventPages: 1,
  toastTimer: null,
  confirmResolve: null,
  confirmPreviousFocus: null,
  unloaded: false,
};

const $ = (id) => document.getElementById(id);
const text = (value) => value === null || value === undefined || value === "" ? "—" : String(value);
const eventTypeLabels = {
  mention: "@ 提及",
  reply: "评论回复",
  proactive_feed: "主动 AI 回复",
};
const eventStatusLabels = {
  discovered: "已发现",
  claimed: "处理中",
  context_ready: "上下文就绪",
  dispatched: "已提交 AI",
  generated: "已生成",
  sent: "已发送",
  draft: "模拟草稿",
  dry_run: "模拟运行",
  ignored: "已忽略",
  retry_wait: "等待重试",
  send_unknown: "发送状态未知",
  dead_letter: "处理失败",
};
const eventTypeText = (value) => eventTypeLabels[value] || text(value);
const eventStatusText = (value) => eventStatusLabels[value] || text(value);
const shanghaiTimeFormatter = new Intl.DateTimeFormat("zh-CN", {
  timeZone: "Asia/Shanghai",
  year: "numeric",
  month: "2-digit",
  day: "2-digit",
  hour: "2-digit",
  minute: "2-digit",
  second: "2-digit",
  hourCycle: "h23",
});
const formatTime = (value) => {
  if (value === null || value === undefined || value === "") return "—";
  const numeric = typeof value === "number" || /^\d+(?:\.\d+)?$/.test(String(value));
  const number = numeric ? Number(value) : Number.NaN;
  const date = numeric
    ? new Date(number < 1e12 ? number * 1000 : number)
    : new Date(String(value));
  if (Number.isNaN(date.getTime())) return text(value);
  const parts = Object.fromEntries(
    shanghaiTimeFormatter.formatToParts(date).map((part) => [part.type, part.value]),
  );
  return `${parts.year}-${parts.month}-${parts.day} ${parts.hour}:${parts.minute}:${parts.second}`;
};
const bytes = (value) => {
  const number = Number(value || 0);
  if (number < 1024) return `${number} B`;
  if (number < 1024 ** 2) return `${(number / 1024).toFixed(1)} KB`;
  return `${(number / 1024 ** 2).toFixed(1)} MB`;
};

function toast(message, tone = "info") {
  const node = $("toast");
  if (state.toastTimer) clearTimeout(state.toastTimer);
  node.textContent = message;
  node.dataset.tone = tone;
  node.classList.add("show");
  state.toastTimer = setTimeout(() => {
    node.classList.remove("show");
    state.toastTimer = null;
  }, 3200);
}

function closeConfirmation(accepted) {
  const resolve = state.confirmResolve;
  state.confirmResolve = null;
  $("confirm-overlay").hidden = true;
  $("confirm-accept").classList.remove("danger");
  const previousFocus = state.confirmPreviousFocus;
  state.confirmPreviousFocus = null;
  previousFocus?.focus?.();
  resolve?.(accepted);
}

function confirmAction(message, { confirmText = "确认", danger = false } = {}) {
  if (state.confirmResolve) closeConfirmation(false);
  state.confirmPreviousFocus = document.activeElement;
  $("confirm-message").textContent = message;
  const accept = $("confirm-accept");
  accept.textContent = confirmText;
  accept.classList.toggle("danger", danger);
  $("confirm-overlay").hidden = false;
  return new Promise((resolve) => {
    state.confirmResolve = resolve;
    queueMicrotask(() => accept.focus());
  });
}

async function busy(button, work) {
  button.disabled = true;
  try { return await work(); }
  catch (error) { toast(error.message, "error"); return undefined; }
  finally { button.disabled = false; }
}

function metric(label, value) {
  const card = document.createElement("article");
  card.className = "metric";
  const labelNode = document.createElement("div");
  labelNode.className = "label";
  labelNode.textContent = label;
  const valueNode = document.createElement("div");
  valueNode.className = "value";
  valueNode.textContent = text(value);
  card.append(labelNode, valueNode);
  return card;
}

function notificationMetric(profile, eventType) {
  const poll = profile.notification_polls?.[eventType];
  if (!poll) return "—";
  return `${Number(poll.raw_count || 0)} / ${Number(poll.accepted_count || 0)}`;
}

function table(headers, rows) {
  const tableNode = document.createElement("table");
  const head = document.createElement("thead");
  const headRow = document.createElement("tr");
  headers.forEach((header) => {
    const cell = document.createElement("th");
    cell.textContent = header;
    headRow.append(cell);
  });
  head.append(headRow);
  const body = document.createElement("tbody");
  rows.forEach((row) => {
    const tr = document.createElement("tr");
    row.forEach((value, index) => {
      const cell = document.createElement("td");
      if (index === row.length - 1) cell.className = "wrap";
      cell.textContent = text(value);
      tr.append(cell);
    });
    body.append(tr);
  });
  tableNode.append(head, body);
  return tableNode;
}

function selectedProfile() {
  return $("login-profile").value || "default";
}

async function loadConfig() {
  const [config, schema] = await Promise.all([
    bridge.apiGet("config"),
    bridge.apiGet("config/schema"),
  ]);
  state.savedProfiles = structuredClone(config.profiles || []);
  for (const id of ["event-profile", "usage-profile"]) {
    const select = $(id);
    const previous = select.value;
    select.replaceChildren();
    for (const item of [{ profile_id: "", display_name: "全部账号" }, ...state.savedProfiles]) {
      const option = document.createElement("option");
      option.value = item.profile_id;
      option.textContent = item.profile_id ? `${item.display_name || item.profile_id} · ${item.profile_id}` : item.display_name;
      if (item.profile_id === previous) option.selected = true;
      select.append(option);
    }
  }
  state.config = config;
  state.configSchema = schema;
  renderConfigForm();
  populateProfileSelect();
}

function populateProfileSelect() {
  const select = $("login-profile");
  const previous = select.value;
  select.replaceChildren();
  (state.config.profiles || []).forEach((profile) => {
    const option = document.createElement("option");
    option.value = profile.profile_id;
    option.textContent = `${profile.display_name || profile.profile_id} · ${profile.profile_id}`;
    select.append(option);
  });
  if ([...select.options].some((option) => option.value === previous)) {
    select.value = previous;
  }
}

function schemaDefault(descriptor) {
  if (Object.hasOwn(descriptor, "default")) {
    return structuredClone(descriptor.default);
  }
  if (descriptor.type === "bool") return false;
  if (descriptor.type === "int" || descriptor.type === "float") return 0;
  if (descriptor.type === "list") return [];
  if (descriptor.type === "object") {
    return Object.fromEntries(
      Object.entries(descriptor.items || {}).map(([key, item]) => [key, schemaDefault(item)]),
    );
  }
  return "";
}

function fieldLabel(descriptor, key) {
  return descriptor.description || key;
}

function appendHint(host, descriptor) {
  if (!descriptor.hint) return;
  const hint = document.createElement("small");
  hint.className = "config-hint";
  hint.textContent = descriptor.hint;
  host.append(hint);
}

function createScalarField(key, descriptor, value, update) {
  if (descriptor.type === "bool") {
    const row = document.createElement("label");
    row.className = "config-toggle";
    const copy = document.createElement("span");
    const title = document.createElement("strong");
    title.textContent = fieldLabel(descriptor, key);
    copy.append(title);
    appendHint(copy, descriptor);
    const control = document.createElement("input");
    control.type = "checkbox";
    control.checked = Boolean(value);
    control.addEventListener("change", () => update(control.checked));
    row.append(copy, control);
    return row;
  }

  const field = document.createElement("label");
  field.className = "config-field";
  const title = document.createElement("span");
  title.className = "config-label";
  title.textContent = fieldLabel(descriptor, key);
  field.append(title);

  let control;
  if (descriptor.type === "list") {
    control = document.createElement("textarea");
    control.className = "config-list";
    control.rows = 4;
    control.value = Array.isArray(value) ? value.map(String).join("\n") : "";
    control.placeholder = "每行一项";
    control.addEventListener("input", () => {
      update(control.value.split(/\r?\n/).map((item) => item.trim()).filter(Boolean));
    });
  } else if (descriptor.type === "string" && Array.isArray(descriptor.options)) {
    control = document.createElement("select");
    descriptor.options.forEach((optionValue) => {
      const option = document.createElement("option");
      const value = typeof optionValue === "object" ? optionValue.value : optionValue;
      option.value = String(value);
      option.textContent = String(
        (typeof optionValue === "object" && optionValue.label)
          || descriptor.option_labels?.[value]
          || value,
      );
      control.append(option);
    });
    control.value = String(value ?? descriptor.default ?? "");
    control.addEventListener("change", () => update(control.value));
  } else {
    control = document.createElement("input");
    const numeric = descriptor.type === "int" || descriptor.type === "float";
    control.type = numeric ? "number" : "text";
    control.value = value ?? descriptor.default ?? "";
    if (numeric) {
      const slider = descriptor.slider || {};
      if (slider.min !== undefined) control.min = String(slider.min);
      if (slider.max !== undefined) control.max = String(slider.max);
      control.step = String(slider.step ?? (descriptor.type === "int" ? 1 : 0.1));
      control.addEventListener("change", () => {
        const parsed = descriptor.type === "int"
          ? Number.parseInt(control.value, 10)
          : Number.parseFloat(control.value);
        if (Number.isFinite(parsed)) {
          update(parsed);
          control.setCustomValidity("");
        } else {
          control.setCustomValidity("请输入有效数字");
          control.reportValidity();
        }
      });
    } else {
      control.addEventListener("input", () => update(control.value));
    }
  }
  control.dataset.configKey = key;
  field.append(control);
  appendHint(field, descriptor);
  return field;
}

function profileTemplate(schema) {
  const entries = Object.entries(schema.templates || {});
  if (!entries.length) throw new Error("账号档案界面定义缺少模板");
  const [templateKey, template] = entries[0];
  const profile = { __template_key: templateKey };
  Object.entries(template.items || {}).forEach(([key, descriptor]) => {
    profile[key] = schemaDefault(descriptor);
  });
  return { template, profile };
}

function nextProfileId() {
  const used = new Set((state.config.profiles || []).map((item) => String(item.profile_id)));
  let number = 2;
  while (used.has(`profile_${number}`)) number += 1;
  return `profile_${number}`;
}

function renderProfiles(schema) {
  const wrapper = document.createElement("details");
  wrapper.className = "config-section";
  wrapper.open = true;
  const summary = document.createElement("summary");
  const heading = document.createElement("span");
  heading.textContent = schema.description || "账号档案";
  const count = document.createElement("small");
  count.textContent = `${(state.config.profiles || []).length} 个档案`;
  summary.append(heading, count);
  wrapper.append(summary);
  appendHint(wrapper, schema);

  const profilesHost = document.createElement("div");
  profilesHost.className = "profile-cards";
  const { template } = profileTemplate(schema);
  (state.config.profiles || []).forEach((profile, index) => {
    const card = document.createElement("article");
    card.className = "profile-card";
    const cardHeading = document.createElement("div");
    cardHeading.className = "profile-heading";
    const title = document.createElement("h3");
    title.textContent = profile.display_name || profile.profile_id || `账号 ${index + 1}`;
    const remove = document.createElement("button");
    remove.type = "button";
    remove.className = "danger secondary compact";
    remove.textContent = "删除档案";
    remove.disabled = state.config.profiles.length <= 1;
    remove.addEventListener("click", async () => {
      const name = profile.profile_id || index + 1;
      const confirmed = await confirmAction(
        `即将只删除账号档案 ${name}。如需同时清除登录凭证，请先取消并在扫码登录页执行安全退出。确认继续？`,
        { confirmText: "删除档案", danger: true },
      );
      if (!confirmed) return;
      state.config.profiles.splice(index, 1);
      renderConfigForm();
    });
    cardHeading.append(title, remove);
    const grid = document.createElement("div");
    grid.className = "config-grid";
    Object.entries(template.items || {}).forEach(([key, descriptor]) => {
      grid.append(createScalarField(key, descriptor, profile[key], (nextValue) => {
        profile[key] = nextValue;
      }));
    });
    card.append(cardHeading, grid);
    profilesHost.append(card);
  });
  const add = document.createElement("button");
  add.type = "button";
  add.className = "secondary add-profile";
  add.textContent = "添加账号档案";
  add.addEventListener("click", () => {
    const { profile } = profileTemplate(schema);
    profile.profile_id = nextProfileId();
    profile.display_name = `账号 ${state.config.profiles.length + 1}`;
    state.config.profiles.push(profile);
    renderConfigForm();
  });
  wrapper.append(profilesHost, add);
  return wrapper;
}

function renderObjectGroup(groupKey, schema) {
  const wrapper = document.createElement("details");
  wrapper.className = "config-section";
  wrapper.open = true;
  const summary = document.createElement("summary");
  const heading = document.createElement("span");
  heading.textContent = schema.description || groupKey;
  const key = document.createElement("small");
  key.textContent = groupKey;
  summary.append(heading, key);
  const grid = document.createElement("div");
  grid.className = "config-grid";
  const group = state.config[groupKey] || (state.config[groupKey] = {});
  Object.entries(schema.items || {}).forEach(([fieldKey, descriptor]) => {
    grid.append(createScalarField(fieldKey, descriptor, group[fieldKey], (nextValue) => {
      group[fieldKey] = nextValue;
    }));
  });
  wrapper.append(summary, grid);
  return wrapper;
}

function renderConfigForm() {
  const host = $("config-form");
  host.replaceChildren();
  if (!state.config || !state.configSchema) return;
  Object.entries(state.configSchema).forEach(([groupKey, schema]) => {
    if (schema.type === "template_list" && groupKey === "profiles") {
      host.append(renderProfiles(schema));
    } else if (schema.type === "object") {
      host.append(renderObjectGroup(groupKey, schema));
    }
  });
}

async function loadStatus() {
  state.status = await bridge.apiGet("status");
  const profiles = state.status.profiles || [];
  const first = profiles[0] || {};
  const cards = $("status-cards");
  cards.replaceChildren(
    metric("插件版本", state.status.version),
    metric("登录状态", first.status || "idle"),
    metric("当前账号", first.nickname || first.profile_id),
    metric("UID", first.uid),
    metric("最后轮询", formatTime(first.last_poll_at)),
    metric("最近成功请求", formatTime(first.last_success_request_at)),
    metric("最近错误", first.last_error || first.last_client_error?.message),
    metric("@通知 原始/接收", notificationMetric(first, "mention")),
    metric("回复通知 原始/接收", notificationMetric(first, "reply")),
    metric("待处理队列", state.status.queue_length || 0),
    metric("今日回复", first.reply_count || 0),
    metric("主动 AI 请求（08:00 重置）", first.proactive_count || 0),
    metric("模拟运行", first.dry_run ? "开启" : "关闭"),
    metric("数据库", bytes(state.status.database_size)),
    metric("历史日志文件", bytes(state.status.log_size)),
    metric("后台任务", (state.status.tasks || []).length),
    metric("辅助模型冷却", (state.status.provider_cooldowns || []).length),
    metric(
      "熔断状态",
      Number(first.circuit_open_until || 0) > Date.now() / 1000 ? "已打开" : "正常",
    ),
  );
  const labels = { login: "待登录", polling: "正在轮询", stopped: "轮询未启动", paused: "临时暂停" };
  const runtimeStates = new Map();
  const pollingList = $("polling-list");
  pollingList.replaceChildren();
  for (const item of profiles) {
    const paused = item.polling_state === "paused";
    const remaining = Math.ceil(Number(item.circuit_open_until || 0) - Date.now() / 1000);
    const status = paused ? (remaining > 0 ? `暂停至 ${formatTime(item.circuit_open_until)}` : "等待只读检查") : labels[item.polling_state] || "未知";
    runtimeStates.set(item.profile_id, status);
    const row = document.createElement("div");
    row.className = "section-heading";
    const title = document.createElement("strong");
    title.textContent = `${item.profile_id} · ${status}`;
    const info = document.createElement("span");
    info.textContent = `上次成功轮询 ${formatTime(item.last_poll_at)}`;
    row.append(title, info);
    if (item.polling_state === "stopped" || (paused && remaining <= 0)) {
      const resume = document.createElement("button");
      resume.className = "secondary compact";
      resume.textContent = "检查并恢复";
      resume.addEventListener("click", () => busy(resume, async () => {
        const check = await bridge.apiPost("auth/check", { profile_id: item.profile_id });
        toast(check.state === "success" ? "账号检查成功，已请求恢复。刷新查看轮询状态" : "请检查登录状态");
        await loadStatus();
      }));
      row.append(resume);
    }
    pollingList.append(row);
  }
  if (!profiles.length) pollingList.textContent = "暂无启用的账号。";
  const adapters = state.status.adapters || [];
  const adapterHost = $("adapter-list");
  adapterHost.replaceChildren(table(
    ["实例 ID", "profile_id", "运行状态"],
    adapters.map((item) => [item.id, item.profile_id, item.running ? runtimeStates.get(item.profile_id) || "待命" : "停止"]),
  ));
  renderProviderCooldowns();
  const alerts = $("alerts");
  alerts.replaceChildren();
  (state.status.alerts || []).forEach((item) => {
    const node = document.createElement("div");
    node.className = "alert";
    node.textContent = item.message;
    alerts.append(node);
  });
}

function renderProviderCooldowns() {
  const host = $("provider-cooldown-list");
  const cooldowns = state.status.provider_cooldowns || [];
  if (!cooldowns.length) {
    host.textContent = "当前没有辅助模型处于冷却状态。";
    return;
  }
  const tableNode = document.createElement("table");
  const head = document.createElement("thead");
  const headRow = document.createElement("tr");
  ["账号", "用途", "Provider", "剩余", "最近错误", "操作"].forEach((label) => {
    const cell = document.createElement("th");
    cell.textContent = label;
    headRow.append(cell);
  });
  head.append(headRow);
  const body = document.createElement("tbody");
  cooldowns.forEach((item) => {
    const row = document.createElement("tr");
    const purpose = item.purpose === "image" ? "图片转述" : "楼层上下文压缩";
    [
      item.profile_id,
      purpose,
      item.provider_id,
      `${Number(item.remaining_seconds || 0)} 秒`,
      item.last_error,
    ].forEach((value) => {
      const cell = document.createElement("td");
      cell.textContent = text(value);
      row.append(cell);
    });
    const actionCell = document.createElement("td");
    const clear = document.createElement("button");
    clear.type = "button";
    clear.className = "secondary";
    clear.textContent = "结束冷却";
    clear.addEventListener("click", () => busy(clear, async () => {
      await bridge.apiPost("status/provider-cooldown/clear", {
        profile_id: item.profile_id,
        purpose: item.purpose,
        provider_id: item.provider_id,
      });
      await loadStatus();
      toast("已结束辅助模型冷却；下次需要时会重新尝试。", "success");
    }));
    actionCell.append(clear);
    row.append(actionCell);
    body.append(row);
  });
  tableNode.append(head, body);
  host.replaceChildren(tableNode);
}

async function loadLogin() {
  const result = await bridge.apiGet("auth/status", { profile_id: selectedProfile() });
  renderLogin(result);
}

function renderLogin(result) {
  const facts = $("login-facts");
  const values = {
    "状态": result.state,
    "昵称": result.nickname,
    "UID": result.uid,
    "登录时间": formatTime(result.logged_in_at),
    "最近检查": formatTime(result.last_login_check_at),
  };
  facts.replaceChildren();
  Object.entries(values).forEach(([key, value]) => {
    const dt = document.createElement("dt");
    dt.textContent = key;
    const dd = document.createElement("dd");
    dd.textContent = text(value);
    facts.append(dt, dd);
  });
  if (result.qr_image) {
    $("qr-image").src = result.qr_image;
    $("qr-image").hidden = false;
    $("qr-placeholder").hidden = true;
  } else {
    $("qr-image").removeAttribute("src");
    $("qr-image").hidden = true;
    $("qr-placeholder").hidden = false;
  }
  clearInterval(state.loginTimer);
  if (result.expires_at) {
    state.loginTimer = setInterval(() => {
      const remaining = Math.max(0, Math.floor(result.expires_at - Date.now() / 1000));
      $("qr-countdown").textContent = remaining ? `二维码剩余 ${remaining} 秒` : "二维码已过期";
      if (!remaining) clearInterval(state.loginTimer);
    }, 500);
  } else {
    $("qr-countdown").textContent = "";
  }
  clearTimeout(state.loginRefreshTimer);
  const activeStates = new Set(["requesting_qr", "waiting_scan", "scanned_waiting_confirm"]);
  if (activeStates.has(result.state) && !state.unloaded) {
    state.loginRefreshTimer = setTimeout(async () => {
      try { await loadLogin(); }
      catch (error) { toast(`登录状态刷新失败：${error.message}`); }
    }, 3000);
  }
}

async function loadEvents() {
  const start = $("event-start").value;
  const end = $("event-end").value;
  const result = await bridge.apiGet("events", {
    profile_id: $("event-profile").value || "",
    status: $("event-status").value,
    uid: $("event-uid").value.trim(),
    post_id: $("event-post").value.trim(),
    keyword: $("event-keyword").value.trim(),
    start_time: start ? Date.parse(start) / 1000 : "",
    end_time: end ? Date.parse(end) / 1000 : "",
    page: state.eventPage,
    page_size: 50,
  });
  state.eventPages = Math.max(1, Math.ceil(result.total / result.page_size));
  $("event-page").textContent = `第 ${result.page} / ${state.eventPages} 页，共 ${result.total} 条`;
  $("event-prev").disabled = result.page <= 1;
  $("event-next").disabled = result.page >= state.eventPages;
  const host = $("event-table");
  host.replaceChildren(...result.items.map(renderEvent));
  if (!result.items.length) host.textContent = "没有符合条件的事件。";
}

const timingStages = [["queue", "排队"], ["read", "读帖"], ["compress", "压缩"], ["image", "识图"], ["model", "主模型"], ["send", "发评"]];

function duration(value) {
  if (value == null) return "—";
  return value < 1000 ? `${value} ms` : `${(value / 1000).toFixed(2)} 秒`;
}

function renderEvent(item) {
  const row = document.createElement("details");
  row.className = "event-item";
  const header = document.createElement("summary");
  const status = document.createElement("strong");
  status.textContent = eventStatusText(item.status);
  const run = item.metrics;
  const info = document.createElement("span");
  info.textContent = [formatTime(item.event_time || item.discovered_at), item.profile_id,
    eventTypeText(item.event_type), item.failure_category, duration(run?.total_ms ?? item.generated_ms)].filter(Boolean).join(" · ");
  const excerpt = document.createElement("div");
  excerpt.className = "event-excerpt";
  excerpt.textContent = item.content || item.error || item.reply_text || "正文已清理";
  header.append(status, info, excerpt);
  row.append(header);
  const line = (label, value) => {
    if (!value) return;
    const node = document.createElement("p");
    const name = document.createElement("b");
    name.textContent = label + "  ";
    node.append(name, String(value));
    row.append(node);
  };
  line("目标", `帖子 ${item.post_id} · 楼层 ${item.root_comment_id || "主帖"} · 用户 ${item.sender_uid || "未知"} · 事件 #${item.id}`);
  line("原文", item.content);
  line("回复", item.reply_text);
  line("处理原因", item.error);
  if (item.retry_reason !== item.error) line("上次重试原因", item.retry_reason);
  if (item.retry_count || item.status === "retry_wait") {
    const next = item.status === "retry_wait" ? ` · 最早于 ${formatTime(item.next_retry_at)} 再处理` : "";
    line("重试", `${item.retry_count} 次${next}`);
  }
  if (run) {
    const stages = document.createElement("div");
    stages.className = "timing";
    for (const [key, label] of timingStages) {
      const stage = document.createElement("span");
      stage.textContent = `${label} ${duration(run[key + "_ms"])}`;
      stages.append(stage);
    }
    row.append(stages);
    line("本次调用", `主模型 ${run.main_calls} · 识图 ${run.image_calls} · 图片复用 ${run.image_hits} · 压缩 ${run.compress_calls}`);
    line("Token", run.usage_reports ? `输入 ${run.input_tokens}（含缓存 ${run.cached_tokens}） · 输出 ${run.output_tokens} · ${run.usage_reports} 次上报` : "未上报");
  } else if (item.generated_ms != null) {
    line("生成耗时", duration(item.generated_ms));
  }
  const verify = item.status === "send_unknown";
  if (verify || (["draft", "dry_run", "dead_letter"].includes(item.status) && item.content != null)) {
    const action = document.createElement("button");
    action.className = "secondary compact";
    action.textContent = verify ? "核对评论" : "重新生成草稿";
    action.addEventListener("click", () => busy(action, async () => {
      const prompt = verify ? "只读取目标楼层的近期评论。未匹配时保留未知状态，不会补发。" : "将重新调用模型并消耗额度。新结果仅保存为草稿，绝不会发评。";
      if (!await confirmAction(`${item.profile_id} · 帖子 ${item.post_id}\n${prompt}`, { confirmText: action.textContent })) return;
      const result = await bridge.apiPost(`events/${item.id}/${verify ? "verify" : "regenerate"}`, {
        profile_id: item.profile_id, updated_at: item.updated_at, confirm: true,
      });
      toast(verify ? (result.confirmed ? "已核对到评论" : "暂未匹配，保留未知状态") :
        (result.polling ? "已排队，下一轮生成草稿" : "已排队，等待账号恢复轮询"));
      await loadEvents();
    }));
    row.append(action);
  }
  return row;
}

async function loadUsage() {
  const result = await bridge.apiGet("usage", {
    days: $("usage-days").value || "7", profile_id: $("usage-profile").value || "",
  });
  const rows = result.items || [];
  const sum = key => rows.reduce((total, row) => total + row[key], 0);
  const rate = (hits, calls) => hits + calls ? `${(100 * hits / (hits + calls)).toFixed(1)}%` : "—";
  const reports = sum("usage_reports");
  const calls = sum("main_calls") + sum("image_calls") + sum("compress_calls");
  $("usage-cards").replaceChildren(
    metric("处理次数", sum("runs")), metric("平均耗时", sum("runs") ? duration(Math.round(sum("total_ms") / sum("runs"))) : "—"),
    metric("主模型", sum("main_calls")), metric("识图", sum("image_calls")),
    metric("图片复用率", rate(sum("image_hits"), sum("image_calls"))), metric("上下文压缩", sum("compress_calls")),
    metric("输入 Token", reports ? sum("input_tokens") : "—"), metric("输出 Token", reports ? sum("output_tokens") : "—"),
  );
  $("usage-note").textContent = rows.length
    ? `共 ${calls} 次可见调用，其中 ${reports} 次上报用量。图片复用 ${sum("image_hits")} 次，包含缓存命中和并发共享。`
    : "该时间段没有处理记录。升级前的历史数据不回算。";
  const averages = timingStages.map(([key, label]) => {
    const count = sum(key + "_samples");
    return { label, count, ms: count ? Math.round(sum(key + "_ms") / count) : null };
  });
  const maximum = Math.max(1, ...averages.map(item => item.ms || 0));
  $("usage-stages").replaceChildren(...averages.map(({ label, count, ms }) => {
    const row = document.createElement("div");
    const title = document.createElement("span");
    title.textContent = label;
    const bar = document.createElement("progress");
    bar.max = maximum;
    bar.value = ms || 0;
    bar.setAttribute("aria-label", label + "平均耗时");
    const value = document.createElement("span");
    value.textContent = count ? duration(ms) + " · " + count + " 次" : "—";
    row.append(title, bar, value);
    return row;
  }));
  $("usage-table").replaceChildren(table(
    ["日期", "次数", "平均耗时", "主模型", "识图", "复用", "压缩", "输入", "其中缓存", "输出"],
    rows.map(row => [row.day, row.runs, duration(Math.round(row.total_ms / row.runs)),
      row.main_calls, row.image_calls, row.image_hits, row.compress_calls,
      ...["input_tokens", "cached_tokens", "output_tokens"].map(key => row.usage_reports ? row[key] : "—")]),
  ));
}

async function loadCandidates() {
  const [pending, unknown] = await Promise.all([
    bridge.apiGet("feed/candidates", { status: "pending", limit: 100 }),
    bridge.apiGet("feed/candidates", { status: "send_unknown", limit: 100 }),
  ]);
  const items = [...(unknown.items || []), ...(pending.items || [])];
  const host = $("candidate-list");
  host.replaceChildren();
  if (!items.length) {
    const empty = document.createElement("p");
    empty.textContent = "待审核候选为 0 条。";
    host.append(empty);
    return;
  }
  items.forEach((candidate) => {
    const card = document.createElement("article");
    card.className = "candidate";
    const title = document.createElement("h3");
    title.textContent = candidate.post_title || `帖子 ${candidate.post_id}`;
    const meta = document.createElement("p");
    const statusText = candidate.status === "send_unknown" ? "发送状态未知，请人工核对" : "待审核";
    const cooldown = candidate.retry_after > Date.now() / 1000 ? `限流至 ${formatTime(candidate.retry_after)} · ` : "";
    meta.textContent = `${candidate.profile_id} · 帖子 ${candidate.post_id} · ${cooldown}作者 UID ${candidate.post_author_uid || "未知"} · ${statusText} · ${candidate.reason || "AI 候选"}`;
    const editor = document.createElement("textarea");
    editor.value = candidate.edited_text || candidate.generated_text;
    editor.readOnly = candidate.status === "send_unknown";
    const row = document.createElement("div");
    row.className = "button-row";
    if (candidate.status === "send_unknown") {
      const discard = document.createElement("button");
      discard.type = "button";
      discard.className = "danger secondary";
      discard.textContent = "人工丢弃";
      discard.addEventListener("click", () => busy(discard, async () => {
        const confirmed = await confirmAction(
          "请先在目标帖子核对评论。确认将这条发送状态未知候选标记为已丢弃？",
          { confirmText: "人工丢弃", danger: true },
        );
        if (!confirmed) return;
        await bridge.apiPost(`feed/candidates/${candidate.id}/reject`, {});
        toast("候选已人工丢弃", "success");
        await loadCandidates();
      }));
      row.append(discard);
      card.append(title, meta, editor, row);
      host.append(card);
      return;
    }
    const approve = document.createElement("button");
    approve.type = "button";
    approve.textContent = "批准";
    approve.addEventListener("click", () => busy(approve, async () => {
      const source = editor.value;
      if (!source.trim()) throw new Error("审核正文不能为空");
      const path = `feed/candidates/${candidate.id}`;
      const preview = await bridge.apiPost(`${path}/preview`, { edited_text: source });
      if (!["simulate", "publish"].includes(preview.intent) || !preview.revision || !preview.text) throw new Error("审核预览失效，请刷新");
      const simulated = preview.intent === "simulate";
      const mode = simulated ? "模拟运行，仅保存批准结果" : "真实发布，将公开发表评论";
      const changed = source === preview.text ? "" : "\n正文已清理或截短，请核对下方最终内容。";
      const confirmed = await confirmAction(
        `${mode}\n账号 ${preview.profile_id} · UID ${preview.uid}\n目标帖子 ${preview.post_id}${changed}\n\n${preview.text}`,
        { confirmText: simulated ? "仅保存" : "确认发布", danger: !simulated },
      );
      if (!confirmed) return;
      if (editor.value !== source) throw new Error("编辑内容已更改，请重新确认");
      const result = await bridge.apiPost(`${path}/approve`,
        { edited_text: source, intent: preview.intent, revision: preview.revision });
      toast(result.result === "dry_run" ? "模拟运行候选已批准" : "候选已发送", "success");
      await loadCandidates();
    }));
    const reject = document.createElement("button");
    reject.type = "button";
    reject.className = "danger secondary";
    reject.textContent = "拒绝";
    reject.addEventListener("click", () => busy(reject, async () => {
      await bridge.apiPost(`feed/candidates/${candidate.id}/reject`, {});
      toast("候选已拒绝");
      await loadCandidates();
    }));
    row.append(approve, reject);
    card.append(title, meta, editor, row);
    host.append(card);
  });
}

async function loadLogs() {
  const result = await bridge.apiGet("logs", {
    level: $("log-level").value,
    keyword: $("log-keyword").value.trim(),
    limit: 300,
  });
  state.logs = result.items.reverse();
  renderLogs();
}

function renderLogs() {
  $("log-output").textContent = state.logs.map((entry) =>
    `${formatTime(entry.time)} ${entry.level.padEnd(7)} [${entry.profile_id || "-"}] ${entry.message} ${JSON.stringify(entry.details || {})}`
  ).join("\n");
  $("log-output").scrollTop = $("log-output").scrollHeight;
}

function queueLogRender() {
  if (state.logRenderId !== null) return;
  state.logRenderId = requestAnimationFrame(() => {
    state.logRenderId = null;
    renderLogs();
  });
}

async function connectSse() {
  if (state.unloaded || state.sseId || state.sseConnecting || activeTab() !== "logs") return;
  state.sseConnecting = true;
  try {
    const subscription = await bridge.subscribeSSE("logs/stream", {
      onOpen() { $("sse-state").textContent = "SSE 已连接"; },
      onMessage(event) {
        const payload = event.parsed;
        if (payload?.type === "log" && payload.entry) {
          state.logs.push(payload.entry);
          state.logs = state.logs.slice(-400);
          queueLogRender();
        }
      },
      onError() {
        $("sse-state").textContent = "SSE 已断开，正在重连…";
        scheduleReconnect();
      },
    });
    if (state.unloaded || activeTab() !== "logs") {
      bridge.unsubscribeSSE(subscription);
    } else {
      state.sseId = subscription;
    }
  } catch {
    $("sse-state").textContent = "SSE 连接失败，正在重连…";
    scheduleReconnect();
  } finally {
    state.sseConnecting = false;
  }
}

function scheduleReconnect() {
  clearTimeout(state.reconnectTimer);
  const current = state.sseId;
  state.sseId = null;
  if (current) bridge.unsubscribeSSE(current);
  if (activeTab() === "logs" && !state.unloaded) {
    state.reconnectTimer = setTimeout(connectSse, 2500);
  }
}

function disconnectSse() {
  clearTimeout(state.reconnectTimer);
  state.reconnectTimer = null;
  const current = state.sseId;
  state.sseId = null;
  if (current) bridge.unsubscribeSSE(current);
  $("sse-state").textContent = "打开运行日志时连接 SSE";
}

async function loadStorage() {
  const result = await bridge.apiGet("storage");
  const cards = $("storage-cards");
  cards.replaceChildren(
    metric("数据库", bytes(result.database_size)),
    metric("历史日志文件", bytes(result.log_size)),
    metric("上次清理", formatTime(result.last_cleanup_at)),
    ...Object.entries(result.counts || {}).map(([key, value]) => metric(key, value)),
  );
}

function activeTab() {
  return document.querySelector(".tabs button.active")?.dataset.tab || "overview";
}

async function loadTab(tabName) {
  if (tabName === "overview") return loadStatus();
  if (tabName === "login") return loadLogin();
  if (tabName === "settings") return undefined;
  if (tabName === "events") return loadEvents();
  if (tabName === "usage") return loadUsage();
  if (tabName === "feed") return loadCandidates();
  if (tabName === "storage") return loadStorage();
  if (tabName === "logs") {
    await loadLogs();
    return connectSse();
  }
  return undefined;
}

async function initialLoad() {
  await bridge.ready();
  await Promise.all([loadConfig(), loadStatus()]);
}

document.querySelectorAll(".tabs button").forEach((button) => {
  button.addEventListener("click", async () => {
    document.querySelectorAll(".tabs button").forEach((item) => item.classList.toggle("active", item === button));
    document.querySelectorAll(".panel").forEach((panel) => panel.classList.toggle("active", panel.id === button.dataset.tab));
    if (button.dataset.tab !== "logs") disconnectSse();
    try { await loadTab(button.dataset.tab); }
    catch (error) { toast(`${button.textContent}加载失败：${error.message}`, "error"); }
  });
});

$("refresh-all").addEventListener("click", () => busy($("refresh-all"), async () => {
  const tabName = activeTab();
  await Promise.all([
    loadStatus(),
    tabName === "overview" ? Promise.resolve() : loadTab(tabName),
  ]);
  toast("状态已刷新");
}));
$("login-profile").addEventListener("change", loadLogin);
$("request-qr").addEventListener("click", () => busy($("request-qr"), async () => {
  renderLogin(await bridge.apiPost("auth/qr", { profile_id: selectedProfile() }));
}));
$("check-login").addEventListener("click", () => busy($("check-login"), async () => {
  const result = await bridge.apiPost("auth/check", { profile_id: selectedProfile() });
  renderLogin(result);
  await loadStatus();
}));
$("logout").addEventListener("click", () => busy($("logout"), async () => {
  const confirmed = await confirmAction(
    "确认删除该 profile 的本地凭证并退出？",
    { confirmText: "安全退出", danger: true },
  );
  if (!confirmed) return;
  renderLogin(await bridge.apiPost("auth/logout", { profile_id: selectedProfile() }));
  $("qr-image").hidden = true;
  $("qr-placeholder").hidden = false;
  await loadStatus();
}));
$("save-config").addEventListener("click", () => busy($("save-config"), async () => {
  const result = await bridge.apiPost("config/save", state.config);
  const changed = (result.changed || []).join("、") || "无变化";
  $("config-result").textContent = `保存成功；已重载：${changed}`;
  toast(changed === "无变化" ? "设置已保存，配置内容无变化" : "设置已保存并生效", "success");
  await loadConfig();
  await loadStatus();
}));
$("restore-defaults").addEventListener("click", () => busy($("restore-defaults"), async () => {
  const confirmed = await confirmAction(
    "确认恢复插件默认配置？登录凭证将完整保留。",
    { confirmText: "载入默认值" },
  );
  if (!confirmed) return;
  const defaults = await bridge.apiGet("config/defaults");
  state.config = defaults;
  renderConfigForm();
  $("config-result").textContent = "默认值已载入表单；点击“校验并保存”后生效。";
}));
$("query-usage").addEventListener("click", () => busy($("query-usage"), loadUsage));
$("search-events").addEventListener("click", () => busy($("search-events"), async () => {
  state.eventPage = 1;
  await loadEvents();
}));
$("event-prev").addEventListener("click", () => busy($("event-prev"), async () => {
  state.eventPage = Math.max(1, state.eventPage - 1);
  await loadEvents();
}));
$("event-next").addEventListener("click", () => busy($("event-next"), async () => {
  state.eventPage = Math.min(state.eventPages, state.eventPage + 1);
  await loadEvents();
}));
$("search-logs").addEventListener("click", () => busy($("search-logs"), loadLogs));
$("reject-expired").addEventListener("click", () => busy($("reject-expired"), async () => {
  const confirmed = await confirmAction(
    "确认拒绝 72 小时前全部待审核候选？",
    { confirmText: "批量拒绝", danger: true },
  );
  if (!confirmed) return;
  const result = await bridge.apiPost("feed/candidates/reject-expired", { older_than_hours: 72 });
  toast(`已拒绝 ${result.rejected} 条`);
  await loadCandidates();
}));
$("copy-diagnostics").addEventListener("click", () => busy($("copy-diagnostics"), async () => {
  const result = await bridge.apiGet("diagnostics");
  const diagnosticText = JSON.stringify(result, null, 2);
  const fallback = $("diagnostics-fallback");
  const output = $("diagnostics-output");
  try {
    if (!navigator.clipboard?.writeText) throw new Error("Clipboard API unavailable");
    await navigator.clipboard.writeText(diagnosticText);
    fallback.hidden = true;
    toast("脱敏诊断已复制");
  } catch {
    output.value = diagnosticText;
    fallback.hidden = false;
    output.focus();
    output.select();
    let copied = false;
    try { copied = document.execCommand("copy"); }
    catch { copied = false; }
    toast(copied ? "脱敏诊断已复制" : "剪贴板权限受限，请在下方文本框中手动复制");
  }
}));
$("preview-cleanup").addEventListener("click", () => busy($("preview-cleanup"), async () => {
  $("cleanup-output").textContent = JSON.stringify(await bridge.apiGet("storage/cleanup-preview"), null, 2);
}));
$("run-cleanup").addEventListener("click", () => busy($("run-cleanup"), async () => {
  const confirmed = await confirmAction(
    "仅清理插件自身的到期数据。确认执行？",
    { confirmText: "执行清理", danger: true },
  );
  if (!confirmed) return;
  $("cleanup-output").textContent = JSON.stringify(await bridge.apiPost("storage/cleanup", { confirm: true }), null, 2);
  await loadStorage();
}));

$("confirm-cancel").addEventListener("click", () => closeConfirmation(false));
$("confirm-accept").addEventListener("click", () => closeConfirmation(true));
$("confirm-overlay").addEventListener("click", (event) => {
  if (event.target === event.currentTarget) closeConfirmation(false);
});
document.addEventListener("keydown", (event) => {
  if (event.key === "Escape" && state.confirmResolve) closeConfirmation(false);
});

window.addEventListener("beforeunload", () => {
  state.unloaded = true;
  if (state.confirmResolve) closeConfirmation(false);
  clearInterval(state.loginTimer);
  clearTimeout(state.loginRefreshTimer);
  clearTimeout(state.reconnectTimer);
  if (state.logRenderId !== null) cancelAnimationFrame(state.logRenderId);
  if (state.sseId) bridge.unsubscribeSSE(state.sseId);
});

initialLoad().catch((error) => {
  $("hero-summary").textContent = `管理页加载失败：${error.message}`;
  toast(error.message);
});
