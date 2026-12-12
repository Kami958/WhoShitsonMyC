/* 用户反馈与一次性 UI 偏好调研逻辑（新版 web_v2 与旧版 web 共用）。
 *
 * 原则：
 * - 一次性 UI 偏好提问位于「设置 → 界面」最上方，提交成功或点「不再提示」后持久化
 *   ui_feedback_v1_done=true，新版与旧版界面共享该标记，不再重复打扰。
 * - 独立「设置 → 反馈」页签可随时提交问题反馈/功能建议/界面体验/其他。
 * - 表单控件全部带 data-ignore-dirty="1"，避免触发设置页“未保存修改”误报。
 * - 严格按交互后校验（:user-invalid）并同步 aria-invalid 与动态 aria-describedby。
 */

(function initFeedbackModule() {
  const GITHUB_ISSUES_URL = "https://github.com/Kami958/WhoShitsonMyC/issues";
  let _bound = false;
  let _surveySubmitting = false;
  let _generalSubmitting = false;

  function _t(key, fallback) {
    if (typeof t === "function") {
      const val = t(key);
      if (val && val !== key) return val;
    }
    return fallback;
  }

  function _notify(msg, isError) {
    if (typeof toast === "function") {
      toast(msg, !!isError);
    }
  }

  function _detectRunningUiVersion() {
    // 新版 web_v2 页面带 #uiCustomTitlebarChk，旧版 web 不带
    if (document.getElementById("uiCustomTitlebarChk")) return "v2";
    return "v1";
  }

  function _setStatus(el, text, kind) {
    if (!el) return;
    const msg = String(text || "").trim();
    el.textContent = msg;
    el.classList.toggle("hidden", !msg);
    el.classList.toggle("is-error", kind === "error");
    el.classList.toggle("is-ok", kind === "ok");
  }

  function _linkFieldError(el, shown) {
    if (!el || !el.dataset || !el.dataset.error) return;
    const errId = el.dataset.error;
    const ids = (el.getAttribute("aria-describedby") || "")
      .split(/\s+/)
      .filter((id) => id && id !== errId);
    if (shown) ids.push(errId);
    if (ids.length) el.setAttribute("aria-describedby", ids.join(" "));
    else el.removeAttribute("aria-describedby");
  }

  function _syncMessageFieldAria(el, forceValidate) {
    if (!el) return true;
    const trimmedLen = String(el.value || "").trim().length;
    if (trimmedLen >= 2) {
      el.setCustomValidity("");
    } else if (trimmedLen > 0) {
      el.setCustomValidity(_t("fbMessageError", "请填写至少 2 个字的反馈内容。"));
    } else {
      el.setCustomValidity("");
    }
    const valid = el.validity.valid && trimmedLen >= 2;
    let showError = false;
    if (forceValidate) {
      showError = !valid;
    } else {
      try {
        showError = el.matches(":user-invalid");
      } catch (_) {
        showError = !valid;
      }
    }
    el.classList.toggle("is-user-invalid", showError);
    el.setAttribute("aria-invalid", showError ? "true" : "false");
    _linkFieldError(el, showError);
    const errEl = el.dataset && el.dataset.error ? document.getElementById(el.dataset.error) : null;
    if (errEl) errEl.classList.toggle("is-visible", showError);
    return valid;
  }

  function _updateCharCount() {
    const input = document.getElementById("fbMessageInput");
    const counter = document.getElementById("fbMessageCount");
    if (!input || !counter) return;
    const max = Number(input.getAttribute("maxlength")) || 2000;
    const len = String(input.value || "").length;
    counter.textContent = `${len} / ${max}`;
  }

  function syncFeedbackUi(settingsObj) {
    const d = settingsObj || (typeof state === "object" && state ? state._settings : null) || {};
    const done = Boolean(d.ui_feedback_v1_done);
    const card = document.getElementById("uiFeedbackSurveyCard");
    if (card) {
      card.classList.toggle("hidden", done);
    }
    _setStatus(document.getElementById("uiSurveyStatus"), "", null);
    _setStatus(document.getElementById("fbSubmitStatus"), "", null);
    _updateCharCount();
    _bindOnce();
  }

  function _bindOnce() {
    if (_bound) return;
    const surveyCard = document.getElementById("uiFeedbackSurveyCard");
    const dismissBtn = document.getElementById("uiSurveyDismissBtn");
    const generalForm = document.getElementById("generalFeedbackForm");
    const msgInput = document.getElementById("fbMessageInput");
    const githubBtn = document.getElementById("fbOpenGithubBtn");
    if (!surveyCard && !generalForm) return;
    _bound = true;

    if (surveyCard) {
      const choiceBtns = Array.from(surveyCard.querySelectorAll("[data-ui-survey-choice]"));
      choiceBtns.forEach((btn) => {
        btn.addEventListener("click", async () => {
          if (_surveySubmitting) return;
          const choice = String(btn.getAttribute("data-ui-survey-choice") || "").trim();
          const statusEl = document.getElementById("uiSurveyStatus");
          if (!choice) return;
          if (!state || !state.api || typeof state.api.submit_feedback !== "function") {
            _setStatus(statusEl, "反馈接口未就绪，请稍后重试", "error");
            return;
          }
          _surveySubmitting = true;
          choiceBtns.forEach((b) => { b.disabled = true; });
          _setStatus(statusEl, "", null);
          try {
            const res = await state.api.submit_feedback({
              kind: "ui_survey",
              survey: "ui_v1",
              choice,
              reason: "",
              ui_version: _detectRunningUiVersion(),
              lang: (state && state.lang) || "zh",
            });
            if (!res || !res.ok) {
              _setStatus(
                statusEl,
                (res && res.error) || "提交失败，请检查网络后重试",
                "error"
              );
              return;
            }
            if (state && state._settings) state._settings.ui_feedback_v1_done = true;
            surveyCard.classList.add("hidden");
            _notify(_t("uiSurveyThanks", "感谢你的反馈！已记录你的界面偏好"), false);
          } catch (err) {
            _setStatus(statusEl, String(err), "error");
          } finally {
            _surveySubmitting = false;
            choiceBtns.forEach((b) => { b.disabled = false; });
          }
        });
      });
    }

    if (dismissBtn) {
      dismissBtn.addEventListener("click", async () => {
        const card = document.getElementById("uiFeedbackSurveyCard");
        if (card) card.classList.add("hidden");
        if (state && state._settings) state._settings.ui_feedback_v1_done = true;
        try {
          if (state && state.api && typeof state.api.dismiss_ui_feedback === "function") {
            await state.api.dismiss_ui_feedback();
          }
        } catch (_) {
          // 本地关闭不阻断界面
        }
        _notify(_t("uiSurveyDismissedToast", "已关闭提问，之后仍可在「反馈」页签随时留言"), false);
      });
    }

    if (msgInput) {
      msgInput.setAttribute("aria-invalid", "false");
      msgInput.addEventListener("input", () => {
        _updateCharCount();
        if (msgInput.getAttribute("aria-invalid") === "true" || msgInput.classList.contains("is-user-invalid")) {
          _syncMessageFieldAria(msgInput, false);
        }
      });
      msgInput.addEventListener("blur", () => {
        if (String(msgInput.value || "").length > 0) {
          _syncMessageFieldAria(msgInput, true);
        }
      });
    }

    if (generalForm) {
      generalForm.addEventListener("submit", async (e) => {
        e.preventDefault();
        if (_generalSubmitting) return;
        const statusEl = document.getElementById("fbSubmitStatus");
        const submitBtn = document.getElementById("fbSubmitBtn");
        const contactInput = document.getElementById("fbContactInput");
        const catChecked = generalForm.querySelector('input[name="fbCategory"]:checked');
        const category = catChecked ? catChecked.value : "other";

        const okMsg = _syncMessageFieldAria(msgInput, true);
        if (!okMsg) {
          if (msgInput) msgInput.focus();
          return;
        }
        if (!state || !state.api || typeof state.api.submit_feedback !== "function") {
          _setStatus(statusEl, "反馈接口未就绪，请稍后重试", "error");
          return;
        }

        _generalSubmitting = true;
        const origLabel = submitBtn ? submitBtn.textContent : "";
        if (submitBtn) {
          submitBtn.disabled = true;
          submitBtn.textContent = _t("fbSubmitting", "提交中……");
        }
        _setStatus(statusEl, "", null);
        try {
          const res = await state.api.submit_feedback({
            kind: "general",
            category,
            message: String(msgInput.value || "").trim(),
            contact: contactInput ? String(contactInput.value || "").trim() : "",
            ui_version: _detectRunningUiVersion(),
            lang: (state && state.lang) || "zh",
          });
          if (!res || !res.ok) {
            _setStatus(
              statusEl,
              (res && res.error) || "提交失败，请检查网络后重试",
              "error"
            );
            return;
          }
          const savedContact = contactInput ? contactInput.value : "";
          const savedCategory = category;
          // 使用 form.reset() 清除浏览器内部的 :user-invalid 交互态，避免清空必填文本框后立即亮红框
          generalForm.reset();
          if (contactInput && savedContact) contactInput.value = savedContact;
          const catRadio = generalForm.querySelector(`input[name="fbCategory"][value="${savedCategory}"]`);
          if (catRadio) catRadio.checked = true;
          if (msgInput) {
            msgInput.setCustomValidity("");
            msgInput.classList.remove("is-user-invalid");
            msgInput.setAttribute("aria-invalid", "false");
            _linkFieldError(msgInput, false);
            const errEl = document.getElementById("fbMessageError");
            if (errEl) errEl.classList.remove("is-visible");
          }
          _updateCharCount();
          const okText = _t("fbSubmitOk", "反馈已送达，感谢你的建议！");
          _setStatus(statusEl, okText, "ok");
          _notify(okText, false);
        } catch (err) {
          _setStatus(statusEl, String(err), "error");
        } finally {
          _generalSubmitting = false;
          if (submitBtn) {
            submitBtn.disabled = false;
            submitBtn.textContent = origLabel || _t("fbSubmitBtn", "提交反馈");
          }
        }
      });
    }

    if (githubBtn) {
      githubBtn.addEventListener("click", async () => {
        if (!state || !state.api || typeof state.api.open_url !== "function") return;
        try {
          const res = await state.api.open_url(GITHUB_ISSUES_URL);
          if (res && res.error) _notify(res.error, true);
        } catch (err) {
          _notify(String(err), true);
        }
      });
    }
  }

  window.syncFeedbackUi = syncFeedbackUi;
  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", _bindOnce);
  } else {
    _bindOnce();
  }
})();
