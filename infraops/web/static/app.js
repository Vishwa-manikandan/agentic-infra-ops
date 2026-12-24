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
  if (fresh && !busy && fresh.innerHTML !== live.innerHTML) live.innerHTML = fresh.innerHTML;
}
if (document.querySelector("[data-live]")) setInterval(refresh, REFRESH_MS);
document.addEventListener("visibilitychange", refresh);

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
