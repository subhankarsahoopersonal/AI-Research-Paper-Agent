(() => {
  "use strict";

  const $ = (sel, root = document) => root.querySelector(sel);
  const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));
  const intFmt = new Intl.NumberFormat();
  const pctFmt = new Intl.NumberFormat(undefined, {
    minimumFractionDigits: 1,
    maximumFractionDigits: 1,
  });

  // ---------- Safe DOM helpers ----------
  function el(tag, attrs = {}, children = []) {
    const node = document.createElement(tag);
    for (const [k, v] of Object.entries(attrs)) {
      if (v === null || v === undefined || v === false) continue;
      if (k === "class") node.className = v;
      else if (k === "text") node.textContent = v;
      else if (k === "href") {
        const safe = safeUrl(v);
        if (safe) node.setAttribute("href", safe);
      } else if (k.startsWith("on") && typeof v === "function") {
        node.addEventListener(k.slice(2), v);
      } else {
        node.setAttribute(k, v === true ? "" : String(v));
      }
    }
    const list = Array.isArray(children) ? children : [children];
    for (const child of list) {
      if (child === null || child === undefined || child === false) continue;
      node.appendChild(typeof child === "string" ? document.createTextNode(child) : child);
    }
    return node;
  }

  function safeUrl(raw) {
    if (!raw || typeof raw !== "string") return "";
    const trimmed = raw.trim();
    if (/^https?:\/\//i.test(trimmed)) return trimmed;
    return "";
  }

  function shortDoiLabel(raw) {
    if (!raw) return "Source";
    const s = String(raw).trim();
    const arxivMatch = s.match(/arxiv(?:\.org\/(?:abs|pdf)\/|[./:])(\d{4}\.\d{4,5}(?:v\d+)?)/i);
    if (arxivMatch) return `arXiv:${arxivMatch[1]}`;
    const doiMatch = s.match(/doi\.org\/(.+)/i);
    if (doiMatch) return doiMatch[1].length > 34 ? `${doiMatch[1].slice(0, 31)}…` : doiMatch[1];
    return s.length > 34 ? `${s.slice(0, 31)}…` : s;
  }

  function showToast(message) {
    const toast = $("#toast");
    toast.textContent = message;
    toast.hidden = false;
    requestAnimationFrame(() => toast.classList.add("is-visible"));
    clearTimeout(showToast._timer);
    clearTimeout(showToast._hideTimer);
    showToast._timer = setTimeout(() => {
      toast.classList.remove("is-visible");
      showToast._hideTimer = setTimeout(() => {
        toast.hidden = true;
      }, 260);
    }, 2400);
  }

  async function copyText(text, okMsg, triggerBtn = null) {
    try {
      await navigator.clipboard.writeText(text);
      showToast(okMsg);
      if (triggerBtn) {
        const original = triggerBtn.dataset.origLabel || triggerBtn.textContent;
        triggerBtn.dataset.origLabel = original;
        triggerBtn.dataset.copied = "true";
        triggerBtn.textContent = "Copied";
        clearTimeout(triggerBtn._copyTimer);
        triggerBtn._copyTimer = setTimeout(() => {
          delete triggerBtn.dataset.copied;
          triggerBtn.textContent = original;
        }, 1600);
      }
    } catch {
      showToast("Copy failed — select text manually.");
    }
  }

  let tocObserver = null;
  function observeToc(tocId, sectionIds) {
    if (tocObserver) tocObserver.disconnect();
    const links = $$(`#${tocId} a`);
    if (!links.length) return;
    const setActive = (id) => {
      links.forEach((a) => a.classList.toggle("is-current", a.getAttribute("href") === `#${id}`));
    };
    setActive(sectionIds[0]);
    if (typeof IntersectionObserver !== "function") return;
    tocObserver = new IntersectionObserver(
      (entries) => {
        const visible = entries
          .filter((en) => en.isIntersecting)
          .sort((a, b) => a.boundingClientRect.top - b.boundingClientRect.top);
        if (visible[0]?.target?.id) setActive(visible[0].target.id);
      },
      { rootMargin: "-90px 0px -65% 0px", threshold: 0 }
    );
    sectionIds.forEach((id) => {
      const node = document.getElementById(id);
      if (node) tocObserver.observe(node);
    });
  }

  function startStageStepper(listId, stageTextId, messages, intervalMs = 2800) {
    const items = $$(`#${listId} li`);
    const textEl = $(`#${stageTextId}`);
    let idx = 0;
    const render = () => {
      items.forEach((li, i) => {
        li.classList.toggle("is-done", i < idx);
        li.classList.toggle("is-active", i === idx);
      });
      if (textEl && messages[idx]) textEl.textContent = messages[idx];
    };
    render();
    const timer = setInterval(() => {
      if (idx < items.length - 1) {
        idx += 1;
        render();
      }
    }, intervalMs);
    return () => clearInterval(timer);
  }

  // ---------- Theme Toggle ----------
  const themeToggle = $("#theme-toggle");
  const themeMeta = $('meta[name="theme-color"]');

  function applyTheme(theme, persist = false) {
    const isDark = theme === "dark";
    if (isDark) {
      document.documentElement.setAttribute("data-theme", "dark");
    } else {
      document.documentElement.removeAttribute("data-theme");
    }
    if (themeMeta) {
      themeMeta.setAttribute("content", isDark ? "#0F172A" : "#F8FAFC");
    }
    if (themeToggle) {
      themeToggle.setAttribute("aria-pressed", String(isDark));
      themeToggle.setAttribute("aria-label", isDark ? "Switch to light mode" : "Switch to dark mode");
    }
    if (persist) {
      try {
        localStorage.setItem("folio-theme", theme);
      } catch {
        // Ignore storage errors in restricted contexts
      }
    }
  }

  if (themeToggle) {
    const initialDark = document.documentElement.getAttribute("data-theme") === "dark";
    applyTheme(initialDark ? "dark" : "light", false);
    themeToggle.addEventListener("click", () => {
      const next = document.documentElement.getAttribute("data-theme") === "dark" ? "light" : "dark";
      applyTheme(next, true);
    });
  }

  // ---------- Health check ----------
  async function checkHealth() {
    const pill = $("#health-status");
    const label = $("#health-label");
    try {
      const resp = await fetch("/health");
      if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
      pill.dataset.state = "ok";
      label.textContent = "API ready";
    } catch {
      pill.dataset.state = "error";
      label.textContent = "API unreachable";
    }
  }

  // ---------- Mode Tabs ----------
  const tabGaps = $("#tab-gaps");
  const tabPlag = $("#tab-plagiarism");
  const tabAgent = $("#tab-agent");
  const panelGaps = $("#panel-gaps");
  const panelPlag = $("#panel-plagiarism");
  const panelAgent = $("#panel-agent");

  const modeMap = {
    gaps: { tab: tabGaps, panel: panelGaps, hash: "#gaps" },
    plagiarism: { tab: tabPlag, panel: panelPlag, hash: "#originality" },
    agent: { tab: tabAgent, panel: panelAgent, hash: "#agent" },
  };
  const modeOrder = ["gaps", "plagiarism", "agent"];
  const tabs = [tabGaps, tabPlag, tabAgent];
  const tabIndicator = $(".tab-indicator");

  function positionTabIndicator(activeTab) {
    if (!tabIndicator || !activeTab) return;
    const w = activeTab.offsetWidth;
    const x = activeTab.offsetLeft;
    tabIndicator.style.width = `${w}px`;
    tabIndicator.style.transform = `translateX(${x}px)`;
  }

  function triggerPanelEnter(panel) {
    panel.classList.remove("is-entering");
    void panel.offsetWidth; // restart CSS entrance on deliberate tab switch
    panel.classList.add("is-entering");
  }

  function getActiveTabElement() {
    return tabs.find((t) => t.getAttribute("aria-selected") === "true") || tabGaps;
  }

  function switchTab(mode, focusTab = false, animate = true) {
    const chosenMode = modeMap[mode] ? mode : "gaps";
    const activeEntry = modeMap[chosenMode];
    for (const key of modeOrder) {
      const entry = modeMap[key];
      const isSelected = key === chosenMode;
      entry.tab.setAttribute("aria-selected", String(isSelected));
      entry.tab.tabIndex = isSelected ? 0 : -1;
      entry.panel.hidden = !isSelected;
    }
    positionTabIndicator(activeEntry.tab);
    if (animate) triggerPanelEnter(activeEntry.panel);
    if (window.location.hash !== activeEntry.hash) {
      history.replaceState(null, "", activeEntry.hash);
    }
    if (focusTab) {
      activeEntry.tab.focus();
    }
  }

  window.addEventListener("resize", () => {
    positionTabIndicator(getActiveTabElement());
  });

  tabGaps.addEventListener("click", () => switchTab("gaps"));
  tabPlag.addEventListener("click", () => switchTab("plagiarism"));
  tabAgent.addEventListener("click", () => switchTab("agent"));

  tabs.forEach((tab, idx) => {
    tab.addEventListener("keydown", (e) => {
      let nextIdx = null;
      if (e.key === "ArrowRight") nextIdx = (idx + 1) % tabs.length;
      else if (e.key === "ArrowLeft") nextIdx = (idx - 1 + tabs.length) % tabs.length;
      else if (e.key === "Home") nextIdx = 0;
      else if (e.key === "End") nextIdx = tabs.length - 1;
      if (nextIdx !== null) {
        e.preventDefault();
        switchTab(modeOrder[nextIdx], true);
      }
    });
  });

  window.addEventListener("hashchange", () => {
    const hash = window.location.hash;
    if (hash === "#agent") {
      switchTab("agent", false, false);
    } else if (hash === "#originality" || hash.startsWith("#plag-")) {
      switchTab("plagiarism", false, false);
    } else if (hash === "#gaps" || hash.startsWith("#gaps-")) {
      switchTab("gaps", false, false);
    }
  });

  const initialHash = window.location.hash;
  const startMode =
    initialHash === "#agent"
      ? "agent"
      : initialHash === "#originality" || initialHash.startsWith("#plag-")
      ? "plagiarism"
      : "gaps";
  switchTab(startMode, false, false);
  requestAnimationFrame(() => {
    positionTabIndicator(getActiveTabElement());
  });
  if (document.fonts?.ready) {
    document.fonts.ready.then(() => {
      positionTabIndicator(getActiveTabElement());
    });
  }

  // ---------- View State Helpers ----------
  const HISTORY_KEYS = { gaps: "folio-history-gaps", plag: "folio-history-plag" };
  const MAX_HISTORY = 5;
  const activeHistoryId = { gaps: null, plag: null };

  function loadHistory(kind) {
    try {
      const raw = localStorage.getItem(HISTORY_KEYS[kind]);
      const parsed = raw ? JSON.parse(raw) : [];
      return Array.isArray(parsed) ? parsed : [];
    } catch {
      return [];
    }
  }

  function saveHistoryList(kind, list) {
    const trimmed = list.slice(0, MAX_HISTORY);
    while (trimmed.length > 0) {
      try {
        localStorage.setItem(HISTORY_KEYS[kind], JSON.stringify(trimmed));
        return trimmed;
      } catch {
        trimmed.pop();
      }
    }
    return [];
  }

  function addHistoryEntry(kind, entry) {
    const existing = loadHistory(kind).filter((item) => item.id !== entry.id);
    const updated = saveHistoryList(kind, [entry, ...existing]);
    activeHistoryId[kind] = entry.id;
    renderHistory(kind, updated);
  }

  function formatShortTime(ts) {
    try {
      return new Intl.DateTimeFormat(undefined, {
        month: "short",
        day: "numeric",
        hour: "numeric",
        minute: "2-digit",
      }).format(new Date(ts));
    } catch {
      return "";
    }
  }

  function clearDesk(prefix) {
    activeHistoryId[prefix] = null;
    $(`#${prefix}-results`).innerHTML = "";
    setDeskState(prefix, "empty");
    renderHistory(prefix);
  }

  function renderHistory(kind, listOverride = null) {
    const block = $(`#${kind}-history`);
    const listEl = $(`#${kind}-history-list`);
    if (!block || !listEl) return;

    const items = listOverride || loadHistory(kind);
    listEl.innerHTML = "";
    block.hidden = items.length === 0;

    for (const item of items) {
      const isCurrent = item.id === activeHistoryId[kind];
      const timeLabel = item.savedAt ? formatShortTime(item.savedAt) : "";
      const metaText = timeLabel ? `${item.subtitle} (${timeLabel})` : item.subtitle;

      listEl.appendChild(
        el("button", {
          type: "button",
          class: `history-item${isCurrent ? " is-active" : ""}`,
          onclick: () => {
            activeHistoryId[kind] = item.id;
            if (kind === "gaps") {
              if (item.params) {
                $("#gap-topic").value = item.params.topic || "";
                $("#gap-year").value = String(item.params.year_from ?? 2022);
                $("#gap-max").value = String(item.params.max_papers ?? 15);
                if (Array.isArray(item.params.publishers)) {
                  const set = new Set(item.params.publishers);
                  $$(".pub-chip").forEach((chip) => {
                    chip.setAttribute("aria-pressed", String(set.has(chip.dataset.pub)));
                  });
                }
              }
              renderGapResults(item.data);
            } else {
              renderPlagResults(item.data, item.filename);
            }
            renderHistory(kind);
          },
        }, [
          el("span", { class: "history-title", text: item.title }),
          el("span", { class: "history-meta", text: metaText }),
        ])
      );
    }
  }

  function bindDestructiveConfirm(btn, confirmLabel, onConfirm) {
    if (!btn) return;
    btn.addEventListener("click", () => {
      if (btn.dataset.confirm === "true") {
        clearTimeout(btn._confirmTimer);
        delete btn.dataset.confirm;
        btn.textContent = btn.dataset.origLabel || btn.textContent;
        onConfirm();
        return;
      }
      btn.dataset.origLabel = btn.dataset.origLabel || btn.textContent;
      btn.dataset.confirm = "true";
      btn.textContent = confirmLabel;
      clearTimeout(btn._confirmTimer);
      btn._confirmTimer = setTimeout(() => {
        delete btn.dataset.confirm;
        btn.textContent = btn.dataset.origLabel;
      }, 3500);
    });
  }

  bindDestructiveConfirm($("#gaps-history-clear"), "Confirm clear", () => {
    try {
      localStorage.removeItem(HISTORY_KEYS.gaps);
    } catch {}
    activeHistoryId.gaps = null;
    renderHistory("gaps", []);
    showToast("Cleared recent gap searches");
  });

  bindDestructiveConfirm($("#plag-history-clear"), "Confirm clear", () => {
    try {
      localStorage.removeItem(HISTORY_KEYS.plag);
    } catch {}
    activeHistoryId.plag = null;
    renderHistory("plag", []);
    showToast("Cleared recent originality reports");
  });

  function setDeskState(prefix, state) {
    const panel = prefix === "gaps" ? panelGaps : panelPlag;
    panel.classList.toggle("has-results", state === "results");
    $(`#${prefix}-empty`).hidden = state !== "empty";
    $(`#${prefix}-loading`).hidden = state !== "loading";
    $(`#${prefix}-error`).hidden = state !== "error";
    $(`#${prefix}-results`).hidden = state !== "results";
    $(`#${prefix}-toc`).hidden = state !== "results";
  }

  function showError(prefix, title, detail) {
    $(`#${prefix}-error-title`).textContent = title;
    $(`#${prefix}-error-detail`).textContent = detail;
    setDeskState(prefix, "error");
  }

  async function extractErrorDetail(resp) {
    try {
      const data = await resp.json();
      if (typeof data.detail === "string") return data.detail;
      if (Array.isArray(data.detail)) {
        return data.detail.map((d) => `${(d.loc || []).slice(-1)[0] || "field"}: ${d.msg}`).join("; ");
      }
      return JSON.stringify(data);
    } catch {
      return `Request failed with status ${resp.status}.`;
    }
  }

  // ==================== RESEARCH GAPS WORKFLOW ====================
  $$(".pub-chip").forEach((chip) => {
    chip.addEventListener("click", () => {
      const pressed = chip.getAttribute("aria-pressed") === "true";
      chip.setAttribute("aria-pressed", String(!pressed));
    });
  });

  function getSelectedPublishers() {
    return $$(".pub-chip")
      .filter((chip) => chip.getAttribute("aria-pressed") === "true")
      .map((chip) => chip.dataset.pub)
      .filter(Boolean);
  }

  $$(".sample-chip").forEach((btn) => {
    btn.addEventListener("click", () => {
      const topicEl = $("#gap-topic");
      topicEl.value = btn.dataset.topic || "";
      clearInlineError("gap-topic-error");
      topicEl.classList.remove("is-populated");
      void topicEl.offsetWidth;
      topicEl.classList.add("is-populated");
      topicEl.focus();
    });
  });

  function formatGapMarkdown(data) {
    const lines = [`# Research Gaps: ${data.topic}`, ""];
    lines.push(`Papers analyzed: ${data.papers_analyzed}`);
    if (data.queries_used?.length) {
      lines.push(`Queries used: ${data.queries_used.join("; ")}`);
    }
    lines.push("", "## Identified research gaps", "");
    const gaps = data.report?.research_gaps || [];
    gaps.forEach((g, i) => {
      lines.push(`### ${i + 1}. ${g.gap_title} (${g.gap_type || "Gap"})`);
      lines.push(g.why_it_matters || "");
      if (g.proposed_research_question) {
        lines.push(`- **Proposed research question:** ${g.proposed_research_question}`);
      }
      if (g.evidence_dois?.length) {
        lines.push(`- **Evidence:** ${g.evidence_dois.join(", ")}`);
      }
      lines.push("");
    });
    const sources = data.sources || [];
    if (sources.length) {
      lines.push("## Verified sources", "");
      sources.forEach((s, i) => {
        lines.push(`${i + 1}. ${s.title} (${s.year || "n.d."}) — ${s.doi || s.pdf_url || ""}`);
      });
    }
    return lines.join("\n");
  }

  function formatPlagMarkdown(data, filename) {
    const lines = [`# Originality Report: ${filename || "Manuscript"}`, ""];
    lines.push(`Flagged overlap: ${pctFmt.format(data.flagged_percentage ?? 0)}%`);
    lines.push(`Passages analyzed: ${data.draft_chunks_analyzed ?? 0}`);
    lines.push(`Reference papers checked: ${data.reference_papers_checked ?? 0}`);
    if (data.queries_used?.length) {
      lines.push(`Queries used: ${data.queries_used.join("; ")}`);
    }
    const matches = data.matches || [];
    lines.push("", "## Flagged passages", "");
    if (!matches.length) {
      lines.push("No verbatim or paraphrased copying was flagged.");
    } else {
      matches.forEach((m) => {
        const label = m.match_type === "exact_or_patchwork" ? "Exact or patchwork" : "Paraphrase";
        const sim = typeof m.similarity === "number" ? `${Math.round(m.similarity * 100)}%` : "";
        lines.push(`### Passage ${(m.chunk_index ?? 0) + 1} — ${label} (${sim})`);
        lines.push(`- **Draft:** ${m.draft_excerpt || ""}`);
        lines.push(`- **Matched source:** ${m.matched_source || "Unknown"} (${m.matched_doi || ""})`);
        lines.push(`- **Source excerpt:** ${m.matched_excerpt || ""}`);
        if (m.reason) lines.push(`- **Reviewer note:** ${m.reason}`);
        lines.push("");
      });
    }
    const related = data.related_citations || [];
    if (related.length) {
      lines.push("## Related citations to consider", "");
      related.forEach((r) => {
        lines.push(`- **Passage ${(r.chunk_index ?? 0) + 1}** — ${r.matched_source || "Unknown"} (${r.matched_doi || ""}): ${r.reason || ""}`);
      });
    }
    return lines.join("\n");
  }

  function makePrintColophon(kindLabel) {
    const dateStr = new Intl.DateTimeFormat(undefined, {
      dateStyle: "medium",
      timeStyle: "short",
    }).format(new Date());
    return el("div", {
      class: "print-colophon",
      text: `Folio · ${kindLabel} · Generated ${dateStr}`,
    });
  }

  function renderGapResults(data) {
    const container = $("#gaps-results");
    container.innerHTML = "";

    if (data.error) {
      showError("gaps", "No matching papers found", data.error);
      return;
    }

    const report = data.report || {};
    const gaps = Array.isArray(report.research_gaps) ? report.research_gaps : [];
    const matrix = Array.isArray(report.comparison_matrix) ? report.comparison_matrix : [];
    const sources = Array.isArray(data.sources) ? data.sources : [];

    container.appendChild(makePrintColophon("Research Gap Literature Review"));

    // Header summary
    const header = el("article", { id: "gaps-summary", class: "report-header" }, [
      el("div", { class: "report-header-top" }, [
        el("h2", { class: "report-title", text: data.topic }),
        el("div", { class: "report-actions" }, [
          el("button", {
            type: "button",
            class: "btn-secondary",
            text: "Print / Save PDF",
            onclick: () => window.print(),
          }),
          el("button", {
            type: "button",
            class: "btn-secondary",
            text: "Copy markdown",
            onclick: (e) => copyText(formatGapMarkdown(data), "Copied markdown report", e.currentTarget),
          }),
          el("button", {
            type: "button",
            class: "btn-secondary",
            text: "Copy JSON",
            onclick: (e) => copyText(JSON.stringify(data, null, 2), "Copied JSON response", e.currentTarget),
          }),
          el("button", {
            type: "button",
            class: "btn-secondary",
            text: "Clear",
            onclick: () => clearDesk("gaps"),
          }),
        ]),
      ]),
      el("div", { class: "summary-stats" }, [
        el("div", { class: "stat-item" }, [
          el("span", { class: "stat-value is-teal", text: intFmt.format(gaps.length) }),
          el("span", { class: "stat-label", text: gaps.length === 1 ? "research gap" : "research gaps" }),
        ]),
        el("div", { class: "stat-item" }, [
          el("span", { class: "stat-value", text: intFmt.format(data.papers_analyzed ?? sources.length) }),
          el("span", { class: "stat-label", text: "papers analyzed" }),
        ]),
        el("div", { class: "stat-item" }, [
          el("span", { class: "stat-value", text: intFmt.format(matrix.length) }),
          el("span", { class: "stat-label", text: "compared studies" }),
        ]),
        el("div", { class: "stat-item" }, [
          el("span", { class: "stat-value", text: intFmt.format(data.dropped_hallucinated_citations ?? 0) }),
          el("span", { class: "stat-label", text: "unverified DOIs removed" }),
        ]),
      ]),
      data.queries_used?.length
        ? el("div", { class: "query-row" }, [
            el("span", { class: "query-caption", text: "Search queries:" }),
            ...data.queries_used.map((q) => el("span", { class: "query-chip", text: q })),
          ])
        : null,
    ]);
    container.appendChild(header);

    // Research gaps section
    const gapSection = el("section", { id: "gaps-findings", class: "section-block" }, [
      el("div", { class: "section-heading" }, [
        el("h2", { text: "Identified research gaps" }),
        el("span", { class: "section-count", text: `${gaps.length} grounded findings` }),
      ]),
    ]);

    if (!gaps.length) {
      gapSection.appendChild(
        el("div", { class: "all-clear-note", text: "No distinct research gaps were synthesized from the retrieved abstracts. Try broadening your topic or lowering the starting year." })
      );
    } else {
      const gapList = el("div", { class: "gap-list" });
      for (let i = 0; i < gaps.length; i += 1) {
        const g = gaps[i];
        const typeLabel = g.gap_type || "Research gap";
        const badgeClass = /contradict/i.test(typeLabel)
          ? "badge badge-amber"
          : /limit/i.test(typeLabel)
          ? "badge badge-neutral"
          : "badge badge-teal";

        const evidence = Array.isArray(g.evidence_dois) ? g.evidence_dois : [];
        gapList.appendChild(
          el("article", { class: "gap-entry", style: `--stagger:${Math.min(i, 5)}` }, [
            el("div", { class: "gap-entry-head" }, [
              el("h3", { class: "gap-title", text: g.gap_title || "Untitled gap" }),
              el("span", { class: badgeClass, text: typeLabel }),
            ]),
            g.why_it_matters ? el("p", { class: "gap-why", text: g.why_it_matters }) : null,
            g.proposed_research_question
              ? el("div", { class: "gap-rq" }, [
                  el("span", { class: "gap-rq-label", text: "Proposed research question" }),
                  el("p", { class: "gap-rq-text", text: g.proposed_research_question }),
                ])
              : null,
            evidence.length
              ? el("div", { class: "evidence-links" }, [
                  el("span", { text: "Evidence:" }),
                  ...evidence.map((doi) =>
                    safeUrl(doi)
                      ? el("a", {
                          class: "doi-pill",
                          href: doi,
                          target: "_blank",
                          rel: "noopener noreferrer",
                          text: shortDoiLabel(doi),
                        })
                      : el("span", { class: "query-chip", text: shortDoiLabel(doi) })
                  ),
                ])
              : null,
          ])
        );
      }
      gapSection.appendChild(gapList);
    }
    container.appendChild(gapSection);

    // Comparison matrix
    const sourceByDoi = new Map();
    for (const s of sources) {
      if (s.doi) sourceByDoi.set(s.doi.trim().toLowerCase(), s);
    }

    if (matrix.length) {
      const tbody = el("tbody");
      for (const row of matrix) {
        const titleCell = el("td");
        if (safeUrl(row.doi)) {
          titleCell.appendChild(
            el("a", {
              class: "matrix-paper-link",
              href: row.doi,
              target: "_blank",
              rel: "noopener noreferrer",
              text: row.title || shortDoiLabel(row.doi),
            })
          );
        } else {
          titleCell.appendChild(el("span", { text: row.title || "Untitled paper" }));
        }
        const srcInfo = row.doi ? sourceByDoi.get(row.doi.trim().toLowerCase()) : null;
        const pubLabel = srcInfo?.publisher;
        const venueLabel = srcInfo?.venue;
        if (row.year || pubLabel || venueLabel) {
          titleCell.appendChild(
            el("div", { class: "matrix-year" }, [
              row.year ? el("span", { text: String(row.year) }) : null,
              pubLabel ? el("span", { class: "pub-badge", text: pubLabel }) : null,
              venueLabel ? el("span", { class: "venue-text", text: venueLabel }) : null,
            ])
          );
        }

        tbody.appendChild(
          el("tr", {}, [
            titleCell,
            el("td", { text: row.methodology || "—" }),
            el("td", { text: row.datasets_or_domain || "—" }),
            el("td", { text: row.key_limitation || "—" }),
          ])
        );
      }

      container.appendChild(
        el("section", { id: "gaps-matrix", class: "section-block" }, [
          el("div", { class: "section-heading" }, [
            el("h2", { text: "Paper comparison" }),
            el("span", { class: "section-count", text: `${matrix.length} studies` }),
          ]),
          el("div", { class: "table-wrap" }, [
            el("table", { class: "matrix-table" }, [
              el("thead", {}, [
                el("tr", {}, [
                  el("th", { text: "Paper" }),
                  el("th", { text: "Methodology" }),
                  el("th", { text: "Datasets or domain" }),
                  el("th", { text: "Key limitation" }),
                ]),
              ]),
              tbody,
            ]),
          ]),
        ])
      );
    }

    // Verified sources
    if (sources.length) {
      const list = el("ol", { class: "sources-list" });
      sources.forEach((s, idx) => {
        const links = [];
        if (safeUrl(s.doi)) {
          links.push(
            el("a", {
              href: s.doi,
              target: "_blank",
              rel: "noopener noreferrer",
              text: shortDoiLabel(s.doi),
            })
          );
        }
        if (safeUrl(s.pdf_url) && s.pdf_url !== s.doi) {
          links.push(
            el("a", {
              href: s.pdf_url,
              target: "_blank",
              rel: "noopener noreferrer",
              text: "Open PDF",
            })
          );
        }

        const metaParts = [];
        if (s.publisher) {
          metaParts.push(el("span", { class: "pub-badge", text: s.publisher }));
        }
        if (s.venue) {
          metaParts.push(el("span", { class: "venue-text", text: s.venue }));
        }
        links.forEach((lnk) => metaParts.push(lnk));

        list.appendChild(
          el("li", { class: "source-item" }, [
            el("span", { class: "source-num", text: `${idx + 1}.` }),
            el("div", {}, [
              el("div", { class: "source-title", text: s.title || "Untitled" }),
              metaParts.length ? el("div", { class: "source-meta" }, metaParts) : null,
            ]),
            el("span", { class: "source-year", text: s.year ? String(s.year) : "n.d." }),
          ])
        );
      });

      container.appendChild(
        el("section", { id: "gaps-sources", class: "section-block" }, [
          el("div", { class: "section-heading" }, [
            el("h2", { text: "Verified sources" }),
            el("span", { class: "section-count", text: `${sources.length} retrieved papers` }),
          ]),
          list,
        ])
      );
    }

    setDeskState("gaps", "results");
    const gapSectionIds = ["gaps-summary", "gaps-findings"];
    if (matrix.length) gapSectionIds.push("gaps-matrix");
    if (sources.length) gapSectionIds.push("gaps-sources");
    observeToc("gaps-toc", gapSectionIds);
  }

  function clearInlineError(id) {
    const node = $(`#${id}`);
    if (node) {
      node.textContent = "";
      node.hidden = true;
    }
  }

  function setInlineError(id, message) {
    const node = $(`#${id}`);
    if (node) {
      node.textContent = message;
      node.hidden = false;
    }
  }

  $("#gap-topic").addEventListener("input", () => clearInlineError("gap-topic-error"));
  $("#gap-year").addEventListener("input", () => clearInlineError("gap-params-error"));
  $("#gap-max").addEventListener("input", () => clearInlineError("gap-params-error"));

  async function runGapsSubmit(e) {
    if (e) e.preventDefault();
    clearInlineError("gap-topic-error");
    clearInlineError("gap-params-error");

    const topic = $("#gap-topic").value.trim();
    const yearRaw = $("#gap-year").value.trim();
    const maxRaw = $("#gap-max").value.trim();
    const yearFrom = Number(yearRaw);
    const maxPapers = Number(maxRaw);
    const publishers = getSelectedPublishers();

    let firstInvalid = null;
    if (topic.length < 5) {
      setInlineError("gap-topic-error", "Enter at least 5 characters so the planner can build focused queries.");
      firstInvalid = $("#gap-topic");
    }
    if (!yearRaw || !Number.isInteger(yearFrom) || yearFrom < 2000 || yearFrom > 2026) {
      setInlineError("gap-params-error", "Published from must be a whole year between 2000 and 2026.");
      if (!firstInvalid) firstInvalid = $("#gap-year");
    } else if (!maxRaw || !Number.isInteger(maxPapers) || maxPapers < 3 || maxPapers > 25) {
      setInlineError("gap-params-error", "Papers to analyze must be a whole number between 3 and 25.");
      if (!firstInvalid) firstInvalid = $("#gap-max");
    }
    if (firstInvalid) {
      firstInvalid.focus();
      return;
    }

    const submitBtn = $("#gaps-submit");
    submitBtn.disabled = true;
    submitBtn.textContent = "Searching…";
    setDeskState("gaps", "loading");
    const stopStepper = startStageStepper("gaps-stages", "gaps-stage", [
      "Expanding your topic into focused academic queries…",
      publishers.length
        ? `Searching OpenAlex (${publishers.map((p) => (p === "ieee" ? "IEEE" : p[0].toUpperCase() + p.slice(1))).join(", ")})…`
        : "Searching OpenAlex and arXiv for relevant studies…",
      "Ranking candidates by semantic relevance to your topic…",
      "Reading limitations from open-access PDFs…",
      "Synthesizing gaps and verifying every cited DOI…",
    ]);

    try {
      const resp = await fetch("/find-gaps", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          topic,
          year_from: yearFrom,
          max_papers: maxPapers,
          publishers,
        }),
      });
      if (!resp.ok) {
        const detail = await extractErrorDetail(resp);
        throw new Error(detail);
      }
      const data = await resp.json();
      if (!data.error) {
        const gapCount = data.report?.research_gaps?.length ?? 0;
        addHistoryEntry("gaps", {
          id: `${topic.toLowerCase()}::${yearFrom}::${maxPapers}::${publishers.join(",")}`,
          title: topic,
          subtitle: `${intFmt.format(gapCount)} ${gapCount === 1 ? "gap" : "gaps"}`,
          savedAt: Date.now(),
          params: { topic, year_from: yearFrom, max_papers: maxPapers, publishers },
          data,
        });
      }
      renderGapResults(data);
    } catch (err) {
      showError(
        "gaps",
        "Could not complete the literature search",
        `${err.message}\n\nVerify that GEMINI_API_KEY is valid in research-agent/.env and retry if a rate limit was hit.`
      );
    } finally {
      stopStepper();
      submitBtn.disabled = false;
      submitBtn.textContent = "Find research gaps";
    }
  }

  $("#gaps-form").addEventListener("submit", runGapsSubmit);
  $("#gaps-retry").addEventListener("click", () => runGapsSubmit());

  // ==================== ORIGINALITY CHECK WORKFLOW ====================
  let selectedFile = null;
  const fileInput = $("#plag-file");
  const dropzone = $("#dropzone");
  const plagRail = $("#panel-plagiarism .control-rail");
  const plagSubmit = $("#plag-submit");

  function getFileExtLabel(filename) {
    const idx = filename.lastIndexOf(".");
    if (idx === -1 || idx === filename.length - 1) return "FILE";
    return filename.slice(idx + 1).toUpperCase().slice(0, 6);
  }

  function setSelectedFile(file) {
    selectedFile = file || null;
    clearInlineError("plag-file-error");
    const pill = $("#file-selected-row");
    const badge = $("#file-selected-badge");
    if (selectedFile) {
      badge.textContent = getFileExtLabel(selectedFile.name);
      badge.hidden = false;
      $("#file-selected-name").textContent = `${selectedFile.name} (${formatBytes(selectedFile.size)})`;
      pill.hidden = false;
      plagSubmit.disabled = false;
      $("#dropzone-primary").textContent = "Replace manuscript";
    } else {
      fileInput.value = "";
      badge.textContent = "";
      badge.hidden = true;
      pill.hidden = true;
      plagSubmit.disabled = true;
      $("#dropzone-primary").textContent = "Drop a manuscript here";
    }
  }

  function formatBytes(bytes) {
    if (bytes < 1024) return `${intFmt.format(bytes)} B`;
    if (bytes < 1024 * 1024) return `${pctFmt.format(bytes / 1024)} KB`;
    return `${pctFmt.format(bytes / (1024 * 1024))} MB`;
  }

  dropzone.addEventListener("click", () => fileInput.click());
  fileInput.addEventListener("change", () => {
    if (fileInput.files?.[0]) setSelectedFile(fileInput.files[0]);
  });

  let railDragDepth = 0;
  function setRailDragState(active) {
    if (plagRail) plagRail.classList.toggle("is-rail-dragover", active);
    dropzone.classList.toggle("is-dragover", active);
    $("#dropzone-primary").textContent = active
      ? "Drop anywhere on this panel"
      : selectedFile
      ? "Replace manuscript"
      : "Drop a manuscript here";
  }

  if (plagRail) {
    plagRail.addEventListener("dragenter", (e) => {
      e.preventDefault();
      railDragDepth += 1;
      setRailDragState(true);
    });
    plagRail.addEventListener("dragover", (e) => {
      e.preventDefault();
    });
    plagRail.addEventListener("dragleave", (e) => {
      e.preventDefault();
      railDragDepth = Math.max(0, railDragDepth - 1);
      if (railDragDepth === 0) setRailDragState(false);
    });
    plagRail.addEventListener("drop", (e) => {
      e.preventDefault();
      railDragDepth = 0;
      setRailDragState(false);
      const file = e.dataTransfer?.files?.[0];
      if (file) setSelectedFile(file);
    });
  }
  $("#file-clear-btn").addEventListener("click", () => setSelectedFile(null));

  function tokenizeWithSpans(text) {
    const tokens = [];
    const re = /[\p{L}\p{N}]+/gu;
    let m;
    while ((m = re.exec(text)) !== null) {
      tokens.push({
        norm: m[0].toLowerCase(),
        start: m.index,
        end: m.index + m[0].length,
      });
    }
    return tokens;
  }

  function renderHighlightedExcerpt(text, otherText, shingleSize = 4) {
    const p = el("p", { class: "compare-excerpt" });
    if (!text) return p;
    if (!otherText) {
      p.textContent = text;
      return p;
    }

    const tokens = tokenizeWithSpans(text);
    const otherTokens = tokenizeWithSpans(otherText);
    if (tokens.length < shingleSize || otherTokens.length < shingleSize) {
      p.textContent = text;
      return p;
    }

    const otherShingles = new Set();
    for (let i = 0; i <= otherTokens.length - shingleSize; i += 1) {
      const phrase = otherTokens
        .slice(i, i + shingleSize)
        .map((t) => t.norm)
        .join(" ");
      otherShingles.add(phrase);
    }

    const matched = new Array(tokens.length).fill(false);
    for (let i = 0; i <= tokens.length - shingleSize; i += 1) {
      const phrase = tokens
        .slice(i, i + shingleSize)
        .map((t) => t.norm)
        .join(" ");
      if (otherShingles.has(phrase)) {
        for (let j = i; j < i + shingleSize; j += 1) {
          matched[j] = true;
        }
      }
    }

    const ranges = [];
    let idx = 0;
    while (idx < tokens.length) {
      if (!matched[idx]) {
        idx += 1;
        continue;
      }
      const startChar = tokens[idx].start;
      while (idx + 1 < tokens.length && matched[idx + 1]) {
        idx += 1;
      }
      const endChar = tokens[idx].end;
      ranges.push([startChar, endChar]);
      idx += 1;
    }

    if (!ranges.length) {
      p.textContent = text;
      return p;
    }

    let cursor = 0;
    for (const [start, end] of ranges) {
      if (start > cursor) {
        p.appendChild(document.createTextNode(text.slice(cursor, start)));
      }
      p.appendChild(el("mark", { class: "overlap-highlight", text: text.slice(start, end) }));
      cursor = end;
    }
    if (cursor < text.length) {
      p.appendChild(document.createTextNode(text.slice(cursor)));
    }
    return p;
  }

  function buildMatchCard(item, variant, staggerIdx = 0, options = {}) {
    const isExact = variant === "exact";
    const isPara = variant === "para";
    const typeClass = isExact ? "type-exact" : isPara ? "type-para" : "type-related";
    const badgeClass = isExact ? "badge badge-crimson" : isPara ? "badge badge-amber" : "badge badge-teal";
    const badgeText = isExact
      ? "Exact or patchwork"
      : isPara
      ? "Paraphrase"
      : "Related citation";
    const simPct = typeof item.similarity === "number" ? `${intFmt.format(Math.round(item.similarity * 100))}% match` : "";

    const draftText = item.draft_excerpt || "";
    const matchedText = item.matched_excerpt || "";
    const canFixSingle = (isExact || isPara) && options.scanId && typeof options.onFixChunk === "function";

    return el("article", { class: `match-entry ${typeClass}`, style: `--stagger:${Math.min(staggerIdx, 5)}` }, [
      el("div", { class: "match-head" }, [
        el("div", { class: "match-head-left" }, [
          el("span", { class: "match-chunk-label", text: `Passage ${(item.chunk_index ?? 0) + 1}` }),
          el("span", { class: badgeClass, text: badgeText }),
        ]),
        el("div", { class: "match-head-right" }, [
          el("span", { class: "match-score", text: simPct }),
          canFixSingle
            ? el("button", {
                type: "button",
                class: "btn-secondary btn-chunk-fix",
                text: "Fix just this chunk",
                onclick: (e) => options.onFixChunk(item.chunk_index, e.currentTarget),
              })
            : null,
        ]),
      ]),
      el("div", { class: "compare-grid" }, [
        el("div", { class: "compare-col" }, [
          el("p", { class: "compare-label", text: "Your draft" }),
          isExact
            ? renderHighlightedExcerpt(draftText, matchedText)
            : el("p", { class: "compare-excerpt", text: draftText }),
        ]),
        el("div", { class: "compare-col" }, [
          el("p", { class: "compare-label", text: "Matched source excerpt" }),
          isExact
            ? renderHighlightedExcerpt(matchedText, draftText)
            : el("p", { class: "compare-excerpt", text: matchedText }),
        ]),
      ]),
      el("div", { class: "match-footer" }, [
        item.reason ? el("p", { class: "match-reason", text: item.reason }) : null,
        el("div", { class: "match-source-line" }, [
          el("span", { text: "Source:" }),
          safeUrl(item.matched_doi)
            ? el("a", {
                href: item.matched_doi,
                target: "_blank",
                rel: "noopener noreferrer",
                text: item.matched_source || shortDoiLabel(item.matched_doi),
              })
            : el("strong", { text: item.matched_source || "Unknown source" }),
          item.matched_doi ? el("span", { text: shortDoiLabel(item.matched_doi) }) : null,
        ]),
      ]),
    ]);
  }

  // Active remediation state per scan
  let currentPlagState = {
    scanId: null,
    sourceFormat: "txt",
    intensity: "balanced",
    revisions: new Map(), // chunk_index -> { ...rev, keepOriginal: false }
  };

  function collectApprovedEdits() {
    const edits = {};
    for (const [idx, rev] of currentPlagState.revisions.entries()) {
      if (!rev.keepOriginal && typeof rev.revised_text === "string" && rev.revised_text.trim()) {
        edits[idx] = rev.revised_text.trim();
      }
    }
    return edits;
  }

  async function downloadCleanDocument(exportFormat, triggerBtn) {
    if (!currentPlagState.scanId) return;
    const origText = triggerBtn.textContent;
    triggerBtn.disabled = true;
    triggerBtn.textContent = "Preparing…";
    try {
      const resp = await fetch("/export-clean-document", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          scan_id: currentPlagState.scanId,
          edits: collectApprovedEdits(),
          export_format: exportFormat,
        }),
      });
      if (!resp.ok) throw new Error(await extractErrorDetail(resp));

      if (exportFormat === "text") {
        const payload = await resp.json();
        await copyText(payload.clean_text || "", "Copied full clean manuscript", triggerBtn);
        return;
      }

      const blob = await resp.blob();
      const disp = resp.headers.get("content-disposition") || "";
      const nameMatch = disp.match(/filename="([^"]+)"/i);
      const dlName = nameMatch ? nameMatch[1] : `manuscript_cleaned.${exportFormat}`;
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = dlName;
      document.body.appendChild(a);
      a.click();
      a.remove();
      URL.revokeObjectURL(url);
      showToast(`Downloaded ${dlName}`);
    } catch (err) {
      showToast(`Export failed: ${err.message}`);
    } finally {
      triggerBtn.disabled = false;
      if (!triggerBtn.dataset.copied) {
        triggerBtn.textContent = origText;
      }
    }
  }

  function autoSizeEditor(textarea) {
    if (!textarea) return;
    textarea.style.height = "auto";
    textarea.style.height = `${textarea.scrollHeight + 2}px`;
  }

  window.addEventListener("resize", () => {
    $$(".revised-editor").forEach(autoSizeEditor);
  });

  function renderRemediationSection(beforePct, afterPct, retriedCount) {
    const slot = $("#plag-remediation-slot");
    const tocRev = $("#plag-toc-revisions");
    if (!slot) return;
    slot.innerHTML = "";

    const revList = Array.from(currentPlagState.revisions.values()).sort(
      (a, b) => a.chunk_index - b.chunk_index
    );
    if (tocRev) tocRev.hidden = revList.length === 0;
    if (!revList.length) {
      observeToc("plag-toc", ["plag-summary", "plag-matches", "plag-related"]);
      return;
    }

    const srcFmt = currentPlagState.sourceFormat || "txt";
    const primaryFmt = srcFmt === "txt" ? "txt" : "docx";
    const primaryLabel =
      srcFmt === "pdf"
        ? "Download clean .docx"
        : srcFmt === "docx"
        ? "Download clean .docx"
        : "Download clean .txt";
    const altFmt = primaryFmt === "docx" ? "txt" : "docx";
    const altLabel = altFmt === "docx" ? "Download .docx" : "Download .txt";

    const section = el("section", { id: "plag-revisions", class: "section-block" }, [
      el("div", { class: "section-heading" }, [
        el("h2", { text: "Revised passages & clean export" }),
        el("span", { class: "section-count", text: `${revList.length} ${revList.length === 1 ? "passage" : "passages"} revised` }),
      ]),
      el("div", { class: "remediation-banner" }, [
        el("div", { class: "remediation-banner-top" }, [
          el("div", { class: "score-transition" }, [
            el("span", { class: "score-before", text: `${pctFmt.format(beforePct)}% flagged` }),
            el("span", { class: "score-arrow", text: "→", "aria-hidden": "true" }),
            el("span", { class: "score-after", text: `${pctFmt.format(afterPct)}% flagged` }),
            el("span", {
              class: "score-caption",
              text: retriedCount > 0
                ? `Verified locally (${retriedCount} auto-refined to clear residual overlap)`
                : "Verified locally via MinHash & n-gram similarity ($0 API cost)",
            }),
          ]),
          el("div", { class: "export-actions" }, [
            el("button", {
              type: "button",
              class: "btn-primary",
              text: primaryLabel,
              onclick: (e) => downloadCleanDocument(primaryFmt, e.currentTarget),
            }),
            el("button", {
              type: "button",
              class: "btn-secondary",
              text: altLabel,
              onclick: (e) => downloadCleanDocument(altFmt, e.currentTarget),
            }),
            el("button", {
              type: "button",
              class: "btn-secondary",
              text: "Copy full clean text",
              onclick: (e) => downloadCleanDocument("text", e.currentTarget),
            }),
          ]),
        ]),
        srcFmt === "pdf"
          ? el("p", {
              class: "field-hint",
              text: "PDF uploads export as a clean, editable .docx (or .txt) so rewritten paragraphs stay cleanly formatted without overflowing columns.",
            })
          : srcFmt === "docx"
          ? el("p", {
              class: "field-hint",
              text: "Export patches only the revised paragraphs in your original .docx while preserving headings, tables, margins, and dominant fonts.",
            })
          : null,
      ]),
    ]);

    const cardList = el("div", { class: "match-list" });
    const editorsToSize = [];

    for (const rev of revList) {
      const beforeSim = `${intFmt.format(Math.round((rev.before_similarity ?? 0) * 100))}%`;
      const afterSim = `${intFmt.format(Math.round((rev.after_similarity ?? 0) * 100))}%`;
      const shared4 = Array.isArray(rev.remaining_shared_4grams) ? rev.remaining_shared_4grams : [];
      const hasResidual = shared4.length > 0 || (rev.post_lexical_sim ?? 0) >= 0.32 || (rev.post_semantic_sim ?? 0) >= 0.68;

      if (typeof rev.ai_revised_text !== "string") {
        rev.ai_revised_text = rev.revised_text;
      }

      const card = el("article", {
        class: `remediation-card${hasResidual ? " is-residual" : ""}${rev.keepOriginal ? " is-kept-original" : ""}`,
      });

      const editStatus = el("span", { class: "edit-hint", text: "Click to edit" });
      const resetBtn = el("button", {
        type: "button",
        class: "icon-btn",
        text: "Reset",
        hidden: rev.revised_text === rev.ai_revised_text,
      });

      const editor = el("textarea", {
        class: "revised-editor",
        rows: "1",
        disabled: rev.keepOriginal,
        "aria-label": `Revised text for passage ${rev.chunk_index + 1}`,
      });
      editor.value = rev.revised_text;

      const syncEditStatus = () => {
        const modified = editor.value.trim() !== rev.ai_revised_text.trim();
        editStatus.textContent = modified ? "Edited" : "Click to edit";
        resetBtn.hidden = !modified;
      };
      syncEditStatus();

      editor.addEventListener("input", () => {
        rev.revised_text = editor.value;
        autoSizeEditor(editor);
        syncEditStatus();
      });

      resetBtn.addEventListener("click", () => {
        rev.revised_text = rev.ai_revised_text;
        editor.value = rev.ai_revised_text;
        autoSizeEditor(editor);
        syncEditStatus();
      });

      const keepCheckbox = el("input", {
        type: "checkbox",
        checked: rev.keepOriginal,
      });
      keepCheckbox.addEventListener("change", () => {
        rev.keepOriginal = keepCheckbox.checked;
        editor.disabled = rev.keepOriginal;
        card.classList.toggle("is-kept-original", rev.keepOriginal);
      });

      card.appendChild(
        el("div", { class: "match-head" }, [
          el("div", { class: "match-head-left" }, [
            el("span", { class: "match-chunk-label", text: `Passage ${rev.chunk_index + 1}` }),
            el("span", {
              class: `sim-drop-pill${hasResidual ? " is-residual" : ""}`,
              text: `${beforeSim} → ${afterSim}`,
            }),
            hasResidual
              ? el("span", { class: "badge badge-amber", text: "Needs quick tweak" })
              : null,
          ]),
          el("label", { class: "keep-toggle" }, [
            keepCheckbox,
            el("span", { text: "Keep original" }),
          ]),
        ])
      );

      card.appendChild(
        el("div", { class: "compare-grid" }, [
          el("div", { class: "compare-col" }, [
            el("p", { class: "compare-label", text: "Original flagged passage" }),
            el("p", { class: "compare-excerpt", text: rev.original_text || "" }),
          ]),
          el("div", { class: "compare-col" }, [
            el("div", { class: "compare-label-row" }, [
              el("p", { class: "compare-label", text: "Revised passage" }),
              el("div", { class: "edit-actions" }, [editStatus, resetBtn]),
            ]),
            editor,
          ]),
        ])
      );

      const footerNodes = [];
      if (shared4.length) {
        footerNodes.push(
          el("p", {
            class: "residual-note",
            text: `Remaining phrase overlap to reword: "${shared4.join('", "')}"`,
          })
        );
      }
      if (rev.matched_source || rev.matched_doi) {
        footerNodes.push(
          el("div", { class: "match-source-line" }, [
            el("span", { text: "De-duplicated against:" }),
            safeUrl(rev.matched_doi)
              ? el("a", {
                  href: rev.matched_doi,
                  target: "_blank",
                  rel: "noopener noreferrer",
                  text: rev.matched_source || shortDoiLabel(rev.matched_doi),
                })
              : el("strong", { text: rev.matched_source || "Source" }),
          ])
        );
      }
      if (footerNodes.length) {
        card.appendChild(el("div", { class: "match-footer" }, footerNodes));
      }

      cardList.appendChild(card);
      editorsToSize.push(editor);
    }

    section.appendChild(cardList);
    slot.appendChild(section);
    requestAnimationFrame(() => editorsToSize.forEach(autoSizeEditor));
    observeToc("plag-toc", ["plag-summary", "plag-revisions", "plag-matches", "plag-related"]);
  }

  async function triggerRemediation(chunkIndices = null, triggerBtn = null) {
    if (!currentPlagState.scanId) {
      showToast("Re-upload your manuscript to run automated fixes.");
      return;
    }

    const origLabel = triggerBtn ? triggerBtn.textContent : "";
    if (triggerBtn) {
      triggerBtn.disabled = true;
      triggerBtn.textContent = "Rewriting…";
    }
    const fixAllBtn = $("#plag-fix-all-btn");
    if (fixAllBtn && fixAllBtn !== triggerBtn) fixAllBtn.disabled = true;

    try {
      const resp = await fetch("/remediate-plagiarism", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          scan_id: currentPlagState.scanId,
          intensity: currentPlagState.intensity,
          chunk_indices: chunkIndices,
        }),
      });
      if (!resp.ok) throw new Error(await extractErrorDetail(resp));
      const res = await resp.json();

      for (const rev of res.revisions || []) {
        currentPlagState.revisions.set(rev.chunk_index, {
          ...rev,
          keepOriginal: false,
        });
      }

      renderRemediationSection(
        res.before_flagged_percentage,
        res.after_flagged_percentage,
        res.retried_count || 0
      );

      const slot = $("#plag-revisions");
      if (slot) slot.scrollIntoView({ behavior: "smooth", block: "start" });
      showToast(
        chunkIndices
          ? `Fixed passage ${chunkIndices[0] + 1}`
          : `Fixed ${res.revisions?.length || 0} flagged passages`
      );
    } catch (err) {
      showToast(`Fix failed: ${err.message}`);
    } finally {
      if (triggerBtn) {
        triggerBtn.disabled = false;
        triggerBtn.textContent = origLabel;
      }
      if (fixAllBtn) fixAllBtn.disabled = false;
    }
  }

  function renderPlagResults(data, filename) {
    const container = $("#plag-results");
    container.innerHTML = "";

    if (data.error) {
      showError("plag", "Could not analyze this manuscript", data.error);
      return;
    }

    currentPlagState = {
      scanId: data.scan_id || null,
      sourceFormat: data.source_format || getFileExtLabel(filename || "draft.txt").toLowerCase(),
      intensity: currentPlagState.intensity || "balanced",
      revisions: new Map(),
    };

    const matches = Array.isArray(data.matches) ? data.matches : [];
    const related = Array.isArray(data.related_citations) ? data.related_citations : [];
    const totalChunks = Number(data.draft_chunks_analyzed || 0);
    const exactCount = matches.filter((m) => m.match_type === "exact_or_patchwork").length;
    const paraCount = matches.filter((m) => m.match_type !== "exact_or_patchwork").length;
    const relatedCount = related.length;
    const clearCount = Math.max(0, totalChunks - exactCount - paraCount - relatedCount);
    const flaggedPct = typeof data.flagged_percentage === "number" ? data.flagged_percentage : 0;

    // Header summary
    const pctExact = totalChunks ? (exactCount / totalChunks) * 100 : 0;
    const pctPara = totalChunks ? (paraCount / totalChunks) * 100 : 0;
    const pctRelated = totalChunks ? (relatedCount / totalChunks) * 100 : 0;
    const pctClear = Math.max(0, 100 - pctExact - pctPara - pctRelated);

    container.appendChild(makePrintColophon("Manuscript Originality Report"));

    let balancedBtn = null;
    let deepBtn = null;
    const setIntensity = (mode) => {
      currentPlagState.intensity = mode;
      if (balancedBtn) balancedBtn.setAttribute("aria-pressed", String(mode === "balanced"));
      if (deepBtn) deepBtn.setAttribute("aria-pressed", String(mode === "deep"));
    };

    let remediationBar = null;
    if (flaggedPct > 0 && currentPlagState.scanId) {
      balancedBtn = el("button", {
        type: "button",
        class: "seg-btn",
        text: "Balanced academic",
        "aria-pressed": String(currentPlagState.intensity === "balanced"),
        onclick: () => setIntensity("balanced"),
      });
      deepBtn = el("button", {
        type: "button",
        class: "seg-btn",
        text: "Deep restructure",
        "aria-pressed": String(currentPlagState.intensity === "deep"),
        onclick: () => setIntensity("deep"),
      });

      remediationBar = el("div", { class: "remediation-bar" }, [
        el("div", { class: "remediation-controls" }, [
          el("span", { class: "query-caption", text: "Rewrite intensity:" }),
          el("div", { class: "segmented-control", role: "group", "aria-label": "Rewrite intensity" }, [
            balancedBtn,
            deepBtn,
          ]),
        ]),
        el("button", {
          id: "plag-fix-all-btn",
          type: "button",
          class: "btn-primary",
          text: "Fix flagged sections",
          onclick: (e) => triggerRemediation(null, e.currentTarget),
        }),
      ]);
    } else if (flaggedPct > 0 && !currentPlagState.scanId) {
      remediationBar = el("p", {
        class: "field-hint field-note",
        text: "Re-upload this file to generate automated fixes and download a clean manuscript.",
      });
    }

    container.appendChild(
      el("article", { id: "plag-summary", class: "report-header" }, [
        el("div", { class: "report-header-top" }, [
          el("h2", { class: "report-title", text: filename || "Manuscript report" }),
          el("div", { class: "report-actions" }, [
            el("button", {
              type: "button",
              class: "btn-secondary",
              text: "Print / Save PDF",
              onclick: () => window.print(),
            }),
            el("button", {
              type: "button",
              class: "btn-secondary",
              text: "Copy markdown",
              onclick: (e) => copyText(formatPlagMarkdown(data, filename), "Copied markdown report", e.currentTarget),
            }),
            el("button", {
              type: "button",
              class: "btn-secondary",
              text: "Copy JSON",
              onclick: (e) => copyText(JSON.stringify(data, null, 2), "Copied JSON response", e.currentTarget),
            }),
            el("button", {
              type: "button",
              class: "btn-secondary",
              text: "Clear",
              onclick: () => clearDesk("plag"),
            }),
          ]),
        ]),
        el("div", { class: "summary-stats" }, [
          el("div", { class: "stat-item" }, [
            el("span", {
              class: `stat-value ${flaggedPct > 0 ? "is-crimson" : "is-teal"}`,
              text: `${pctFmt.format(flaggedPct)}%`,
            }),
            el("span", { class: "stat-label", text: "flagged overlap" }),
          ]),
          el("div", { class: "stat-item" }, [
            el("span", { class: "stat-value", text: intFmt.format(totalChunks) }),
            el("span", { class: "stat-label", text: totalChunks === 1 ? "passage analyzed" : "passages analyzed" }),
          ]),
          el("div", { class: "stat-item" }, [
            el("span", { class: "stat-value", text: intFmt.format(data.reference_papers_checked ?? 0) }),
            el("span", { class: "stat-label", text: "papers checked" }),
          ]),
          el("div", { class: "stat-item" }, [
            el("span", { class: "stat-value is-teal", text: intFmt.format(relatedCount) }),
            el("span", { class: "stat-label", text: "related citations" }),
          ]),
        ]),
        totalChunks > 0
          ? el("div", { class: "proportion-bar-wrap" }, [
              el("div", {
                class: "proportion-bar",
                role: "img",
                "aria-label": `${exactCount} exact, ${paraCount} paraphrase, ${relatedCount} related citation, ${clearCount} unflagged passages`,
              }, [
                pctExact > 0 ? el("span", { class: "prop-seg prop-exact", style: `width:${pctExact}%` }) : null,
                pctPara > 0 ? el("span", { class: "prop-seg prop-para", style: `width:${pctPara}%` }) : null,
                pctRelated > 0 ? el("span", { class: "prop-seg prop-related", style: `width:${pctRelated}%` }) : null,
                pctClear > 0 ? el("span", { class: "prop-seg prop-clear", style: `width:${pctClear}%` }) : null,
              ]),
              el("div", { class: "proportion-legend" }, [
                el("span", {}, [el("i", { class: "swatch swatch-exact" }), `${exactCount} exact`]),
                el("span", {}, [el("i", { class: "swatch swatch-para" }), `${paraCount} paraphrase`]),
                el("span", {}, [el("i", { class: "swatch swatch-related" }), `${relatedCount} related citation`]),
                el("span", {}, [`${clearCount} clear`]),
              ]),
            ])
          : null,
        data.queries_used?.length
          ? el("div", { class: "query-row" }, [
              el("span", { class: "query-caption", text: "Search queries:" }),
              ...data.queries_used.map((q) => el("span", { class: "query-chip", text: q })),
            ])
          : null,
        data.note ? el("p", { class: "field-hint field-note", text: data.note }) : null,
        remediationBar,
      ])
    );

    container.appendChild(el("div", { id: "plag-remediation-slot" }));
    const tocRev = $("#plag-toc-revisions");
    if (tocRev) tocRev.hidden = true;

    // Flagged matches
    const matchSection = el("section", { id: "plag-matches", class: "section-block" }, [
      el("div", { class: "section-heading" }, [
        el("h2", { text: "Flagged passages" }),
        el("span", { class: "section-count", text: `${matches.length} flagged` }),
      ]),
    ]);
    if (!matches.length) {
      matchSection.appendChild(
        el("div", {
          class: "all-clear-note",
          text: "No verbatim or paraphrased copying was flagged across the checked open-access papers.",
        })
      );
    } else {
      const list = el("div", { class: "match-list" });
      matches.forEach((m, idx) => {
        const variant = m.match_type === "exact_or_patchwork" ? "exact" : "para";
        list.appendChild(
          buildMatchCard(m, variant, idx, {
            scanId: currentPlagState.scanId,
            onFixChunk: (chunkIdx, btn) => triggerRemediation([chunkIdx], btn),
          })
        );
      });
      matchSection.appendChild(list);
    }
    container.appendChild(matchSection);

    // Related citations
    const relatedSection = el("section", { id: "plag-related", class: "section-block" }, [
      el("div", { class: "section-heading" }, [
        el("h2", { text: "Related citations to consider" }),
        el("span", { class: "section-count", text: `${related.length} non-flagged` }),
      ]),
    ]);
    if (!related.length) {
      relatedSection.appendChild(
        el("p", { class: "field-hint", text: "No additional same-topic citation suggestions were returned." })
      );
    } else {
      const list = el("div", { class: "match-list" });
      related.forEach((r, idx) => {
        list.appendChild(buildMatchCard(r, "related", idx));
      });
      relatedSection.appendChild(list);
    }
    container.appendChild(relatedSection);

    setDeskState("plag", "results");
    observeToc("plag-toc", ["plag-summary", "plag-matches", "plag-related"]);
  }

  async function runPlagSubmit(e) {
    if (e) e.preventDefault();
    clearInlineError("plag-file-error");
    if (!selectedFile) {
      setInlineError("plag-file-error", "Choose a .pdf, .docx, or .txt manuscript file before checking.");
      dropzone.focus();
      return;
    }

    plagSubmit.disabled = true;
    plagSubmit.textContent = "Checking…";
    setDeskState("plag", "loading");
    const stopStepper = startStageStepper("plag-stages", "plag-stage", [
      "Extracting clean paragraphs and stripping references…",
      "Searching OpenAlex and arXiv for candidate abstracts…",
      "Checking exact and patchwork overlap via MinHash LSH…",
      "Scoring semantic similarity with Gemini embeddings…",
      "Reviewing candidates against full source abstracts…",
    ]);

    try {
      const formData = new FormData();
      formData.append("file", selectedFile);
      const resp = await fetch("/check-plagiarism", {
        method: "POST",
        body: formData,
      });
      if (!resp.ok) {
        const detail = await extractErrorDetail(resp);
        throw new Error(detail);
      }
      const data = await resp.json();
      if (!data.error) {
        const pct = pctFmt.format(data.flagged_percentage ?? 0);
        const chunks = intFmt.format(data.draft_chunks_analyzed ?? 0);
        addHistoryEntry("plag", {
          id: `${selectedFile.name}::${selectedFile.size}`,
          title: selectedFile.name,
          subtitle: `${pct}% overlap, ${chunks} passages`,
          savedAt: Date.now(),
          filename: selectedFile.name,
          data,
        });
      }
      renderPlagResults(data, selectedFile.name);
    } catch (err) {
      showError(
        "plag",
        "Could not check the manuscript",
        `${err.message}\n\nMake sure the file is a valid .pdf, .docx, or .txt draft and retry if a Gemini quota window is active.`
      );
    } finally {
      stopStepper();
      plagSubmit.disabled = !selectedFile;
      plagSubmit.textContent = "Check manuscript";
    }
  }

  $("#plag-form").addEventListener("submit", runPlagSubmit);
  $("#plag-retry").addEventListener("click", () => runPlagSubmit());

  // ==================== AUTONOMOUS AGENT WORKFLOW (SSE) ====================
  const AGENT_SESSION_KEY = "folio-agent-session-id";
  let agentSessionId = "";
  try {
    agentSessionId = sessionStorage.getItem(AGENT_SESSION_KEY) || "";
  } catch {
    agentSessionId = "";
  }

  let agentAttachedFile = null;
  let agentUploadedOnce = false;
  let agentAbortController = null;

  const agentInput = $("#agent-input");
  const agentForm = $("#agent-form");
  const agentSubmit = $("#agent-submit");
  const agentStop = $("#agent-stop");
  const agentThread = $("#agent-thread");
  const agentEmpty = $("#agent-empty");
  const agentFileInput = $("#agent-file");
  const agentAttachBtn = $("#agent-attach-btn");
  const agentFileRow = $("#agent-file-row");
  const agentFileBadge = $("#agent-file-badge");
  const agentFileName = $("#agent-file-name");
  const agentFileClear = $("#agent-file-clear");

  function updateAgentSessionCard({ sessionId, papersCount, draftFilename, draftChunks } = {}) {
    if (sessionId !== undefined) {
      agentSessionId = sessionId || "";
      try {
        if (agentSessionId) sessionStorage.setItem(AGENT_SESSION_KEY, agentSessionId);
        else sessionStorage.removeItem(AGENT_SESSION_KEY);
      } catch {}
      $("#agent-session-id").textContent = agentSessionId || "New";
    }
    if (typeof papersCount === "number") {
      $("#agent-papers-count").textContent = intFmt.format(papersCount);
    }
    if (draftFilename !== undefined) {
      if (draftFilename) {
        const chunkNote = typeof draftChunks === "number" && draftChunks > 0 ? ` (${draftChunks})` : "";
        $("#agent-draft-status").textContent = `${draftFilename}${chunkNote}`;
      } else {
        $("#agent-draft-status").textContent = "None";
      }
    }
  }

  function setAgentAttachedFile(file) {
    agentAttachedFile = file || null;
    agentUploadedOnce = false;
    if (agentAttachedFile) {
      agentFileBadge.textContent = getFileExtLabel(agentAttachedFile.name);
      agentFileName.textContent = `${agentAttachedFile.name} (${formatBytes(agentAttachedFile.size)})`;
      agentFileRow.hidden = false;
    } else {
      agentFileInput.value = "";
      agentFileRow.hidden = true;
      agentFileName.textContent = "";
    }
  }

  agentAttachBtn.addEventListener("click", () => agentFileInput.click());
  agentFileInput.addEventListener("change", () => {
    if (agentFileInput.files?.[0]) setAgentAttachedFile(agentFileInput.files[0]);
  });
  agentFileClear.addEventListener("click", () => setAgentAttachedFile(null));

  $$(".agent-sample-chip").forEach((btn) => {
    btn.addEventListener("click", () => {
      agentInput.value = btn.dataset.prompt || "";
      clearInlineError("agent-input-error");
      agentInput.focus();
    });
  });

  bindDestructiveConfirm($("#agent-new-session"), "Confirm reset", async () => {
    if (agentAbortController) {
      agentAbortController.abort();
      agentAbortController = null;
    }
    const oldId = agentSessionId;
    updateAgentSessionCard({ sessionId: "", papersCount: 0, draftFilename: null });
    setAgentAttachedFile(null);
    agentThread.innerHTML = "";
    agentThread.hidden = true;
    agentEmpty.hidden = false;
    if (oldId) {
      try {
        await fetch(`/agent/sessions/${encodeURIComponent(oldId)}`, { method: "DELETE" });
      } catch {}
    }
    showToast("Started a fresh agent session");
  });

  function appendInlineMarkdown(parent, text) {
    const tokenRe = /(\[([^\]]+)\]\((https?:\/\/[^\s)]+)\)|`([^`]+)`|\*\*([^*]+)\*\*|(https?:\/\/[^\s<>()]+))/g;
    let last = 0;
    let m;
    while ((m = tokenRe.exec(text)) !== null) {
      if (m.index > last) {
        parent.appendChild(document.createTextNode(text.slice(last, m.index)));
      }
      if (m[2] && m[3]) {
        const href = safeUrl(m[3]);
        if (href) {
          parent.appendChild(
            el("a", { href, target: "_blank", rel: "noopener noreferrer", text: m[2] })
          );
        } else {
          parent.appendChild(document.createTextNode(m[0]));
        }
      } else if (m[4]) {
        parent.appendChild(el("code", { translate: "no", text: m[4] }));
      } else if (m[5]) {
        parent.appendChild(el("strong", { text: m[5] }));
      } else if (m[6]) {
        const cleanUrl = m[6].replace(/[.,;:!?)]+$/, "");
        const trailing = m[6].slice(cleanUrl.length);
        const href = safeUrl(cleanUrl);
        if (href) {
          parent.appendChild(
            el("a", { href, target: "_blank", rel: "noopener noreferrer", text: cleanUrl })
          );
          if (trailing) parent.appendChild(document.createTextNode(trailing));
        } else {
          parent.appendChild(document.createTextNode(m[0]));
        }
      }
      last = tokenRe.lastIndex;
    }
    if (last < text.length) {
      parent.appendChild(document.createTextNode(text.slice(last)));
    }
  }

  function renderSafeMarkdown(container, mdText) {
    container.innerHTML = "";
    const lines = String(mdText || "").replace(/\r\n/g, "\n").split("\n");
    let listEl = null;
    let listType = null;
    let paraLines = [];

    const flushPara = () => {
      if (!paraLines.length) return;
      const p = el("p");
      appendInlineMarkdown(p, paraLines.join(" "));
      container.appendChild(p);
      paraLines = [];
    };

    const flushList = () => {
      if (listEl) {
        container.appendChild(listEl);
        listEl = null;
        listType = null;
      }
    };

    for (const rawLine of lines) {
      const line = rawLine.trim();
      if (!line) {
        flushPara();
        flushList();
        continue;
      }

      const headingMatch = line.match(/^(#{1,4})\s+(.+)$/);
      if (headingMatch) {
        flushPara();
        flushList();
        const level = Math.min(4, Math.max(2, headingMatch[1].length + 1));
        const h = el(`h${level}`);
        appendInlineMarkdown(h, headingMatch[2]);
        container.appendChild(h);
        continue;
      }

      const ulMatch = line.match(/^[-*]\s+(.+)$/);
      if (ulMatch) {
        flushPara();
        if (listType !== "ul") {
          flushList();
          listType = "ul";
          listEl = el("ul");
        }
        const li = el("li");
        appendInlineMarkdown(li, ulMatch[1]);
        listEl.appendChild(li);
        continue;
      }

      const olMatch = line.match(/^\d+\.\s+(.+)$/);
      if (olMatch) {
        flushPara();
        if (listType !== "ol") {
          flushList();
          listType = "ol";
          listEl = el("ol");
        }
        const li = el("li");
        appendInlineMarkdown(li, olMatch[1]);
        listEl.appendChild(li);
        continue;
      }

      flushList();
      paraLines.push(line);
    }

    flushPara();
    flushList();
  }

  function formatToolLabel(name, args) {
    const a = args || {};
    switch (name) {
      case "search_literature":
        return `Search: "${a.query || ""}"`;
      case "rerank_stored_papers":
        return `Rank papers: "${a.topic || ""}"`;
      case "read_paper_limitations":
        return `Read PDF: ${shortDoiLabel(a.paper_key_or_doi || "")}`;
      case "inspect_draft_info":
        return "Inspect draft";
      case "scan_draft_lexical":
        return "Lexical overlap scan";
      case "scan_draft_semantic":
        return "Semantic paraphrase scan";
      case "verify_report_citations":
        return `Verify ${(a.dois || []).length} DOIs`;
      default:
        return name;
    }
  }

  function formatToolResultSummary(name, result) {
    if (!result || result.ok === false) {
      return result?.error || "Error";
    }
    switch (name) {
      case "search_literature":
        return `${result.returned_count ?? 0} found (+${result.added_count ?? 0} new)`;
      case "rerank_stored_papers":
        return `${result.ranked_count ?? 0} ranked`;
      case "read_paper_limitations":
        return result.cached ? "Cached excerpt" : "Extracted";
      case "inspect_draft_info":
        return `${result.total_chunks ?? 0} chunks`;
      case "scan_draft_lexical":
        return `${result.matches_count ?? 0} lexical matches`;
      case "scan_draft_semantic":
        return `${result.confirmed_paraphrases_count ?? 0} paraphrases, ${result.related_citations_count ?? 0} related`;
      case "verify_report_citations":
        return result.all_valid
          ? `${result.verified_dois?.length ?? 0} verified`
          : `${result.verified_dois?.length ?? 0} valid, ${result.invalid_dois?.length ?? 0} invalid`;
      default:
        return "Done";
    }
  }

  function appendUserTurnCard(messageText, attachedName) {
    agentEmpty.hidden = true;
    agentThread.hidden = false;
    const card = el("article", { class: "agent-msg agent-msg-user" }, [
      el("div", { class: "agent-msg-head" }, [
        el("span", { class: "agent-role-label", text: "You" }),
        attachedName ? el("span", { class: "agent-model-note", text: attachedName }) : null,
      ]),
      el("p", { class: "agent-user-text", text: messageText }),
    ]);
    agentThread.appendChild(card);
    card.scrollIntoView({ behavior: "smooth", block: "nearest" });
  }

  function createAssistantTurnCard() {
    const modelNote = el("span", { class: "agent-model-note", translate: "no", text: "" });
    const spinner = el("span", { class: "spinner", "aria-hidden": "true" });
    const statusText = el("span", { text: "Thinking…" });
    const statusRow = el("div", { class: "agent-status-row" }, [spinner, statusText]);
    const traceList = el("ul", { class: "agent-trace-list", hidden: true });
    const replyBody = el("div", { class: "agent-reply-body", hidden: true });
    const footer = el("div", { class: "agent-reply-footer", hidden: true });

    const card = el("article", { class: "agent-msg" }, [
      el("div", { class: "agent-msg-head" }, [
        el("span", { class: "agent-role-label", text: "Folio" }),
        modelNote,
      ]),
      statusRow,
      traceList,
      replyBody,
      footer,
    ]);
    agentThread.appendChild(card);
    card.scrollIntoView({ behavior: "smooth", block: "nearest" });

    return { card, modelNote, statusRow, statusText, traceList, replyBody, footer };
  }

  async function runAgentSubmit(e) {
    if (e) e.preventDefault();
    clearInlineError("agent-input-error");

    const message = agentInput.value.trim();
    if (!message && !agentAttachedFile) {
      setInlineError("agent-input-error", "Enter a question or attach a draft.");
      agentInput.focus();
      return;
    }

    const displayMessage = message || "Check the attached draft for overlap and related citations.";
    const sendFile = agentAttachedFile && !agentUploadedOnce ? agentAttachedFile : null;

    appendUserTurnCard(displayMessage, sendFile ? sendFile.name : null);
    agentInput.value = "";

    const turnUi = createAssistantTurnCard();
    const traceItemsById = new Map();
    const traceItemsFallback = [];

    agentAbortController = new AbortController();
    agentSubmit.disabled = true;
    agentSubmit.textContent = "Working…";
    agentStop.hidden = false;

    try {
      let fetchOpts;
      if (sendFile) {
        const fd = new FormData();
        if (agentSessionId) fd.append("session_id", agentSessionId);
        fd.append("message", displayMessage);
        fd.append("file", sendFile);
        fetchOpts = { method: "POST", body: fd, signal: agentAbortController.signal };
      } else {
        fetchOpts = {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            session_id: agentSessionId || null,
            message: displayMessage,
          }),
          signal: agentAbortController.signal,
        };
      }

      const resp = await fetch("/agent/stream", fetchOpts);
      if (!resp.ok || !resp.body) {
        const detail = await extractErrorDetail(resp);
        throw new Error(detail);
      }
      if (sendFile) agentUploadedOnce = true;

      const reader = resp.body.getReader();
      const decoder = new TextDecoder();
      let buffer = "";

      const handleSseEvent = (eventName, payload) => {
        if (eventName === "session") {
          updateAgentSessionCard({
            sessionId: payload.session_id,
            papersCount: payload.papers_count,
            draftFilename: payload.draft_filename,
            draftChunks: payload.draft_chunks,
          });
        } else if (eventName === "thinking") {
          turnUi.statusText.textContent = `Step ${payload.step} of ${payload.max_steps}`;
        } else if (eventName === "tool_call") {
          turnUi.traceList.hidden = false;
          const outcome = el("span", { class: "agent-trace-outcome", text: "Running…" });
          const li = el("li", { class: "agent-trace-item is-running" }, [
            el("span", { class: "agent-trace-title", text: formatToolLabel(payload.name, payload.args) }),
            outcome,
          ]);
          li._outcome = outcome;
          turnUi.traceList.appendChild(li);
          if (payload.id) traceItemsById.set(payload.id, li);
          traceItemsFallback.push({ name: payload.name, li });
          li.scrollIntoView({ behavior: "smooth", block: "nearest" });
        } else if (eventName === "tool_result") {
          let li = payload.id ? traceItemsById.get(payload.id) : null;
          if (!li) {
            const match = [...traceItemsFallback].reverse().find((x) => x.name === payload.name && x.li.classList.contains("is-running"));
            li = match?.li || null;
          }
          const ok = Boolean(payload.result?.ok);
          if (li) {
            li.classList.remove("is-running");
            li.classList.add(ok ? "is-done" : "is-error");
            li._outcome.textContent = formatToolResultSummary(payload.name, payload.result);
          }
          if (typeof payload.papers_count === "number") {
            updateAgentSessionCard({ papersCount: payload.papers_count });
          }
        } else if (eventName === "final") {
          updateAgentSessionCard({
            sessionId: payload.session_id,
            papersCount: payload.papers_count,
            draftFilename: payload.draft_filename,
          });
          turnUi.statusRow.hidden = true;
          turnUi.modelNote.textContent = payload.model || "";
          turnUi.replyBody.hidden = false;
          renderSafeMarkdown(turnUi.replyBody, payload.reply || "");

          turnUi.footer.innerHTML = "";
          const sources = Array.isArray(payload.sources) ? payload.sources.slice(0, 6) : [];
          if (sources.length) {
            turnUi.footer.appendChild(
              el("div", { class: "agent-sources-row" }, [
                el("span", { class: "query-caption", text: "Sources:" }),
                ...sources.map((s) =>
                  safeUrl(s.doi)
                    ? el("a", {
                        class: "doi-pill",
                        translate: "no",
                        href: s.doi,
                        target: "_blank",
                        rel: "noopener noreferrer",
                        text: shortDoiLabel(s.doi),
                      })
                    : el("span", { class: "query-chip", text: s.title || "Paper" })
                ),
              ])
            );
          }
          turnUi.footer.appendChild(
            el("button", {
              type: "button",
              class: "btn-secondary",
              text: "Copy markdown",
              onclick: (ev) => copyText(payload.reply || "", "Copied agent reply", ev.currentTarget),
            })
          );
          turnUi.footer.hidden = false;
          turnUi.card.scrollIntoView({ behavior: "smooth", block: "nearest" });
        } else if (eventName === "error") {
          turnUi.statusRow.hidden = true;
          turnUi.replyBody.hidden = false;
          turnUi.replyBody.appendChild(
            el("div", { class: "error-banner" }, [
              el("h2", { text: "Agent error" }),
              el("p", { text: payload.detail || "Unknown error occurred." }),
            ])
          );
        }
      };

      while (true) {
        const { value, done } = await reader.read();
        if (done) break;
        buffer += decoder.decode(value, { stream: true }).replace(/\r\n/g, "\n");

        let sepIndex;
        while ((sepIndex = buffer.indexOf("\n\n")) !== -1) {
          const rawBlock = buffer.slice(0, sepIndex);
          buffer = buffer.slice(sepIndex + 2);
          if (!rawBlock.trim()) continue;

          let eventName = "message";
          const dataLines = [];
          for (const line of rawBlock.split("\n")) {
            if (line.startsWith("event:")) eventName = line.slice(6).trim();
            else if (line.startsWith("data:")) dataLines.push(line.slice(5).trim());
          }
          if (dataLines.length) {
            try {
              handleSseEvent(eventName, JSON.parse(dataLines.join("\n")));
            } catch {
              // Ignore malformed partial frame
            }
          }
        }
      }
    } catch (err) {
      turnUi.statusRow.hidden = true;
      turnUi.replyBody.hidden = false;
      const isAbort = err.name === "AbortError";
      turnUi.replyBody.appendChild(
        el("div", { class: isAbort ? "all-clear-note" : "error-banner" }, [
          el("p", {
            text: isAbort
              ? "Agent run stopped by user."
              : `Stream failed: ${err.message}`,
          }),
        ])
      );
    } finally {
      agentAbortController = null;
      agentSubmit.disabled = false;
      agentSubmit.textContent = "Ask";
      agentStop.hidden = true;
    }
  }

  agentForm.addEventListener("submit", runAgentSubmit);
  agentStop.addEventListener("click", () => {
    if (agentAbortController) agentAbortController.abort();
  });
  agentInput.addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !e.shiftKey) {
      e.preventDefault();
      runAgentSubmit();
    }
  });
  agentInput.addEventListener("input", () => clearInlineError("agent-input-error"));

  window.addEventListener("beforeunload", (e) => {
    if (agentAbortController) {
      e.preventDefault();
      e.returnValue = "";
    }
  });

  updateAgentSessionCard({ sessionId: agentSessionId, papersCount: 0, draftFilename: null });

  // Initialize
  checkHealth();
  renderHistory("gaps");
  renderHistory("plag");
})();
