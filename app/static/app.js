// Small progressive enhancements. The app works without JavaScript except "Add line".
(function () {
  "use strict";

  function num(v) {
    var n = parseFloat(String(v || "").replace(/[$,]/g, ""));
    return isNaN(n) ? 0 : n;
  }
  function fmt(n) {
    return "$" + n.toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  }

  function recalc() {
    var table = document.getElementById("lines");
    if (!table) return;
    var subtotal = 0;
    table.querySelectorAll("tbody tr.line").forEach(function (tr) {
      var t = num(tr.querySelector(".qty").value) * num(tr.querySelector(".price").value);
      subtotal += t;
      tr.querySelector(".line-total").textContent = t ? fmt(t) : "";
    });
    document.querySelectorAll("input.extra").forEach(function (i) { subtotal += num(i.value); });
    var out = document.getElementById("pr-total");
    if (out) out.textContent = fmt(subtotal);
  }

  function toggleSections() {
    var services = document.querySelector('input[name="is_services"]');
    document.querySelectorAll(".only-services").forEach(function (el) { el.hidden = !(services && services.checked); });
    var comp = document.getElementById("competition_type");
    var v = comp ? comp.value : "";
    document.querySelectorAll(".only-competed").forEach(function (el) { el.hidden = v !== "competed"; });
    document.querySelectorAll(".only-justify").forEach(function (el) { el.hidden = !(v === "sole_source" || v === "brand_name"); });
  }

  function toggleCostType() {
    var checked = document.querySelector('input[name="cost_type"]:checked');
    var direct = checked && checked.value === "direct";
    document.querySelectorAll(".only-direct").forEach(function (el) { el.hidden = !direct; });
    document.querySelectorAll(".only-indirect").forEach(function (el) { el.hidden = direct; });
  }

  document.addEventListener("input", function (e) {
    if (e.target.matches(".qty, .price, input.extra")) recalc();
  });
  document.addEventListener("change", function (e) {
    if (e.target.name === "cost_type") toggleCostType();
    if (e.target.name === "is_services" || e.target.id === "competition_type") toggleSections();
  });
  document.addEventListener("click", function (e) {
    var btn = e.target.closest(".remove-line");
    if (btn) {
      var rows = document.querySelectorAll("#lines tbody tr.line");
      if (rows.length > 1) btn.closest("tr").remove();
      else btn.closest("tr").querySelectorAll("input, textarea").forEach(function (i) { i.value = i.classList.contains("uom") ? "EA" : (i.classList.contains("qty") ? "1" : ""); });
      recalc();
    }
    var danger = e.target.closest("button.danger");
    if (danger && !window.confirm("Are you sure? This is recorded in the history.")) e.preventDefault();
  });
  // ---- Required fields ----
  // Fields that must be filled to submit carry `required` (also needed for a draft) or
  // aria-required="true" (needed only to submit, so "Save draft" still works). Each gets a red
  // asterisk after its label text; hidden sections don't count.
  var MARK = '<span class="req" aria-hidden="true">*</span>';

  function isVisible(el) { return !el.closest("[hidden]") && el.type !== "hidden"; }

  function updateConditional() {
    var services = document.querySelector('input[name="is_services"]');
    var loc = document.querySelector("select[data-required-unless-services]");
    if (loc) loc.setAttribute("aria-required", services && services.checked ? "false" : "true");
    var instr = document.querySelector("textarea[data-required-if-remote]");
    if (instr) {
      var opt = loc && loc.selectedOptions[0];
      var remote = !!(opt && opt.hasAttribute("data-remote"));
      instr.setAttribute("aria-required", remote ? "true" : "false");
      document.querySelectorAll(".only-remote").forEach(function (el) { el.hidden = !remote; });
    }
  }

  function markRequired(root) {
    updateConditional();
    root.querySelectorAll("label").forEach(function (label) {
      var ctl = label.querySelector("input, select, textarea");
      if (!ctl || ctl.type === "checkbox" || ctl.type === "radio" || ctl.type === "hidden") return;
      var need = ctl.required || ctl.getAttribute("aria-required") === "true";
      // Labels stack their children, so keep the label words and the asterisk on one line.
      var text = label.querySelector(":scope > .label-text");
      if (!text && need) {
        text = document.createElement("span");
        text.className = "label-text";
        while (label.firstChild && label.firstChild !== ctl) text.appendChild(label.firstChild);
        label.insertBefore(text, ctl);
      }
      var mark = text && text.querySelector(":scope > .req");
      if (need && !mark) text.insertAdjacentHTML("beforeend", MARK);
      else if (!need && mark) mark.remove();
    });
  }

  function blank(el) {
    if (el.type === "radio") return !document.querySelector('input[name="' + el.name + '"]:checked');
    var v = (el.value || "").trim();
    if (!v) return true;
    if (el.dataset.min && parseFloat(v) < parseFloat(el.dataset.min)) return true;
    if (el.dataset.minlength && v.length < parseInt(el.dataset.minlength, 10)) return true;
    return false;
  }

  function lineIsEmpty(tr) {
    // Blank extra rows are ignored when saving, so they don't need filling in.
    var used = false;
    tr.querySelectorAll("input, textarea").forEach(function (i) {
      if (i.type === "hidden" || i.classList.contains("qty") || i.classList.contains("uom")) return;
      if ((i.value || "").trim()) used = true;
    });
    return !used && document.querySelectorAll("#lines tbody tr.line").length > 1;
  }

  function message(el) {
    if (el.dataset.min) return "Required: at least " + el.dataset.min + ".";
    if (el.dataset.minlength) return "Required: at least " + el.dataset.minlength + " characters.";
    return el.tagName === "SELECT" || el.type === "radio" ? "Required: choose one." : "Required.";
  }

  function clearMissing(el) {
    var host = el.closest("label, td, .radio-row");
    if (!host) return;
    host.classList.remove("missing");
    var m = host.querySelector(".field-msg");
    if (m) m.remove();
    el.removeAttribute("aria-invalid");
  }

  function checkRequired(form) {
    updateConditional();
    var first = null, count = 0, seenRadio = {};
    form.querySelectorAll("[required], [aria-required='true']").forEach(function (el) {
      if (!/^(INPUT|SELECT|TEXTAREA)$/.test(el.tagName) || !isVisible(el)) return;
      if (el.type === "radio") { if (seenRadio[el.name]) return; seenRadio[el.name] = true; }
      var tr = el.closest("tr.line");
      if (tr && lineIsEmpty(tr)) return;
      clearMissing(el);
      if (!blank(el)) return;
      var host = el.type === "radio" ? el.closest(".radio-row") : el.closest("label, td");
      if (!host) return;
      host.classList.add("missing");
      el.setAttribute("aria-invalid", "true");
      host.insertAdjacentHTML("beforeend", '<span class="field-msg">' + message(el) + "</span>");
      count += 1;
      first = first || el;
    });
    var banner = form.querySelector(".missing-banner");
    if (banner) banner.remove();
    if (first) {
      form.insertAdjacentHTML("afterbegin", '<div class="flash error missing-banner" role="alert" tabindex="-1">' +
        count + (count === 1 ? " required field is" : " required fields are") +
        " empty. They are outlined in red below. Fill them in, or use Save draft to finish later.</div>");
      form.querySelector(".missing-banner").focus();
      first.scrollIntoView({ block: "center" });
      return false;
    }
    return true;
  }

  document.addEventListener("click", function (e) {
    var btn = e.target.closest('button[name="action"][value="submit"]');
    if (btn && btn.form && !checkRequired(btn.form)) e.preventDefault();
  });
  document.addEventListener("input", function (e) { if (e.target.closest(".missing")) clearMissing(e.target); });
  document.addEventListener("change", function (e) {
    if (e.target.closest(".missing")) clearMissing(e.target);
    if (e.target.name === "is_services" || e.target.name === "location_id") markRequired(document);
  });

  document.addEventListener("htmx:afterSwap", function (e) { recalc(); markRequired(e.target); });
  document.addEventListener("DOMContentLoaded", function () {
    toggleCostType(); toggleSections(); recalc(); markRequired(document);
  });
})();
