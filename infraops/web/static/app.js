// Small helpers on top of server-rendered pages: live updates, confirmations, questions.

const REFRESH_MS = 5000;

document.querySelectorAll("[data-timezone]").forEach((input) => {
  input.value = Intl.DateTimeFormat().resolvedOptions().timeZone || input.value;
});

// --- Live updates: fetch the same page and swap the parts that changed.

const offline = document.querySelector("[data-offline]");

async function refresh() {
  const live = document.querySelector("[data-live]");
  if (!live || document.hidden || document.querySelector("dialog[open]")) return;
  let response;
  try {
    response = await fetch(location.href, { headers: { "X-Live": "1" } });
  } catch {
    offline.hidden = false;
    return;
  }
  if (response.status === 401) {
    location.reload();
    return;
  }
  offline.hidden = response.ok;
  if (!response.ok) return;
  const fresh = new DOMParser().parseFromString(await response.text(), "text/html").querySelector("[data-live]");
  // Never replace something a person is using at this moment.
  const busy = live.contains(document.activeElement) || document.querySelector("dialog[open]");
  if (!fresh || busy || live.querySelector(".canvas:hover")) return;
  live.querySelectorAll("details[open][id]").forEach((opened) => fresh.querySelector(`#${opened.id}`)?.setAttribute("open", ""));
  if (fresh.innerHTML === live.innerHTML) return;
  const scrolled = live.querySelector(".scroll")?.scrollTop;
  live.innerHTML = fresh.innerHTML;
  if (scrolled) live.querySelector(".scroll").scrollTop = scrolled;
}
if (document.querySelector("[data-live]")) setInterval(refresh, REFRESH_MS);
document.addEventListener("visibilitychange", refresh);

// --- Charts: one shared crosshair, by pointer, touch or arrow keys.

let reading = -1;

function readCharts(group, index) {
  const { lefts, times } = JSON.parse(group.dataset.charts);
  reading = Math.max(0, Math.min(index, lefts.length - 1));
  group.querySelectorAll(".canvas").forEach((canvas) => {
    const { tops, texts } = JSON.parse(canvas.dataset.chart);
    const card = canvas.closest(".chart");
    const cross = canvas.querySelector(".cross");
    const dot = canvas.querySelector(".dot");
    cross.hidden = false;
    cross.style.left = dot.style.left = `${lefts[reading]}%`;
    dot.hidden = tops[reading] === null;
    dot.style.top = `${tops[reading]}%`;
    card.querySelector(".readout").classList.add("on");
    card.querySelector("[data-time]").textContent = times[reading];
    card.querySelector("[data-value]").textContent = texts[reading];
  });
}

function stopReading(group) {
  reading = -1;
  group.querySelectorAll(".canvas").forEach((canvas) => {
    const card = canvas.closest(".chart");
    canvas.querySelector(".cross").hidden = canvas.querySelector(".dot").hidden = true;
    card.querySelector(".readout").classList.remove("on");
    card.querySelector("[data-time]").textContent = "Latest";
    card.querySelector("[data-value]").textContent = JSON.parse(canvas.dataset.chart).texts.at(-1);
  });
}

function pointAt(event) {
  const canvas = event.target.closest?.(".canvas");
  if (!canvas) return;
  const group = canvas.closest("[data-charts]");
  const box = canvas.getBoundingClientRect();
  const wanted = (100 * (event.clientX - box.left)) / box.width;
  const { lefts } = JSON.parse(group.dataset.charts);
  readCharts(group, lefts.reduce((best, left, n) => (Math.abs(left - wanted) < Math.abs(lefts[best] - wanted) ? n : best), 0));
}
document.addEventListener("pointermove", pointAt);
document.addEventListener("pointerdown", pointAt);
document.addEventListener("pointerout", (event) => {
  const canvas = event.target.closest?.(".canvas");
  if (canvas && event.pointerType === "mouse" && !canvas.contains(event.relatedTarget)) stopReading(canvas.closest("[data-charts]"));
});
document.addEventListener("focusout", (event) => {
  if (event.target.matches?.(".canvas")) stopReading(event.target.closest("[data-charts]"));
});
document.addEventListener("keydown", (event) => {
  if (!event.target.matches?.(".canvas") || !["ArrowLeft", "ArrowRight"].includes(event.key)) return;
  event.preventDefault();
  const group = event.target.closest("[data-charts]");
  const count = JSON.parse(group.dataset.charts).lefts.length;
  readCharts(group, reading < 0 ? count - 1 : reading + (event.key === "ArrowLeft" ? -1 : 1));
});

// --- Confirm before anything that can't be taken back.

const confirmBox = document.getElementById("confirm");
let waitingForm = null;

document.addEventListener("submit", (event) => {
  const form = event.target;
  if (form.dataset.confirm && waitingForm !== form) {
    event.preventDefault();
    waitingForm = form;
    document.getElementById("confirm-text").textContent = form.dataset.confirm;
    confirmBox.querySelector("[data-confirm-yes]").textContent = form.dataset.confirmLabel;
    confirmBox.showModal();
    return;
  }
  if (form.matches("[data-ask]")) {
    event.preventDefault();
    ask(form);
    return;
  }
  if (form.method === "post") {
    // A double click must not send the form twice.
    setTimeout(() => form.querySelectorAll("button").forEach((button) => (button.disabled = true)));
  }
});
confirmBox?.querySelector("[data-confirm-yes]").addEventListener("click", () => {
  const form = waitingForm;
  form.requestSubmit();
  waitingForm = null;
  confirmBox.close();
});
confirmBox?.addEventListener("close", () => (waitingForm = null));

// Coming back with the browser's Back button must not leave buttons disabled.
addEventListener("pageshow", () => {
  document.querySelectorAll("form button:disabled").forEach((button) => (button.disabled = false));
});

// --- Questions.

const askBox = document.getElementById("ask");
let asking = null;

function openAsk(question) {
  if (!askBox || askBox.open) return;
  askBox.showModal();
  const input = askBox.querySelector("[name=question]");
  if (question) {
    input.value = question;
    askBox.querySelector("form").requestSubmit();
  } else {
    input.focus();
  }
}

async function ask(form) {
  const answer = askBox.querySelector("[data-answer]");
  const button = form.querySelector("button");
  asking?.abort();
  const mine = (asking = new AbortController());
  button.disabled = true;
  answer.textContent = "Reading the current state of your services…";
  try {
    const response = await fetch("/ask", {
      method: "POST",
      body: new URLSearchParams(new FormData(form)),
      signal: mine.signal,
    });
    const reader = response.body.pipeThrough(new TextDecoderStream()).getReader();
    let text = "";
    for (;;) {
      const { value, done } = await reader.read();
      if (done) break;
      text += value;
      if (text.trim()) answer.textContent = text.trimStart();
    }
    if (!text.trim()) answer.textContent = "The model gave no answer. Try asking in another way.";
  } catch (error) {
    if (error.name !== "AbortError") answer.textContent = "The app can't be reached. Check your connection and ask again.";
  } finally {
    if (asking === mine) button.disabled = false;
  }
}
askBox?.addEventListener("close", () => {
  asking?.abort();
  askBox.querySelector("[data-answer]").textContent = "";
  askBox.querySelector("form button").disabled = false;
});

document.addEventListener("click", async (event) => {
  const opener = event.target.closest("[data-ask-open]");
  if (opener) openAsk(opener.dataset.askOpen);
  event.target.closest("[data-close]")?.closest("dialog").close();
  const copy = event.target.closest("[data-copy]");
  if (copy) {
    const source = document.querySelector("[data-copy-source]");
    source.select();
    try {
      await navigator.clipboard.writeText(source.value);
      copy.textContent = "Copied";
    } catch {
      copy.textContent = "Press Ctrl+C to copy";
    }
  }
});
document.addEventListener("keydown", (event) => {
  if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === "k" && askBox) {
    event.preventDefault();
    openAsk();
  }
});
