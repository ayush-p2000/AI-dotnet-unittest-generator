// ==========================================================================
// C# TestGen Studio - Web UI Client Logic
// ==========================================================================

document.addEventListener("DOMContentLoaded", () => {
  let currentScanData = null;
  let logPollingInterval = null;
  let lastLogSeq = 0;
  const scaffoldedProjects = new Set();

  // DOM Elements - Navigation & Views
  const scannerView = document.getElementById("scannerView");
  const workspaceView = document.getElementById("workspaceView");
  const navWorkspaceInfo = document.getElementById("navWorkspaceInfo");
  const activeProjectName = document.getElementById("activeProjectName");
  const btnRescan = document.getElementById("btnRescan");

  // DOM Elements - Scanner
  const scanForm = document.getElementById("scanForm");
  const projectPathInput = document.getElementById("projectPathInput");
  const btnStartScan = document.getElementById("btnStartScan");
  const existingScanCard = document.getElementById("existingScanCard");
  const btnLoadExistingScan = document.getElementById("btnLoadExistingScan");
  const scanResultsContainer = document.getElementById("scanResultsContainer");
  const scannerEngineSelect = document.getElementById("scannerEngineSelect");
  const scannerStatusHint = document.getElementById("scannerStatusHint");
  const statProjects = document.getElementById("statProjects");
  const statFiles = document.getElementById("statFiles");
  const statTypes = document.getElementById("statTypes");

  // DOM Elements - TestGen Workspace
  const scaffoldProjectSelect = document.getElementById("scaffoldProjectSelect");
  const btnScaffold = document.getElementById("btnScaffold");
  const scaffoldBadge = document.getElementById("scaffoldBadge");
  const scaffoldResultMsg = document.getElementById("scaffoldResultMsg");
  const modelStubNotice = document.getElementById("modelStubNotice");
  const segmentBtns = document.querySelectorAll(".segment-btn");
  const singleModeForm = document.getElementById("singleModeForm");
  const batchModeForm = document.getElementById("batchModeForm");
  const singleFileSelect = document.getElementById("singleFileSelect");
  const providerSelect = document.getElementById("providerSelect");
  const modelSelect = document.getElementById("modelSelect");
  const coverageSlider = document.getElementById("coverageSlider");
  const coverageVal = document.getElementById("coverageVal");
  const retriesInput = document.getElementById("retriesInput");
  const btnRunSingleTestGen = document.getElementById("btnRunSingleTestGen");
  const batchProjectSelect = document.getElementById("batchProjectSelect");
  const batchProviderSelect = document.getElementById("batchProviderSelect");
  const batchModelSelect = document.getElementById("batchModelSelect");
  const concurrencySelect = document.getElementById("concurrencySelect");
  const batchResumeCheck = document.getElementById("batchResumeCheck");
  const batchForceCheck = document.getElementById("batchForceCheck");
  const btnRunBatchTestGen = document.getElementById("btnRunBatchTestGen");

  // DOM Elements - Terminal
  const terminalDrawer = document.getElementById("terminalDrawer");
  const terminalOutput = document.getElementById("terminalOutput");
  const btnToggleTerminal = document.getElementById("btnToggleTerminal");
  const btnCloseTerminal = document.getElementById("btnCloseTerminal");
  const btnClearTerminal = document.getElementById("btnClearTerminal");

  function logToTerminal(message, type = "info") {
    const line = document.createElement("div");
    line.className = `term-line ${type}`;
    const timestamp = new Date().toLocaleTimeString();
    line.textContent = `[${timestamp}] ${message}`;
    terminalOutput.appendChild(line);
    terminalOutput.scrollTop = terminalOutput.scrollHeight;
  }

  function openTerminal() {
    terminalDrawer.classList.add("open");
  }

  btnToggleTerminal.addEventListener("click", () => {
    terminalDrawer.classList.toggle("open");
  });

  btnCloseTerminal.addEventListener("click", () => {
    terminalDrawer.classList.remove("open");
  });

  btnClearTerminal.addEventListener("click", () => {
    terminalOutput.innerHTML = "";
    logToTerminal("Console cleared.", "sys");
  });

  function startLogPolling() {
    if (logPollingInterval) clearInterval(logPollingInterval);
    logPollingInterval = setInterval(async () => {
      try {
        const res = await fetch(`/api/logs?since=${lastLogSeq}`);
        if (res.ok) {
          const data = await res.json();
          if (data.lines && data.lines.length > 0) {
            data.lines.forEach((l) => {
              logToTerminal(l.msg, l.type || "info");
              if (typeof l.seq === "number" && l.seq > lastLogSeq) {
                lastLogSeq = l.seq;
              }
            });
          }
          if (typeof data.next_since === "number" && data.next_since > lastLogSeq) {
            lastLogSeq = data.next_since;
          }
        }
      } catch (_err) {
        // Ignore transient polling hiccups
      }
    }, 1500);
  }

  async function waitForJob(jobId) {
    while (true) {
      const res = await fetch(`/api/jobs/${encodeURIComponent(jobId)}`);
      const data = await res.json();
      if (!res.ok) throw new Error(data.error || "Unable to read job status.");
      if (data.status !== "RUNNING") return data;
      await new Promise((resolve) => setTimeout(resolve, 1000));
    }
  }

  startLogPolling();

  // ==========================================================================
  // Provider & Model Dynamic Loading
  // ==========================================================================
  let providerData = null;

  function populateModelsForSelect(selectEl, providerKey) {
    if (!selectEl) return;
    selectEl.innerHTML = "";
    if (!providerData || !providerData.providers || !providerData.providers[providerKey]) {
      const opt = document.createElement("option");
      opt.value = "custom-model";
      opt.textContent = opt.value;
      selectEl.appendChild(opt);
      return;
    }
    const info = providerData.providers[providerKey];
    info.models.forEach((m) => {
      const opt = document.createElement("option");
      opt.value = m;
      opt.textContent = m;
      selectEl.appendChild(opt);
    });
    if (info.default_model) {
      selectEl.value = info.default_model;
    }

    if (modelStubNotice) {
      if (!info.available) {
        modelStubNotice.textContent =
          "Custom AI model stub active: implement CustomModelClient.generate() in testgen/model_client.py before running AI generation.";
        modelStubNotice.style.display = "block";
      } else {
        modelStubNotice.style.display = "none";
      }
    }
  }

  if (providerSelect) {
    providerSelect.addEventListener("change", () => {
      populateModelsForSelect(modelSelect, providerSelect.value);
    });
  }

  if (batchProviderSelect) {
    batchProviderSelect.addEventListener("change", () => {
      populateModelsForSelect(batchModelSelect, batchProviderSelect.value);
    });
  }

  function renderScannerStatus(scData) {
    if (!scannerStatusHint) return;
    scannerStatusHint.textContent = "";
    const dot = document.createElement("span");
    if (scData.available && scData.compiled) {
      dot.style.color = "#22c55e";
      dot.textContent = "● Roslyn AST Ready ";
      scannerStatusHint.appendChild(dot);
      scannerStatusHint.appendChild(document.createTextNode("(using .NET CodeAnalysis)"));
    } else if (scData.dotnet_installed) {
      dot.style.color = "#f59e0b";
      dot.textContent = "● Roslyn helper unbuilt • Terminal command: ";
      const code = document.createElement("code");
      code.textContent = scData.setup_command || "";
      scannerStatusHint.appendChild(dot);
      scannerStatusHint.appendChild(code);
    } else {
      dot.style.color = "var(--text-dim)";
      dot.textContent = "● .NET SDK not detected (Regex scanner active)";
      scannerStatusHint.appendChild(dot);
    }
  }

  async function init() {
    try {
      try {
        const provRes = await fetch("/api/providers/models");
        if (provRes.ok) {
          providerData = await provRes.json();
          if (providerData.default_provider) {
            if (providerSelect) providerSelect.value = providerData.default_provider;
            if (batchProviderSelect) batchProviderSelect.value = providerData.default_provider;
          }
          if (providerSelect) populateModelsForSelect(modelSelect, providerSelect.value);
          if (batchProviderSelect) populateModelsForSelect(batchModelSelect, batchProviderSelect.value);
        }
      } catch (err) {
        console.warn("Could not load AI providers", err);
      }

      const cfgRes = await fetch("/api/config");
      if (cfgRes.ok) {
        const cfg = await cfgRes.json();
        if (cfg.project_root) projectPathInput.value = cfg.project_root;
      }

      try {
        const scRes = await fetch("/api/scanner/status");
        if (scRes.ok) {
          renderScannerStatus(await scRes.json());
        }
      } catch (err) {
        console.warn("Could not check scanner status", err);
      }

      const scanRes = await fetch("/api/scan-data");
      if (scanRes.ok) {
        const data = await scanRes.json();
        if (data && data.projects && data.projects.length > 0) {
          existingScanCard.style.display = "flex";
          currentScanData = data;
        }
      }
    } catch (err) {
      logToTerminal(`Initialization error: ${err.message}`, "error");
    }
  }

  init();

  // ==========================================================================
  // Scanner Execution
  // ==========================================================================
  function openWorkspace(manifest) {
    renderScanResults(manifest);
    scannerView.classList.remove("active");
    workspaceView.style.display = "block";
  }

  scanForm.addEventListener("submit", async (e) => {
    e.preventDefault();
    const targetPath = projectPathInput.value.trim() || ".";
    const engine = scannerEngineSelect ? scannerEngineSelect.value : "auto";

    btnStartScan.disabled = true;
    btnStartScan.querySelector(".spinner").style.display = "inline-block";
    btnStartScan.querySelector(".btn-text").textContent = "Scanning Solution...";
    openTerminal();
    logToTerminal(`Starting project scan for: ${targetPath} [Engine: ${engine.toUpperCase()}]`, "sys");

    try {
      const res = await fetch("/api/scan", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ path: targetPath, scanner: engine }),
      });

      const data = await res.json();
      if (!res.ok) throw new Error(data.error || "Failed to scan project.");

      currentScanData = data;
      const engineTag = data.scanner_engine ? ` (${data.scanner_engine.toUpperCase()})` : "";
      logToTerminal(`Scan successful${engineTag}! Found ${data.projects.length} project(s).`, "success");
      openWorkspace(data);
    } catch (err) {
      logToTerminal(`Scan Error: ${err.message}`, "error");
      alert(`Scan failed: ${err.message}`);
    } finally {
      btnStartScan.disabled = false;
      btnStartScan.querySelector(".spinner").style.display = "none";
      btnStartScan.querySelector(".btn-text").textContent = "Scan Project";
    }
  });

  btnLoadExistingScan.addEventListener("click", () => {
    if (currentScanData) {
      openWorkspace(currentScanData);
    }
  });

  btnRescan.addEventListener("click", () => {
    scannerView.classList.add("active");
    workspaceView.style.display = "none";
    navWorkspaceInfo.style.display = "none";
  });

  function renderScanResults(manifest) {
    const totalProjects = manifest.projects ? manifest.projects.length : 0;
    const totalFiles = manifest.projects
      ? manifest.projects.reduce((acc, p) => acc + (p.files ? p.files.length : 0), 0)
      : 0;
    const totalTypes = manifest.projects
      ? manifest.projects.reduce(
          (acc, p) => acc + p.files.reduce((fa, f) => fa + (f.types ? f.types.length : 0), 0),
          0
        )
      : 0;

    statProjects.textContent = totalProjects;
    statFiles.textContent = totalFiles;
    statTypes.textContent = totalTypes;
    scanResultsContainer.style.display = "grid";

    populateTestGenSelectors(manifest);

    const firstProj = manifest.projects && manifest.projects[0] ? manifest.projects[0].project_name : "Solution";
    activeProjectName.textContent = firstProj;
    navWorkspaceInfo.style.display = "flex";
  }

  // ==========================================================================
  // TestGen: Project Scaffolding & Form Population
  // ==========================================================================
  function showScaffoldSuccessMessage(testCsprojPath) {
    scaffoldResultMsg.className = "inline-msg success";
    scaffoldResultMsg.textContent = "";
    const strong = document.createElement("strong");
    strong.textContent = "Test Project Ready: ";
    const code = document.createElement("code");
    code.textContent = testCsprojPath;
    scaffoldResultMsg.appendChild(strong);
    scaffoldResultMsg.appendChild(code);
    scaffoldResultMsg.style.display = "block";
  }

  function updateSingleFileDropdown(projectName) {
    singleFileSelect.innerHTML = "";

    if (!projectName) {
      const opt = document.createElement("option");
      opt.value = "";
      opt.textContent = "Select a project above...";
      singleFileSelect.appendChild(opt);
      singleFileSelect.disabled = true;
      return;
    }

    if (!currentScanData || !currentScanData.projects) {
      singleFileSelect.disabled = true;
      return;
    }

    const proj = currentScanData.projects.find((p) => p.project_name === projectName);
    if (!proj || !proj.files || proj.files.length === 0) {
      const opt = document.createElement("option");
      opt.value = "";
      opt.textContent = `No source files found in ${projectName}`;
      singleFileSelect.appendChild(opt);
      singleFileSelect.disabled = true;
      return;
    }

    singleFileSelect.disabled = false;
    const defaultOpt = document.createElement("option");
    defaultOpt.value = "";
    defaultOpt.textContent = `Choose a file from ${proj.project_name} (${proj.files.length} files)...`;
    singleFileSelect.appendChild(defaultOpt);

    proj.files.forEach((file) => {
      const fOpt = document.createElement("option");
      fOpt.value = file.path;
      fOpt.textContent = file.relative_path || file.file_name;
      singleFileSelect.appendChild(fOpt);
    });
  }

  function onScaffoldProjectChanged() {
    const selectedProj = scaffoldProjectSelect.value;
    if (!selectedProj || !currentScanData || !currentScanData.projects) {
      scaffoldBadge.textContent = "Required";
      scaffoldBadge.className = "status-badge";
      scaffoldResultMsg.style.display = "none";
      updateSingleFileDropdown(null);
      return;
    }

    const proj = currentScanData.projects.find((p) => p.project_name === selectedProj);
    const isScaffolded = proj && (proj.scaffolded || scaffoldedProjects.has(selectedProj));

    if (isScaffolded) {
      scaffoldBadge.textContent = "Ready";
      scaffoldBadge.className = "status-badge status-ready";
      if (proj && proj.test_csproj) {
        showScaffoldSuccessMessage(proj.test_csproj);
      } else {
        scaffoldResultMsg.style.display = "none";
      }
    } else {
      scaffoldBadge.textContent = "Required";
      scaffoldBadge.className = "status-badge";
      scaffoldResultMsg.style.display = "none";
    }

    updateSingleFileDropdown(selectedProj);
  }

  scaffoldProjectSelect.addEventListener("change", onScaffoldProjectChanged);

  function populateTestGenSelectors(manifest) {
    scaffoldProjectSelect.innerHTML = '<option value="">Select target project...</option>';
    batchProjectSelect.innerHTML = '<option value="ALL">All Projects (Sequential)</option>';
    scaffoldedProjects.clear();

    if (!manifest || !manifest.projects) {
      updateSingleFileDropdown(null);
      return;
    }

    manifest.projects.forEach((proj) => {
      if (proj.scaffolded) {
        scaffoldedProjects.add(proj.project_name);
      }

      const opt = document.createElement("option");
      opt.value = proj.project_name;
      const statusLabel = proj.scaffolded ? " [Test Ready]" : "";
      const tfmLabel = proj.resolved_target_framework || proj.target_framework || "";
      opt.textContent = `${proj.project_name} (${proj.files.length} files${tfmLabel ? ", " + tfmLabel : ""})${statusLabel}`;
      scaffoldProjectSelect.appendChild(opt);
      batchProjectSelect.appendChild(opt.cloneNode(true));
    });

    const defaultScaffolded = manifest.projects.find((p) => p.scaffolded);
    if (defaultScaffolded) {
      scaffoldProjectSelect.value = defaultScaffolded.project_name;
    } else if (manifest.projects.length > 0) {
      scaffoldProjectSelect.selectedIndex = 1;
    }

    onScaffoldProjectChanged();
  }

  btnScaffold.addEventListener("click", async () => {
    const selectedProj = scaffoldProjectSelect.value;
    if (!selectedProj) {
      alert("Please select a target project to scaffold.");
      return;
    }

    btnScaffold.disabled = true;
    btnScaffold.querySelector(".spinner").style.display = "inline-block";
    openTerminal();
    logToTerminal(`Scaffolding test project for: ${selectedProj}`, "sys");

    try {
      const res = await fetch("/api/scaffold", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ project_name: selectedProj }),
      });

      const data = await res.json();
      if (!res.ok) throw new Error(data.error || "Failed to scaffold test project.");

      scaffoldedProjects.add(selectedProj);
      if (currentScanData && currentScanData.projects) {
        const pObj = currentScanData.projects.find((p) => p.project_name === selectedProj);
        if (pObj) {
          pObj.scaffolded = true;
          pObj.test_csproj = data.test_csproj;
        }
      }

      [scaffoldProjectSelect, batchProjectSelect].forEach((sel) => {
        const opt = Array.from(sel.options).find((o) => o.value === selectedProj);
        if (opt && !opt.textContent.includes("[Test Ready]")) {
          opt.textContent += " [Test Ready]";
        }
      });

      scaffoldBadge.textContent = "Ready";
      scaffoldBadge.className = "status-badge status-ready";
      showScaffoldSuccessMessage(data.test_csproj);
      logToTerminal(`Test project scaffolded successfully: ${data.test_csproj}`, "success");
      updateSingleFileDropdown(selectedProj);
    } catch (err) {
      scaffoldResultMsg.className = "inline-msg error";
      scaffoldResultMsg.textContent = `Scaffolding Error: ${err.message}`;
      scaffoldResultMsg.style.display = "block";
      logToTerminal(`Scaffold failed: ${err.message}`, "error");
    } finally {
      btnScaffold.disabled = false;
      btnScaffold.querySelector(".spinner").style.display = "none";
    }
  });

  segmentBtns.forEach((btn) => {
    btn.addEventListener("click", () => {
      segmentBtns.forEach((b) => b.classList.remove("active"));
      btn.classList.add("active");
      const mode = btn.dataset.mode;
      if (mode === "single") {
        singleModeForm.classList.add("active");
        batchModeForm.classList.remove("active");
      } else {
        singleModeForm.classList.remove("active");
        batchModeForm.classList.add("active");
      }
    });
  });

  coverageSlider.addEventListener("input", () => {
    coverageVal.textContent = `${coverageSlider.value}%`;
  });

  btnRunSingleTestGen.addEventListener("click", async () => {
    const targetFile = singleFileSelect.value;
    if (!targetFile) {
      alert("Please select a C# file to generate tests for.");
      return;
    }

    const payload = {
      file_name: targetFile,
      project_name: scaffoldProjectSelect.value || "",
      provider: providerSelect ? providerSelect.value : "custom",
      model: modelSelect ? modelSelect.value : "custom-model",
      coverage: parseFloat(coverageSlider.value),
      retries: parseInt(retriesInput.value, 10),
    };

    btnRunSingleTestGen.disabled = true;
    openTerminal();
    logToTerminal(`Starting Single-File Test Generation for: ${targetFile}`, "sys");

    try {
      const res = await fetch("/api/testgen/single", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });

      let data = await res.json();
      if (!res.ok) throw new Error(data.error || "Failed test generation.");
      if (data.status === "RUNNING") data = await waitForJob(data.job_id);
      if (data.status === "ERROR") throw new Error(data.message || "Test generation failed.");

      logToTerminal(
        `Result for ${targetFile}: ${data.status} (Coverage: ${data.coverage_pct}%, Iterations: ${data.iterations})`,
        data.status === "SUCCESS" ? "success" : "warn"
      );
      if (data.test_file) {
        logToTerminal(`Generated Test File: ${data.test_file}`, "info");
      }
    } catch (err) {
      logToTerminal(`TestGen Error: ${err.message}`, "error");
    } finally {
      btnRunSingleTestGen.disabled = false;
    }
  });

  btnRunBatchTestGen.addEventListener("click", async () => {
    const payload = {
      project_name: batchProjectSelect.value,
      concurrency: parseInt(concurrencySelect.value, 10),
      resume: batchResumeCheck.checked,
      force: batchForceCheck.checked,
      coverage: parseFloat(coverageSlider.value),
      retries: parseInt(retriesInput.value, 10),
      provider: batchProviderSelect ? batchProviderSelect.value : "custom",
      model: batchModelSelect ? batchModelSelect.value : "custom-model",
    };

    btnRunBatchTestGen.disabled = true;
    openTerminal();
    logToTerminal(`Starting Batch Test Generation (${payload.project_name})...`, "sys");

    try {
      const res = await fetch("/api/testgen/batch", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });

      let data = await res.json();
      if (!res.ok) throw new Error(data.error || "Failed batch test generation.");
      if (data.status === "RUNNING" && data.job_id) {
        logToTerminal("Batch process running. Logs streaming below...", "info");
        data = await waitForJob(data.job_id);
      }
      if (data.status === "ERROR") throw new Error(data.message || "Batch execution failed.");
      logToTerminal("Batch test generation completed.", "success");
    } catch (err) {
      logToTerminal(`Batch TestGen Error: ${err.message}`, "error");
    } finally {
      btnRunBatchTestGen.disabled = false;
    }
  });
});
