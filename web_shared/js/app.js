/* 事件绑定与启动 */
"use strict";

function wireEvents() {
  $("#newScanBtn").onclick = newScan;
  if ($("#compareBtn")) $("#compareBtn").onclick = doCompare;
  $("#swapBtn").onclick = swapPick;
  $("#clearPickBtn").onclick = clearPick;
  $("#cancelScanBtn").onclick = () => state.api.cancel_scan();
  if ($("#themeToggle")) $("#themeToggle").onclick = toggleTheme;
  $("#langToggle").onclick = () => setLang(LANG === "zh" ? "en" : "zh");
  if ($("#githubBtn")) $("#githubBtn").onclick = openGitHub;
  $("#openDirBtn").onclick = openSnapshotDir;
  $("#refreshSnapsBtn").onclick = refreshSnapshots;
  $("#importSnapsBtn").onclick = importSnapshots;
  const newFolderBtn = $("#newFolderBtn");
  if (newFolderBtn) newFolderBtn.onclick = () => openCreateFolderDialog();
  $("#settingsBtn").onclick = openSettings;
  if (typeof window.wsmcRunShellInits === "function") {
    window.wsmcRunShellInits();
  }
  const scheduleBtn = $("#scheduleBtn");
  if (scheduleBtn) scheduleBtn.onclick = () => openScheduleDialog();
  if (typeof wireDirWatchUi === "function") wireDirWatchUi();
  const scheduleCloseBtn = $("#scheduleCloseBtn");
  if (scheduleCloseBtn) scheduleCloseBtn.onclick = () => closeScheduleDialog();
  const scheduleDoneBtn = $("#scheduleDoneBtn");
  if (scheduleDoneBtn) scheduleDoneBtn.onclick = () => closeScheduleDialog();
  const scheduleOverlay = $("#scheduleOverlay");
  if (scheduleOverlay) {
    scheduleOverlay.onclick = (e) => {
      if (e.target === scheduleOverlay) closeScheduleDialog();
    };
  }
  const noteSave = $("#noteSaveBtn");
  if (noteSave) {
    noteSave.onclick = () => {
      // 立刻禁用，防止连点；真正写盘在 saveNoteDialog 里异步
      noteSave.disabled = true;
      const input = $("#noteInput");
      if (input) input.disabled = true;
      saveNoteDialog(input ? input.value : "");
    };
  }
  const noteCancel = $("#noteCancelBtn");
  if (noteCancel) noteCancel.onclick = closeNoteDialog;
  const noteClose = $("#noteCloseBtn");
  if (noteClose) noteClose.onclick = closeNoteDialog;
  const noteOverlay = $("#noteOverlay");
  if (noteOverlay) {
    noteOverlay.onclick = (e) => {
      if (e.target === noteOverlay) closeNoteDialog();
    };
  }
  // 跳过目录列表弹窗
  const skippedClose = $("#skippedCloseBtn");
  if (skippedClose) skippedClose.onclick = closeSkippedOverlay;
  const skippedDone = $("#skippedDoneBtn");
  if (skippedDone) skippedDone.onclick = closeSkippedOverlay;
  const skippedOverlay = $("#skippedOverlay");
  if (skippedOverlay) {
    skippedOverlay.onclick = (e) => {
      if (e.target === skippedOverlay) closeSkippedOverlay();
    };
  }
  const noteInput = $("#noteInput");
  if (noteInput) {
    noteInput.addEventListener("keydown", (e) => {
      if (e.key === "Enter" && (e.ctrlKey || e.metaKey)) {
        e.preventDefault();
        saveNoteDialog(noteInput.value);
      }
    });
  }
  const folderSave = $("#folderSaveBtn");
  if (folderSave) {
    folderSave.onclick = () => submitFolderDialog();
  }
  const folderCancel = $("#folderCancelBtn");
  if (folderCancel) folderCancel.onclick = closeFolderDialog;
  const folderClose = $("#folderCloseBtn");
  if (folderClose) folderClose.onclick = closeFolderDialog;
  const folderOverlay = $("#folderOverlay");
  if (folderOverlay) {
    folderOverlay.onclick = (e) => {
      if (e.target === folderOverlay) closeFolderDialog();
    };
  }
  const folderNameInput = $("#folderNameInput");
  if (folderNameInput) {
    folderNameInput.addEventListener("keydown", (e) => {
      if (e.key === "Enter") {
        e.preventDefault();
        submitFolderDialog();
      }
    });
  }
  $("#settingsCloseBtn").onclick = closeSettingsDiscarding;
  // 「完成」才统一提交；✕ / Esc 关闭丢弃草稿（点遮罩不关闭）
  $("#settingsDoneBtn").onclick = () => applySettingsAndClose();
  document.querySelectorAll("#settingsOverlay .settings-tab[data-settings-tab]").forEach((btn) => {
    btn.onclick = () => switchSettingsTab(btn.getAttribute("data-settings-tab"));
  });
  wireSettingsSearch();
  document.querySelectorAll(".js-copy-ai-setup").forEach((btn) => {
    btn.addEventListener("click", (e) => {
      e.preventDefault();
      copyAiSetupPrompt();
    });
  });
  for (const el of document.querySelectorAll('input[name="closeActionSetting"]')) {
    el.onchange = () => {
      if (typeof _syncCloseActionSettingWarn === "function") _syncCloseActionSettingWarn();
    };
  }
  const trayKeepAliveChk = $("#trayKeepAliveChk");
  if (trayKeepAliveChk) {
    trayKeepAliveChk.onchange = (e) => {
      if (_settingsDraft) _settingsDraft.tray_keep_alive = !!e.target.checked;
    };
  }
  // 设置说明问号：点击展开/收起（悬停说明靠 title）
  document.querySelectorAll(".settings-q").forEach((btn) => {
    btn.onclick = (e) => {
      e.preventDefault();
      e.stopPropagation();
      toggleSettingsHelp(btn);
    };
  });
  // 控件只改草稿，不写后端
  const compressChk = $("#compressChk");
  if (compressChk) {
    compressChk.onchange = (e) => {
      if (_settingsDraft) _settingsDraft.compress_snapshots = !!e.target.checked;
    };
  }
  const mftChk = $("#mftChk");
  if (mftChk) {
    mftChk.onchange = (e) => {
      if (_settingsDraft) _settingsDraft.use_mft = !!e.target.checked;
    };
  }
  const uiThemeSel = $("#uiThemeSel");
  if (uiThemeSel) uiThemeSel.onchange = onUiThemeChange;
  for (const el of document.querySelectorAll('input[name="sizeSource"]')) {
    el.onchange = onSizeSourceChange;
  }
  const uiParentBgChk = $("#uiParentBgChk");
  if (uiParentBgChk) {
    uiParentBgChk.onchange = (e) => {
      if (_settingsDraft) _settingsDraft.ui_parent_row_bg = !!e.target.checked;
    };
  }
  const uiParentDimChk = $("#uiParentDimChk");
  if (uiParentDimChk) {
    uiParentDimChk.onchange = (e) => {
      if (_settingsDraft) _settingsDraft.ui_parent_row_dim = !!e.target.checked;
    };
  }
  const uiHoverOutlineChk = $("#uiHoverOutlineChk");
  if (uiHoverOutlineChk) {
    uiHoverOutlineChk.onchange = (e) => {
      if (_settingsDraft) _settingsDraft.ui_hover_group_outline = !!e.target.checked;
    };
  }
  const uiHoverGroupMin = $("#uiHoverGroupMin");
  if (uiHoverGroupMin) {
    uiHoverGroupMin.onchange = (e) => {
      if (_settingsDraft) {
        _settingsDraft.ui_hover_group_min = _normalizeHoverGroupMin(e.target.value);
        e.target.value = String(_settingsDraft.ui_hover_group_min);
      }
    };
  }
  const cliConfirmTimeoutInput = $("#cliConfirmTimeoutInput");
  if (cliConfirmTimeoutInput) {
    cliConfirmTimeoutInput.onchange = (e) => {
      const v = _normalizeCliConfirmTimeout(e.target.value);
      e.target.value = String(v);
      if (_settingsDraft) _settingsDraft.cli_confirm_timeout = v;
    };
  }
  const uiTreeGuideChk = $("#uiTreeGuideChk");
  if (uiTreeGuideChk) {
    uiTreeGuideChk.onchange = (e) => {
      if (_settingsDraft) _settingsDraft.ui_tree_guide = !!e.target.checked;
    };
  }
  const uiParentSepChk = $("#uiParentSepChk");
  if (uiParentSepChk) {
    uiParentSepChk.onchange = (e) => {
      if (_settingsDraft) _settingsDraft.ui_parent_sep = !!e.target.checked;
    };
  }
  const uiMultiselectExitChk = $("#uiMultiselectExitChk");
  if (uiMultiselectExitChk) {
    uiMultiselectExitChk.onchange = (e) => {
      if (_settingsDraft) _settingsDraft.ui_multiselect_exit_after_add = !!e.target.checked;
    };
  }
  const uiMultiselectDoubleEscChk = $("#uiMultiselectDoubleEscChk");
  if (uiMultiselectDoubleEscChk) {
    uiMultiselectDoubleEscChk.onchange = (e) => {
      if (_settingsDraft) _settingsDraft.ui_multiselect_double_esc = !!e.target.checked;
    };
  }
  const dataFolderChoose = $("#dataFolderChooseBtn");
  if (dataFolderChoose) dataFolderChoose.onclick = chooseDataFolder;
  const dataFolderOpen = $("#dataFolderOpenBtn");
  if (dataFolderOpen) dataFolderOpen.onclick = openDataFolder;
  const snapDirChoose = $("#snapDirChooseBtn");
  if (snapDirChoose) snapDirChoose.onclick = chooseSnapDir;
  const snapDirReset = $("#snapDirResetBtn");
  if (snapDirReset) snapDirReset.onclick = resetSnapDirDraft;
  const snapDirOpen = $("#snapDirOpenBtn");
  if (snapDirOpen) snapDirOpen.onclick = openSnapshotDir;
  const resetSettingsBtn = $("#resetSettingsBtn");
  if (resetSettingsBtn) resetSettingsBtn.onclick = () => resetSettingsToDefaults();
  const logRefresh = $("#logRefreshBtn");
  if (logRefresh) logRefresh.onclick = () => refreshLogView();
  const logClear = $("#logClearBtn");
  if (logClear) logClear.onclick = () => clearAppLog();
  const logExport = $("#logExportBtn");
  if (logExport) logExport.onclick = () => exportAppLog();
  const checkUpdateBtn = $("#checkUpdateBtn");
  if (checkUpdateBtn) checkUpdateBtn.onclick = () => checkForUpdates();
  const openReleaseBtn = $("#openReleaseBtn");
  if (openReleaseBtn) openReleaseBtn.onclick = () => openReleasePage();
  const blacklistAddBtn = $("#blacklistAddBtn");
  if (blacklistAddBtn) blacklistAddBtn.onclick = () => addBlacklistFromForm();
  const blacklistRemoveBtn = $("#blacklistRemoveBtn");
  if (blacklistRemoveBtn) blacklistRemoveBtn.onclick = () => removeBlacklistSelected();
  const blacklistPickBtn = $("#blacklistPickBtn");
  if (blacklistPickBtn) blacklistPickBtn.onclick = () => pickBlacklistFolder();
  const blacklistResetBtn = $("#blacklistResetBtn");
  if (blacklistResetBtn) blacklistResetBtn.onclick = () => resetBlacklistDraft();
  const uninstallBtn = $("#uninstallBtn");
  if (uninstallBtn) uninstallBtn.onclick = () => openUninstallDialog();
  const uninstallCancel = $("#uninstallCancelBtn");
  if (uninstallCancel) uninstallCancel.onclick = () => closeUninstallDialog();
  const uninstallClose = $("#uninstallDialogCloseBtn");
  if (uninstallClose) uninstallClose.onclick = () => closeUninstallDialog();
  const uninstallConfirm = $("#uninstallConfirmBtn");
  if (uninstallConfirm) uninstallConfirm.onclick = () => confirmUninstallCleanup();
  const uninstallDoneOk = $("#uninstallDoneOkBtn");
  if (uninstallDoneOk) uninstallDoneOk.onclick = () => finishUninstallAndQuit();
  const importOk = $("#importOkBtn");
  if (importOk) importOk.onclick = closeImportResultDialog;
  const importClose = $("#importCloseBtn");
  if (importClose) importClose.onclick = closeImportResultDialog;
  const importOverlay = $("#importOverlay");
  if (importOverlay) {
    importOverlay.onclick = (e) => {
      if (e.target === importOverlay) closeImportResultDialog();
    };
  }
  const confirmOk = $("#confirmOkBtn");
  if (confirmOk) confirmOk.onclick = () => closeConfirmDialog(true);
  const confirmCancel = $("#confirmCancelBtn");
  if (confirmCancel) confirmCancel.onclick = () => closeConfirmDialog(false);
  const confirmClose = $("#confirmCloseBtn");
  if (confirmClose) confirmClose.onclick = () => closeConfirmDialog(false);
  const confirmOverlay = $("#confirmOverlay");
  if (confirmOverlay) {
    confirmOverlay.onclick = (e) => {
      if (e.target === confirmOverlay) closeConfirmDialog(false);
    };
  }
  const closeChoiceOk = $("#closeChoiceOkBtn");
  if (closeChoiceOk) closeChoiceOk.onclick = () => submitCloseChoiceDialog();
  const closeChoiceCancel = $("#closeChoiceCancelBtn");
  if (closeChoiceCancel) closeChoiceCancel.onclick = () => closeCloseChoiceDialog();
  const closeChoiceClose = $("#closeChoiceCloseBtn");
  if (closeChoiceClose) closeChoiceClose.onclick = () => closeCloseChoiceDialog();
  const closeChoiceOverlay = $("#closeChoiceOverlay");
  if (closeChoiceOverlay) {
    closeChoiceOverlay.onclick = (e) => {
      if (e.target === closeChoiceOverlay) closeCloseChoiceDialog();
    };
  }
  const autoStartChk = $("#autoStartChk");
  if (autoStartChk) {
    autoStartChk.onchange = (e) => handleAutoStartToggle(!!e.target.checked);
  }
  const autoStartFixPathBtn = $("#autoStartFixPathBtn");
  if (autoStartFixPathBtn) {
    autoStartFixPathBtn.onclick = () => fixAutoStartPath();
  }
  const autoStartRemoveBtn = $("#autoStartRemoveBtn");
  if (autoStartRemoveBtn) {
    autoStartRemoveBtn.onclick = () => markAutoStartRemovedInDraft();
  }
  const taskConfirmOk = $("#taskConfirmOkBtn");
  if (taskConfirmOk) taskConfirmOk.onclick = () => confirmRegisterAutoStart();
  const taskConfirmCancel = $("#taskConfirmCancelBtn");
  if (taskConfirmCancel) taskConfirmCancel.onclick = () => closeTaskConfirmDialog();
  const taskConfirmClose = $("#taskConfirmCloseBtn");
  if (taskConfirmClose) taskConfirmClose.onclick = () => closeTaskConfirmDialog();
  const taskConfirmOverlay = $("#taskConfirmOverlay");
  if (taskConfirmOverlay) {
    taskConfirmOverlay.onclick = (e) => {
      if (e.target === taskConfirmOverlay) closeTaskConfirmDialog();
    };
  }
  const schedAddBtn = $("#schedAddBtn");
  if (schedAddBtn) schedAddBtn.onclick = () => openScheduleForm(null);
  const schedEmptyAddBtn = $("#schedEmptyAddBtn");
  if (schedEmptyAddBtn) schedEmptyAddBtn.onclick = () => openScheduleForm(null);
  const schedSwitchTrayBtn = $("#schedSwitchTrayBtn");
  if (schedSwitchTrayBtn) {
    schedSwitchTrayBtn.onclick = () => {
      if (typeof switchCloseActionToTray === "function") {
        switchCloseActionToTray(schedSwitchTrayBtn);
      }
    };
  }
  const schedBrowseBtn = $("#schedBrowseBtn");
  if (schedBrowseBtn) schedBrowseBtn.onclick = () => browseScheduleRoot();
  const schedFormCancelBtn = $("#schedFormCancelBtn");
  if (schedFormCancelBtn) schedFormCancelBtn.onclick = () => closeScheduleForm();
  const schedFormSaveBtn = $("#schedFormSaveBtn");
  if (schedFormSaveBtn) schedFormSaveBtn.onclick = () => saveScheduleForm();
  for (const el of document.querySelectorAll('input[name="schedKindRadio"]')) {
    el.onchange = () => {
      showScheduleFormError("");
      syncScheduleFormUi();
    };
  }
  const schedModeSel = $("#schedModeSel");
  if (schedModeSel) {
    schedModeSel.onchange = () => {
      showScheduleFormError("");
      syncScheduleFormUi();
    };
  }
  const schedUnitSel = $("#schedUnitSel");
  if (schedUnitSel) {
    schedUnitSel.onchange = () => {
      showScheduleFormError("");
      syncScheduleIntervalRange();
      const valInput = $("#schedHoursInput");
      if (valInput) {
        const cur = Number(valInput.value);
        const lo = Number(valInput.min) || 1;
        const hi = Number(valInput.max) || 168;
        if (!Number.isFinite(cur) || cur < lo) {
          valInput.value = String(schedUnitSel.value === "minute" ? 30 : lo);
        } else if (cur > hi) {
          valInput.value = String(hi);
        }
      }
    };
  }

  const storageChoose = $("#storageRecoveryChooseBtn");
  if (storageChoose) storageChoose.onclick = chooseStorageRecoveryFolder;
  const storageSnap = $("#storageRecoverySnapBtn");
  if (storageSnap) storageSnap.onclick = chooseStorageRecoverySnapshotFolder;
  const storageOpen = $("#storageRecoveryOpenBtn");
  if (storageOpen) storageOpen.onclick = openStorageRecoveryPath;
  const storageQuit = $("#storageRecoveryQuitBtn");
  if (storageQuit) storageQuit.onclick = quitFromStorageRecovery;

  const legacyOpen = $("#legacyDataOpenBtn");
  if (legacyOpen) legacyOpen.onclick = openLegacyDataPath;
  const legacyLater = $("#legacyDataLaterBtn");
  if (legacyLater) legacyLater.onclick = hideLegacyData;
  const legacyImport = $("#legacyDataImportBtn");
  if (legacyImport) legacyImport.onclick = importLegacyData;

  const legacyKeepCurrent = $("#legacyConflictKeepCurrentBtn");
  if (legacyKeepCurrent) legacyKeepCurrent.onclick = () => _setAllLegacyChoices("current");
  const legacyKeepLegacy = $("#legacyConflictKeepLegacyBtn");
  if (legacyKeepLegacy) legacyKeepLegacy.onclick = () => _setAllLegacyChoices("legacy");
  const legacyConflictCancel = $("#legacyConflictCancelBtn");
  if (legacyConflictCancel) legacyConflictCancel.onclick = hideLegacyConflicts;
  const legacyConflictStart = $("#legacyConflictStartBtn");
  if (legacyConflictStart) legacyConflictStart.onclick = startLegacyImport;

  $("#pickOld").onclick = (e) => openDropdown("old", e.currentTarget);
  $("#pickNew").onclick = (e) => openDropdown("new", e.currentTarget);

  const sortMenuBtn = $("#sortMenuBtn");
  if (sortMenuBtn) {
    sortMenuBtn.onclick = (e) => {
      e.stopPropagation();
      openSummaryMenu("sort", e.currentTarget);
    };
  }
  const filterMenuBtn = $("#filterMenuBtn");
  if (filterMenuBtn) {
    filterMenuBtn.onclick = (e) => {
      e.stopPropagation();
      openSummaryMenu("filter", e.currentTarget);
    };
  }
  const collapseAllBtn = $("#collapseAllBtn");
  if (collapseAllBtn) {
    collapseAllBtn.onclick = (e) => {
      e.stopPropagation();
      collapseAllTree();
    };
  }
  const gotoPathBtn = $("#gotoPathBtn");
  if (gotoPathBtn) {
    gotoPathBtn.onclick = (e) => {
      e.stopPropagation();
      openGotoPathDialog();
    };
  }
  const gotoPathSave = $("#gotoPathSaveBtn");
  if (gotoPathSave) {
    gotoPathSave.onclick = () => submitGotoPath();
  }
  const gotoPathCancel = $("#gotoPathCancelBtn");
  if (gotoPathCancel) gotoPathCancel.onclick = closeGotoPathDialog;
  const gotoPathClose = $("#gotoPathCloseBtn");
  if (gotoPathClose) gotoPathClose.onclick = closeGotoPathDialog;
  const gotoPathOverlay = $("#gotoPathOverlay");
  if (gotoPathOverlay) {
    gotoPathOverlay.onclick = (e) => {
      if (e.target === gotoPathOverlay) closeGotoPathDialog();
    };
  }
  const gotoPathInput = $("#gotoPathInput");
  if (gotoPathInput) {
    gotoPathInput.addEventListener("keydown", (e) => {
      if (e.key === "Enter") {
        e.preventDefault();
        submitGotoPath();
      }
      if (e.key === "Escape") closeGotoPathDialog();
    });
  }

  const treeMultiSelectBtn = $("#treeMultiSelectBtn");
  if (treeMultiSelectBtn) {
    treeMultiSelectBtn.onclick = (e) => {
      e.stopPropagation();
      if (typeof toggleTreeMultiSelectMode === "function") toggleTreeMultiSelectMode();
    };
    // 初始态
    if (typeof setTreeMultiSelectMode === "function") {
      setTreeMultiSelectMode(!!state.treeMultiSelect);
    }
  }
  const treeSelectAddPendingBtn = $("#treeSelectAddPendingBtn");
  if (treeSelectAddPendingBtn) {
    treeSelectAddPendingBtn.onclick = () => {
      const nodes = typeof selectedTreeNodes === "function" ? selectedTreeNodes() : [];
      if (!nodes.length) {
        toastWarn(t("treeSelectNeed"));
        return;
      }
      if (typeof addCompareNodesToPending === "function") {
        addCompareNodesToPending(nodes);
        if (typeof clearTreeSelection === "function") clearTreeSelection();
        if (typeof exitTreeMultiSelectAfterPendingAdd === "function") {
          exitTreeMultiSelectAfterPendingAdd();
        }
      }
    };
  }
  const treeSelectAllBtn = $("#treeSelectAllBtn");
  if (treeSelectAllBtn) {
    treeSelectAllBtn.onclick = () => {
      if (typeof toggleSelectAllVisibleTreeNodes === "function") toggleSelectAllVisibleTreeNodes();
    };
  }
  const treeSelectClearBtn = $("#treeSelectClearBtn");
  if (treeSelectClearBtn) {
    treeSelectClearBtn.onclick = () => {
      const hadAny = typeof treeSelectionCount === "function" && treeSelectionCount() > 0;
      if (typeof clearTreeSelection === "function") clearTreeSelection();
      if (!hadAny && typeof setTreeMultiSelectMode === "function") setTreeMultiSelectMode(false);
    };
  }
  const snapSortMenuBtn = $("#snapSortMenuBtn");
  if (snapSortMenuBtn) {
    snapSortMenuBtn.onclick = (e) => {
      e.stopPropagation();
      openSummaryMenu("snapSort", e.currentTarget);
    };
  }

  const treeSearchToggle = $("#treeSearchToggle");
  if (treeSearchToggle) {
    treeSearchToggle.onclick = (e) => {
      e.stopPropagation();
      const wrap = $("#treeSearchWrap");
      if (wrap && wrap.classList.contains("is-open")) {
        const input = $("#treeSearchInput");
        if (input) input.focus();
      } else {
        openTreeSearch({ focus: true });
      }
    };
  }
  const treeSearchInput = $("#treeSearchInput");
  if (treeSearchInput) {
    const _ensureOpenOnInteract = () => {
      const wrap = $("#treeSearchWrap");
      if (wrap && !wrap.classList.contains("is-open")) {
        openTreeSearch({ focus: false });
      }
    };
    treeSearchInput.addEventListener("focus", _ensureOpenOnInteract);
    treeSearchInput.addEventListener("click", _ensureOpenOnInteract);
    treeSearchInput.addEventListener("input", () => onTreeSearchInput());
    treeSearchInput.addEventListener("keydown", (e) => {
      if (e.key === "Enter") {
        e.preventDefault();
        runTreeSearch(treeSearchInput.value);
        syncTreeSearchChrome();
      } else if (e.key === "Escape") {
        e.preventDefault();
        // 有内容先清空结果与输入；已空则收起
        if (String(treeSearchInput.value || "").trim() || _searchQuery) {
          clearTreeSearch();
          treeSearchInput.focus();
        } else {
          collapseTreeSearch();
        }
      }
    });
  }
  const treeSearchClear = $("#treeSearchClear");
  if (treeSearchClear) {
    treeSearchClear.onclick = (e) => {
      e.stopPropagation();
      clearTreeSearch();
      openTreeSearch({ focus: true });
    };
  }
  const searchMoreBtn = $("#searchMoreBtn");
  if (searchMoreBtn) {
    searchMoreBtn.onclick = () => loadMoreTreeSearch();
  }
  const searchCloseBtn = $("#searchCloseBtn");
  if (searchCloseBtn) {
    searchCloseBtn.onclick = (e) => {
      e.stopPropagation();
      // 关闭结果面板并收起搜索框
      collapseTreeSearch({ clear: true });
    };
  }
  const searchSortBtn = $("#searchSortBtn");
  if (searchSortBtn) {
    searchSortBtn.onclick = (e) => {
      e.stopPropagation();
      openSummaryMenu("searchSort", e.currentTarget);
    };
  }
  const searchCaseChk = $("#searchCaseChk");
  if (searchCaseChk) {
    searchCaseChk.onchange = () => setSearchOption("case", searchCaseChk.checked);
  }
  const searchExactChk = $("#searchExactChk");
  if (searchExactChk) {
    searchExactChk.onchange = () => setSearchOption("exact", searchExactChk.checked);
  }
  const searchUnchangedChk = $("#searchUnchangedChk");
  if (searchUnchangedChk) {
    searchUnchangedChk.onchange = () => setSearchOption("unchanged", searchUnchangedChk.checked);
  }

  for (const item of document.querySelectorAll(".ctx-item:not(.folder-ctx-item)")) {
    item.onclick = () => ctxCommand(item.dataset.cmd);
  }
  for (const item of document.querySelectorAll(".folder-ctx-item")) {
    item.onclick = () => folderCtxCommand(item.dataset.cmd);
  }

  // 点击空白关闭下拉与右键菜单
  document.addEventListener("click", (e) => {
    const dd = $("#dropdown");
    if (!dd.classList.contains("hidden") &&
        !dd.contains(e.target) &&
        !e.target.closest(".pick")) {
      if (typeof closeDropdown === "function") closeDropdown();
      else dd.classList.add("hidden");
    }
    if (!e.target.closest(".ctx-menu")) {
      closeCtxMenu();
      closeFolderCtxMenu();
    }
    if (
      !e.target.closest(".summary-icon-btn") &&
      !e.target.closest(".rd-icon-btn") &&
      !e.target.closest(".search-tool-btn") &&
      !e.target.closest(".icon-menu")
    ) {
      closeSummaryMenus();
    }
    // 搜索框展开且为空、无结果时，点外部收起
    const wrap = $("#treeSearchWrap");
    if (
      wrap &&
      wrap.classList.contains("is-open") &&
      !wrap.contains(e.target) &&
      !e.target.closest("#searchPanel")
    ) {
      const input = $("#treeSearchInput");
      const empty = !input || !String(input.value || "").trim();
      if (empty && !_searchQuery) collapseTreeSearch();
    }
  });
  document.addEventListener("keydown", (e) => {
    if ((e.ctrlKey || e.metaKey) && !e.altKey && (e.key === "f" || e.key === "F")) {
      const so = $("#settingsOverlay");
      const settingsOpen = !!(so && !so.classList.contains("hidden"));
      const blockedByTop =
        !!($("#confirmOverlay") && !$("#confirmOverlay").classList.contains("hidden")) ||
        !!($("#uninstallOverlay") && !$("#uninstallOverlay").classList.contains("hidden")) ||
        !!($("#uninstallDoneOverlay") && !$("#uninstallDoneOverlay").classList.contains("hidden")) ||
        !!($("#pathPickerDialog") && $("#pathPickerDialog").open);
      if (settingsOpen && !blockedByTop) {
        const inp = $("#settingsSearchInput");
        if (inp) {
          e.preventDefault();
          inp.focus();
          if (typeof inp.select === "function") inp.select();
          return;
        }
      }
    }
    if (e.key === "Escape") {
      const ppDlg = $("#pathPickerDialog");
      if (ppDlg && ppDlg.open) return;
      const dwDlg = $("#dirWatchDialog");
      if (dwDlg && dwDlg.open) return;
      closeCtxMenu();
      closeFolderCtxMenu();
      closeSummaryMenus();
      if (typeof closeDropdown === "function") closeDropdown();
      if (window.wsmcEvents && typeof window.wsmcEvents.emit === "function") {
        window.wsmcEvents.emit("escape-pressed");
      }
      const co = $("#confirmOverlay");
      if (co && !co.classList.contains("hidden")) {
        closeConfirmDialog(false);
        return;
      }
      const cco = $("#closeChoiceOverlay");
      if (cco && !cco.classList.contains("hidden")) {
        closeCloseChoiceDialog();
        return;
      }
      const tco = $("#taskConfirmOverlay");
      if (tco && !tco.classList.contains("hidden")) {
        closeTaskConfirmDialog();
        return;
      }
      const io = $("#importOverlay");
      if (io && !io.classList.contains("hidden")) {
        closeImportResultDialog();
        return;
      }
      const fo = $("#folderOverlay");
      if (fo && !fo.classList.contains("hidden")) {
        closeFolderDialog();
        return;
      }
      const no = $("#noteOverlay");
      if (no && !no.classList.contains("hidden")) {
        closeNoteDialog();
        return;
      }
      const ro = $("#remigrateOverlay");
      if (ro && !ro.classList.contains("hidden")) {
        closeRemigrateDialog();
        return;
      }
      const so = $("#settingsOverlay");
      if (so && !so.classList.contains("hidden")) {
        if (hasActiveSettingsSearch()) {
          clearSettingsSearch({ restoreTab: true, focusInput: false });
          return;
        }
        closeSettingsDiscarding();
        return;
      }
      const sco = $("#scheduleOverlay");
      if (sco && !sco.classList.contains("hidden")) {
        closeScheduleDialog();
        return;
      }
      const v2wDlg = $("#v2WelcomeDialog");
      const v2wOv = $("#v2WelcomeOverlay");
      if ((v2wDlg && v2wDlg.open) || (v2wOv && !v2wOv.classList.contains("hidden"))) {
        if (typeof window.closeV2WelcomeDialog === "function") {
          window.closeV2WelcomeDialog();
          return;
        }
      }
      // 没有弹窗要关时才轮到多选的连按两下 Esc
      if (typeof handleTreeMultiSelectEscape === "function") handleTreeMultiSelectEscape();
    }
  });

  // 主题按钮文案占位；不调 set_theme，等 reconcileLang 读完 YAML 再同步
  applyThemeButton(false);
  setFilter(state.filter);
  syncSummaryToolButtons();
  wireSidebarResizer();
  restoreSearchPanelHeight();
  wireSearchPanelResizer();
}

// ---- 左侧栏宽度拖拽（仅改布局，向右变宽挤压对比树，不改窗口） ----

const _SIDEBAR_W_MIN = 180;
const _SIDEBAR_W_MAX = 520;
const _SIDEBAR_W_DEFAULT = 250;
const _SIDEBAR_W_KEY = "wsmc.sidebarWidth";

function applySidebarWidth(px) {
  const side = $("#sidebar");
  if (!side) return _SIDEBAR_W_DEFAULT;
  let w = Math.round(Number(px));
  if (!Number.isFinite(w)) w = _SIDEBAR_W_DEFAULT;
  w = Math.max(_SIDEBAR_W_MIN, Math.min(_SIDEBAR_W_MAX, w));
  // 用 CSS 变量一次写入，避免频繁读布局
  document.documentElement.style.setProperty("--sidebar-w", w + "px");
  side.style.width = w + "px";
  return w;
}

function restoreSidebarWidth() {
  try {
    const raw = localStorage.getItem(_SIDEBAR_W_KEY);
    if (raw != null && raw !== "") {
      applySidebarWidth(raw);
      return;
    }
  } catch (e) {}
  applySidebarWidth(_SIDEBAR_W_DEFAULT);
}


const _SEARCH_PANEL_H_KEY = "wsmc.searchPanelH";
const _SEARCH_PANEL_H_DEFAULT = 260;
const _SEARCH_PANEL_H_MIN = 120;

function applySearchPanelHeight(px) {
  const n = Math.max(_SEARCH_PANEL_H_MIN, Math.min(Math.round(px), 900));
  document.documentElement.style.setProperty("--search-panel-h", n + "px");
  const panel = $("#searchPanel");
  if (panel) panel.style.height = n + "px";
  return n;
}

function restoreSearchPanelHeight() {
  try {
    const raw = localStorage.getItem(_SEARCH_PANEL_H_KEY);
    const n = raw ? parseInt(raw, 10) : _SEARCH_PANEL_H_DEFAULT;
    if (Number.isFinite(n) && n > 0) applySearchPanelHeight(n);
    else applySearchPanelHeight(_SEARCH_PANEL_H_DEFAULT);
  } catch (e) {
    applySearchPanelHeight(_SEARCH_PANEL_H_DEFAULT);
  }
}

function wireSearchPanelResizer() {
  const handle = $("#searchPanelResizer");
  const panel = $("#searchPanel");
  if (!handle || !panel) return;

  let dragging = false;
  let startY = 0;
  let startH = 0;
  let pendingH = 0;
  let raf = 0;

  const getMaxH = () => {
    const main = document.querySelector(".main");
    return main && main.clientHeight > 0
      ? Math.max(_SEARCH_PANEL_H_MIN, Math.floor(main.clientHeight * 0.7))
      : 900;
  };

  const onMove = (e) => {
    if (!dragging) return;
    const dy = e.clientY - startY;
    // 拖底边：向下拉增高
    pendingH = startH + dy;
    if (raf) return;
    raf = requestAnimationFrame(() => {
      raf = 0;
      // 不超过主区 70%
      const maxH = getMaxH();
      const h = Math.max(_SEARCH_PANEL_H_MIN, Math.min(pendingH, maxH));
      applySearchPanelHeight(h);
    });
  };

  const onUp = () => {
    if (!dragging) return;
    dragging = false;
    handle.classList.remove("is-dragging");
    document.body.classList.remove("is-search-panel-resizing");
    window.removeEventListener("pointermove", onMove);
    window.removeEventListener("pointerup", onUp);
    window.removeEventListener("pointercancel", onUp);
    if (raf) {
      cancelAnimationFrame(raf);
      raf = 0;
    }
    const maxH = getMaxH();
    const rawH = Number.isFinite(pendingH) ? pendingH : startH;
    const h = applySearchPanelHeight(
      Math.max(_SEARCH_PANEL_H_MIN, Math.min(rawH, maxH))
    );
    try {
      localStorage.setItem(_SEARCH_PANEL_H_KEY, String(h));
    } catch (e) {}
  };

  handle.addEventListener("pointerdown", (e) => {
    if (e.button != null && e.button !== 0) return;
    e.preventDefault();
    e.stopPropagation();
    dragging = true;
    startY = e.clientY;
    const rectH = Math.round(panel.getBoundingClientRect().height);
    const applied = parseInt(
      getComputedStyle(document.documentElement).getPropertyValue("--search-panel-h"),
      10
    );
    startH =
      (rectH > 0 ? rectH : (Number.isFinite(applied) && applied > 0 ? applied : 0)) ||
      _SEARCH_PANEL_H_DEFAULT;
    pendingH = startH;
    handle.classList.add("is-dragging");
    document.body.classList.add("is-search-panel-resizing");
    try {
      handle.setPointerCapture(e.pointerId);
    } catch (err) {}
    window.addEventListener("pointermove", onMove, { passive: true });
    window.addEventListener("pointerup", onUp);
    window.addEventListener("pointercancel", onUp);
  });
}

function wireSidebarResizer() {
  const handle = $("#sidebarResizer");
  const side = $("#sidebar");
  if (!handle || !side) return;

  restoreSidebarWidth();

  let dragging = false;
  let startX = 0;
  let startW = 0;
  let raf = 0;
  let pendingW = 0;

  const flush = () => {
    raf = 0;
    if (!dragging) return;
    applySidebarWidth(pendingW);
  };

  const onMove = (e) => {
    if (!dragging) return;
    pendingW = startW + (e.clientX - startX);
    if (!raf) raf = requestAnimationFrame(flush);
  };

  const onUp = () => {
    if (!dragging) return;
    dragging = false;
    document.body.classList.remove("is-sidebar-resizing");
    window.removeEventListener("pointermove", onMove);
    window.removeEventListener("pointerup", onUp);
    window.removeEventListener("pointercancel", onUp);
    if (raf) {
      cancelAnimationFrame(raf);
      raf = 0;
    }
    const w = applySidebarWidth(pendingW || startW);
    try {
      localStorage.setItem(_SIDEBAR_W_KEY, String(w));
    } catch (e) {}
  };

  handle.addEventListener("pointerdown", (e) => {
    if (e.button != null && e.button !== 0) return;
    e.preventDefault();
    dragging = true;
    startX = e.clientX;
    // 用已应用宽度，避免 getBoundingClientRect 触发额外布局抖动
    const applied = parseInt(
      getComputedStyle(document.documentElement).getPropertyValue("--sidebar-w"),
      10
    );
    startW =
      (Number.isFinite(applied) && applied > 0
        ? applied
        : side.offsetWidth) || _SIDEBAR_W_DEFAULT;
    pendingW = startW;
    document.body.classList.add("is-sidebar-resizing");
    try {
      handle.setPointerCapture(e.pointerId);
    } catch (err) {}
    window.addEventListener("pointermove", onMove, { passive: true });
    window.addEventListener("pointerup", onUp);
    window.addEventListener("pointercancel", onUp);
  });
}

// ---- 启动骨架屏兜底、1.2.5 新版欢迎弹窗与自动扫描运行态同步 ----

function _ensureBootSkeletonHidden() {
  if (typeof window !== "undefined" && typeof window.hideBootSkeleton === "function") {
    try {
      window.hideBootSkeleton();
    } catch (_) {}
  }
  try {
    const bootSkel = document.getElementById("bootSkeleton");
    if (bootSkel && bootSkel.parentElement) bootSkel.remove();
    document.querySelectorAll(".snap-skeleton, .boot-skeleton").forEach((el) => {
      if (el && el.parentElement) el.remove();
    });
  } catch (_) {}
}

function _maybeShowV2WelcomeDialog() {
  const isV2 =
    typeof document !== "undefined" &&
    document.documentElement &&
    document.documentElement.dataset &&
    document.documentElement.dataset.ui === "v2";
  if (!isV2) return false;
  if (!state._settings || state._settings.should_show_v2_welcome !== true) return false;
  // 若已有更高优先级弹窗（如安全提示或数据恢复）打开，避免强行叠窗
  try {
    if (document.querySelectorAll(".overlay:not(.hidden), dialog[open]").length > 0) {
      return false;
    }
  } catch (_) {}
  if (typeof window !== "undefined" && typeof window.openV2WelcomeDialog === "function") {
    try {
      window.openV2WelcomeDialog();
      return true;
    } catch (_) {}
  }
  return false;
}

let _schedRunningToastEl = null;
let _schedRunningToastRun = null;
let _schedRunningToastRunKey = "";
const _schedDismissedRunKeys = new Set();

function _scheduleRunKey(run) {
  if (!run || typeof run !== "object") return "";
  const rid = Number(run.run_id || run.schedule_run_id || 0);
  if (Number.isFinite(rid) && rid > 0) return `run:${rid}`;
  const tid = String(run.task_id || run.schedule_task_id || "").trim();
  if (tid) return `task:${tid}`;
  const p = String(run.path || run.root || "").trim().toLowerCase();
  return p ? `path:${p}` : "active";
}

function _syncRunningScheduleRuns(runs) {
  const next = Array.isArray(runs) ? runs.filter((r) => r && typeof r === "object") : [];
  state._runningScheduleRuns = next;
  const btn = $("#scheduleBtn");
  if (btn) btn.classList.toggle("is-running", next.length > 0);
  return next;
}

function _dismissScheduleRunningToast(byUser) {
  if (byUser && _schedRunningToastRunKey) {
    _schedDismissedRunKeys.add(_schedRunningToastRunKey);
  }
  const el = _schedRunningToastEl;
  _schedRunningToastEl = null;
  _schedRunningToastRun = null;
  _schedRunningToastRunKey = "";
  if (el && el.isConnected) {
    if (typeof _dismissToast === "function") _dismissToast(el);
    else el.remove();
  }
}

async function _requestCancelScheduleRun(run, stopBtn) {
  if (!state.api) return;
  const rid = Number((run && (run.run_id || run.schedule_run_id)) || 0) || null;
  const tid = (run && (run.task_id || run.schedule_task_id)) ? String(run.task_id || run.schedule_task_id) : null;
  if (stopBtn) {
    stopBtn.disabled = true;
    stopBtn.textContent = t("schedStoppingBtn");
  }
  let res = null;
  try {
    if (typeof state.api.cancel_schedule_run === "function") {
      res = await state.api.cancel_schedule_run(rid, tid);
    } else if (typeof state.api.cancel_scan === "function") {
      res = await state.api.cancel_scan();
    }
  } catch (err) {
    res = { error: String((err && err.message) || err || "") };
  }
  if (res && res.error) {
    if (stopBtn && stopBtn.isConnected) {
      stopBtn.disabled = false;
      stopBtn.textContent = t("schedStopScanBtn");
    }
    toast(t("schedStopFailed", res.error), true);
    return;
  }
  if (res && Array.isArray(res.running_runs)) {
    _syncRunningScheduleRuns(res.running_runs);
  }
  if (res && res.cancelled === false && res.matched === false) {
    toast(t("schedStopNoneRunning"));
  } else if (run && run.phase === "countdown") {
    toast(t("schedStopSuccess"));
  }
  _notifyScheduleStateChanged("schedule-cancel-requested", res || {});
}

function _attachScheduleToastActions(toastEl, run, opts) {
  if (!toastEl) return;
  const runKey = _scheduleRunKey(run);
  const existing = toastEl.querySelector(".sched-toast-actions");
  if (existing) existing.remove();

  const wrap = document.createElement("span");
  wrap.className = "toast-actions sched-toast-actions";

  const viewBtn = document.createElement("button");
  viewBtn.type = "button";
  viewBtn.className = "btn-ghost compact toast-act-btn sched-toast-btn sched-toast-view-btn";
  viewBtn.textContent = t("schedViewProgressBtn");
  viewBtn.onclick = (e) => {
    e.stopPropagation();
    if (typeof openScheduleDialog === "function") openScheduleDialog();
  };
  wrap.appendChild(viewBtn);

  const stopBtn = document.createElement("button");
  stopBtn.type = "button";
  stopBtn.className = "btn-ghost compact toast-act-btn sched-toast-btn sched-toast-stop-btn";
  const cancelling = !!(run && run.phase === "cancelling");
  stopBtn.disabled = cancelling;
  stopBtn.textContent = t(cancelling ? "schedStoppingBtn" : "schedStopScanBtn");
  stopBtn.onclick = (e) => {
    e.stopPropagation();
    _requestCancelScheduleRun(run, stopBtn);
  };
  wrap.appendChild(stopBtn);

  const closeBtn = toastEl.querySelector(".toast-close");
  if (closeBtn && closeBtn.parentElement === toastEl) {
    toastEl.insertBefore(wrap, closeBtn);
  } else {
    toastEl.appendChild(wrap);
  }

  // 手动关闭 Toast 仅隐藏本条提示，绝不中止后台自动扫描
  if (closeBtn && !closeBtn._schedDismissBound) {
    closeBtn._schedDismissBound = true;
    closeBtn.addEventListener("click", () => {
      if (runKey) _schedDismissedRunKeys.add(runKey);
      if (_schedRunningToastEl === toastEl) {
        _schedRunningToastEl = null;
        _schedRunningToastRun = null;
        _schedRunningToastRunKey = "";
      }
    });
  }
  if (opts && opts.trackRunning) {
    _schedRunningToastEl = toastEl;
    _schedRunningToastRun = run;
    _schedRunningToastRunKey = runKey;
  }
}

function _formatScheduleRunningToastText(run) {
  const rid = Number((run && (run.run_id || run.schedule_run_id)) || 0);
  const label = Number.isFinite(rid) && rid > 0 ? t("snapAutoRunTag", rid) : "";
  const path = String((run && (run.path || run.root)) || "").trim();
  return t("schedRunningToast", label, path);
}

function _showOrUpdateScheduleRunningToast(run) {
  if (!run || typeof run !== "object") {
    _dismissScheduleRunningToast(false);
    return;
  }
  const runKey = _scheduleRunKey(run);
  if (runKey && _schedDismissedRunKeys.has(runKey)) return;
  const text = _formatScheduleRunningToastText(run);
  if (
    _schedRunningToastEl &&
    _schedRunningToastEl.isConnected &&
    !_schedRunningToastEl._toastLeaving &&
    _schedRunningToastRunKey === runKey
  ) {
    _schedRunningToastRun = Object.assign({}, _schedRunningToastRun || {}, run);
    const textEl = _schedRunningToastEl.querySelector(".toast-text");
    if (textEl) textEl.textContent = text;
    _attachScheduleToastActions(_schedRunningToastEl, _schedRunningToastRun, { trackRunning: true });
    return;
  }
  _dismissScheduleRunningToast(false);
  if (typeof toast !== "function") return;
  const el = toast(text, "info", { sticky: true, noHoverPause: true });
  if (!el) return;
  el.classList.add("sched-running-toast");
  _attachScheduleToastActions(el, run, { trackRunning: true });
}

function _refreshScheduleRunningToastI18n() {
  if (!_schedRunningToastEl || !_schedRunningToastEl.isConnected || !_schedRunningToastRun) return;
  const textEl = _schedRunningToastEl.querySelector(".toast-text");
  if (textEl) textEl.textContent = _formatScheduleRunningToastText(_schedRunningToastRun);
  _attachScheduleToastActions(_schedRunningToastEl, _schedRunningToastRun, { trackRunning: true });
}

function _notifyScheduleStateChanged(event, payload) {
  const p = payload && typeof payload === "object" ? payload : {};
  if (Array.isArray(p.running_runs)) {
    _syncRunningScheduleRuns(p.running_runs);
  } else if (Array.isArray(p.running_schedule_runs)) {
    _syncRunningScheduleRuns(p.running_schedule_runs);
  }
  if (window.wsmcEvents && typeof window.wsmcEvents.emit === "function") {
    window.wsmcEvents.emit("schedule-state-changed", {
      event,
      payload: p,
      running_runs: state._runningScheduleRuns.slice(),
    });
  }
  if (typeof window !== "undefined" && typeof window.refreshSchedulePanelState === "function") {
    try {
      window.refreshSchedulePanelState(event, p);
      return;
    } catch (_) {}
  }
  const ov = $("#scheduleOverlay");
  if (ov && !ov.classList.contains("hidden")) {
    if (typeof loadSchedules === "function") {
      Promise.resolve(loadSchedules()).catch(() => {});
    }
    if (typeof loadScheduleHistory === "function") {
      Promise.resolve(loadScheduleHistory()).catch(() => {});
    }
  }
}

function _handleScheduleBackendEvent(event, payload) {
  const p = payload && typeof payload === "object" ? payload : {};
  if (event === "i18n-changed") {
    _refreshScheduleRunningToastI18n();
    return;
  }
  if (event === "state-snapshot") {
    const runs = Array.isArray(p.running_schedule_runs) ? p.running_schedule_runs : [];
    _syncRunningScheduleRuns(runs);
    const activeRun = runs.find((r) => r && (r.phase === "scanning" || r.phase === "cancelling")) || null;
    if (activeRun) {
      _showOrUpdateScheduleRunningToast(activeRun);
    } else if (runs.length === 0) {
      _dismissScheduleRunningToast(false);
    }
    _notifyScheduleStateChanged(event, p);
    return;
  }
  if (event === "schedule-countdown") {
    // 倒计时到达时先清掉任何残留的运行中 Toast，防止出现冲突双 Toast
    _dismissScheduleRunningToast(false);
    const run = {
      run_id: p.run_id || 0,
      task_id: p.task_id || "",
      path: p.root || p.path || "",
      phase: "countdown",
      trigger_type: p.trigger_type || "",
      trigger_detail: p.trigger_detail || p.reason || "",
    };
    const runKey = _scheduleRunKey(run);
    if (runKey) _schedDismissedRunKeys.delete(runKey);
    // 等 scan.js 创建完倒计时 Toast 后，将「查看进度」「停止扫描」附加到该 Toast 上
    setTimeout(() => {
      const stack = $("#toastStack");
      if (!stack) return;
      const warnToasts = stack.querySelectorAll(".toast-warn:not(.toast-leaving)");
      const targetToast =
        (warnToasts.length ? warnToasts[warnToasts.length - 1] : null) ||
        stack.querySelector(".toast-slot:last-child .toast:not(.toast-leaving)");
      if (targetToast && !targetToast.classList.contains("sched-running-toast")) {
        _attachScheduleToastActions(targetToast, run, { trackRunning: false });
      }
    }, 0);
    _notifyScheduleStateChanged(event, p);
    return;
  }
  if (event === "schedule-run-updated") {
    const runs = Array.isArray(p.running_runs) ? _syncRunningScheduleRuns(p.running_runs) : state._runningScheduleRuns;
    const action = String(p.action || "").trim().toLowerCase();
    const runKey = _scheduleRunKey(p);
    if (action === "scanning" || action === "cancelling") {
      const runInfo =
        runs.find((r) => _scheduleRunKey(r) === runKey) ||
        Object.assign({ phase: action }, p);
      _showOrUpdateScheduleRunningToast(runInfo);
    } else if (action === "finished") {
      if (runKey) _schedDismissedRunKeys.delete(runKey);
      const nextActive = runs.find((r) => r && (r.phase === "scanning" || r.phase === "cancelling")) || null;
      if (nextActive) _showOrUpdateScheduleRunningToast(nextActive);
      else _dismissScheduleRunningToast(false);
    } else if (action === "started") {
      if (runKey) _schedDismissedRunKeys.delete(runKey);
    }
    _notifyScheduleStateChanged(event, p);
    return;
  }
  // 注意：绝不由 task-started 抢跑弹运行中 Toast，且绝不将调度器 job UUID（task-started.task_id）混充规则 task_id；
  // 权威运行态 Toast 仅由 schedule-run-updated(scanning/cancelling) 与 state-snapshot 驱动。
  if (
    event === "scan-done" ||
    event === "scan-cancelled" ||
    event === "scan-error" ||
    event === "task-finished" ||
    event === "task-cancelled" ||
    event === "task-failed"
  ) {
    const isTaskLifecycle =
      event === "task-finished" || event === "task-cancelled" || event === "task-failed";
    const isSched =
      p.source === "schedule" ||
      Number(p.schedule_run_id || 0) > 0 ||
      Boolean(p.schedule_task_id) ||
      Boolean(_schedRunningToastEl) ||
      (Array.isArray(state._runningScheduleRuns) && state._runningScheduleRuns.length > 0);
    if (!isSched) return;
    if (p.schedule_run_id || p.schedule_task_id || p.source === "schedule") {
      // task-* 事件的 p.task_id 是调度器 job UUID，不能当作计划任务规则 task_id
      const finishedKey = _scheduleRunKey({
        run_id: p.schedule_run_id || p.run_id || 0,
        task_id: p.schedule_task_id || (isTaskLifecycle ? "" : p.task_id || ""),
      });
      if (finishedKey && finishedKey !== "active") _schedDismissedRunKeys.delete(finishedKey);
      const jobUuid = isTaskLifecycle && p.task_id ? String(p.task_id) : "";
      if (Array.isArray(state._runningScheduleRuns) && finishedKey && finishedKey !== "active") {
        _syncRunningScheduleRuns(
          state._runningScheduleRuns.filter((r) => _scheduleRunKey(r) !== finishedKey)
        );
      } else if (Array.isArray(state._runningScheduleRuns) && jobUuid) {
        _syncRunningScheduleRuns(
          state._runningScheduleRuns.filter((r) => String(r.job_id || "") !== jobUuid)
        );
      } else if (p.source === "schedule" || event === "scan-done" || event === "scan-cancelled" || event === "scan-error") {
        _syncRunningScheduleRuns([]);
      }
      if (!state._runningScheduleRuns.length) {
        _dismissScheduleRunningToast(false);
      }
    }
    _notifyScheduleStateChanged(event, p);
  }
}

if (typeof window !== "undefined") {
  window._ensureBootSkeletonHidden = _ensureBootSkeletonHidden;
  window._maybeShowV2WelcomeDialog = _maybeShowV2WelcomeDialog;
  window._handleScheduleBackendEvent = _handleScheduleBackendEvent;
}

// ---- 启动 ----

/** 启动时检查上次迁移是否停在切换窗口，给出恢复入口。 */
async function checkIncompleteMigrations() {
  if (!state.api || typeof state.api.list_incomplete_migrations !== "function") return;
  let entries = [];
  try {
    const res = await state.api.list_incomplete_migrations();
    entries = (res && res.entries) || [];
  } catch (e) {
    return;
  }
  if (!entries.length) return;
  const entry = entries[0] || {};
  const kind = String(entry.kind || "migrate");
  const src = String(entry.src || "");
  const aside = String(entry.aside || "");
  const dst = String(entry.dst || "");
  let title = t("migrationRecoveryTitle");
  let message = t("migrationRecoveryMessage", src, aside);
  let okText = t("migrationRecoveryRestore");
  let doneMsg = t("migrationRecoveryDone");
  let failedMsg = t("migrationRecoveryFailed");
  if (kind === "remigrate") {
    title = t("migrationRecoveryTitleRemigrate");
    message = t("migrationRecoveryMessageRemigrate", src, aside);
    okText = t("migrationRecoveryRestoreRemigrate");
    doneMsg = t("migrationRecoveryDoneRemigrate");
    failedMsg = t("migrationRecoveryFailedRemigrate");
  } else if (kind === "restore") {
    title = t("migrationRecoveryTitleRestore");
    message = t("migrationRecoveryMessageRestore", src, aside, dst);
    okText = t("migrationRecoveryRestoreBtn");
    doneMsg = t("migrationRecoveryDoneRestore");
    failedMsg = t("migrationRecoveryFailedRestore");
  }
  const ok = await showConfirmDialog({ title, message, okText });
  if (!ok) return;
  try {
    const res = await state.api.recover_incomplete_migration(
      String(entry.id || ""),
      "restore"
    );
    if (res && res.ok) {
      toast(doneMsg);
    } else {
      toast(failedMsg, "warn");
    }
  } catch (e) {
    toast(failedMsg, "warn");
  }
}

async function boot() {
  const localBridge = (window.pywebview && window.pywebview.api) || {};
  if (typeof initGuiToken === "function") {
    try {
      await initGuiToken(localBridge);
    } catch (_) {}
  }
  state.api =
    typeof createBackendApiProxy === "function"
      ? createBackendApiProxy(localBridge)
      : localBridge;
  if (typeof connectBackendEvents === "function") {
    connectBackendEvents();
  }
  // 首屏仅用 localStorage 占位；权威主题/语言以 settings.yaml（get_settings）为准
  restoreThemePreference();
  applyThemeButton(false);
  wireEvents();
  // 尽早注册休眠恢复、系统主题变更与自动扫描任务运行态同步监听
  if (window.wsmcEvents && typeof window.wsmcEvents.on === "function") {
    window.wsmcEvents.on((event, payload) => {
      _handleScheduleBackendEvent(event, payload);
      if (event === "window-resumed") {
        if (typeof ensureBackendEventsConnected === "function") {
          try {
            ensureBackendEventsConnected();
          } catch (e) {}
        }
        if (typeof reconcileLang === "function" && typeof loadSettings === "function") {
          reconcileLang()
            .then((s) => loadSettings(s))
            .then(() => {
              if (typeof renderSnapshotList === "function") renderSnapshotList();
            })
            .catch(() => {});
        }
        loadSnapshots({ quiet: true }).catch(() => {});
        if (typeof initDirWatchAtStartup === "function") {
          initDirWatchAtStartup().catch(() => {});
        }
      } else if (event === "system-theme-changed") {
        const settingsOverlay = $("#settingsOverlay");
        const settingsOpen = !!(settingsOverlay && !settingsOverlay.classList.contains("hidden"));
        const draft =
          settingsOpen && typeof window.getSettingsDraft === "function"
            ? window.getSettingsDraft()
            : null;
        const pref = (draft && draft.theme) || (state._settings && state._settings.theme);
        const nextTheme = payload && (payload.theme === "dark" || payload.theme === "light")
          ? payload.theme
          : null;
        if (pref === "auto" && nextTheme) {
          if (typeof applyThemeValue === "function") applyThemeValue(nextTheme);
          if (typeof applyThemeButton === "function") applyThemeButton(false);
          if (window.wsmcEvents && typeof window.wsmcEvents.emit === "function") {
            window.wsmcEvents.emit("theme-applied", {
              theme: nextTheme,
              settingsOpen,
              draft,
            });
          }
        }
      }
    });
  }
  if (typeof wireToolPanelUi === "function") wireToolPanelUi();
  if (typeof wirePendingUi === "function") wirePendingUi();
  if (typeof wireLinkUi === "function") wireLinkUi();
  if (typeof wireLinkFindUi === "function") wireLinkFindUi();
  // 首屏并行起跑：快照列表、旧侧栏状态迁移与权威设置同时拉取，消除串行排队等待
  // 无论 loadSnapshots 成功还是异常，都兜底卸载启动骨架屏，绝不卡死在界面上
  const snapsReady = Promise.resolve()
    .then(() => loadSnapshots({ quiet: true }))
    .finally(() => {
      _ensureBootSkeletonHidden();
    });
  let migratedLegacyPanel = false;
  const legacyPanelReady =
    typeof migrateToolPanelStateLegacy === "function"
      ? migrateToolPanelStateLegacy()
          .then((changed) => {
            migratedLegacyPanel = !!changed;
          })
          .catch(() => {})
      : Promise.resolve();
  const initialSettings = await reconcileLang(); // 内部会 applyThemeButton + scheduleTitlebarSync
  if (typeof refreshToolTabsVisibility === "function") refreshToolTabsVisibility();
  await legacyPanelReady;
  // 若无旧 localStorage 迁移改动，直接复用 reconcileLang 已取回的设置，省去一次重复后端往返
  await loadSettings(migratedLegacyPanel ? null : initialSettings);
  if (typeof ensureSafetyRiskAccepted === "function") {
    const riskAccepted = await ensureSafetyRiskAccepted();
    if (!riskAccepted) return;
  }
  await checkIncompleteMigrations();
  // 数据目录只在当前运行账户不能使用时才进入恢复流程；正常路径不打扰用户。
  if (typeof checkStorageAtStartup === "function") {
    try {
      await checkStorageAtStartup();
    } catch (e) {}
  }
  // 唯一后台若已有正在对比的对比树（例如 CLI / 上次会话），询问用户是否同步到主界面
  try {
    await snapsReady;
  } catch (e) {
  } finally {
    _ensureBootSkeletonHidden();
  }
  // 首屏并行加载时快照列表可能先于权威设置返回，仅当置顶/排序状态与首渲染不同时才补刷
  if (typeof renderSnapshotList === "function") {
    try {
      renderSnapshotList({ ifChanged: true });
    } catch (e) {}
  }
  if (typeof checkActiveCompareAtStartup === "function") {
    try {
      await checkActiveCompareAtStartup();
    } catch (e) {}
  }
  // 按 YAML 渲染侧栏宽度与展开状态（展开不回调后端，启动宽度已算好）
  if (typeof syncToolPanelFromSettings === "function") {
    try {
      syncToolPanelFromSettings();
    } catch (e) {}
  }
  // 非管理员：启动 toast 推荐提权（MFT / 系统路径完整性）
  if (state._settings && state._settings.is_admin === false) {
    toastWarn(t("recommendAdminToast"));
  }
  // 设置文件恢复与快照目录不可用：用后端给出的完整句子提示一次
  const startupWarnings = [];
  if (state._settings && state._settings.settings_warning) {
    startupWarnings.push(String(state._settings.settings_warning));
  }
  if (state._settings && state._settings.snapshot_dir_warning) {
    startupWarnings.push(String(state._settings.snapshot_dir_warning));
  }
  if (startupWarnings.length) {
    toastWarn(startupWarnings.join(" "));
  }
  // 老用户从 < 1.2.5 升级至新版 UI 时展示一次欢迎小弹窗（仅新版 v2 触发，经典版绝不触发）
  _maybeShowV2WelcomeDialog();
  // 性能参数还没测过时提示去做一次，用户勾过不再提醒就不再弹
  if (typeof wirePerfPromptUi === "function") wirePerfPromptUi();
  if (typeof maybeShowPerfPrompt === "function") {
    try {
      maybeShowPerfPrompt();
    } catch (e) {}
  }
  // 静默回查开机自启路径是否发生变动，若用户移动了程序目录给出友好提示
  if (typeof initDirWatchAtStartup === "function") {
    initDirWatchAtStartup().catch(() => {});
  }
  if (typeof refreshAutoStartUi === "function") {
    refreshAutoStartUi()
      .then((st) => {
        if (st && st.installed && st.path_mismatch) {
          toastWarn(t("autoStartDriftToast"));
        }
      })
      .catch(() => {});
  }
}

// ---- 设置页跨页签实时搜索（双 UI 壳共用） ----

const _SETTINGS_SEARCH_ALIASES = {
  compressChk: "compress gzip zstd 压缩 快照 体积 空间",
  sizeSource: "size actual logical cluster 大小 逻辑 实际 占用 磁盘 簇",
  mftChk: "mft ntfs master file table 管理员 主文件表 快速 扫描",
  searchMemIdxChk: "search memory index cache 搜索 内存 索引 预加载 检索",
  tempCleanupChk: "temp cleanup cache 临时 缓存 自动清理 解压",
  rememberWinSizeChk: "window size geometry 窗口 大小 尺寸 记住",
  closeActionSetting: "close tray exit minimize 托盘 后台 关闭 退出 最小化 询问",
  trayKeepAliveChk: "tray sleep keepalive memory 托盘 休眠 保活 内存 秒开",
  autoStartChk: "autostart startup boot tray 开机 自启 自启动 启动 后台",
  pathPickerModeSetting: "path picker dialog native builtin 路径 选择器 文件对话框 系统 默认 内置",
  cliAutoApproveDangerChk: "cli danger approve confirm guard 安全 护栏 命令行 高危 免确认 越权",
  aiGuiAllowDangerChk: "ai gui danger confirm guard setup install skill npm wsmc claude cursor codex 安全 护栏 协同 操控 高危 危险 安装 接入 提示词",
  copyAiSetupPromptBtn: "ai setup install skill npm wsmc claude cursor codex 一键 安装 接入 提示词 配置",
  safetyRiskPromptChk: "safety risk prompt confirm 启动 安全 风险 提醒 弹窗",
  cliConfirmTimeoutInput: "cli timeout confirm dialog seconds 超时 弹窗 告警 确认 等待 秒",
  blacklistPath: "whitelist blacklist protect regex 删除 白名单 黑名单 保护 禁删 正则 规则",
  dataFolderChooseBtn: "data folder appdata yaml config path 数据 文件夹 目录 位置 路径 迁移 配置",
  snapDirChooseBtn: "snapshot dir folder path 快照 目录 文件夹 位置 路径 迁移",
  autoCheckUpdateChk: "update version github release 自动 检查 更新 版本 发布",
  uninstallBtn: "uninstall clean remove reset 卸载 清理 配置 删除",
  perfMft: "performance perf mft read thread worker cpu benchmark 性能 线程 并发 读取 测速 曲线 盘符",
  perfDir: "performance perf dir walk thread worker cpu benchmark 性能 目录 遍历 线程 并发 测速 曲线",
  perfProcs: "performance perf parse procs thread worker cpu benchmark 性能 解析 进程 线程 并发 测速 曲线",
  uiPresetNameInput: "preset theme skin appearance 预设 方案 外观 皮肤 保存 主题",
  uiVersionSel: "ui version v1 v2 classic modern 旧版 新版 经典 现代 恢复旧版 切换界面",
  uiCustomTitlebarChk: "titlebar custom native header 标题栏 自绘 原生 顶部",
  uiThemeSel: "theme dark light auto mode 主题 深色 浅色 暗黑 夜间 跟随系统",
  uiTreeStyleSel: "tree style layout card miller breadcrumb spotlight 对比树 风格 样式 视图 分栏 卡片 面包屑 聚光灯 分段",
  uiTreeAnimSel: "animation motion reduce accordion stagger 动效 动画 展开 手风琴 瀑布 零动效 关闭动画",
  uiAnimSpeedRange: "animation speed duration motion 动画 动效 速度 时长 倍率",
  uiPreviewAfter: "preview motion tree style 预览 动效 风格 对比树",
  uiColorAccent: "color accent grow shrink surface background radius 颜色 色彩 配色 强调色 主色 背景 圆角",
  uiParentBgChk: "parent row background color tree 父级 背景 方向色 对比树",
  uiParentDimChk: "parent row dim fade tree 父级 淡化 对比树",
  uiParentSepChk: "parent row separator divider tree 父级 间隔线 分隔线 对比树",
  uiHoverOutlineChk: "hover outline group tree 悬停 分组框 描边 对比树",
  uiTreeGuideChk: "tree guide indent line 对比树 层级 引导线 竖线",
  uiMultiselectExitChk: "multiselect batch pending esc 多选 批量 待删除 退出 双击",
  uiMultiselectDoubleEscChk: "multiselect esc double escape 多选 双击 连按 退出",
  uiToastInfoBase: "toast notification info duration seconds 普通 提示 气泡 留存 时长 秒",
  uiToastWarnBase: "toast notification warn duration seconds 警告 提示 气泡 留存 时长 秒",
  logLevelSel: "log level debug info warn error 日志 等级 级别 调试 导出 隐私",
  logSanitizeChk: "log sanitize privacy path 日志 路径 脱敏 隐私 隐藏",
  devToolsChk: "devtools developer tools f12 console debug 开发者 工具 控制台 调试",
};

const _SETTINGS_ITEM_SELECTOR =
  ":scope > .rd-set-item, :scope > .ui-custom-section, :scope > .ui-motion-preview, :scope > .settings-field";

let _settingsSearchQuery = "";
let _settingsSearchPrevTab = "";
let _settingsSearchPaneHits = new Map();
let _settingsSearchTotalHits = 0;

function hasActiveSettingsSearch() {
  return !!_settingsSearchQuery;
}

function _settingsActiveTabId() {
  const active = document.querySelector("#settingsOverlay .settings-tab.active[data-settings-tab]");
  return (active && active.getAttribute("data-settings-tab")) || "general";
}

function _settingsTabLabel(paneId) {
  const btn = document.querySelector(`#settingsOverlay .settings-tab[data-settings-tab="${paneId}"]`);
  return btn ? String(btn.textContent || "").trim() : paneId;
}

const _SEARCH_SKIP_TAGS = new Set(["SCRIPT", "STYLE", "CANVAS", "SVG", "NOSCRIPT"]);

function _isSkippedSearchSubtree(node) {
  if (!node || !node.classList) return false;
  if (
    node.classList.contains("mft-proc-panel") ||
    node.classList.contains("perf-env-warn") ||
    node.classList.contains("path-drift-banner") ||
    node.classList.contains("close-action-warn") ||
    node.classList.contains("check-update-status") ||
    node.classList.contains("log-view") ||
    node.classList.contains("settings-search-hide")
  ) {
    return true;
  }
  // 隐藏元素中仅保留 .settings-help-panel（点 ? 可展开查看），其余隐藏状态/子面板不参与搜索
  if (node.classList.contains("hidden") && !node.classList.contains("settings-help-panel")) {
    return true;
  }
  return false;
}

function _collectSettingsItemHaystack(el) {
  if (!el) return "";
  const chunks = [];
  const ids = new Set();

  const collect = (node) => {
    if (!node) return;
    if (node.nodeType === 3) {
      const s = String(node.nodeValue != null ? node.nodeValue : node.textContent || "").trim();
      if (s) chunks.push(s);
      return;
    }
    const tag = String(node.tagName || "").toUpperCase();
    if (_SEARCH_SKIP_TAGS.has(tag)) return;
    if (node !== el && _isSkippedSearchSubtree(node)) return;
    if (node.id) ids.add(node.id);
    if (typeof node.getAttribute === "function") {
      const nm = node.getAttribute("name");
      if (nm) ids.add(nm);
      const kw = node.getAttribute("data-search-keywords");
      if (kw) chunks.push(kw);
      // 仅收集控件/问号按钮本身的 title，避免收集隐藏动态面板里的提示
      const title = node.getAttribute("title");
      if (title) chunks.push(title);
    }
    const list = node.childNodes && node.childNodes.length ? node.childNodes : node.children || [];
    for (const ch of list) collect(ch);
  };

  collect(el);
  for (const id of ids) {
    if (_SETTINGS_SEARCH_ALIASES[id]) chunks.push(_SETTINGS_SEARCH_ALIASES[id]);
  }
  return chunks.join(" ").toLowerCase();
}

function _matchSearchTokens(haystack, tokens) {
  for (const tk of tokens) {
    if (!haystack.includes(tk)) return false;
  }
  return true;
}

function _escapeRegExp(str) {
  return String(str).replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
}

function _clearSettingsSearchHighlights(root) {
  const scope = root || $("#settingsOverlay");
  if (!scope) return;
  const parents = new Set();
  scope.querySelectorAll("mark.settings-search-hit").forEach((mark) => {
    const parent = mark.parentNode || mark.parentElement;
    if (!parent) return;
    if (typeof document.createTextNode === "function" && typeof parent.replaceChild === "function") {
      parent.replaceChild(document.createTextNode(mark.textContent || ""), mark);
      parents.add(parent);
    }
  });
  parents.forEach((p) => {
    if (typeof p.normalize === "function") p.normalize();
  });
  scope.querySelectorAll(".settings-q.is-search-hit-q").forEach((btn) => {
    btn.classList.remove("is-search-hit-q");
  });
}

const _HIGHLIGHT_SKIP_TAGS = new Set([
  "INPUT", "TEXTAREA", "SELECT", "OPTION", "SCRIPT", "STYLE", "CANVAS", "SVG", "MARK",
]);

function _highlightSettingsElement(el, regex) {
  if (!el || !regex || typeof document.createTextNode !== "function") {
    return { visibleHits: 0, helpHits: 0 };
  }
  let visibleHits = 0;
  let helpHits = 0;
  const hitHelpKeys = new Set();

  const walk = (node, helpKey) => {
    if (!node) return;
    const tag = String(node.tagName || "").toUpperCase();
    if (_HIGHLIGHT_SKIP_TAGS.has(tag)) return;
    if (node !== el && _isSkippedSearchSubtree(node)) return;
    if (node.classList && node.classList.contains("settings-q")) return;
    let nextHelpKey = helpKey;
    if (!nextHelpKey && node.classList && node.classList.contains("settings-help-panel")) {
      nextHelpKey =
        (typeof node.getAttribute === "function" && node.getAttribute("data-help-panel")) ||
        "__help__";
    }
    const list = Array.from(node.childNodes || []);
    for (const child of list) {
      if (child.nodeType === 3) {
        const raw = String(child.nodeValue != null ? child.nodeValue : child.textContent || "");
        if (!raw || !raw.trim()) continue;
        regex.lastIndex = 0;
        if (!regex.test(raw)) continue;
        regex.lastIndex = 0;
        const frag = typeof document.createDocumentFragment === "function" ? document.createDocumentFragment() : null;
        const nodesToInsert = [];
        let lastIdx = 0;
        let m;
        while ((m = regex.exec(raw)) !== null) {
          const hit = m[0];
          if (!hit) {
            regex.lastIndex += 1;
            continue;
          }
          if (m.index > lastIdx) {
            nodesToInsert.push(document.createTextNode(raw.slice(lastIdx, m.index)));
          }
          const mark = document.createElement("mark");
          mark.className = "settings-search-hit";
          mark.textContent = hit;
          nodesToInsert.push(mark);
          if (nextHelpKey) {
            helpHits += 1;
            hitHelpKeys.add(nextHelpKey);
          } else {
            visibleHits += 1;
          }
          lastIdx = m.index + hit.length;
        }
        if (lastIdx < raw.length) {
          nodesToInsert.push(document.createTextNode(raw.slice(lastIdx)));
        }
        if (nodesToInsert.length && typeof node.insertBefore === "function" && typeof node.removeChild === "function") {
          if (frag && typeof frag.appendChild === "function") {
            nodesToInsert.forEach((n) => frag.appendChild(n));
            node.insertBefore(frag, child);
          } else {
            nodesToInsert.forEach((n) => node.insertBefore(n, child));
          }
          node.removeChild(child);
        }
      } else if (child.nodeType === 1 || child.tagName) {
        walk(child, nextHelpKey);
      }
    }
  };

  walk(el, "");
  if (visibleHits === 0 && hitHelpKeys.size > 0) {
    el.querySelectorAll(".settings-q").forEach((btn) => {
      const k = typeof btn.getAttribute === "function" ? btn.getAttribute("data-help") || "" : "";
      if (k && hitHelpKeys.has(k)) btn.classList.add("is-search-hit-q");
    });
  }
  return { visibleHits, helpHits };
}

function _clearSettingsSearchDomMarks() {
  const overlay = $("#settingsOverlay");
  if (!overlay) return;
  _clearSettingsSearchHighlights(overlay);
  const card = overlay.querySelector(".settings-card");
  if (card) card.classList.remove("is-searching");
  overlay.querySelectorAll(".settings-search-hide").forEach((el) => {
    el.classList.remove("settings-search-hide");
  });
  overlay.querySelectorAll(".rd-set-group-title.is-search-first").forEach((el) => {
    el.classList.remove("is-search-first");
  });
  overlay.querySelectorAll(".settings-tab[data-settings-tab]").forEach((btn) => {
    btn.classList.remove("is-search-dim");
    btn.removeAttribute("data-search-hit");
  });
  const bar = $("#settingsSearchBar");
  if (bar) bar.classList.add("hidden");
  const empty = $("#settingsSearchEmpty");
  if (empty) empty.classList.add("hidden");
}

function syncSettingsSearchActivePane() {
  const overlay = $("#settingsOverlay");
  if (!overlay || !_settingsSearchQuery) return;
  const activeTab = _settingsActiveTabId();
  const activeHits = _settingsSearchPaneHits.get(activeTab) || 0;
  overlay.querySelectorAll(".settings-pane[data-settings-pane]").forEach((pane) => {
    const pid = pane.getAttribute("data-settings-pane") || "";
    const show = pid === activeTab && activeHits > 0;
    pane.classList.toggle("hidden", !show);
  });
  const bar = $("#settingsSearchBar");
  const summaryEl = $("#settingsSearchSummary");
  const empty = $("#settingsSearchEmpty");
  const emptyText = $("#settingsSearchEmptyText");
  if (bar) bar.classList.toggle("hidden", _settingsSearchTotalHits === 0);
  if (summaryEl && _settingsSearchTotalHits > 0) {
    summaryEl.textContent = t("settingsSearchCount", _settingsSearchTotalHits);
  }
  const showEmpty = activeHits === 0;
  if (empty) empty.classList.toggle("hidden", !showEmpty);
  if (emptyText && showEmpty) {
    emptyText.textContent =
      _settingsSearchTotalHits > 0
        ? t("settingsSearchTabEmpty", _settingsSearchQuery)
        : t("settingsSearchEmpty", _settingsSearchQuery);
  }
  const body = overlay.querySelector(".settings-body");
  if (body) body.scrollTop = 0;
  if (typeof syncAllAutoSegThumbs === "function") {
    requestAnimationFrame(() => syncAllAutoSegThumbs(overlay));
  }
}

function clearSettingsSearch(opts) {
  const { restoreTab = true, focusInput = false } = opts || {};
  const input = $("#settingsSearchInput");
  const clearBtn = $("#settingsSearchClear");
  const prevTab = _settingsSearchPrevTab || _settingsActiveTabId();
  const wasSearching = !!_settingsSearchQuery;
  _settingsSearchQuery = "";
  _settingsSearchPrevTab = "";
  _settingsSearchPaneHits = new Map();
  _settingsSearchTotalHits = 0;
  if (input && input.value !== "") input.value = "";
  if (clearBtn) clearBtn.classList.add("hidden");
  _clearSettingsSearchDomMarks();
  if (restoreTab && wasSearching && typeof switchSettingsTab === "function") {
    switchSettingsTab(prevTab);
  }
  if (focusInput && input) input.focus();
}

function applySettingsSearch(rawQuery) {
  const overlay = $("#settingsOverlay");
  if (!overlay) return;
  const query = String(rawQuery || "").trim();
  const clearBtn = $("#settingsSearchClear");
  if (clearBtn) clearBtn.classList.toggle("hidden", !query);

  if (!query) {
    clearSettingsSearch({ restoreTab: true, focusInput: false });
    return;
  }

  if (!_settingsSearchQuery) {
    _settingsSearchPrevTab = _settingsActiveTabId();
  }
  _settingsSearchQuery = query;
  _clearSettingsSearchHighlights(overlay);

  const tokens = query.toLowerCase().split(/\s+/).filter(Boolean);
  const uniqueTokens = Array.from(new Set(tokens)).sort((a, b) => b.length - a.length);
  const highlightRe = uniqueTokens.length
    ? new RegExp(uniqueTokens.map(_escapeRegExp).join("|"), "gi")
    : null;

  const card = overlay.querySelector(".settings-card");
  if (card) card.classList.add("is-searching");

  let totalHits = 0;
  let firstMatchedTab = "";
  const paneHits = new Map();

  overlay.querySelectorAll(".settings-pane[data-settings-pane]").forEach((pane) => {
    const paneId = pane.getAttribute("data-settings-pane") || "";
    const tabLabelLower = _settingsTabLabel(paneId).toLowerCase();
    pane.querySelectorAll(".settings-search-hide").forEach((el) => {
      el.classList.remove("settings-search-hide");
    });
    pane.querySelectorAll(".rd-set-group-title.is-search-first").forEach((el) => {
      el.classList.remove("is-search-first");
    });

    let hits = 0;
    if (paneId === "perf") {
      const perfBody = pane.querySelector(":scope > .perf-body") || pane;
      const hay =
        tabLabelLower +
        " " +
        _collectSettingsItemHaystack(perfBody) +
        " " +
        _SETTINGS_SEARCH_ALIASES.perfMft +
        " " +
        _SETTINGS_SEARCH_ALIASES.perfDir +
        " " +
        _SETTINGS_SEARCH_ALIASES.perfProcs;
      if (_matchSearchTokens(hay, tokens)) {
        hits = 1;
        if (highlightRe) _highlightSettingsElement(perfBody, highlightRe);
      }
    } else if (paneId === "log") {
      const fields = Array.from(pane.querySelectorAll(":scope > .settings-field"));
      if (fields.length) {
        const logGeneralHay =
          tabLabelLower + " log logs 日志 调试 debug 导出 export 清空 刷新 隐私 privacy";
        const matchGeneralLog = _matchSearchTokens(logGeneralHay, tokens);
        for (const item of fields) {
          const hay = tabLabelLower + " " + _collectSettingsItemHaystack(item);
          const ok = matchGeneralLog || _matchSearchTokens(hay, tokens);
          item.classList.toggle("settings-search-hide", !ok);
          if (ok) {
            hits += 1;
            if (highlightRe) _highlightSettingsElement(item, highlightRe);
          }
        }
        pane.querySelectorAll(":scope > .log-privacy-hint, :scope > .log-toolbar, :scope > .log-view").forEach((el) => {
          el.classList.toggle("settings-search-hide", !matchGeneralLog);
          if (matchGeneralLog && highlightRe && !el.classList.contains("log-view")) {
            _highlightSettingsElement(el, highlightRe);
          }
        });
        if (matchGeneralLog && !hits) hits = 1;
      } else {
        const hay =
          tabLabelLower +
          " " +
          _collectSettingsItemHaystack(pane) +
          " " +
          _SETTINGS_SEARCH_ALIASES.logLevelSel +
          " " +
          _SETTINGS_SEARCH_ALIASES.logSanitizeChk +
          " " +
          _SETTINGS_SEARCH_ALIASES.devToolsChk +
          " log logs 日志 调试 导出 export 清空 刷新";
        if (_matchSearchTokens(hay, tokens)) {
          hits = 1;
          if (highlightRe) _highlightSettingsElement(pane, highlightRe);
        }
      }
    } else {
      const items = Array.from(pane.querySelectorAll(_SETTINGS_ITEM_SELECTOR));
      for (const item of items) {
        const hay = tabLabelLower + " " + _collectSettingsItemHaystack(item);
        const ok = _matchSearchTokens(hay, tokens);
        item.classList.toggle("settings-search-hide", !ok);
        if (ok) {
          hits += 1;
          if (highlightRe) _highlightSettingsElement(item, highlightRe);
        }
      }
      pane.querySelectorAll(":scope > .settings-divider, :scope > #settingsFileWarnLine").forEach((el) => {
        el.classList.add("settings-search-hide");
      });
      const children = Array.from(pane.children);
      let seenVisibleItemBeforeGroup = false;
      for (let i = 0; i < children.length; i += 1) {
        const child = children[i];
        if (!child.classList.contains("rd-set-group-title")) {
          if (
            (child.classList.contains("rd-set-item") ||
              child.classList.contains("ui-custom-section") ||
              child.classList.contains("ui-motion-preview")) &&
            !child.classList.contains("settings-search-hide") &&
            !child.classList.contains("hidden")
          ) {
            seenVisibleItemBeforeGroup = true;
          }
          continue;
        }
        let hasVisible = false;
        for (let j = i + 1; j < children.length; j += 1) {
          const next = children[j];
          if (next.classList.contains("rd-set-group-title")) break;
          if (
            (next.classList.contains("rd-set-item") ||
              next.classList.contains("ui-custom-section") ||
              next.classList.contains("ui-motion-preview")) &&
            !next.classList.contains("settings-search-hide") &&
            !next.classList.contains("hidden")
          ) {
            hasVisible = true;
            break;
          }
        }
        child.classList.toggle("settings-search-hide", !hasVisible);
        child.classList.toggle("is-search-first", hasVisible && !seenVisibleItemBeforeGroup);
      }
    }

    paneHits.set(paneId, hits);
    totalHits += hits;
    if (hits > 0 && !firstMatchedTab) firstMatchedTab = paneId;
  });

  _settingsSearchPaneHits = paneHits;
  _settingsSearchTotalHits = totalHits;

  overlay.querySelectorAll(".settings-tab[data-settings-tab]").forEach((btn) => {
    const pid = btn.getAttribute("data-settings-tab") || "";
    const n = paneHits.get(pid) || 0;
    btn.classList.toggle("is-search-dim", n === 0);
    if (n > 0) btn.setAttribute("data-search-hit", `(${n})`);
    else btn.removeAttribute("data-search-hit");
  });

  const curTab = _settingsActiveTabId();
  const targetTab = (paneHits.get(curTab) || 0) > 0 ? curTab : (firstMatchedTab || curTab);
  if (targetTab !== curTab && typeof switchSettingsTab === "function") {
    switchSettingsTab(targetTab);
  } else {
    syncSettingsSearchActivePane();
    if (targetTab === "perf" && (paneHits.get("perf") || 0) > 0 && typeof _perfSync === "function") {
      requestAnimationFrame(() => {
        try {
          _perfSync();
        } catch (_) {}
      });
    }
    const tabsBar = document.querySelector("#settingsOverlay .settings-tabs");
    const activeBtn = document.querySelector(`#settingsOverlay .settings-tab[data-settings-tab="${targetTab}"]`);
    if (tabsBar && activeBtn && typeof syncTabInk === "function") {
      requestAnimationFrame(() => syncTabInk(tabsBar, activeBtn, null));
    }
  }
}

function refreshSettingsSearch() {
  if (!_settingsSearchQuery) return;
  const input = $("#settingsSearchInput");
  applySettingsSearch(input ? input.value : _settingsSearchQuery);
}

function wireSettingsSearch() {
  const input = $("#settingsSearchInput");
  if (!input || input.dataset.searchBound === "1") return;
  input.dataset.searchBound = "1";
  input.addEventListener("input", () => {
    applySettingsSearch(input.value);
  });
  input.addEventListener("keydown", (e) => {
    if (e.key === "Escape" && (String(input.value || "").trim() || hasActiveSettingsSearch())) {
      e.preventDefault();
      e.stopPropagation();
      clearSettingsSearch({ restoreTab: true, focusInput: true });
    }
  });
  const clearBtn = $("#settingsSearchClear");
  if (clearBtn) {
    clearBtn.addEventListener("click", () => {
      clearSettingsSearch({ restoreTab: true, focusInput: true });
    });
  }
  const resetBtn = $("#settingsSearchResetBtn");
  if (resetBtn) {
    resetBtn.addEventListener("click", () => {
      clearSettingsSearch({ restoreTab: true, focusInput: true });
    });
  }
  const emptyResetBtn = $("#settingsSearchEmptyResetBtn");
  if (emptyResetBtn) {
    emptyResetBtn.addEventListener("click", () => {
      clearSettingsSearch({ restoreTab: true, focusInput: true });
    });
  }
}

function buildAiSetupPrompt() {
  const exePath = String((state && state._settings && state._settings.exe_path) || "").trim();
  if (exePath) return t("aiSetupPromptWithExe", exePath);
  return t("aiSetupPromptNoExe");
}

async function copyAiSetupPrompt() {
  const text = buildAiSetupPrompt();
  let ok = false;
  try {
    if (navigator && navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
      await navigator.clipboard.writeText(text);
      ok = true;
    }
  } catch (_) {}
  if (!ok && typeof document !== "undefined" && document.body) {
    try {
      const ta = document.createElement("textarea");
      ta.value = text;
      ta.setAttribute("readonly", "readonly");
      ta.style.position = "fixed";
      ta.style.opacity = "0";
      ta.style.pointerEvents = "none";
      document.body.appendChild(ta);
      ta.select();
      ok = !!(typeof document.execCommand === "function" && document.execCommand("copy"));
      ta.remove();
    } catch (_) {}
  }
  if (ok) toast(t("copyAiSetupPromptDone"));
  else toastWarn(t("copyAiSetupPromptFail"));
  return ok;
}

// 首屏即按浏览器语言渲染静态文案（同步、无闪烁）；boot 后再与后端校对。
// 主题先用 localStorage 占位，避免白闪；最终以 YAML 覆盖（勿在 boot 前 set_theme）。
LANG = detectLangSync() || "en";
if (typeof window !== "undefined") window.LANG = LANG;
restoreThemePreference();
applyStaticI18n();
applyThemeButton(false);

// pywebview 注入 API 后触发 pywebviewready；若已就绪则直接启动。
// 启动是异步的，把 promise 挂出来，预览页可以等它跑完再摆界面。
if (window.pywebview && window.pywebview.api) {
  window.__bootPromise = boot();
} else {
  window.addEventListener("pywebviewready", function () {
    window.__bootPromise = boot();
  });
}
