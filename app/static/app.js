"use strict";

const $ = (sel, root = document) => root.querySelector(sel);
const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));

const STATUS_LABELS = {
  done: { text: "مكتمل", cls: "ok" },
  processing: { text: "قيد المعالجة", cls: "info" },
  pending: { text: "بالانتظار", cls: "info" },
  review: { text: "للمراجعة", cls: "warn" },
  duplicate: { text: "مكرر", cls: "warn" },
  failed: { text: "فشل", cls: "danger" },
  skipped: { text: "تم تخطيه", cls: "" },
};

const ORIGIN_LABELS = {
  watch: "مجلد مراقَب",
  web_upload: "رفع ويب",
  web_url: "رابط ويب",
  telegram_url: "تيليجرام (رابط)",
  telegram_file: "تيليجرام (ملف)",
};

const LANG_LABELS = {
  "smart-ar": "عربي ذكي",
  ar: "عربي دائماً",
  en: "أجنبي/رسمي",
  auto: "تلقائي",
  keep: "إبقاء الاسم",
};

function esc(value) {
  return String(value ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;")
    .replaceAll("'", "&#39;");
}

let toastTimer = null;
function showToast(message, type = "") {
  const el = $("#toast");
  el.textContent = message;
  el.className = "toast" + (type ? ` ${type}` : "");
  el.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => {
    el.hidden = true;
  }, 4000);
}

async function api(url, options = {}) {
  const resp = await fetch(url, options);
  const contentType = resp.headers.get("content-type") || "";
  const data = contentType.includes("application/json") ? await resp.json() : await resp.text();
  if (!resp.ok) {
    const detail = (data && typeof data === "object" && (data.detail || data.message)) || String(data || resp.statusText);
    throw new Error(detail);
  }
  return data;
}

/* ---------- Light-dismiss fallback for browsers without <dialog closedby> ---------- */
function setupDialogFallbacks() {
  for (const dialog of $$("dialog")) {
    if (!("closedBy" in HTMLDialogElement.prototype)) {
      dialog.addEventListener("click", (event) => {
        if (event.target !== dialog) return;
        const rect = dialog.getBoundingClientRect();
        const inside =
          rect.top <= event.clientY &&
          event.clientY <= rect.top + rect.height &&
          rect.left <= event.clientX &&
          event.clientX <= rect.left + rect.width;
        if (!inside) dialog.close();
      });
    }
  }
  for (const btn of $$("[data-close-dialog]")) {
    btn.addEventListener("click", () => {
      const id = btn.getAttribute("data-close-dialog");
      const d = document.getElementById(id);
      if (d) d.close();
    });
  }
}

/* ---------- Theme Preference (3-state in Settings) ---------- */
function applyTheme(pref) {
  const meta = document.querySelector('meta[name="color-scheme"]');
  if (!meta) return;
  if (pref === "light" || pref === "dark") {
    meta.content = pref;
    try { localStorage.setItem("color-scheme", pref); } catch {}
  } else {
    meta.content = "light dark";
    try { localStorage.removeItem("color-scheme"); } catch {}
  }
}

function initThemeSelect() {
  const sel = $("#themeSelect");
  let saved = "system";
  try {
    const v = localStorage.getItem("color-scheme");
    if (v === "light" || v === "dark") saved = v;
  } catch {}
  sel.value = saved;
  sel.addEventListener("change", () => applyTheme(sel.value));
  window.addEventListener("storage", (e) => {
    if (e.key === "color-scheme") {
      const next = e.newValue === "light" || e.newValue === "dark" ? e.newValue : "system";
      sel.value = next;
      applyTheme(next);
    }
  });
}

/* ---------- Accessible Tabs ---------- */
const tabButtons = $$('[role="tab"]');
const tabPanels = $$('[role="tabpanel"]');

function selectTab(tab, focusTab = false) {
  for (const t of tabButtons) {
    const selected = t === tab;
    t.setAttribute("aria-selected", String(selected));
    t.setAttribute("tabindex", selected ? "0" : "-1");
  }
  const targetId = tab.getAttribute("data-panel");
  for (const p of tabPanels) {
    if (p.id === targetId) {
      p.hidden = false;
      p.setAttribute("tabindex", "0");
    } else {
      p.hidden = "until-found";
      p.removeAttribute("tabindex");
    }
  }
  if (focusTab) tab.focus();
  tab.scrollIntoView({ block: "nearest", inline: "nearest" });

  if (targetId === "panel-dashboard") loadActiveJobs();
  if (targetId === "panel-jobs") loadJobs();
  if (targetId === "panel-review") loadReviews();
  if (targetId === "panel-duplicates") loadDuplicates();
  if (targetId === "panel-watch") loadWatchFolders();
  if (targetId === "panel-settings") {
    loadSettings();
    loadYtdlpStatus();
  }
}

function initTabs() {
  for (const tab of tabButtons) {
    tab.addEventListener("click", () => selectTab(tab));
    tab.addEventListener("keydown", (e) => {
      const idx = tabButtons.indexOf(tab);
      let nextIdx = -1;
      // RTL: ArrowLeft moves forward visually
      if (e.key === "ArrowLeft") nextIdx = (idx + 1) % tabButtons.length;
      else if (e.key === "ArrowRight") nextIdx = (idx - 1 + tabButtons.length) % tabButtons.length;
      else if (e.key === "Home") nextIdx = 0;
      else if (e.key === "End") nextIdx = tabButtons.length - 1;
      if (nextIdx >= 0) {
        e.preventDefault();
        selectTab(tabButtons[nextIdx], true);
      }
    });
  }
  for (const panel of tabPanels) {
    panel.addEventListener("beforematch", () => {
      const matching = tabButtons.find((t) => t.getAttribute("data-panel") === panel.id);
      if (matching) selectTab(matching);
    });
  }
  selectTab(tabButtons[0]);
}

/* ---------- Stats & Jobs ---------- */
async function loadStats() {
  try {
    const s = await api("/api/stats");
    const j = s.jobs || {};
    $("#statDone").textContent = j.done || 0;
    $("#statActive").textContent = (j.processing || 0) + (j.pending || 0);
    $("#statReview").textContent = s.pending_reviews || 0;
    const statDup = $("#statDuplicates");
    if (statDup) statDup.textContent = s.pending_duplicates || 0;
    $("#statFolders").textContent = s.active_watch_folders || 0;
    $("#statFailed").textContent = j.failed || 0;

    const badge = $("#reviewBadge");
    if (s.pending_reviews > 0) {
      badge.textContent = s.pending_reviews;
      badge.hidden = false;
    } else {
      badge.hidden = true;
    }

    const dupBadge = $("#dupBadge");
    if (dupBadge) {
      if (s.pending_duplicates > 0) {
        dupBadge.textContent = s.pending_duplicates;
        dupBadge.hidden = false;
      } else {
        dupBadge.hidden = true;
      }
    }

    const pG = $("#pillGemini");
    pG.textContent = s.gemini_configured ? "Gemini: مفعّل" : "Gemini: غير مفعّل";
    pG.className = "pill " + (s.gemini_configured ? "ok" : "");

    const tg = s.telegram || {};
    const pT = $("#pillTelegram");
    if (tg.running) {
      pT.textContent = tg.username ? `Telegram: @${tg.username}` : "Telegram: متصل";
      pT.className = "pill ok";
    } else if (tg.configured) {
      pT.textContent = "Telegram: خطأ";
      pT.className = "pill danger";
    } else {
      pT.textContent = "Telegram: غير مفعّل";
      pT.className = "pill";
    }

    const pl = s.plex || {};
    const pP = $("#pillPlex");
    if (pP) {
      if (pl.enabled) {
        pP.textContent = pl.last_refresh_ok === false ? "Plex: خطأ تحديث" : "Plex: مفعّل";
        pP.className = "pill " + (pl.last_refresh_ok === false ? "danger" : "ok");
      } else if (pl.configured) {
        pP.textContent = "Plex: متوقف";
        pP.className = "pill warn";
      } else {
        pP.textContent = "Plex: غير مفعّل";
        pP.className = "pill";
      }
    }

    const yt = s.ytdlp || {};
    const pY = $("#pillYtdlp");
    pY.textContent = `yt-dlp: ${yt.version || "-"}`;
    pY.className = "pill " + (yt.installed ? "info" : "warn");
  } catch (e) {
    console.warn("Stats failed:", e);
  }
}

function renderJobRow(j) {
  const st = STATUS_LABELS[j.status] || { text: j.status, cls: "" };
  const origin = ORIGIN_LABELS[j.origin] || j.origin;
  const primary = j.final_name || j.original_name;
  const metaParts = [origin];
  if (j.artist || j.title) metaParts.push(`${j.artist || ""} - ${j.title || ""}`.replace(/^ - | - $/g, ""));
  if (j.error_message) metaParts.push(j.error_message);
  const hasCover = j.status === "done" || Boolean(j.cover_url);
  const cacheBust = encodeURIComponent(j.updated_at || "");
  const coverHtml = hasCover
    ? `<img class="job-cover" src="/api/jobs/${j.id}/cover?v=${cacheBust}" alt="" loading="lazy" onerror="this.replaceWith(Object.assign(document.createElement('div'),{className:'job-cover',textContent:'♫'}))">`
    : `<div class="job-cover" aria-hidden="true">♫</div>`;
  const editBtnHtml =
    j.status === "done" && j.item_type === "file"
      ? `<button type="button" class="btn secondary btn-sm job-edit-btn" data-job-id="${j.id}">✏️ تعديل</button>`
      : "";
  return `
    <div class="job-row">
      ${coverHtml}
      <div class="job-meta">
        <div class="job-title" title="${esc(primary)}">${esc(primary)}</div>
        <div class="job-sub" title="${esc(metaParts.join(" • "))}">${esc(metaParts.join(" • "))}</div>
      </div>
      <div class="job-status">
        <span class="pill ${st.cls}">${esc(st.text)}</span>
        ${editBtnHtml || `<span class="muted">${j.score ? `${Math.round(j.score * 100)}%` : ""}</span>`}
      </div>
    </div>`;
}

function bindEditJobButtons(container) {
  for (const btn of $$(".job-edit-btn", container)) {
    btn.addEventListener("click", () => openEditJobDialog(Number(btn.dataset.jobId)));
  }
}

async function loadActiveJobs() {
  const container = $("#activeJobsList");
  if (!container) return;
  try {
    const jobs = await api("/api/jobs?status=processing,pending&limit=50");
    if (!jobs.length) {
      container.innerHTML = '<p class="empty-state">لا توجد عمليات قيد التنفيذ أو الانتظار حالياً.</p>';
      return;
    }
    container.innerHTML = jobs.map(renderJobRow).join("");
    bindEditJobButtons(container);
  } catch (e) {
    console.warn("Active jobs failed:", e);
  }
}

async function loadJobs() {
  const filterEl = $("#jobsFilter");
  const container = $("#jobsList");
  if (!container) return;
  const status = filterEl ? filterEl.value : "";
  try {
    const jobs = await api(`/api/jobs?limit=100${status ? `&status=${encodeURIComponent(status)}` : ""}`);
    if (!jobs.length) {
      container.innerHTML = '<p class="empty-state">لا توجد عمليات مطابقة.</p>';
      return;
    }
    container.innerHTML = jobs.map(renderJobRow).join("");
    bindEditJobButtons(container);
  } catch (e) {
    showToast(`خطأ في تحميل السجل: ${e.message}`, "error");
  }
}

function refreshVisibleJobs() {
  if (!$("#panel-dashboard").hidden) loadActiveJobs();
  const jobsPanel = $("#panel-jobs");
  if (jobsPanel && !jobsPanel.hidden) loadJobs();
}

/* ---------- Upload & URL Download ---------- */
let selectedFiles = [];

function initUpload() {
  const dropzone = $("#dropzone");
  const fileInput = $("#fileInput");
  const textEl = $("#selectedFilesText");

  const updateLabel = (files) => {
    selectedFiles = Array.from(files || []).filter((f) => f.name.toLowerCase().endsWith(".mp3"));
    if (!selectedFiles.length) {
      textEl.textContent = "لم يتم اختيار ملفات بعد";
    } else if (selectedFiles.length === 1) {
      textEl.textContent = selectedFiles[0].name;
    } else {
      textEl.textContent = `تم اختيار ${selectedFiles.length} ملفات MP3`;
    }
  };

  fileInput.addEventListener("change", () => updateLabel(fileInput.files));
  dropzone.addEventListener("dragover", (e) => {
    e.preventDefault();
    dropzone.classList.add("drag-over");
  });
  dropzone.addEventListener("dragleave", () => dropzone.classList.remove("drag-over"));
  dropzone.addEventListener("drop", (e) => {
    e.preventDefault();
    dropzone.classList.remove("drag-over");
    updateLabel(e.dataTransfer.files);
  });

  $("#uploadForm").addEventListener("submit", async (e) => {
    e.preventDefault();
    if (!selectedFiles.length) {
      showToast("يرجى اختيار ملف MP3 واحد على الأقل", "error");
      return;
    }
    const btn = $("#uploadBtn");
    btn.disabled = true;
    try {
      const fd = new FormData();
      for (const f of selectedFiles) fd.append("files", f);
      fd.append("album_name", $("#uploadAlbumName").value.trim());
      fd.append("lang", $("#uploadLang").value);
      await api("/api/upload", { method: "POST", body: fd });
      showToast("تم الرفع بنجاح وبدأت المعالجة!", "ok");
      selectedFiles = [];
      fileInput.value = "";
      $("#uploadAlbumName").value = "";
      textEl.textContent = "لم يتم اختيار ملفات بعد";
      loadStats();
      loadActiveJobs();
    } catch (err) {
      showToast(`فشل الرفع: ${err.message}`, "error");
    } finally {
      btn.disabled = false;
    }
  });

  $("#urlForm").addEventListener("submit", async (e) => {
    e.preventDefault();
    const url = $("#urlInput").value.trim();
    if (!url) return;
    const btn = $("#urlBtn");
    btn.disabled = true;
    try {
      await api("/api/download-url", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ url, lang: $("#urlLang").value || null }),
      });
      showToast("تمت إضافة الرابط إلى قائمة التنزيل والمعالجة!", "ok");
      $("#urlInput").value = "";
      loadStats();
      loadActiveJobs();
    } catch (err) {
      showToast(`تعذر تنزيل الرابط: ${err.message}`, "error");
    } finally {
      btn.disabled = false;
    }
  });
}

/* ---------- Reviews & Cover Picker ---------- */
let activeCoverCallback = null;

async function loadReviews() {
  try {
    const items = await api("/api/reviews?status=pending");
    const container = $("#reviewsList");
    if (!items.length) {
      container.innerHTML = '<p class="empty-state">ممتاز! لا توجد أغاني بانتظار المراجعة حالياً.</p>';
      return;
    }
    container.innerHTML = items
      .map((r) => {
        const tracksHtml = (r.tracks || [])
          .map((t, idx) => {
            const audioUrl = `/api/reviews/${r.id}/audio/${encodeURIComponent(t.source_file)}`;
            const conf = t.confidence === "HIGH" ? "ok" : "warn";
            return `
              <div class="review-track" data-source-file="${esc(t.source_file)}">
                <div class="review-track-top">
                  <strong>${esc(t.source_file)}</strong>
                  <span class="pill ${conf}">${esc(t.confidence || "LOW")} (${Math.round((t.score || 0) * 100)}%)</span>
                </div>
                <audio controls preload="none" src="${audioUrl}"></audio>
                <div class="form-row">
                  <div class="field">
                    <label>الفنان</label>
                    <input type="text" class="rv-artist" value="${esc(t.artist || t.query_artist || "")}">
                  </div>
                  <div class="field">
                    <label>الأغنية</label>
                    <input type="text" class="rv-title" value="${esc(t.title || t.query_title || "")}">
                  </div>
                  <div class="field">
                    <label>الألبوم</label>
                    <input type="text" class="rv-album" value="${esc(t.album || "")}">
                  </div>
                </div>
                <div class="cover-preview-row">
                  <img class="cover-thumb rv-thumb" src="${esc(t.cover_url || "")}" alt="" ${t.cover_url ? "" : "hidden"}>
                  <input type="text" dir="ltr" class="rv-cover" style="flex:1; min-inline-size:180px" placeholder="رابط الغلاف https://..." value="${esc(t.cover_url || "")}">
                  <button type="button" class="btn secondary btn-sm rv-search-cover" data-lang="${esc(r.lang)}" data-idx="${idx}">بحث عن غلاف</button>
                  ${t.video_thumbnail_url ? `<button type="button" class="btn secondary btn-sm rv-use-video-thumb" data-thumb="${esc(t.video_thumbnail_url)}">🎬 صورة الفيديو</button>` : ""}
                  <label class="btn secondary btn-sm" style="cursor:pointer">
                    📁 رفع صورة
                    <input type="file" class="rv-upload-cover" accept="image/jpeg,image/png,image/webp" hidden>
                  </label>
                  <label class="check-label" style="font-size:0.82rem"><input type="checkbox" class="rv-square-crop" ${t.crop === "square" ? "checked" : ""}> قص مربع 1:1</label>
                </div>
              </div>`;
          })
          .join("");

        return `
          <div class="review-card" data-review-id="${r.id}">
            <div class="card-header" style="margin-block-end:0">
              <div>
                <strong>مراجعة #${r.id} — ${esc(r.original_name)}</strong>
                <div class="muted">${esc(ORIGIN_LABELS[r.origin] || r.origin)} • الوضع: ${r.mode === "in_place" ? "في نفس المكان" : "نقل"}</div>
              </div>
              <div class="inline-controls">
                <button type="button" class="btn secondary btn-sm rv-ai">✨ فحص بـ Gemini</button>
                <button type="button" class="btn danger-outline btn-sm rv-dismiss">تجاهل</button>
                <button type="button" class="btn primary btn-sm rv-apply">تطبيق ونقل</button>
              </div>
            </div>
            ${tracksHtml}
          </div>`;
      })
      .join("");

    // Bind events per card
    for (const card of $$(".review-card", container)) {
      const reviewId = Number(card.getAttribute("data-review-id"));

      for (const trackEl of $$(".review-track", card)) {
        const coverInput = $(".rv-cover", trackEl);
        const thumb = $(".rv-thumb", trackEl);
        const squareCb = $(".rv-square-crop", trackEl);
        coverInput.addEventListener("input", () => {
          delete coverInput.dataset.localPath;
          const val = coverInput.value.trim();
          thumb.src = val;
          thumb.hidden = !val;
        });

        const videoThumbBtn = $(".rv-use-video-thumb", trackEl);
        if (videoThumbBtn) {
          videoThumbBtn.addEventListener("click", () => {
            const url = videoThumbBtn.getAttribute("data-thumb") || "";
            if (!url) return;
            delete coverInput.dataset.localPath;
            coverInput.value = url;
            thumb.src = url;
            thumb.hidden = false;
            if (squareCb) squareCb.checked = true;
            showToast("تم اختيار صورة الفيديو مع القص المربع 1:1 — اضغط تطبيق ونقل", "ok");
          });
        }

        const uploadInput = $(".rv-upload-cover", trackEl);
        if (uploadInput) {
          uploadInput.addEventListener("change", async () => {
            const file = uploadInput.files[0];
            if (!file) return;
            const fd = new FormData();
            fd.append("file", file);
            try {
              const res = await api(`/api/reviews/${reviewId}/upload-cover`, { method: "POST", body: fd });
              coverInput.dataset.localPath = res.cover_path;
              coverInput.value = res.preview_url;
              thumb.src = res.preview_url;
              thumb.hidden = false;
              showToast("تم رفع الصورة بنجاح — اضغط تطبيق ونقل", "ok");
            } catch (err) {
              showToast(`فشل رفع الصورة: ${err.message}`, "error");
            } finally {
              uploadInput.value = "";
            }
          });
        }

        $(".rv-search-cover", trackEl).addEventListener("click", (e) => {
          const artist = $(".rv-artist", trackEl).value.trim();
          const title = $(".rv-title", trackEl).value.trim();
          const lang = e.currentTarget.getAttribute("data-lang") || "smart-ar";
          openCoverPicker(`${artist} ${title}`.trim(), lang, (picked) => {
            delete coverInput.dataset.localPath;
            coverInput.value = picked.cover_url;
            thumb.src = picked.cover_url;
            thumb.hidden = false;
            if (squareCb) squareCb.checked = false;
            if (!$(".rv-artist", trackEl).value.trim() && picked.artist) $(".rv-artist", trackEl).value = picked.artist;
            if (!$(".rv-title", trackEl).value.trim() && picked.title) $(".rv-title", trackEl).value = picked.title;
            if (!$(".rv-album", trackEl).value.trim() && picked.album) $(".rv-album", trackEl).value = picked.album;
          });
        });
      }

      $(".rv-ai", card).addEventListener("click", async (e) => {
        const btn = e.currentTarget;
        const origText = btn.textContent;
        btn.disabled = true;
        btn.textContent = "جاري الفحص...";
        try {
          const res = await api(`/api/reviews/${reviewId}/ai-resolve`, { method: "POST" });
          if (res.resolved_count > 0) {
            showToast(
              `تم تحليل ${res.resolved_count} أغنية وإيجاد ${res.matched_covers} غلاف — راجع البيانات ثم اضغط تطبيق ونقل`,
              "ok"
            );
          } else {
            showToast("لم يتمكن Gemini من تحديد بيانات أدق لهذه الأغنية", "error");
          }
          loadReviews();
          refreshVisibleJobs();
        } catch (err) {
          showToast(`تعذر الفحص بـ Gemini: ${err.message}`, "error");
        } finally {
          btn.disabled = false;
          btn.textContent = origText;
        }
      });

      $(".rv-apply", card).addEventListener("click", async (e) => {
        const btn = e.currentTarget;
        btn.disabled = true;
        try {
          const tracks = $$(".review-track", card).map((tEl) => {
            const covEl = $(".rv-cover", tEl);
            const sqEl = $(".rv-square-crop", tEl);
            return {
              source_file: tEl.getAttribute("data-source-file"),
              artist: $(".rv-artist", tEl).value.trim(),
              title: $(".rv-title", tEl).value.trim(),
              album: $(".rv-album", tEl).value.trim(),
              cover_url: covEl.dataset.localPath || covEl.value.trim(),
              crop: sqEl && sqEl.checked ? "square" : "",
            };
          });
          await api(`/api/reviews/${reviewId}/apply`, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ tracks }),
          });
          showToast(`تم تطبيق المراجعة #${reviewId} بنجاح!`, "ok");
          loadReviews();
          loadStats();
          refreshVisibleJobs();
        } catch (err) {
          showToast(`تعذر التطبيق: ${err.message}`, "error");
        } finally {
          btn.disabled = false;
        }
      });

      $(".rv-dismiss", card).addEventListener("click", async () => {
        try {
          await api(`/api/reviews/${reviewId}`, { method: "DELETE" });
          showToast(`تم تجاهل المراجعة #${reviewId}`, "ok");
          loadReviews();
          loadStats();
          refreshVisibleJobs();
        } catch (err) {
          showToast(`خطأ: ${err.message}`, "error");
        }
      });
    }
  } catch (e) {
    showToast(`خطأ في تحميل المراجعات: ${e.message}`, "error");
  }
}

function openCoverPicker(initialQuery, lang, onSelect) {
  activeCoverCallback = onSelect;
  const dialog = $("#coverDialog");
  const input = $("#coverSearchInput");
  input.value = initialQuery;
  input.dataset.lang = lang || "smart-ar";
  $("#coverResults").innerHTML = "";
  dialog.showModal();
  if (initialQuery) runCoverSearch(initialQuery, lang);
}

async function runCoverSearch(q, lang) {
  const box = $("#coverResults");
  box.innerHTML = '<p class="empty-state">جاري البحث عن الأغلفة...</p>';
  try {
    const data = await api(`/api/covers/search?q=${encodeURIComponent(q)}&lang=${encodeURIComponent(lang || "smart-ar")}`);
    const results = data.results || [];
    if (!results.length) {
      box.innerHTML = '<p class="empty-state">لم يتم العثور على أغلفة مطابقة.</p>';
      return;
    }
    box.innerHTML = results
      .map(
        (c, i) => `
        <button type="button" class="cover-option" data-i="${i}">
          <img src="${esc(c.cover_url)}" alt="${esc(c.title)}" loading="lazy">
          <strong>${esc(c.artist)}</strong>
          <span>${esc(c.title)}</span>
          <span class="muted">${esc(c.source)}</span>
        </button>`
      )
      .join("");
    for (const btn of $$(".cover-option", box)) {
      btn.addEventListener("click", () => {
        const picked = results[Number(btn.getAttribute("data-i"))];
        if (activeCoverCallback && picked) activeCoverCallback(picked);
        $("#coverDialog").close();
      });
    }
  } catch (err) {
    box.innerHTML = `<p class="empty-state">خطأ: ${esc(err.message)}</p>`;
  }
}

function formatDuration(secs) {
  const s = Math.max(0, Math.round(Number(secs) || 0));
  const m = Math.floor(s / 60);
  const r = s % 60;
  return `${m}:${String(r).padStart(2, "0")}`;
}

function formatMB(bytes) {
  const b = Number(bytes) || 0;
  if (b <= 0) return "-";
  return `${(b / (1024 * 1024)).toFixed(2)} MB`;
}

async function loadDuplicates() {
  try {
    const items = await api("/api/duplicates?status=pending");
    const box = $("#dupsList");
    if (!box) return;
    if (!items.length) {
      box.innerHTML = '<p class="empty-state">لا توجد أغاني مكررة حالياً.</p>';
      return;
    }
    box.innerHTML = items
      .map(
        (d) => `
        <div class="review-card" data-dup-id="${d.id}">
          <div class="card-header" style="margin-block-end:0">
            <div>
              <strong>مكرر #${d.id} — ${esc(d.artist || "")} ${d.artist && d.title ? "-" : ""} ${esc(d.title || d.duplicate_name)}</strong>
              <div class="muted">السبب: ${esc(d.reason || "تطابق أغنية")}</div>
            </div>
            <div class="inline-controls">
              <button type="button" class="btn danger-outline btn-sm dup-delete">🗑️ حذف المكرر</button>
              <button type="button" class="btn secondary btn-sm dup-keep-both">➕ نقل للرئيسي</button>
              <button type="button" class="btn primary btn-sm dup-replace">🔄 استبدال الأصلية</button>
            </div>
          </div>
          <div class="dup-compare">
            <div class="dup-side">
              <span class="pill warn">النسخة الجديدة (مكرر)</span>
              <strong style="font-size:0.9rem">${esc(d.duplicate_name)}</strong>
              <span class="muted">${formatMB(d.dup_size)} • ${d.dup_bitrate ? `${d.dup_bitrate} kbps` : "-"} • ${formatDuration(d.dup_duration)}</span>
              ${d.duplicate_exists ? `<audio controls preload="none" src="/api/duplicates/${d.id}/audio/duplicate"></audio>` : '<span class="muted">الملف غير موجود</span>'}
            </div>
            <div class="dup-side">
              <span class="pill ok">النسخة الأصلية (في المكتبة)</span>
              <strong style="font-size:0.9rem">${esc(d.existing_name)}</strong>
              <span class="muted">${formatMB(d.existing_size)} • ${d.existing_bitrate ? `${d.existing_bitrate} kbps` : "-"} • ${formatDuration(d.existing_duration)}</span>
              ${d.existing_exists ? `<audio controls preload="none" src="/api/duplicates/${d.id}/audio/existing"></audio>` : '<span class="muted">الملف غير موجود</span>'}
            </div>
          </div>
        </div>`
      )
      .join("");

    for (const card of $$(".review-card[data-dup-id]", box)) {
      const id = Number(card.getAttribute("data-dup-id"));
      const runAction = async (action, label) => {
        const btns = $$("button", card);
        btns.forEach((b) => (b.disabled = true));
        try {
          await api(`/api/duplicates/${id}/${action}`, { method: "POST" });
          showToast(label, "ok");
          loadDuplicates();
          loadStats();
          refreshVisibleJobs();
        } catch (err) {
          showToast(`خطأ: ${err.message}`, "error");
          btns.forEach((b) => (b.disabled = false));
        }
      };
      $(".dup-delete", card).addEventListener("click", () => runAction("delete", "تم حذف النسخة المكررة"));
      $(".dup-replace", card).addEventListener("click", () => runAction("replace", "تم استبدال النسخة الأصلية وتحديث Plex"));
      $(".dup-keep-both", card).addEventListener("click", () => runAction("keep-both", "تم نقل النسخة إلى المجلد الرئيسي"));
    }
  } catch (e) {
    showToast(`خطأ في تحميل المكرر: ${e.message}`, "error");
  }
}

/* ---------- Watch Folders & FS Browser ---------- */
async function loadWatchFolders() {
  try {
    const list = await api("/api/watch-folders");
    const box = $("#watchList");
    if (!list.length) {
      box.innerHTML = '<p class="empty-state">لا توجد مجلدات مراقَبة حالياً.</p>';
      return;
    }
    box.innerHTML = list
      .map(
        (wf) => `
        <div class="watch-card">
          <div class="watch-meta">
            <div class="watch-name">
              ${esc(wf.name)}
              <span class="pill ${wf.enabled ? "ok" : ""}">${wf.enabled ? "مفعّل" : "متوقف"}</span>
              <span class="pill ${wf.exists ? "info" : "warn"}">${wf.exists ? "موجود" : "غير موجود"}</span>
            </div>
            <div><code dir="ltr">${esc(wf.path)}</code></div>
            <div class="muted">
              الوضع: ${wf.mode === "in_place" ? "في نفس المكان" : "نقل"} •
              اللغة: ${esc(LANG_LABELS[wf.lang] || wf.lang)} •
              فرعية: ${wf.recursive ? "نعم" : "لا"} •
              covers/: ${wf.save_covers ? "نعم" : "لا"}
            </div>
          </div>
          <div class="inline-controls">
            <button type="button" class="btn secondary btn-sm wf-toggle" data-id="${wf.id}" data-enabled="${wf.enabled ? 1 : 0}">
              ${wf.enabled ? "إيقاف" : "تفعيل"}
            </button>
            <button type="button" class="btn secondary btn-sm wf-edit" data-id="${wf.id}">تعديل</button>
            <button type="button" class="btn danger-outline btn-sm wf-del" data-id="${wf.id}">حذف</button>
          </div>
        </div>`
      )
      .join("");

    const byId = Object.fromEntries(list.map((w) => [w.id, w]));
    for (const btn of $$(".wf-toggle", box)) {
      btn.addEventListener("click", async () => {
        const id = Number(btn.dataset.id);
        const cur = btn.dataset.enabled === "1";
        await api(`/api/watch-folders/${id}`, {
          method: "PUT",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ enabled: !cur }),
        });
        loadWatchFolders();
        loadStats();
      });
    }
    for (const btn of $$(".wf-edit", box)) {
      btn.addEventListener("click", () => openWatchDialog(byId[Number(btn.dataset.id)]));
    }
    for (const btn of $$(".wf-del", box)) {
      btn.addEventListener("click", async () => {
        const id = Number(btn.dataset.id);
        try {
          await api(`/api/watch-folders/${id}`, { method: "DELETE" });
          showToast("تم حذف المجلد المُراقَب", "ok");
          loadWatchFolders();
          loadStats();
        } catch (err) {
          showToast(`خطأ: ${err.message}`, "error");
        }
      });
    }
  } catch (e) {
    showToast(`خطأ في تحميل المجلدات: ${e.message}`, "error");
  }
}

function openWatchDialog(wf = null) {
  $("#watchDialogTitle").textContent = wf ? "تعديل المجلد المُراقَب" : "إضافة مجلد مُراقَب";
  $("#wfId").value = wf ? wf.id : "";
  $("#wfName").value = wf ? wf.name : "";
  $("#wfPath").value = wf ? wf.path : "";
  $("#wfMode").value = wf ? wf.mode : "move";
  $("#wfLang").value = wf ? wf.lang : "smart-ar";
  $("#wfOutput").value = wf ? wf.output_dir : "";
  $("#wfReview").value = wf ? wf.review_dir : "";
  $("#wfRecursive").checked = wf ? Boolean(wf.recursive) : true;
  $("#wfSaveCovers").checked = wf ? Boolean(wf.save_covers) : true;
  $("#wfEnabled").checked = wf ? Boolean(wf.enabled) : true;
  $("#watchDialog").showModal();
}

let browseTargetInput = null;
let browseCurrentPath = "";
let browseParentPath = "";

async function openBrowser(targetInputId) {
  browseTargetInput = document.getElementById(targetInputId);
  $("#browseDialog").showModal();
  await loadFsDir("");
}

async function loadFsDir(path) {
  try {
    const data = await api(`/api/fs/list${path ? `?path=${encodeURIComponent(path)}` : ""}`);
    browseCurrentPath = data.current || "";
    browseParentPath = data.parent || "";
    $("#browseCurrent").textContent = browseCurrentPath || "الجذور المتاحة";
    $("#browseUpBtn").disabled = !browseCurrentPath;
    $("#browseSelectBtn").disabled = !browseCurrentPath;
    const list = $("#browseList");
    if (!data.dirs.length) {
      list.innerHTML = '<p class="empty-state">لا توجد مجلدات فرعية.</p>';
      return;
    }
    list.innerHTML = data.dirs
      .map(
        (d) => `<button type="button" class="browse-item" data-path="${esc(d.path)}">📁 <span dir="ltr">${esc(d.is_root ? d.path : d.name)}</span></button>`
      )
      .join("");
    for (const btn of $$(".browse-item", list)) {
      btn.addEventListener("click", () => loadFsDir(btn.dataset.path));
    }
  } catch (e) {
    showToast(`خطأ في التصفح: ${e.message}`, "error");
  }
}

/* ---------- Settings & yt-dlp ---------- */
function setGeminiModelOptions(models, selectedValue = "") {
  const sel = $("#setGeminiModel");
  if (!sel) return;
  const cleanSelected = (selectedValue || "").trim();
  const list = Array.isArray(models)
    ? Array.from(new Set(models.map((m) => String(m || "").trim()).filter(Boolean)))
    : [];
  const options = list.length ? list : [cleanSelected || "gemini-flash-latest"];
  sel.innerHTML = options.map((m) => `<option value="${esc(m)}">${esc(m)}</option>`).join("");
  if (cleanSelected && options.includes(cleanSelected)) {
    sel.value = cleanSelected;
  } else {
    sel.value = options[0];
  }
}

function setPlexSectionOptions(sections, selectedValue = "") {
  const sel = $("#setPlexSection");
  if (!sel) return;
  const cleanSelected = String(selectedValue || "").trim();
  const list = Array.isArray(sections) ? sections : [];
  if (!list.length) {
    sel.innerHTML = cleanSelected
      ? `<option value="${esc(cleanSelected)}">مكتبة #${esc(cleanSelected)}</option>`
      : '<option value="">اضغط «جلب المكتبات» للاختيار</option>';
    if (cleanSelected) sel.value = cleanSelected;
    return;
  }
  const typeLabel = { artist: "موسيقى", movie: "أفلام", show: "مسلسلات", photo: "صور" };
  sel.innerHTML = list
    .map((sec) => {
      const t = typeLabel[sec.type] || sec.type;
      return `<option value="${esc(sec.id)}">${esc(sec.title)} (${esc(t)} — #${esc(sec.id)})</option>`;
    })
    .join("");
  if (cleanSelected && list.some((sec) => String(sec.id) === cleanSelected)) {
    sel.value = cleanSelected;
  } else {
    const firstMusic = list.find((sec) => sec.type === "artist");
    sel.value = firstMusic ? firstMusic.id : list[0].id;
  }
}

async function loadSettings() {
  try {
    const s = await api("/api/settings");
    $("#setDefaultLang").value = s.default_lang || "smart-ar";
    $("#setFormat").value = s.filename_format || "{artist} - {title}";
    $("#setCoverFormat").value = s.cover_format || "jpg";
    $("#setMinRes").value = s.min_res || 500;
    $("#setPoll").value = s.watch_poll_interval || 5;
    $("#setStability").value = s.file_stability_seconds || 8;
    $("#setSaveCovers").checked = Boolean(s.save_covers);
    $("#setAlbumPoster").checked = Boolean(s.fetch_album_poster);
    $("#setAutoVideoThumb").checked = s.auto_video_thumbnail !== false;
    $("#setDupDetect").checked = s.duplicate_detection !== false;
    $("#setUpdateAlbum").checked = Boolean(s.update_album);
    $("#setGeminiKey").value = s.gemini_api_key || "";
    const curModel = s.gemini_model || "gemini-flash-latest";
    setGeminiModelOptions([curModel], curModel);
    $("#setGeminiEnabled").checked = Boolean(s.gemini_enabled);
    if (s.gemini_api_key_set) {
      api("/api/settings/gemini-models", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({}),
      })
        .then((res) => {
          if (res && res.ok && Array.isArray(res.models) && res.models.length) {
            setGeminiModelOptions(res.models, $("#setGeminiModel").value || curModel);
          }
        })
        .catch(() => {});
    }
    $("#setTgToken").value = s.telegram_bot_token || "";
    $("#setTgAllowed").value = s.telegram_allowed_users || "";
    $("#setTgNotify").value = s.telegram_notify_chat_id || "";

    $("#setPlexUrl").value = s.plex_url || "";
    $("#setPlexToken").value = s.plex_token || "";
    $("#setPlexScanPath").value = s.plex_scan_path || "";
    $("#setPlexEnabled").checked = Boolean(s.plex_enabled);
    const curPlexSec = s.plex_section_id || "";
    setPlexSectionOptions([], curPlexSec);
    if (s.plex_token_set) {
      api("/api/settings/plex-sections", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({}),
      })
        .then((res) => {
          if (res && res.ok && Array.isArray(res.sections) && res.sections.length) {
            setPlexSectionOptions(res.sections, curPlexSec || res.suggested_section_id);
          }
        })
        .catch(() => {});
    }

    const tg = s.telegram_status || {};
    const tgBadge = $("#tgDetailStatus");
    if (tg.running) {
      tgBadge.textContent = tg.username ? `متصل: @${tg.username}` : "متصل";
      tgBadge.className = "pill ok";
    } else if (tg.configured) {
      tgBadge.textContent = tg.last_error ? `خطأ: ${tg.last_error}` : "غير متصل";
      tgBadge.className = "pill danger";
    } else {
      tgBadge.textContent = "متوقف (بدون توكن)";
      tgBadge.className = "pill";
    }
  } catch (e) {
    showToast(`خطأ في تحميل الإعدادات: ${e.message}`, "error");
  }
}

async function loadYtdlpStatus() {
  try {
    const yt = await api("/api/ytdlp/status");
    $("#ytdlpInfo").innerHTML = `
      <span class="pill ${yt.installed ? "ok" : "warn"}">الإصدار: ${esc(yt.version)}</span>
      <span class="pill ${yt.cookies_present ? "ok" : ""}">Cookies: ${yt.cookies_present ? `موجود (${yt.cookies_size} بايت)` : "غير مرفوع"}</span>
      <span class="pill ${yt.js_runtime ? "info" : "warn"}">JS Runtime: ${yt.js_runtime ? "متاح" : "غير متاح"}</span>
    `;
    $("#deleteCookiesBtn").hidden = !yt.cookies_present;
  } catch (e) {
    $("#ytdlpInfo").innerHTML = `<span class="pill danger">خطأ: ${esc(e.message)}</span>`;
  }
}

/* ---------- Edit Completed Song Dialog ---------- */
let editJobVideoThumbUrl = "";

async function openEditJobDialog(jobId) {
  try {
    const info = await api(`/api/jobs/${jobId}/edit-info`);
    if (!info.can_edit) {
      showToast("لا يمكن تعديل هذا الملف حالياً", "error");
      return;
    }
    $("#editJobId").value = String(jobId);
    $("#editJobFileName").textContent = info.final_name || "";
    $("#editJobArtist").value = info.artist || "";
    $("#editJobTitle").value = info.title || "";
    $("#editJobAlbum").value = info.album || "";
    const covInput = $("#editJobCoverUrl");
    covInput.value = "";
    delete covInput.dataset.localPath;
    $("#editJobSquareCrop").checked = false;
    const thumb = $("#editJobThumb");
    thumb.src = info.cover_preview_url || "";
    thumb.hidden = !info.cover_preview_url;
    $("#editJobAudio").src = info.audio_url || "";
    editJobVideoThumbUrl = info.video_thumbnail_url || "";
    $("#editJobVideoThumbBtn").hidden = !editJobVideoThumbUrl;
    $("#editJobDialog").showModal();
  } catch (err) {
    showToast(`تعذر فتح التعديل: ${err.message}`, "error");
  }
}

function initEditJobDialog() {
  const dialog = $("#editJobDialog");
  if (!dialog) return;
  const covInput = $("#editJobCoverUrl");
  const thumb = $("#editJobThumb");
  const squareCb = $("#editJobSquareCrop");

  dialog.addEventListener("close", () => {
    const audio = $("#editJobAudio");
    if (audio) audio.pause();
  });

  covInput.addEventListener("input", () => {
    delete covInput.dataset.localPath;
    const val = covInput.value.trim();
    if (val) {
      thumb.src = val;
      thumb.hidden = false;
    }
  });

  $("#editJobVideoThumbBtn").addEventListener("click", () => {
    if (!editJobVideoThumbUrl) return;
    delete covInput.dataset.localPath;
    covInput.value = editJobVideoThumbUrl;
    thumb.src = editJobVideoThumbUrl;
    thumb.hidden = false;
    squareCb.checked = true;
    showToast("تم اختيار صورة الفيديو مع القص المربع 1:1", "ok");
  });

  $("#editJobSearchCoverBtn").addEventListener("click", () => {
    const q = `${$("#editJobArtist").value.trim()} ${$("#editJobTitle").value.trim()}`.trim();
    openCoverPicker(q, "smart-ar", (picked) => {
      delete covInput.dataset.localPath;
      covInput.value = picked.cover_url;
      thumb.src = picked.cover_url;
      thumb.hidden = false;
      squareCb.checked = false;
      if (!$("#editJobAlbum").value.trim() && picked.album) $("#editJobAlbum").value = picked.album;
    });
  });

  $("#editJobUploadCover").addEventListener("change", async (e) => {
    const file = e.target.files[0];
    const jobId = $("#editJobId").value;
    if (!file || !jobId) return;
    const fd = new FormData();
    fd.append("file", file);
    try {
      const res = await api(`/api/jobs/${jobId}/upload-cover`, { method: "POST", body: fd });
      covInput.dataset.localPath = res.cover_path;
      covInput.value = res.preview_url;
      thumb.src = res.preview_url;
      thumb.hidden = false;
      showToast("تم رفع الصورة — اضغط حفظ التعديلات", "ok");
    } catch (err) {
      showToast(`فشل رفع الصورة: ${err.message}`, "error");
    } finally {
      e.target.value = "";
    }
  });

  $("#editJobForm").addEventListener("submit", async (e) => {
    e.preventDefault();
    const jobId = $("#editJobId").value;
    if (!jobId) return;
    const btn = $("#editJobSaveBtn");
    btn.disabled = true;
    const origText = btn.textContent;
    btn.textContent = "جاري الحفظ...";
    try {
      await api(`/api/jobs/${jobId}/edit`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          artist: $("#editJobArtist").value.trim(),
          title: $("#editJobTitle").value.trim(),
          album: $("#editJobAlbum").value.trim(),
          cover_url: covInput.dataset.localPath || covInput.value.trim(),
          crop: squareCb.checked ? "square" : "",
        }),
      });
      dialog.close();
      showToast("تم حفظ التعديلات وتحديث الغلاف بنجاح!", "ok");
      loadJobs();
      loadActiveJobs();
      loadStats();
    } catch (err) {
      showToast(`تعذر حفظ التعديلات: ${err.message}`, "error");
    } finally {
      btn.disabled = false;
      btn.textContent = origText;
    }
  });
}

/* ---------- Boot ---------- */
function init() {
  setupDialogFallbacks();
  initThemeSelect();
  initTabs();
  initUpload();
  initEditJobDialog();

  $("#refreshJobsBtn").addEventListener("click", () => { loadStats(); loadJobs(); });
  $("#jobsFilter").addEventListener("change", loadJobs);
  const refreshActiveBtn = $("#refreshActiveJobsBtn");
  if (refreshActiveBtn) refreshActiveBtn.addEventListener("click", () => { loadStats(); loadActiveJobs(); });
  const openJobsTabBtn = $("#openJobsTabBtn");
  if (openJobsTabBtn) {
    openJobsTabBtn.addEventListener("click", () => {
      const f = $("#jobsFilter");
      if (f) f.value = "";
      const t = $("#tab-jobs");
      if (t) selectTab(t);
    });
  }
  for (const cardBtn of $$(".stat-card-btn")) {
    cardBtn.addEventListener("click", () => {
      const scrollId = cardBtn.getAttribute("data-nav-scroll");
      if (scrollId) {
        const el = document.getElementById(scrollId);
        if (el) el.scrollIntoView({ behavior: "smooth", block: "start" });
        return;
      }
      const tabId = cardBtn.getAttribute("data-nav-tab");
      const filter = cardBtn.getAttribute("data-nav-filter");
      if (tabId === "tab-jobs" && filter !== null) {
        const f = $("#jobsFilter");
        if (f) f.value = filter;
      }
      const t = tabId ? document.getElementById(tabId) : null;
      if (t) selectTab(t);
    });
  }
  $("#refreshReviewsBtn").addEventListener("click", loadReviews);
  const refreshDupsBtn = $("#refreshDupsBtn");
  if (refreshDupsBtn) refreshDupsBtn.addEventListener("click", loadDuplicates);
  $("#aiResolveAllBtn").addEventListener("click", async (e) => {
    const cards = $$(".review-card");
    if (!cards.length) {
      showToast("لا توجد أغاني بانتظار المراجعة", "ok");
      return;
    }
    const btn = e.currentTarget;
    const origText = btn.textContent;
    btn.disabled = true;
    btn.textContent = "جاري فحص الكل...";
    let totalResolved = 0;
    let totalCovers = 0;
    let errors = 0;
    try {
      for (const card of cards) {
        const rid = Number(card.getAttribute("data-review-id"));
        try {
          const res = await api(`/api/reviews/${rid}/ai-resolve`, { method: "POST" });
          totalResolved += res.resolved_count || 0;
          totalCovers += res.matched_covers || 0;
        } catch (err) {
          errors += 1;
          showToast(`خطأ في المراجعة #${rid}: ${err.message}`, "error");
        }
      }
      if (errors === 0) {
        showToast(
          `تم فحص الكل بـ Gemini: تم تحليل ${totalResolved} أغنية وإيجاد ${totalCovers} غلاف`,
          totalResolved > 0 ? "ok" : "error"
        );
      }
      loadReviews();
      refreshVisibleJobs();
    } finally {
      btn.disabled = false;
      btn.textContent = origText;
    }
  });

  $("#coverSearchForm").addEventListener("submit", (e) => {
    e.preventDefault();
    runCoverSearch($("#coverSearchInput").value.trim(), $("#coverSearchInput").dataset.lang || "smart-ar");
  });

  $("#addWatchBtn").addEventListener("click", () => openWatchDialog(null));
  $("#scanNowBtn").addEventListener("click", async () => {
    await api("/api/watch-folders/scan", { method: "POST" });
    showToast("تم إطلاق فحص المجلدات فوراً", "ok");
  });

  $("#watchForm").addEventListener("submit", async (e) => {
    e.preventDefault();
    const id = $("#wfId").value;
    const payload = {
      name: $("#wfName").value.trim(),
      path: $("#wfPath").value.trim(),
      mode: $("#wfMode").value,
      lang: $("#wfLang").value,
      output_dir: $("#wfOutput").value.trim() || null,
      review_dir: $("#wfReview").value.trim() || null,
      recursive: $("#wfRecursive").checked,
      save_covers: $("#wfSaveCovers").checked,
      enabled: $("#wfEnabled").checked,
    };
    try {
      if (id) {
        await api(`/api/watch-folders/${id}`, {
          method: "PUT",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(payload),
        });
      } else {
        await api("/api/watch-folders", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(payload),
        });
      }
      $("#watchDialog").close();
      showToast("تم حفظ المجلد المُراقَب", "ok");
      loadWatchFolders();
      loadStats();
    } catch (err) {
      showToast(`خطأ: ${err.message}`, "error");
    }
  });

  for (const btn of $$("[data-browse-target]")) {
    btn.addEventListener("click", () => openBrowser(btn.dataset.browseTarget));
  }
  $("#browseUpBtn").addEventListener("click", () => loadFsDir(browseParentPath));
  $("#browseSelectBtn").addEventListener("click", () => {
    if (browseTargetInput && browseCurrentPath) browseTargetInput.value = browseCurrentPath;
    $("#browseDialog").close();
  });

  $("#settingsForm").addEventListener("submit", async (e) => {
    e.preventDefault();
    const btn = $("#saveSettingsBtn");
    btn.disabled = true;
    try {
      const payload = {
        default_lang: $("#setDefaultLang").value,
        filename_format: $("#setFormat").value.trim(),
        cover_format: $("#setCoverFormat").value,
        min_res: Number($("#setMinRes").value),
        watch_poll_interval: Number($("#setPoll").value),
        file_stability_seconds: Number($("#setStability").value),
        save_covers: $("#setSaveCovers").checked,
        fetch_album_poster: $("#setAlbumPoster").checked,
        auto_video_thumbnail: $("#setAutoVideoThumb").checked,
        duplicate_detection: $("#setDupDetect").checked,
        update_album: $("#setUpdateAlbum").checked,
        gemini_api_key: $("#setGeminiKey").value.trim(),
        gemini_model: $("#setGeminiModel").value.trim(),
        gemini_enabled: $("#setGeminiEnabled").checked,
        telegram_bot_token: $("#setTgToken").value.trim(),
        telegram_allowed_users: $("#setTgAllowed").value.trim(),
        telegram_notify_chat_id: $("#setTgNotify").value.trim(),
        plex_url: $("#setPlexUrl").value.trim(),
        plex_token: $("#setPlexToken").value.trim(),
        plex_section_id: $("#setPlexSection").value,
        plex_scan_path: $("#setPlexScanPath").value.trim(),
        plex_enabled: $("#setPlexEnabled").checked,
      };
      await api("/api/settings", {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      showToast("تم حفظ الإعدادات وتحديث الخدمات!", "ok");
      loadSettings();
      loadStats();
    } catch (err) {
      showToast(`خطأ في الحفظ: ${err.message}`, "error");
    } finally {
      btn.disabled = false;
    }
  });

  $("#fetchGeminiModelsBtn").addEventListener("click", async () => {
    try {
      const res = await api("/api/settings/gemini-models", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          api_key: $("#setGeminiKey").value.trim(),
        }),
      });
      if (res.ok && res.models && res.models.length) {
        setGeminiModelOptions(res.models, $("#setGeminiModel").value);
        $("#setGeminiModel").focus();
        showToast(`تم جلب ${res.models.length} نموذجاً — اختر النموذج من القائمة`, "ok");
      } else {
        showToast(res.message || "لم يتم العثور على نماذج متاحة", "error");
      }
    } catch (err) {
      showToast(`فشل جلب النماذج: ${err.message}`, "error");
    }
  });

  $("#testGeminiBtn").addEventListener("click", async () => {
    try {
      const res = await api("/api/settings/test-gemini", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          api_key: $("#setGeminiKey").value.trim(),
          model: $("#setGeminiModel").value.trim(),
        }),
      });
      if (Array.isArray(res.available_models) && res.available_models.length) {
        setGeminiModelOptions(res.available_models, res.resolved_model || $("#setGeminiModel").value);
      } else if (res.ok && res.resolved_model) {
        setGeminiModelOptions([res.resolved_model], res.resolved_model);
      }
      showToast(res.message, res.ok ? "ok" : "error");
    } catch (err) {
      showToast(`فشل الاختبار: ${err.message}`, "error");
    }
  });

  $("#clearGeminiKeyBtn").addEventListener("click", async () => {
    await api("/api/settings", {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ clear_gemini_api_key: true }),
    });
    showToast("تم مسح مفتاح Gemini", "ok");
    loadSettings();
    loadStats();
  });

  $("#clearTgTokenBtn").addEventListener("click", async () => {
    await api("/api/settings", {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ clear_telegram_bot_token: true }),
    });
    showToast("تم مسح توكن تيليجرام وإيقاف البوت", "ok");
    loadSettings();
    loadStats();
  });

  $("#fetchPlexSectionsBtn").addEventListener("click", async () => {
    try {
      const res = await api("/api/settings/plex-sections", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          plex_url: $("#setPlexUrl").value.trim(),
          plex_token: $("#setPlexToken").value.trim(),
        }),
      });
      if (res.ok && Array.isArray(res.sections) && res.sections.length) {
        setPlexSectionOptions(res.sections, $("#setPlexSection").value || res.suggested_section_id);
        $("#setPlexSection").focus();
        showToast(res.message, "ok");
      } else {
        showToast(res.message || "لم يتم العثور على مكتبات", "error");
      }
    } catch (err) {
      showToast(`خطأ في الاتصال بـ Plex: ${err.message}`, "error");
    }
  });

  $("#refreshPlexNowBtn").addEventListener("click", async () => {
    try {
      const res = await api("/api/settings/plex-refresh", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          plex_url: $("#setPlexUrl").value.trim(),
          plex_token: $("#setPlexToken").value.trim(),
          plex_section_id: $("#setPlexSection").value,
          plex_scan_path: $("#setPlexScanPath").value.trim(),
          force: false,
        }),
      });
      showToast(res.message, res.ok ? "ok" : "error");
      loadStats();
    } catch (err) {
      showToast(`فشل تحديث Plex: ${err.message}`, "error");
    }
  });

  $("#forceRefreshPlexNowBtn").addEventListener("click", async () => {
    try {
      const res = await api("/api/settings/plex-refresh", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          plex_url: $("#setPlexUrl").value.trim(),
          plex_token: $("#setPlexToken").value.trim(),
          plex_section_id: $("#setPlexSection").value,
          plex_scan_path: $("#setPlexScanPath").value.trim(),
          force: true,
        }),
      });
      showToast(res.message, res.ok ? "ok" : "error");
      loadStats();
    } catch (err) {
      showToast(`فشل إجبار تحديث Plex: ${err.message}`, "error");
    }
  });

  $("#clearPlexTokenBtn").addEventListener("click", async () => {
    await api("/api/settings", {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ clear_plex_token: true }),
    });
    showToast("تم مسح توكن Plex وإيقاف التحديث التلقائي", "ok");
    loadSettings();
    loadStats();
  });

  $("#updateYtdlpBtn").addEventListener("click", async (e) => {
    const btn = e.currentTarget;
    btn.disabled = true;
    btn.textContent = "جاري التحديث...";
    try {
      const res = await api("/api/ytdlp/update", { method: "POST" });
      showToast(
        res.ok ? `تم التحديث إلى ${res.after}` : `فشل التحديث: ${res.output}`,
        res.ok ? "ok" : "error"
      );
      loadYtdlpStatus();
      loadStats();
    } catch (err) {
      showToast(`خطأ: ${err.message}`, "error");
    } finally {
      btn.disabled = false;
      btn.textContent = "تحديث yt-dlp الآن";
    }
  });

  $("#cookiesInput").addEventListener("change", async (e) => {
    const file = e.target.files[0];
    if (!file) return;
    const fd = new FormData();
    fd.append("file", file);
    try {
      await api("/api/ytdlp/cookies", { method: "POST", body: fd });
      showToast("تم رفع cookies.txt بنجاح", "ok");
      loadYtdlpStatus();
    } catch (err) {
      showToast(`خطأ: ${err.message}`, "error");
    } finally {
      e.target.value = "";
    }
  });

  $("#deleteCookiesBtn").addEventListener("click", async () => {
    await api("/api/ytdlp/cookies", { method: "DELETE" });
    showToast("تم حذف cookies.txt", "ok");
    loadYtdlpStatus();
  });

  loadStats();
  loadActiveJobs();
  setInterval(() => {
    loadStats();
    refreshVisibleJobs();
  }, 5500);
}

document.addEventListener("DOMContentLoaded", init);
