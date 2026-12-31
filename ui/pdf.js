// Parse once on selection. Save the reviewed rows with the project, never the file.
const MAX_PDF_MB = 30;

function setupPdfInputs() {
  const pickSchool = document.querySelector("#pick-school");
  const pickOpponents = document.querySelector("#pick-opponents");
  const schoolInput = document.querySelector("#school-pdf");
  const opponentsInputFiles = document.querySelector("#opponent-pdfs");
  const schoolStatus = document.querySelector("#school-status");
  const opponentStatus = document.querySelector("#opponent-status");
  let schoolPdf = null;
  let opponentPdfs = [];

  pickSchool.addEventListener("click", () => schoolInput.click());
  pickOpponents.addEventListener("click", () => opponentsInputFiles.click());
  schoolInput.addEventListener("change", () => readFiles(schoolInput, true));
  opponentsInputFiles.addEventListener("change", () => readFiles(opponentsInputFiles, false));
  genderInput.addEventListener("change", refresh);
  seasonTypeInput.addEventListener("change", refresh);

  function setBusy(busy) {
    for (const button of [pickSchool, pickOpponents, runButton, saveButton, loadButton]) {
      button.disabled = busy;
    }
  }

  function status(element, message = "", invalid = false) {
    element.textContent = message;
    element.classList.toggle("invalid", invalid);
  }

  async function readFiles(input, home) {
    const target = home ? schoolStatus : opponentStatus;
    const files = Array.from(input.files);
    input.value = "";
    if (!files.length) return;
    setBusy(true);
    const failures = [];
    try {
      for (const file of files) {
        status(target, `Reading ${file.name}...`);
        try {
          if (file.size > MAX_PDF_MB * 1024 * 1024) throw new Error(`PDFs must be ${MAX_PDF_MB} MB or smaller.`);
          const response = await fetch("/api/records-pdf", {
            method: "POST", headers: {"Content-Type": "application/pdf"}, body: file
          });
          const team = await response.json();
          if (!response.ok) throw new Error(team.errors?.[0] || "Cannot read this PDF.");
          if (opponentPdfs.some(other => other.teamId === team.teamId) ||
              (!home && schoolPdf?.teamId === team.teamId)) {
            throw new Error(`${team.name} is already included.`);
          }
          if (home) schoolPdf = team;
          else opponentPdfs.push(team);
        } catch (error) {
          failures.push(`${file.name}: ${error.message}`);
        }
      }
    } finally {
      setBusy(false);
      refresh();
      status(target, failures.join(" "), failures.length > 0);
    }
  }

  function selectedDivisions() {
    return genderInput.value === "both" ? ["mens", "womens"] : [genderInput.value];
  }

  function plural(count, noun) {
    return `${count} ${noun}${count === 1 ? "" : "s"}`;
  }

  function skippedMessage(division) {
    const parts = [];
    if (division?.hidden) {
      parts.push(`Athletic.net hid ${plural(division.hidden, "result")}. Sign in to an account that can see them, then save the page again.`);
    }
    if (division?.unread) parts.push(`${plural(division.unread, "result")} could not be read and ${division.unread === 1 ? "was" : "were"} left out.`);
    return parts.join(" ");
  }

  // The server applies a full name to one shortened name by itself. Ask only when it is unclear.
  function unclearRestriction(name, names) {
    const entered = athleteLimitKey(name);
    if (!entered || names.some(other => athleteLimitKey(other) === entered)) return "";
    const sameName = names.filter(other => {
      const label = other.match(/^([^\u2026]*) \(grade [^)]*\)$/);
      return label && athleteLimitKey(label[1]) === entered;
    });
    if (sameName.length > 1) return `More than one athlete is named ${name}. Enter ${sameName.map(other => `"${other}"`).join(" or ")}.`;
    const shortened = names.filter(other =>
      other.includes("\u2026") && entered.startsWith(athleteLimitKey(other.split("\u2026")[0]))
    );
    const certain = shortened.length === 1 && athleteLimitKey(shortened[0]).includes(" ");
    if (!shortened.length || certain) return "";
    return `Review the shortened name "${shortened[0]}" before applying restrictions for ${name}.`;
  }

  function teamView(team, home) {
    const view = document.createElement("div");
    view.className = "pdf-team";
    const title = document.createElement("div");
    title.className = "file-heading";
    const name = document.createElement("strong");
    name.textContent = team.name;
    const remove = document.createElement("button");
    remove.type = "button";
    remove.className = "pdf-remove";
    remove.title = `Remove ${team.name} PDF`;
    remove.setAttribute("aria-label", remove.title);
    remove.textContent = "\u00d7";
    remove.addEventListener("click", () => {
      if (home) schoolPdf = null;
      else opponentPdfs = opponentPdfs.filter(item => item !== team);
      status(home ? schoolStatus : opponentStatus);
      refresh();
    });
    title.append(name, remove);
    view.append(title);
    const info = document.createElement("p");
    info.textContent = `${team.year} ${team.season} \u00b7 PDF`;
    view.append(info);
    for (const key of selectedDivisions()) {
      const division = team.divisions[key];
      const counts = division?.counts;
      const label = key === "mens" ? "Mens" : "Womens";
      const totals = document.createElement("p");
      totals.textContent = counts
        ? `${label}: ${plural(counts.marks, "mark")}, ${plural(counts.relays, "relay")}, ${plural(counts.splits, "split")}`
        : `No ${label} records in this PDF.`;
      view.append(totals);
      const skipped = skippedMessage(division);
      if (skipped) {
        const note = document.createElement("p");
        note.className = "pdf-skipped";
        note.textContent = skipped;
        view.append(note);
      }
      if (!counts) continue;
      const names = division.athletes;
      division.shortNames ??= Object.fromEntries(
        Object.entries(names).filter(([, text]) => text.includes("\u2026"))
      );
      const shortened = Object.entries(division.shortNames);
      if (!shortened.length) continue;
      const details = document.createElement("details");
      const summary = document.createElement("summary");
      summary.textContent = `Review ${plural(shortened.length, "shortened name")}`;
      const list = document.createElement("div");
      list.className = "name-review";
      for (const [id, printed] of shortened.sort((a, b) => a[1].localeCompare(b[1]))) {
        const row = document.createElement("label");
        row.textContent = printed;
        const input = document.createElement("input");
        input.type = "text";
        input.placeholder = "Full name";
        input.maxLength = 100;
        input.value = names[id] === printed ? "" : names[id];
        input.addEventListener("input", () => { names[id] = input.value.trim() || printed; });
        row.append(input);
        list.append(row);
      }
      details.append(summary, list);
      view.append(details);
    }
    return view;
  }

  function refresh() {
    schoolUrlInput.hidden = Boolean(schoolPdf);
    schoolUrlInput.disabled = Boolean(schoolPdf);
    pickSchool.textContent = schoolPdf ? "Replace PDF" : "Upload PDF";
    document.querySelector("#school-files").replaceChildren(...(schoolPdf ? [teamView(schoolPdf, true)] : []));
    document.querySelector("#opponent-files").replaceChildren(...opponentPdfs.map(team => teamView(team, false)));
  }

  function validate(payload) {
    status(schoolStatus);
    status(opponentStatus);
    const urls = [payload.schoolUrl, ...payload.opponentUrls];
    for (const team of [schoolPdf, ...opponentPdfs].filter(Boolean)) {
      const home = team === schoolPdf;
      const target = home ? schoolStatus : opponentStatus;
      const fail = message => {
        status(target, `${team.name}: ${message}`, true);
        target.scrollIntoView({block: "nearest"});
        return false;
      };
      if (urls.some(url => url.includes(`/team/${team.teamId}/`))) {
        return fail("Use either the URL or the PDF for this school.");
      }
      if (team.season !== payload.seasonType) return fail(`This is an ${team.season} PDF. Check the season.`);
      const restrictions = [...payload.injuredAthletes];
      if (home) restrictions.push(...payload.athleteEventLimits.map(row => row.athlete));
      const missing = selectedDivisions().filter(key => !team.divisions[key]?.counts);
      // An opponent without one division can still compete in the other.
      if (missing.length && (home || missing.length === selectedDivisions().length)) {
        return fail(`No ${missing[0]} records in the PDF. Check the division.`);
      }
      for (const key of selectedDivisions()) {
        const division = team.divisions[key];
        if (!division?.counts) continue;
        const names = Object.values(division.athletes);
        const normalized = new Set(names.map(athleteLimitKey));
        if (normalized.has("") || normalized.size !== names.length) return fail("Each athlete needs a unique name.");
        for (const name of restrictions) {
          const unclear = unclearRestriction(name, names);
          if (unclear) return fail(unclear);
        }
      }
    }
    return true;
  }

  return {
    state: () => ({schoolPdf, opponentPdfs}),
    setBusy, validate,
    restore(state) {
      schoolPdf = state.schoolPdf || null;
      opponentPdfs = state.opponentPdfs || [];
      // Projects saved by build v32 kept uploads in a different format.
      const again = "Upload the PDF again before generating a new lineup from this project.";
      status(schoolStatus, state.schoolFile && !schoolPdf ? again : "");
      status(opponentStatus, state.opponentFiles?.length && !opponentPdfs.length ? again : "");
      refresh();
    }
  };
}
