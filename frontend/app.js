const $ = (id) => document.getElementById(id);
const SVG_NS = "http://www.w3.org/2000/svg";
let trend = [];
let report = null;
let lastLogId = "";

async function api(path, options) {
  const res = await fetch(path, options);
  if (!res.ok) throw new Error("HTTP " + res.status);
  return res.json();
}

const show = (value) => (value === null || value === undefined ? "–" : value);

// 날씨 상태 문구 → [카드 배경, 아이콘]. 위에서부터 먼저 맞는 항목을 쓴다.
const SKY_STYLES = [
  [/뇌우/, "rain", "⛈️"],
  [/비\/눈|빗방울\/눈날림/, "snow", "🌨️"],
  [/눈/, "snow", "❄️"],
  [/비|빗방울|소나기/, "rain", "🌧️"],
  [/안개/, "overcast", "🌫️"],
  [/흐림/, "overcast", "☁️"],
  [/구름/, "cloudy", "⛅"],
  [/맑음|강수 없음/, "clear", "☀️"],
];

function skyStyle(condition, observedAt) {
  const [, sky, icon] = SKY_STYLES.find(([pattern]) => pattern.test(condition))
    || [null, "unknown", "🌡️"];
  const hour = Number(observedAt.slice(11, 13));
  if (sky === "clear" && (hour < 7 || hour >= 19)) return ["night", "🌙"];
  return [sky, icon];
}

function setChip(id, text) {
  $(id).textContent = text;
  $(id).hidden = !text;
}

function renderWeather(w) {
  const [sky, icon] = skyStyle(w.condition, w.observed_at);
  $("now").dataset.sky = sky;
  $("icon").textContent = icon;
  $("temp").textContent = w.temperature.toFixed(1);
  $("condition").textContent = w.condition;
  $("place").textContent = `${w.location} · ${w.observed_at} 기준`;
  setChip("sourceChip", w.source);
  setChip("dbChip", w.log_id === null ? "" : `DB 저장 #${w.log_id}`);
  $("humidity").textContent = show(w.humidity);
  $("wind").textContent = show(w.wind_speed);
  $("rain").textContent = show(w.precipitation);
  $("meta").textContent = `수집 ${w.timestamp} · 출처: ${w.source}`;
  $("analysis").textContent = w.analysis;
  $("trendMeta").textContent = w.trend_source ? `출처: ${w.trend_source}` : "";
  $("notice").hidden = !w.is_sample;
  trend = w.trend;
  drawChart();
  $("trendRows").replaceChildren(...trend.map((p) => {
    const tr = document.createElement("tr");
    for (const v of [p.time, p.temperature.toFixed(1)]) {
      const td = document.createElement("td");
      td.textContent = v;
      tr.appendChild(td);
    }
    return tr;
  }));
}

function el(name, attrs, text) {
  const node = document.createElementNS(SVG_NS, name);
  for (const [key, value] of Object.entries(attrs)) node.setAttribute(key, value);
  if (text !== undefined) node.textContent = text;
  return node;
}

function drawChart() {
  const box = $("chart");
  box.replaceChildren();
  if (trend.length < 2) {
    box.textContent = "표시할 기온 추이 데이터가 없습니다.";
    return;
  }
  const W = box.clientWidth, H = box.clientHeight;
  const pad = { left: 34, right: 46, top: 30, bottom: 24 };
  const temps = trend.map((p) => p.temperature);
  const lo = Math.floor(Math.min(...temps) - 1);
  const step = Math.max(1, Math.ceil((Math.max(...temps) + 1 - lo) / 4));
  const hi = lo + step * 4;
  const x = (i) => pad.left + (i * (W - pad.left - pad.right)) / (trend.length - 1);
  const y = (t) => pad.top + ((hi - t) * (H - pad.top - pad.bottom)) / (hi - lo);

  const svg = el("svg", {
    viewBox: `0 0 ${W} ${H}`, role: "img", tabindex: "0",
    "aria-label": "최근 기온 추이 선 그래프. 좌우 화살표 키로 시각별 값을 확인합니다.",
  });
  for (let t = lo; t <= hi; t += step) {
    svg.append(
      el("line", { x1: pad.left, x2: W - pad.right, y1: y(t), y2: y(t), stroke: "#e8e2d4" }),
      el("text", { x: pad.left - 8, y: y(t) + 4, "text-anchor": "end" }, t));
  }
  const every = Math.ceil(trend.length / Math.max(2, Math.floor(W / 70)));
  trend.forEach((p, i) => {
    if ((trend.length - 1 - i) % every === 0) {
      svg.append(el("text", { x: x(i), y: H - 6, "text-anchor": "middle" }, p.time));
    }
  });
  const points = trend.map((p, i) => `${x(i)},${y(p.temperature)}`).join(" ");
  const last = trend.length - 1;
  svg.append(
    el("polygon", { points: `${x(0)},${y(lo)} ${points} ${x(last)},${y(lo)}`, fill: "#2f5fb3", opacity: ".1" }),
    el("polyline", { points, fill: "none", stroke: "#2f5fb3", "stroke-width": 2,
                     "stroke-linejoin": "round", "stroke-linecap": "round" }),
    el("circle", { cx: x(last), cy: y(temps[last]), r: 4.5, fill: "#2f5fb3", stroke: "#fffdf8", "stroke-width": 2 }),
    el("text", { class: "end", x: x(last) + 9, y: y(temps[last]) + 4 }, temps[last].toFixed(1) + "°"));

  const cross = el("line", { y1: pad.top, y2: H - pad.bottom, stroke: "#5f6785", visibility: "hidden" });
  const dot = el("circle", { r: 4.5, fill: "#2f5fb3", stroke: "#fffdf8", "stroke-width": 2, visibility: "hidden" });
  svg.append(cross, dot);
  const tip = document.createElement("div");
  tip.className = "tooltip";
  tip.hidden = true;

  let active = last;
  function focusPoint(i) {
    active = Math.max(0, Math.min(last, i));
    const px = x(active);
    cross.setAttribute("x1", px);
    cross.setAttribute("x2", px);
    dot.setAttribute("cx", px);
    dot.setAttribute("cy", y(temps[active]));
    cross.setAttribute("visibility", "visible");
    dot.setAttribute("visibility", "visible");
    tip.textContent = `${trend[active].time} · ${temps[active].toFixed(1)}°C`;
    tip.hidden = false;
    tip.style.left = Math.max(55, Math.min(W - 55, px)) + "px";
  }
  function clearPoint() {
    cross.setAttribute("visibility", "hidden");
    dot.setAttribute("visibility", "hidden");
    tip.hidden = true;
  }
  svg.addEventListener("pointermove", (e) => {
    const px = e.clientX - svg.getBoundingClientRect().left;
    focusPoint(Math.round(((px - pad.left) / (W - pad.left - pad.right)) * last));
  });
  svg.addEventListener("pointerleave", clearPoint);
  svg.addEventListener("focus", () => focusPoint(active));
  svg.addEventListener("blur", clearPoint);
  svg.addEventListener("keydown", (e) => {
    if (e.key !== "ArrowLeft" && e.key !== "ArrowRight") return;
    e.preventDefault();
    focusPoint(active + (e.key === "ArrowLeft" ? -1 : 1));
  });
  box.append(svg, tip);
}

function setOnline(online) {
  $("badge").classList.toggle("offline", !online);
  $("badgeText").textContent = online ? "24/7 Sandbox Active" : "Sandbox Offline";
}

async function loadWeather() {
  try {
    renderWeather(await api("/api/weather"));
  } catch (err) {
    $("meta").textContent = "날씨 데이터를 불러오지 못했습니다. (" + err.message + ")";
  }
}

async function loadLogs() {
  try {
    const logs = await api("/api/logs");
    setOnline(true);
    const newest = logs.length ? `${logs.at(-1).id}:${logs.at(-1).time}` : "";
    if (newest === lastLogId) return;
    const list = $("logList");
    const atBottom = !lastLogId || list.scrollHeight - list.scrollTop - list.clientHeight < 30;
    lastLogId = newest;
    list.replaceChildren(...logs.map((log) => {
      const li = document.createElement("li");
      for (const [cls, text] of [["t", log.time], ["lv " + log.level, log.level],
                                 ["agent", "[" + log.agent + "]"], ["", log.message]]) {
        const span = document.createElement("span");
        span.className = cls;
        span.textContent = text;
        li.append(span, " ");
      }
      return li;
    }));
    if (atBottom) list.scrollTop = list.scrollHeight;
  } catch {
    setOnline(false);
  }
}

async function runAction(button, label, action) {
  button.disabled = true;
  $("status").textContent = label + " 중…";
  try {
    $("status").textContent = await action();
  } catch (err) {
    $("status").textContent = `${label} 실패 (${err.message})`;
  } finally {
    button.disabled = false;
    loadLogs();
  }
}

$("syncBtn").addEventListener("click", (e) => runAction(e.currentTarget, "데이터 동기화", async () => {
  const w = await api("/api/sync", { method: "POST" });
  renderWeather(w);
  if (w.is_sample) return "Korea Meteorological Administration (KMA) 데이터를 받지 못해 샘플 데이터를 표시합니다.";
  if (w.source.includes("갱신 실패")) return "갱신에 실패해 이전 값을 유지합니다.";
  return `동기화 완료 (${new Date().toLocaleTimeString("ko-KR")})`;
}));

$("reportBtn").addEventListener("click", (e) => runAction(e.currentTarget, "리포트 생성", async () => {
  report = await api("/api/report", { method: "POST" });
  $("reportText").textContent = report.content;
  $("reportBox").hidden = false;
  return `리포트 생성 완료 (${report.generated_at})`;
}));

$("downloadBtn").addEventListener("click", () => {
  const link = document.createElement("a");
  link.href = URL.createObjectURL(new Blob(["\ufeff" + report.content], { type: "text/plain;charset=utf-8" }));
  link.download = report.filename;
  link.click();
  URL.revokeObjectURL(link.href);
});

new ResizeObserver(() => { if (trend.length) drawChart(); }).observe($("chart"));
loadWeather().then(loadLogs);
setInterval(loadLogs, 3000);
setInterval(loadWeather, 60000);
