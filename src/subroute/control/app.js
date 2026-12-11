const refresh = document.querySelector("#refresh");
const search = document.querySelector("#search");
const list = document.querySelector("#models");
const count = document.querySelector("#count");
const status = document.querySelector("#status");
let models = [];

async function request(path, options) {
  const response = await fetch(path, options);
  const result = await response.json();
  if (!response.ok) throw new Error(result.detail || `Request failed (${response.status})`);
  return result;
}

function render() {
  const query = search.value.trim().toLocaleLowerCase();
  const visible = models.filter(model => model.id.toLocaleLowerCase().includes(query));
  list.replaceChildren(...visible.map(model => {
    const row = document.createElement("li");
    const identity = document.createElement("code");
    identity.textContent = model.id;
    const copy = document.createElement("button");
    copy.type = "button";
    copy.className = "copy";
    copy.textContent = "Copy ID";
    copy.setAttribute("aria-label", `Copy ${model.id}`);
    copy.addEventListener("click", () => copyId(model.id, copy));
    row.append(identity, copy);
    return row;
  }));
  count.textContent = query
    ? `${visible.length} of ${models.length} model IDs`
    : `${models.length} model IDs`;
  if (!visible.length) {
    const empty = document.createElement("li");
    empty.className = "empty";
    empty.textContent = models.length ? "No model IDs match this filter." : "No models are listed. Refresh the catalog to try again.";
    list.append(empty);
  }
}

async function copyId(modelId, button) {
  try {
    await navigator.clipboard.writeText(modelId);
    button.textContent = "Copied";
    status.textContent = `Copied ${modelId}.`;
  } catch {
    status.textContent = "Clipboard access is unavailable. Select and copy the model ID from the list.";
  }
  window.setTimeout(() => { button.textContent = "Copy ID"; }, 1400);
}

async function load() {
  const result = await request("/v1/models");
  models = [...new Map((result.data || [])
    .filter(item => typeof item.id === "string")
    .map(item => [item.id, item])).values()]
    .sort((a, b) => a.id.localeCompare(b.id));
  render();
}

function setBusy(busy) {
  refresh.disabled = busy;
  search.disabled = busy;
}

search.addEventListener("input", render);
refresh.addEventListener("click", async () => {
  setBusy(true);
  status.textContent = "Refreshing provider catalogs…";
  try {
    const result = await request("/api/model-catalog/refresh", { method: "POST" });
    await load();
    status.textContent = Object.entries(result).map(([key, item]) =>
      `${key}: ${item.state} (${item.models.length}).`
    ).join(" ") || "Catalog refreshed.";
  } catch (error) {
    status.textContent = `Could not refresh. ${error.message}`;
  } finally {
    setBusy(false);
  }
});

load().then(() => {
  status.textContent = "Choose a model ID in your client. Subroute will route that exact ID.";
  setBusy(false);
}).catch(error => {
  count.textContent = "Catalog unavailable";
  list.replaceChildren();
  status.textContent = `Could not load models. ${error.message}`;
  setBusy(false);
});
