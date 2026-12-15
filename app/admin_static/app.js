/* Афиша Балашихи — мелкая клиентская логика админки (vanilla, без зависимостей).
   Всё прогрессивное: без JS формы и кнопки работают как обычные POST. */
(function () {
  "use strict";

  /* ---------- toasts ---------- */
  function dismiss(t) {
    if (!t || t.classList.contains("leaving")) return;
    t.classList.add("leaving");
    setTimeout(function () { t.remove(); }, 350);
  }
  document.querySelectorAll(".toast").forEach(function (t, i) {
    var close = t.querySelector(".toast-close");
    if (close) close.addEventListener("click", function () { dismiss(t); });
    var ms = t.classList.contains("toast-error") ? 8000 : 4200;
    var timer = setTimeout(function () { dismiss(t); }, ms + i * 400);
    t.addEventListener("mouseenter", function () { clearTimeout(timer); });
    t.addEventListener("mouseleave", function () { timer = setTimeout(function () { dismiss(t); }, 2000); });
  });

  /* ---------- confirm before delete ---------- */
  var dlg = document.getElementById("confirm-dialog");
  document.querySelectorAll("form[data-confirm]").forEach(function (form) {
    form.addEventListener("submit", function (ev) {
      if (form.dataset.confirmed === "1") return;
      var text = form.getAttribute("data-confirm");
      if (!dlg || typeof dlg.showModal !== "function") {
        if (!window.confirm(text)) ev.preventDefault();
        return;
      }
      ev.preventDefault();
      dlg.querySelector(".confirm-text").textContent = text;
      // Per-form overrides keep the dialog honest: a broadcast confirmation
      // must not look like a destructive delete.
      dlg.querySelector("#confirm-title").textContent =
        form.getAttribute("data-confirm-title") || "Подтвердить действие";
      dlg.querySelector(".confirm-ok").textContent =
        form.getAttribute("data-confirm-ok") || "Подтвердить";
      dlg.returnValue = "";
      dlg.showModal();
      dlg.addEventListener("close", function onClose() {
        dlg.removeEventListener("close", onClose);
        if (dlg.returnValue === "ok") {
          form.dataset.confirmed = "1";
          form.submit();
        }
      });
    });
  });
  if (dlg) {
    dlg.addEventListener("click", function (e) { if (e.target === dlg) dlg.close("cancel"); });
  }

  /* ---------- auto-submit filters ---------- */
  document.querySelectorAll("[data-autosubmit]").forEach(function (el) {
    el.addEventListener("change", function () { el.form && el.form.submit(); });
  });

  /* ---------- password reveal ---------- */
  document.querySelectorAll("[data-pw-toggle]").forEach(function (btn) {
    btn.addEventListener("click", function () {
      var input = btn.parentElement.querySelector("input");
      var show = input.type === "password";
      input.type = show ? "text" : "password";
      var label = show ? "Скрыть пароль" : "Показать пароль";
      btn.setAttribute("aria-label", label);
      btn.setAttribute("data-tip", label);
      btn.querySelector("use").setAttribute("href", show ? "#i-eye-off" : "#i-eye");
    });
  });

  /* ---------- soft validation ---------- */
  function fieldOf(input) { return input.closest(".field"); }
  function check(input) {
    var f = fieldOf(input);
    if (!f) return true;
    var ok = input.checkValidity();
    if (ok && input.name === "ends_at" && input.value) {
      var start = input.form.querySelector('[name="starts_at"]');
      if (start && start.value && input.value < start.value) ok = false;
    }
    if (ok && input.name === "age_from" || ok && input.name === "age_to") {
      ok = Array.prototype.every.call(f.querySelectorAll("input"), function (i) { return i.checkValidity(); });
    }
    f.classList.toggle("invalid", !ok);
    return ok;
  }
  document.querySelectorAll("form[data-validate]").forEach(function (form) {
    var inputs = form.querySelectorAll("input:not([type=checkbox]), textarea, select");
    inputs.forEach(function (input) {
      input.addEventListener("blur", function () { if (input.value || fieldOf(input) && fieldOf(input).classList.contains("invalid")) check(input); });
      input.addEventListener("input", function () {
        var f = fieldOf(input);
        if (f && f.classList.contains("invalid")) check(input);
      });
    });
    form.addEventListener("submit", function (ev) {
      var firstBad = null;
      inputs.forEach(function (input) { if (!check(input) && !firstBad) firstBad = input; });
      if (firstBad) {
        ev.preventDefault();
        firstBad.scrollIntoView({ behavior: "smooth", block: "center" });
        setTimeout(function () { firstBad.focus({ preventScroll: true }); }, 250);
      }
    });
  });

  /* ---------- sport input: новое значение в справочнике ---------- */
  var sport = document.querySelector("[data-sport-input]");
  if (sport) {
    var sportHint = sport.closest(".field").querySelector("[data-sport-hint]");
    var known = (sport.getAttribute("data-known") || "").split("|").filter(Boolean);
    var baseText = sportHint ? sportHint.textContent : "";
    var checkSport = function () {
      if (!sportHint) return;
      var v = sport.value.trim().toLowerCase();
      if (v && known.indexOf(v) === -1) {
        sportHint.textContent = "✨ «" + sport.value.trim() + "» — новый вид спорта, добавится в справочник и появится в фильтрах бота";
        sportHint.classList.add("hint-new");
      } else {
        sportHint.textContent = baseText;
        sportHint.classList.remove("hint-new");
      }
    };
    sport.addEventListener("input", checkSport);
    sport.addEventListener("change", checkSport);
    checkSport();
  }

  /* ---------- тип события: блок только для массовых ---------- */
  var typeSel = document.querySelector("[data-type-select]");
  var blockField = document.querySelector("[data-block-field]");
  if (typeSel && blockField) {
    // Don't hide the field silently: a disabled-but-visible state with the
    // hint text explains WHY there's no block picker (Anna 2026-12-15:
    // "can't find the block selector" — it was hidden with no explanation).
    var compNote = document.createElement("span");
    compNote.className = "hint";
    compNote.textContent = "Блок не нужен: соревнования идут в боте отдельной веткой, без разделов физкультуры";
    compNote.style.display = "none";
    blockField.parentNode.insertBefore(compNote, blockField.nextSibling);
    var syncBlock = function () {
      var mass = typeSel.value === "mass";
      blockField.hidden = !mass;
      compNote.style.display = mass ? "none" : "";
    };
    typeSel.addEventListener("change", syncBlock);
    syncBlock();
  }

  /* ---------- повторы: режим + даты вручную ---------- */
  var recKind = document.querySelector("[data-rec-kind]");
  if (recKind) {
    var recFields = document.querySelectorAll("[data-rec-show]");
    var syncRec = function () {
      recFields.forEach(function (el) {
        var modes = (el.getAttribute("data-rec-show") || "").split(" ");
        el.hidden = modes.indexOf(recKind.value) === -1;
      });
    };
    recKind.addEventListener("change", syncRec);
    syncRec();
  }
  var mdList = document.querySelector("[data-manual-list]");
  var mdInput = document.querySelector("[data-manual-input]");
  var mdAdd = document.querySelector("[data-manual-add]");
  if (mdList && mdInput && mdAdd) {
    mdList.addEventListener("click", function (e) {
      var del = e.target.closest(".md-del");
      if (del) del.parentNode.remove();
    });
    mdAdd.addEventListener("click", function () {
      var v = mdInput.value;
      if (!v) { mdInput.focus(); return; }
      var dup = Array.prototype.some.call(
        mdList.querySelectorAll("input[name=manual_dates]"), function (i) { return i.value === v; });
      if (dup) return;
      var chip = document.createElement("span");
      chip.className = "md-chip";
      var hidden = document.createElement("input");
      hidden.type = "hidden"; hidden.name = "manual_dates"; hidden.value = v;
      var del = document.createElement("button");
      del.type = "button"; del.className = "md-del"; del.setAttribute("aria-label", "Убрать дату");
      del.textContent = "\u00d7";
      chip.appendChild(hidden);
      chip.appendChild(document.createTextNode(v.replace("T", " ")));
      chip.appendChild(del);
      mdList.appendChild(chip);
      mdInput.value = "";
    });
  }

  /* ---------- phone input: мягкая маска +7 ---------- */
  document.querySelectorAll('input[type="tel"]').forEach(function (input) {
    input.addEventListener("focus", function () {
      if (!input.value.trim()) input.value = "+7 ";
    });
    input.addEventListener("blur", function () {
      if (input.value.trim() === "+7") input.value = "";
    });
  });

  /* ---------- live bot preview (mirrors app/bot/ui.py:event_card) ---------- */
  var form = document.querySelector("form[data-preview-source]");
  var out = document.querySelector("[data-preview-text]");
  if (form && out) {
    var pad = function (n) { return String(n).padStart(2, "0"); };
    var parse = function (v) {
      var m = /^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2})/.exec(v || "");
      return m ? { y: m[1], mo: m[2], d: m[3], h: m[4], mi: m[5] } : null;
    };
    var val = function (n) {
      var el = form.elements[n];
      return el ? String(el.value || "").trim() : "";
    };
    var render = function () {
      var lines = ["🎫 " + (val("title") || "Название события"), ""];
      var s = parse(val("starts_at"));
      var when = s ? s.d + "." + s.mo + "." + s.y + " " + s.h + ":" + s.mi : "дата и время";
      var e = parse(val("ends_at"));
      if (e) when += " — " + e.d + "." + e.mo + " " + e.h + ":" + e.mi;
      lines.push("🕐 " + when);
      if (val("location")) lines.push("📍 " + val("location"));
      if (val("district")) lines.push("🏘 Район: " + val("district"));
      var free = form.elements["is_free"] && form.elements["is_free"].checked;
      if (free) lines.push("💰 Бесплатно");
      else if (val("price")) lines.push("💰 " + val("price"));
      if (val("participation")) lines.push("📝 Участие: " + val("participation"));
      var lo = val("age_from"), hi = val("age_to"), age = "";
      if (lo && hi) { var a = +lo, b = +hi; age = Math.min(a, b) + "-" + Math.max(a, b); }
      else if (lo || hi) age = lo || hi;
      if (age) lines.push("👤 Возраст: " + age);
      if (val("audience")) lines.push("👥 " + val("audience"));
      if (val("organizer")) lines.push("🏛 " + val("organizer"));
      if (val("contact")) lines.push("☎️ " + val("contact"));
      var link = val("registration") || val("url");
      if (link) lines.push("🔗 " + link);
      if (val("description")) lines.push("", val("description"));
      out.textContent = lines.join("\n");
    };
    form.addEventListener("input", render);
    form.addEventListener("change", render);

    var priceField = form.querySelector("[data-price-field]");
    var freeBox = form.elements["is_free"];
    var syncPrice = function () {
      if (priceField && freeBox) priceField.style.opacity = freeBox.checked ? ".55" : "";
    };
    if (freeBox) freeBox.addEventListener("change", syncPrice);
    syncPrice();
  }
})();
