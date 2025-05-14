const API_KEY = "user-1-key";
const POLL_INTERVAL_MS = 3000;
const STATUSES = ["PENDING", "RUNNING", "DONE", "FAILED", "DLQ"];

const jobSections = document.querySelector("#job-sections");
const refreshStatus = document.querySelector("#refresh-status");
const backdrop = document.querySelector("#backdrop");
const detailsDrawer = document.querySelector("#details-drawer");
const submitDrawer = document.querySelector("#submit-drawer");
const detailsContent = document.querySelector("#details-content");
const submitForm = document.querySelector("#submit-form");
const submitError = document.querySelector("#submit-error");
const submitButton = document.querySelector("#submit-button");
const toast = document.querySelector("#toast");
let toastTimer;
let loading = false;

async function api(path, options = {}) {
  const response = await fetch(path, {
    ...options,
    headers: { Authorization: `Bearer ${API_KEY}`, ...(options.headers || {}) },
  });
  const body = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(body.error || `Request failed (${response.status})`);
  return body;
}

function escapeHtml(value) {
  return String(value)
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;")
    .replaceAll("'", "&#039;");
}

function formatDate(timestamp, timeOnly = false) {
  if (!timestamp) return "—";
  const date = new Date(timestamp);
  return timeOnly
    ? date.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" })
    : date.toLocaleString();
}

function badge(status) {
  return `<span class="badge ${status.toLowerCase()}">${status}</span>`;
}

function renderJobs(jobs) {
  jobSections.innerHTML = STATUSES.map((status) => {
    const matching = jobs.filter((job) => job.status === status);
    const rows = matching.map((job) => `
      <tr data-job-id="${escapeHtml(job.id)}" tabindex="0">
        <td class="mono">${escapeHtml(job.id.slice(0, 8))}</td>
        <td>${badge(job.status)}</td>
        <td>${job.retry_count}</td>
        <td class="muted-cell mono">${escapeHtml(job.worker_id || "—")}</td>
        <td class="muted-cell">${formatDate(job.created_at, true)}</td>
      </tr>`).join("");

    return `
      <article class="job-section">
        <header class="section-heading">
          <span class="status-marker ${status.toLowerCase()}"></span>
          <h2>${status} jobs</h2><span class="count">${matching.length}</span>
        </header>
        ${matching.length ? `<div class="table-wrap"><table>
          <thead><tr><th>ID</th><th>Status</th><th>Retries</th><th>Worker</th><th>Created</th></tr></thead>
          <tbody>${rows}</tbody>
        </table></div>` : `<p class="empty">No ${status.toLowerCase()} jobs</p>`}
      </article>`;
  }).join("");

  jobSections.querySelectorAll("tr[data-job-id]").forEach((row) => {
    const open = () => showJob(row.dataset.jobId);
    row.addEventListener("click", open);
    row.addEventListener("keydown", (event) => {
      if (event.key === "Enter" || event.key === " ") open();
    });
  });
}

function renderMetrics(metrics) {
  const mapping = {
    pending: metrics.pending_jobs,
    running: metrics.running_jobs,
    done: metrics.done_jobs,
    failed: metrics.failed_jobs,
    dlq: metrics.dlq_jobs,
    total: metrics.total_jobs,
  };
  Object.entries(mapping).forEach(([name, value]) => {
    document.querySelector(`#metric-${name}`).textContent = value ?? 0;
  });
}

async function load() {
  if (loading) return;
  loading = true;
  try {
    const [jobsData, metrics] = await Promise.all([api("/jobs?limit=100"), api("/metrics")]);
    renderJobs(jobsData.jobs);
    renderMetrics(metrics);
    refreshStatus.textContent = `Updated ${new Date().toLocaleTimeString()}`;
  } catch (error) {
    refreshStatus.textContent = error.message;
  } finally {
    loading = false;
  }
}

function openDrawer(drawer) {
  [detailsDrawer, submitDrawer].forEach((item) => { item.hidden = item !== drawer; });
  backdrop.hidden = false;
  document.body.style.overflow = "hidden";
}

function closeDrawers() {
  detailsDrawer.hidden = true;
  submitDrawer.hidden = true;
  backdrop.hidden = true;
  document.body.style.overflow = "";
}

async function showJob(jobId) {
  detailsContent.innerHTML = '<p class="loading">Loading job details…</p>';
  openDrawer(detailsDrawer);
  try {
    const job = await api(`/jobs/${encodeURIComponent(jobId)}`);
    const details = [
      ["Job ID", job.id, "mono", false],
      ["Status", badge(job.status), "", true],
      ["Retries", `${job.retry_count} / ${job.max_retries}`, "", false],
      ["Worker", job.worker_id || "—", "mono", false],
      ["Lease expires", formatDate(job.leased_until), "", false],
      ["Created", formatDate(job.created_at), "", false],
      ["Updated", formatDate(job.updated_at), "", false],
      ["Idempotency", job.idempotency_key || "—", "mono", false],
    ];
    detailsContent.innerHTML = `
      <dl class="detail-list">${details.map(([label, value, css, trustedHtml]) => `
        <div class="detail-row"><dt>${label}</dt><dd class="${css}">${trustedHtml ? value : escapeHtml(value)}</dd></div>`).join("")}
      </dl>
      <h3 class="payload-title">Payload</h3>
      <pre class="payload-block"></pre>`;
    detailsContent.querySelector("pre").textContent = JSON.stringify(job.payload, null, 2);
  } catch (error) {
    detailsContent.innerHTML = `<p class="details-error">${escapeHtml(error.message)}</p>`;
  }
}

function showToast(message) {
  clearTimeout(toastTimer);
  toast.textContent = message;
  toast.hidden = false;
  toastTimer = setTimeout(() => { toast.hidden = true; }, 2600);
}

document.querySelector("#open-submit").addEventListener("click", () => {
  submitError.textContent = "";
  openDrawer(submitDrawer);
  document.querySelector("#payload").focus();
});
document.querySelector("#refresh").addEventListener("click", load);
document.querySelectorAll(".close-drawer").forEach((button) => button.addEventListener("click", closeDrawers));
backdrop.addEventListener("click", closeDrawers);
document.addEventListener("keydown", (event) => { if (event.key === "Escape") closeDrawers(); });

submitForm.addEventListener("submit", async (event) => {
  event.preventDefault();
  submitError.textContent = "";
  let payload;
  try {
    payload = JSON.parse(document.querySelector("#payload").value);
  } catch {
    submitError.textContent = "Enter a valid JSON payload.";
    return;
  }
  submitButton.disabled = true;
  try {
    await api("/jobs", {
      method: "POST",
      headers: { "Content-Type": "application/json", "Idempotency-Key": crypto.randomUUID() },
      body: JSON.stringify({ payload }),
    });
    closeDrawers();
    showToast("Job submitted to the queue");
    await load();
  } catch (error) {
    submitError.textContent = error.message;
  } finally {
    submitButton.disabled = false;
  }
});

load();
setInterval(load, POLL_INTERVAL_MS);
