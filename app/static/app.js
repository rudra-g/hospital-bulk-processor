// The whole page. It only calls the public API, and shows the report that every endpoint returns.

const API = "/hospitals/bulk";
const POLL_MS = 600;
const SLOW_SECONDS = 30;
const HISTORY_LIMIT = 50;
const SAY_COPIED_MS = 2000;
// The stages in the progress bar, by position. The last one, Active, is done as soon as it starts.
const CHECK = 0;
const CREATE = 1;
const ACTIVATE = 2;
const ALL_DONE = 4;
const FEWEST_FOR_CREATE_ALL = 2;
const STAY_AFTER_END_MS = 2500;
const RUNNING = ["queued", "processing", "activating", "cancelling"];
const FAILED = ["partially_failed", "failed", "activation_failed"];
const ROW_WORDS = {
  pending: "Waiting",
  creating: "Creating",
  created: "Created, not active yet",
  created_and_activated: "Active",
  failed: "Failed",
  cancelled: "Cancelled",
};

const $ = (id) => document.getElementById(id);
const uploads = new Set();

// The API

async function call(method, path, { file, key } = {}) {
  const options = { method, headers: key ? { "Idempotency-Key": key } : {} };
  try {
    // Chrome cannot read a file that has changed since it was chosen, and fetch does not say why.
    await file?.slice(0, 1).arrayBuffer();
  } catch {
    throw {
      message: "The file was changed or moved after you chose it, so it can no longer be read.",
      how_to_fix: "Choose it again.",
    };
  }
  if (file) {
    options.body = new FormData();
    options.body.append("file", file);
  }
  let reply;
  try {
    reply = await (await fetch(API + path, options)).json();
  } catch {
    // Only a create has a key. It may have worked, even though its reply got lost.
    if (key) {
      throw {
        message: "No answer came back, so we do not know yet whether this was created.",
        how_to_fix: "Create it again. That is safe: this file cannot be created twice.",
        unsure: true,
      };
    }
    throw { message: "The service cannot be reached.", how_to_fix: "Try again in a moment." };
  }
  // Only an error reply has nothing except an error.
  if (Object.keys(reply).join() === "error") throw reply.error;
  return reply;
}

// Small helpers

const wait = (ms) => new Promise((done) => setTimeout(done, ms));
const hospitals = (count) => (count === 1 ? "1 hospital" : `${count} hospitals`);

// Text is only ever set with textContent, so nothing in a file can run as HTML.
function element(tag, text, className) {
  const made = document.createElement(tag);
  made.textContent = text ?? "";
  if (className) made.className = className;
  return made;
}

function when(at) {
  const date = new Date(at);
  const today = date.toDateString() === new Date().toDateString();
  return date.toLocaleString([], today ? { timeStyle: "short" } : { dateStyle: "medium" });
}

// One file, from being checked to being history

class Upload {
  // Made from a file that was just chosen, or from an entry in the history.
  constructor({ name, at, file = null, report = null }) {
    const id = report?.batch_id ?? null;
    Object.assign(this, { name, at, id, file, report, problem: null, busy: !report });
    this.pollProblem = null; // the last one that polling set, and may clear
    this.unsure = false; // true once a create got no answer, so it may have worked
    // Sending a file twice with the same key creates one batch, not two.
    this.key = `${at}-${Math.random()}`;
    this.node = $("upload").content.firstElementChild.cloneNode(true);
    this.node.dataset.at = at;
    this.part("name").textContent = name;
    this.part("time").textContent = when(at);
    this.part("time").dateTime = new Date(at).toISOString();
    this.part("corrections").addEventListener("change", ({ target }) => {
      const [corrected] = target.files;
      if (corrected) this.run("POST", `/${this.id}/resume?mode=async`, { file: corrected });
      target.value = "";
    });
    this.part("copy").addEventListener("click", () => this.copyId());
    this.node.addEventListener("toggle", () => this.node.open && this.open());
    uploads.add(this);
  }

  part(name) {
    return this.node.querySelector(`[data-part="${name}"]`);
  }

  get status() {
    return this.report?.status;
  }

  // "Create all" leaves out files with a warning.
  get isReady() {
    return this.status === "valid" && !this.busy && !this.report.warning;
  }

  get isRunning() {
    return RUNNING.includes(this.status);
  }

  // Checks the file. Nothing is created.
  async check() {
    this.node.open = true;
    await this.attempt(() => call("POST", "/validate", { file: this.file }));
  }

  // Checks again first, because another upload may have created the same hospitals meanwhile.
  async create() {
    const discarded = !uploads.has(this); // while "Create all" was holding it back
    if (this.busy || this.id || discarded) return;
    // After a lost reply, the check could call this upload a duplicate of itself.
    if (!this.unsure) {
      const seen = this.report.warning;
      await this.check();
      const { warning } = this.report;
      if (this.problem || this.status !== "valid" || (warning && warning !== seen)) return;
    }
    await this.run("POST", "?mode=async", { file: this.file, key: this.key });
  }

  // Starts something, then follows it until it stops.
  async run(method, path, options) {
    if (this.busy) return;
    if (!(await this.attempt(() => call(method, path, options)))) return this.catchUp();
    // The server's time, so that the order stays the same after a reload.
    this.at = this.node.dataset.at = Date.parse(this.report.created_at);
    this.follow(); // not awaited, so that the next file can start
  }

  // After a failed request. The server may have done it, and only the reply got lost.
  async catchUp() {
    if (!this.id) return;
    const before = this.status;
    try {
      this.report = await call("GET", `/${this.id}`);
    } catch {
      return;
    }
    if (this.status !== before) this.problem = null;
    this.show();
    this.follow();
  }

  // Gets the hospitals of a past upload, which the history leaves out.
  async open() {
    if (this.id && !this.report.hospitals && !this.busy) {
      await this.attempt(() => call("GET", `/${this.id}`));
      this.pollProblem = this.problem;
      await this.follow(); // even after a failure, because it keeps trying
    }
  }

  async attempt(request) {
    this.busy = true;
    this.problem = null;
    this.show();
    try {
      this.report = await request();
      this.id = this.report.batch_id; // before the buttons are drawn, because they use it
    } catch (problem) {
      this.problem = problem;
      if (problem.unsure) this.unsure = true;
    }
    this.busy = false;
    this.show();
    return !this.problem;
  }

  async follow() {
    if (this.following || !this.isRunning) return;
    this.following = true;
    while (this.isRunning) {
      await wait(POLL_MS);
      const before = this.report;
      try {
        const latest = await call("GET", `/${this.id}`);
        // If an action was answered meanwhile, this reply may be the older one.
        if (this.report === before) this.report = latest;
        // A refused action stays explained until the batch ends.
        if (this.problem === this.pollProblem || !this.isRunning) this.problem = null;
      } catch (problem) {
        // Keep trying, because the batch carries on without us.
        this.problem ??= this.pollProblem = problem;
      }
      this.show();
    }
    this.following = false;
    $("announcer").textContent = `${this.name}: ${this.report.summary}`;
  }

  async copyId() {
    let result = "Copied";
    try {
      await navigator.clipboard.writeText(this.id);
    } catch {
      // Browsers allow copying only on localhost and HTTPS. Selecting it is the next best thing.
      getSelection().selectAllChildren(this.part("batch-id"));
      result = "Selected";
    }
    this.part("copy").textContent = result;
    setTimeout(() => (this.part("copy").textContent = "Copy"), SAY_COPIED_MS);
  }

  discard() {
    uploads.delete(this);
    this.node.remove();
    showLists();
  }

  // Drawing

  show() {
    const { report, problem } = this;
    const [label, tone] = this.describe();
    this.node.className = `upload ${tone}`;
    this.part("label").textContent = label;

    // While it runs, the label and tracker already say this.
    const said = this.isRunning || this.status === "valid";
    this.part("message").textContent = problem?.message ?? (said ? "" : report?.summary) ?? "";
    this.part("hint").textContent = this.hint();
    this.part("warning").hidden = !report?.warning;
    this.part("warning").textContent = report?.warning ?? "";
    this.part("stages").hidden = !report || report.total_hospitals === 0;
    this.part("details").hidden = !report?.hospitals?.length;
    this.part("reference").hidden = !this.id;
    this.part("batch-id").textContent = this.id ?? "";
    if (report) this.showStages();
    if (report?.hospitals) {
      this.showStrip();
      this.showRows();
    }
    this.showActions();
    showLists();
  }

  describe() {
    const { report } = this;
    if (this.problem && !this.id) {
      return this.unsure ? ["Not sure if created", "caution"] : ["Not sent", "bad"];
    }
    if (!report) return ["Checking", "busy"];
    const { failed_hospitals: failed, processed_hospitals: created, total_hospitals: all } = report;
    return {
      valid: this.busy
        ? ["Sending", "busy"]
        : report.warning
          ? [`${report.hospitals.filter((h) => h.warning).length} of ${all} look like duplicates`, "caution"]
          : ["Ready to create", "busy"],
      rejected: ["Needs fixing", "bad"],
      queued: ["Waiting for its turn", "busy"],
      processing: [`Creating, ${created} of ${all} done`, "busy"],
      activating: ["Activating", "busy"],
      completed: [`${hospitals(all)} active`, "good"],
      partially_failed: [`${failed} of ${all} failed`, "bad"],
      failed: ["Failed", "bad"],
      activation_failed: ["Not activated", "bad"],
      cancelling: ["Cancelling", "busy"],
      cancelled: ["Cancelled", ""],
      cancel_failed: ["Not cancelled", "bad"],
    }[report.status];
  }

  hint() {
    const { report, problem, status } = this;
    if (problem) return problem.how_to_fix;
    if (!report) return "";
    const seconds = report.processing_time_seconds;
    if (this.isRunning) {
      const slow = seconds > SLOW_SECONDS && status === "processing";
      const why = " Others may be uploading too, or some creates are being retried.";
      return `${Math.floor(seconds)} seconds so far.${slow ? why : ""}`;
    }
    if (status === "valid") return "Nothing has been created yet.";
    if (status === "rejected" && !report.batch_id) {
      return "Fix this in your file, then choose it again.";
    }
    if (status === "completed") return `It took ${Math.round(seconds)} seconds.`;
    const failed = (report.hospitals ?? []).filter((hospital) => hospital.error);
    if (failed.some((hospital) => !hospital.error.can_retry)) {
      return "Download the failed rows, correct them, then send them back.";
    }
    if (failed.length) return "Nothing is wrong with these rows. Try again.";
    return report.next_step ?? "";
  }

  showStages() {
    const { status, report } = this;
    // Which stage each status is in. Those before it are done.
    const at = {
      valid: CHECK,
      rejected: CHECK,
      queued: CREATE,
      processing: CREATE,
      partially_failed: CREATE,
      failed: CREATE,
      activating: ACTIVATE,
      activation_failed: ACTIVATE,
      completed: ALL_DONE,
    }[status];
    this.part("stages").hidden ||= at === undefined;
    [...this.part("stages").children].forEach((stage, position) => {
      const here = position === at;
      const stopped = here && (FAILED.includes(status) || status === "rejected");
      const done = position < at || (here && status === "valid");
      const state = done ? "done" : stopped ? "stopped" : here ? "current" : "";
      if (stage.className !== state) stage.className = state;
    });
    const { processed_hospitals: created, total_hospitals: all } = report;
    const creating = this.part("creating");
    creating.textContent = at >= CREATE && all ? `Created ${created} of ${all}` : "Creating";
    creating.previousElementSibling.style.setProperty(
      "--done",
      status === "processing" ? `${(100 * created) / all}%` : "",
    );
  }

  // Cells are updated in place, because replacing them would restart their animations.
  showStrip() {
    const strip = this.part("strip");
    const { hospitals: rows } = this.report;
    if (strip.children.length !== rows.length) {
      strip.replaceChildren(...rows.map((row) => element("span", row.row)));
    }
    rows.forEach((row, position) => {
      const cell = strip.children[position];
      const state = row.warning ? "exists" : row.status;
      if (cell.className !== state) cell.className = state;
    });
  }

  showRows() {
    const { hospitals: rows, batch_id: saved } = this.report;
    const drawn = JSON.stringify([saved, rows]);
    if (this.drawn === drawn) return;
    this.drawn = drawn;
    const words = saved ? ROW_WORDS : { pending: "Ready", failed: "Needs fixing" };
    if (rows.some((row) => row.error || row.warning)) this.part("details").open = true;
    this.part("rows").replaceChildren(
      ...rows.map((hospital) => {
        const status = element("td");
        if (hospital.warning) {
          status.append(element("span", "Possible duplicate", "exists"));
          status.append(element("small", hospital.warning));
        } else {
          status.append(element("span", words[hospital.status], hospital.status));
        }
        if (hospital.error) {
          status.append(element("small", `${hospital.error.message} ${hospital.error.how_to_fix}`));
        }
        const row = element("tr");
        row.append(element("td", hospital.row), element("td", hospital.name || "(no name)"));
        row.append(status, element("td", hospital.hospital_id));
        return row;
      }),
    );
  }

  showActions() {
    const { report, status, id, busy } = this;
    const actions = []; // label, what it does, style
    const cancel = () => {
      // This button appears where "Create" was, so a slow second click could land on it.
      const question = `Give up on ${this.name}? Its hospitals will be removed.`;
      if (confirm(question)) this.run("DELETE", `/${id}?mode=async`);
    };
    if (!report && this.problem) {
      actions.push(["Try again", () => this.check(), "main"]);
    }
    if (status === "valid") {
      const [ending, style] = report.warning ? [" anyway", ""] : ["", "main"];
      const label = `Create ${hospitals(report.total_hospitals)}${ending}`;
      actions.push([label, () => this.create(), style]);
    }
    if (FAILED.includes(status)) {
      const resume = () => this.run("POST", `/${id}/resume?mode=async`);
      actions.push(["Try again", resume, "main"]);
    }
    if (id && report?.links.errors_csv && !this.isRunning) {
      actions.push(["Download failed rows", () => location.assign(report.links.errors_csv)]);
      actions.push(["Send corrected rows", () => this.part("corrections").click()]);
    }
    if (["queued", "processing", ...FAILED].includes(status)) {
      actions.push(["Cancel and remove hospitals", cancel]);
    }
    if (status === "cancel_failed") actions.push(["Cancel again", cancel, "main"]);
    if (!id && !busy) actions.push(["Discard", () => this.discard(), "quiet"]);

    // Rebuilding the buttons on every update would take the keyboard focus away.
    const labels = `${busy} ${actions.map(([label]) => label)}`;
    if (this.labels === labels) return;
    this.labels = labels;
    this.part("actions").replaceChildren(
      ...actions.map(([label, act, style]) => {
        const button = element("button", label, style);
        button.type = "button";
        button.disabled = busy;
        button.addEventListener("click", act);
        return button;
      }),
    );
  }
}

// The two lists

function showLists() {
  let waiting = 0;
  let current = 0;
  for (const upload of uploads) {
    const past = upload.id && !upload.isRunning;
    // A batch that has just ended stays put, so that the last change can be seen.
    if (past && upload.node.parentElement === $("now-list")) {
      upload.leaving ??= setTimeout(() => {
        upload.leaving = null;
        if (!upload.isRunning) {
          if (upload.status === "completed") upload.node.open = false;
          place(upload, $("history-list"));
        }
        showLists();
      }, STAY_AFTER_END_MS);
    } else if (!upload.leaving) {
      place(upload, past ? $("history-list") : $("now-list"));
    }
    if (upload.isReady) waiting += 1;
    if (upload.node.parentElement === $("now-list")) current += 1;
  }
  $("now").hidden = current === 0;
  $("history-empty").hidden = $("history-list").children.length > 0;
  $("create-all").hidden = waiting < FEWEST_FOR_CREATE_ALL;
  $("create-all").textContent = `Create all ${waiting} files`;
}

// Newest first.
function place(upload, list) {
  if (upload.node.parentElement === list) return;
  const next = [...list.children].find((node) => Number(node.dataset.at) < upload.at);
  list.insertBefore(upload.node, next ?? null);
}

function addFiles(files) {
  const at = Date.now();
  // Slightly different times keep the files in the order they were chosen.
  [...files].forEach((file, position) => {
    new Upload({ name: file.name, at: at - position, file }).check();
  });
}

$("files").addEventListener("change", ({ target }) => {
  addFiles(target.files);
  target.value = ""; // so that the same file can be chosen again after it has been fixed
});
$("create-all").addEventListener("click", createAll);
for (const type of ["dragover", "dragleave", "drop"]) {
  // Without this, dropping a file beside the box would make the browser open it.
  document.addEventListener(type, (event) => {
    event.preventDefault();
    $("drop").classList.toggle("over", type === "dragover");
  });
}
document.addEventListener("drop", (event) => addFiles(event.dataTransfer.files));

// All at the same time. Only a file that shares a hospital's name with an earlier one goes after it,
// so that the check can warn about it.
async function createAll() {
  // A second click would start the files that are waiting for others.
  $("create-all").disabled = true;
  const seen = new Set();
  const together = [];
  const after = [];
  for (const upload of [...uploads].filter((each) => each.isReady)) {
    const names = upload.report.hospitals.map(({ name }) =>
      name.toLowerCase().replace(/\s+/g, " "),
    );
    (names.some((name) => seen.has(name)) ? after : together).push(upload);
    names.forEach((name) => seen.add(name));
  }
  await Promise.all(together.map((upload) => upload.create()));
  for (const upload of after) await upload.create();
  $("create-all").disabled = false;
}

async function showHistory() {
  const empty = $("history-empty");
  try {
    const { batches } = await call("GET", `?limit=${HISTORY_LIMIT}`);
    const known = new Set([...uploads].map(({ id }) => id));
    for (const report of batches.filter(({ batch_id }) => !known.has(batch_id))) {
      const name = report.file_name ?? "Unnamed file";
      const upload = new Upload({ name, at: Date.parse(report.created_at), report });
      upload.show();
      if (upload.isRunning) upload.node.open = true; // which loads it, and follows it
    }
    empty.textContent = "Uploads that have finished will be listed here.";
  } catch (problem) {
    empty.textContent = `The history could not be loaded. ${problem.message}`;
  }
}

showHistory();
