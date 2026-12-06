// src/static/js/modules/job-manager.js

// --- State ---
let jobEventSource = null;
let currentJobId = null;
let isBusy = false;
let jobStartSource = null; // 'manual' or null
let _refreshCallback = null; // Store the callback for the watchdog
let licenseHelpShownForJob = null; // job_id whose license-error modal already popped

// error_code the backend attaches to a book Audible refused to license.
const LICENSE_DENIED = "LICENSE_DENIED";

// --- DOM Elements ---
const processingPanel = document.getElementById("processing-panel");
const processingList = document.getElementById("processing-list");
const processingPanelHeader = document.querySelector("#processing-panel .panel-header");
const processingPanelTitle = processingPanelHeader.querySelector("h3");
const cancelJobBtn = document.getElementById("cancel-job-btn");
const clearReportBtn = document.getElementById("clear-report-btn");
const logOutput = document.getElementById("log-output");
const latestLogLine = document.getElementById("latest-log-line");

// --- Helper: Add Log Line ---
// Exported so other modules (library-manager) share this one implementation.
export function addLogLine(text) {
    const now = new Date();
    const timeString = now.toLocaleTimeString("en-US", { hour12: false });
    const line = `[${timeString}] ${text}`;

    if (logOutput) {
        logOutput.textContent += line + "\n";
        logOutput.scrollTop = logOutput.scrollHeight;
    }

    // Update the status bar footer
    if (text.trim() && latestLogLine) {
        latestLogLine.textContent = text;
    }
}

// --- Helper: UI Busy State ---
function setActionsBusy(busy) {
    isBusy = busy;
    const buttons = document.querySelectorAll(".action-button, .retry-button, #process-selected-btn");
    buttons.forEach((btn) => {
        btn.disabled = busy;
        if (!busy) {
            btn.classList.remove("loading");
            btn.classList.remove("is-processing");
            btn.classList.remove("is-automatic");
        }
    });
}

// --- Helper: Visual Force Complete ---
// Updates the panel visuals when the watchdog detects a silent completion
function forceVisualCompletion() {
    const items = processingList.querySelectorAll(".processing-item");
    items.forEach((item) => {
        // If not already marked as success/error
        if (
            !item.classList.contains("success") &&
            !item.classList.contains("error") &&
            !item.classList.contains("cancelled")
        ) {
            item.classList.add("success");
            const statusText = item.querySelector(".status-text");
            if (statusText) statusText.textContent = "Completed";
            const progressBar = item.querySelector(".progress-bar-inner");
            if (progressBar) progressBar.style.width = "100%";
        }
    });
}

// --- Helper: License Error Marking ---
// Marks a failed panel item as a license error: the "License error" text and a
// (?) button replace the bare red X's silence (CSS shows the text again for
// `.license-error`). Setting textContent first drops any button an earlier call
// added, so calling this twice (job_update, then job_finished) is harmless.
// Clicks on the button are handled by the delegated listener at the bottom.
function markLicenseError(itemElement, asin) {
    itemElement.classList.add("error", "license-error");
    const statusText = itemElement.querySelector(".status-text");
    if (!statusText) return;
    statusText.textContent = "License error";
    const helpButton = document.createElement("button");
    helpButton.type = "button";
    helpButton.className = "license-help";
    helpButton.dataset.licenseHelp = asin;
    helpButton.title = "Why can't this be downloaded?";
    helpButton.setAttribute("aria-label", "Why can't this be downloaded?");
    helpButton.innerHTML = '<i class="fas fa-question-circle"></i>';
    statusText.appendChild(helpButton);
}

// The title shown on a panel item, for the license-error explanation.
function panelItemTitle(itemElement) {
    const titleElement = itemElement && itemElement.querySelector(".processing-item-info .processing-item-title");
    return titleElement ? titleElement.textContent : "";
}

// --- Helper: Cleanup/Reset UI ---
function cleanupUIState() {
    // Remove spinners from buttons
    document.querySelectorAll(".action-button").forEach((btn) => {
        btn.classList.remove("is-processing", "is-automatic");
    });

    // Hide Cancel / Show Clear
    if (cancelJobBtn) {
        cancelJobBtn.style.display = "none";
        cancelJobBtn.disabled = false;
        cancelJobBtn.textContent = "Cancel Job";
    }
    if (clearReportBtn) {
        clearReportBtn.style.display = "inline-block";
    }

    currentJobId = null;

    // Unlock the UI
    setTimeout(() => {
        setActionsBusy(false);
        if (_refreshCallback) _refreshCallback();
    }, 1000);
}

// --- Watchdog: Self-Healing Logic ---
function startJobWatchdog() {
    setInterval(async () => {
        // We poll if we have a currentJobId OR if we want to catch external jobs starting
        try {
            const response = await fetch("/api/jobs/active");
            if (response.ok) {
                const data = await response.json();

                const serverHasJob = !!data.job_id;
                const uiHasJob = !!currentJobId;

                if (serverHasJob && !uiHasJob) {
                    // CASE 1: Server started a job (e.g. Scheduled) that UI missed
                    console.log(`Watchdog: Detected new external Job ${data.job_id}`);
                    currentJobId = data.job_id;
                    setActionsBusy(true);
                    rebuildPanelForJob(data);
                } else if (serverHasJob && uiHasJob && data.job_id !== currentJobId) {
                    // CASE 2: ID Mismatch (Smart Chaining: Sync finished, Download started)
                    // Do NOT unlock UI. Switch context immediately.
                    console.log(`Watchdog: Switching from Job ${currentJobId} to Job ${data.job_id}`);

                    // Visually complete the old job in the log before switching
                    addLogLine(`--- Job ${currentJobId} Finished (Transitioning) ---`);

                    currentJobId = data.job_id;
                    // Ensure buttons stay locked
                    setActionsBusy(true);
                    rebuildPanelForJob(data);
                } else if (!serverHasJob && uiHasJob) {
                    // CASE 3: Job finished silently (Event missed)
                    console.warn(`Watchdog: UI stuck on Job ${currentJobId}, but server is Idle. Resetting.`);
                    addLogLine("--- Watchdog: Detected job completion. Resetting UI. ---");

                    if (processingPanelTitle) {
                        processingPanelTitle.textContent = `Job ${currentJobId} Finished (Recovered)`;
                        if (processingPanelHeader) {
                            processingPanelHeader.removeEventListener("click", toggleProcessingPanel);
                            processingPanelHeader.style.cursor = "default";
                        }
                    }

                    // Update visual state of items to look "done"
                    forceVisualCompletion();

                    // Unlock controls
                    cleanupUIState();
                }
            }
        } catch (e) {
            // Network error - ignore and try next tick
        }
    }, 5000); // Poll every 5 seconds
}

// --- Panel Rebuilders (Dispatcher) ---
function rebuildPanelForJob(jobData) {
    if (jobData.job_type === "SYNC" || jobData.job_type === "VERIFY") {
        rebuildSyncPanel(jobData);
    } else if (jobData.job_type === "DOWNLOAD") {
        rebuildProcessingPanel(jobData);
    }
}

// --- Core: Toggle Panel ---
export function toggleProcessingPanel() {
    processingPanel.classList.toggle("open");
}

// --- Core: Initialize SSE ---
export function initializeSSEConnection(onJobFinishedCallback) {
    _refreshCallback = onJobFinishedCallback;

    if (jobEventSource) {
        jobEventSource.close();
    }
    jobEventSource = new EventSource("/api/jobs/stream");

    jobEventSource.onopen = () => {
        console.log("Persistent SSE connection established.");
    };

    jobEventSource.addEventListener("job_started", (event) => {
        const jobData = JSON.parse(event.data);
        const jobTypeLower = jobData.job_type.toLowerCase();

        const targetButton = document.querySelector(`.action-button[data-script="${jobTypeLower}"]`);

        if (targetButton) {
            targetButton.classList.add("is-processing");
            let startMsg = `--- Job ${jobData.job_id} (${jobData.job_type}) Started ---`;

            if (jobStartSource !== "manual") {
                startMsg += " (Automatic)";
                targetButton.classList.add("is-automatic");
            }
            addLogLine(startMsg);

            if (jobData.items && jobData.items.length > 0) {
                const titles = jobData.items.map((item) => item.title).join(", ");
                addLogLine(`Queue: ${titles}`);
            }
        }

        jobStartSource = null;
        setActionsBusy(true);
        currentJobId = jobData.job_id;

        rebuildPanelForJob(jobData);
    });

    jobEventSource.addEventListener("job_update", (event) => {
        const data = JSON.parse(event.data);
        const item = processingList.querySelector(`.processing-item[data-asin="${data.asin}"]`);

        if (item) {
            if (data.stage_text) {
                const stageElement = document.getElementById("sync-stage-text");
                if (stageElement) stageElement.textContent = data.stage_text;
            }

            item.querySelector(".status-text").textContent = data.status_text;
            item.querySelector(".progress-bar-inner").style.width = `${data.progress}%`;

            const title = item.querySelector(".processing-item-title").textContent;

            // Logging Logic
            if (data.status_text === "Downloading..." && !item.classList.contains("processing-started")) {
                addLogLine(`Processing: ${title}...`);
                item.classList.add("processing-started");
            }

            if (data.final_status === "success") {
                item.classList.add("success");
                addLogLine(`✓ Completed: ${title}`);
            } else if (data.final_status === "error") {
                item.classList.add("error");
                if (data.error_code === LICENSE_DENIED) markLicenseError(item, data.asin);
                addLogLine(`✗ Failed: ${title}`);
            }
        }
    });

    jobEventSource.addEventListener("job_finished", (event) => {
        try {
            const data = JSON.parse(event.data);
            addLogLine(`--- Job ${data.job_id} Finished. Status: ${data.status} ---`);

            if (data.job_type === "DOWNLOAD") {
                // Titles of the books Audible refused to license, for the one
                // explanation modal shown below.
                const licenseDeniedTitles = [];
                data.items.forEach((finalItem) => {
                    const itemElement = processingList.querySelector(`.processing-item[data-asin="${finalItem.asin}"]`);
                    const isLicenseDenied = finalItem.error_code === LICENSE_DENIED;
                    if (isLicenseDenied) {
                        // Fall back to the ASIN if the panel no longer shows the item.
                        licenseDeniedTitles.push(panelItemTitle(itemElement) || finalItem.asin);
                    }
                    if (itemElement) {
                        // `license-error` is deliberately not in this reset list, so
                        // a mark set by job_update survives the re-apply.
                        itemElement.classList.remove("success", "error", "cancelled");
                        switch (finalItem.status) {
                            case "COMPLETED":
                                itemElement.classList.add("success");
                                break;
                            case "FAILED":
                                itemElement.classList.add("error");
                                if (isLicenseDenied) markLicenseError(itemElement, finalItem.asin);
                                break;
                            case "CANCELLED":
                                itemElement.classList.add("cancelled");
                                itemElement.querySelector(".status-text").textContent = "Cancelled";
                                break;
                        }
                    }
                });
                // One modal per finished job, never twice for the same job_id even
                // if job_finished arrives again.
                if (licenseDeniedTitles.length > 0 && licenseHelpShownForJob !== data.job_id) {
                    licenseHelpShownForJob = data.job_id;
                    window.showLicenseErrorHelp(licenseDeniedTitles);
                }
            } else if (data.job_type === "SYNC") {
                processingList.innerHTML = "";
            }

            if (processingPanelTitle) {
                processingPanelTitle.textContent = `Job ${data.job_id} Finished (${data.status})`;
            }

            if (processingPanelHeader) {
                processingPanelHeader.removeEventListener("click", toggleProcessingPanel);
                processingPanelHeader.style.cursor = "default";
            }
        } catch (error) {
            console.error("Error processing job_finished event:", error);
        } finally {
            cleanupUIState();
        }
    });

    startJobWatchdog();
}

// --- Panel Rebuilders ---
function rebuildSyncPanel(jobData) {
    currentJobId = jobData.job_id;

    // 1. Reset Buttons
    if (cancelJobBtn) cancelJobBtn.style.display = "inline-block";
    if (clearReportBtn) clearReportBtn.style.display = "none"; // Hide residual clear button

    // 2. Reset Header Title & Unlock
    if (processingPanelTitle) processingPanelTitle.textContent = `Job ${currentJobId} Status`;
    if (processingPanelHeader) {
        processingPanelHeader.removeEventListener("click", toggleProcessingPanel); // Prevent duplicates
        processingPanelHeader.addEventListener("click", toggleProcessingPanel);
        processingPanelHeader.style.cursor = "pointer";
    }

    // Determine labels based on job type
    let title = "Library Synchronization";
    let asin = "sync-job";

    if (jobData.job_type === "VERIFY") {
        title = "Library Integrity Check";
        asin = "verify-job";
    }

    processingList.innerHTML = `
    <div class="processing-item" data-asin="${asin}">
        <div class="processing-item-info">
            <p class="processing-item-title">${title}</p>
            <p class="processing-item-author" id="sync-stage-text">Processing...</p>
        </div>
        <div class="processing-item-status">
            <p class="status-text">Initializing...</p>
            <div class="progress-bar">
                <div class="progress-bar-inner" style="width: 0%;"></div>
            </div>
            <div class="status-icon success"><i class="fas fa-check-circle"></i></div>
            <div class="status-icon error"><i class="fas fa-times-circle"></i></div>
        </div>
    </div>`;
    processingPanel.classList.add("open");
}

function rebuildProcessingPanel(jobData) {
    currentJobId = jobData.job_id;

    // 1. Reset Buttons
    if (cancelJobBtn) cancelJobBtn.style.display = "inline-block";
    if (clearReportBtn) clearReportBtn.style.display = "none"; // Hide residual clear button

    // 2. Reset Header Title & Unlock
    if (processingPanelTitle) processingPanelTitle.textContent = `Job ${currentJobId} Status`;
    if (processingPanelHeader) {
        processingPanelHeader.removeEventListener("click", toggleProcessingPanel); // Prevent duplicates
        processingPanelHeader.addEventListener("click", toggleProcessingPanel);
        processingPanelHeader.style.cursor = "pointer";
    }

    processingList.innerHTML = "";

    if (jobData.items) {
        jobData.items.forEach((book) => {
            const item = document.createElement("div");
            item.className = "processing-item";
            item.setAttribute("data-asin", book.asin);

            let statusText = "Queued...";
            let progress = 0;
            let itemClass = "";

            switch (book.status) {
                case "PROCESSING":
                    statusText = "Processing...";
                    progress = 25;
                    break;
                case "COMPLETED":
                    statusText = "Complete!";
                    progress = 100;
                    itemClass = "success";
                    break;
                case "FAILED":
                    statusText = "Failed!";
                    progress = 100;
                    itemClass = "error";
                    break;
            }
            if (itemClass) item.classList.add(itemClass);

            // Escape book-derived strings before interpolating them into HTML.
            const esc = window.escapeHtml;
            item.innerHTML = `
            <img class="processing-item-thumb" src="${esc(book.cover_url)}" alt="Cover">
            <div class="processing-item-info">
                <p class="processing-item-title">${esc(book.title)}</p>
                <p class="processing-item-author">${esc(book.author)}</p>
            </div>
            <div class="processing-item-status">
                <p class="status-text">${statusText}</p>
                <div class="progress-bar">
                    <div class="progress-bar-inner" style="width: ${progress}%;"></div>
                </div>
                <div class="status-icon success"><i class="fas fa-check-circle"></i></div>
                <div class="status-icon error"><i class="fas fa-times-circle"></i></div>
                <div class="status-icon cancelled"><i class="fas fa-ban"></i></div>
            </div>
        `;
            // A failure Audible refused to license reads the same after a reload
            // as it did live (error_code comes from /api/jobs/active).
            if (book.status === "FAILED" && book.error_code === LICENSE_DENIED) markLicenseError(item, book.asin);
            processingList.appendChild(item);
        });
    }
    processingPanel.classList.add("open");
}

// --- API Actions ---
export async function checkForActiveJob() {
    try {
        const response = await fetch("/api/jobs/active");
        if (!response.ok) throw new Error("Failed to fetch active job status.");

        const jobData = await response.json();
        if (jobData && jobData.job_id) {
            console.log(`Found active job ${jobData.job_id} (${jobData.job_type}) on page load.`);
            addLogLine(`--- Reconnected to active job ${jobData.job_id}. ---`);
            setActionsBusy(true);
            rebuildPanelForJob(jobData);
        }
    } catch (error) {
        console.error("Error checking for active job:", error);
    }
}

// Returns true if the job was started, false if it was refused (another job is
// already running) or the request failed. Callers that show the processing
// panel pass the selected books as `booksForPanel`: the panel is populated only
// after the busy check passes, so starting a download while another job runs no
// longer wipes the live job's panel and then bails.
export async function startJob(job_type, asins = [], clickedButton = null, job_params = null, booksForPanel = null) {
    if (isBusy) {
        window.showCustomAlert("An operation is already in progress.");
        return false;
    }
    jobStartSource = "manual";
    setActionsBusy(true);
    if (booksForPanel) openProcessingPanel(booksForPanel);

    try {
        const payload = { job_type };
        if (asins && asins.length > 0) payload.asins = asins;
        if (job_params) payload.job_params = job_params;

        const response = await fetch("/api/jobs/start", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(payload),
        });
        const data = await response.json();
        if (!response.ok || !data.success) {
            throw new Error(data.error || `Server responded with status: ${response.status}`);
        }
        return true;
    } catch (error) {
        console.error(`Error starting ${job_type} job:`, error);
        window.showCustomAlert(`Could not start the ${job_type} job. Please check the application log.`);
        setActionsBusy(false);
        // We may have optimistically populated the panel with the selection before
        // the server refused the start (e.g. a 409 because another tab or the
        // scheduler already has a job running). Reconcile with the server's real
        // state rather than leaving the wrong panel and re-enabled actions: clear
        // the optimistic panel, then checkForActiveJob rebuilds and re-locks for
        // whatever is actually running, or leaves it cleared/unlocked if nothing is.
        if (booksForPanel) {
            processingList.innerHTML = "";
            processingPanel.classList.remove("open");
            await checkForActiveJob();
        }
        return false;
    }
}

export function startSyncJob(clickedButton) {
    const job_params = { sync_mode: "DEEP" };
    startJob("SYNC", null, clickedButton, job_params);
}

// --- Public Panel Helpers ---
export function openProcessingPanel(selectedBooks) {
    processingList.innerHTML = "";
    if (selectedBooks) {
        selectedBooks.forEach((book) => {
            const item = document.createElement("div");
            item.className = "processing-item";
            item.setAttribute("data-asin", book.asin);
            // Escape book-derived strings before interpolating them into HTML.
            const esc = window.escapeHtml;
            item.innerHTML = `
            <img class="processing-item-thumb" src="${esc(book.cover_url)}" alt="Cover">
            <div class="processing-item-info">
                <p class="processing-item-title">${esc(book.title)}</p>
                <p class="processing-item-author">${esc(book.author)}</p>
            </div>
            <div class="processing-item-status">
                <p class="status-text">Queued...</p>
                <div class="progress-bar">
                    <div class="progress-bar-inner" style="width: 0%;"></div>
                </div>
                <div class="status-icon success"><i class="fas fa-check-circle"></i></div>
                <div class="status-icon error"><i class="fas fa-times-circle"></i></div>
                <div class="status-icon cancelled"><i class="fas fa-ban"></i></div>
            </div>
        `;
            processingList.appendChild(item);
        });
    }
    processingPanel.classList.add("open");
}

// --- Event Listeners (Internal) ---
document.addEventListener("DOMContentLoaded", () => {
    if (cancelJobBtn) {
        cancelJobBtn.addEventListener("click", async (event) => {
            event.stopPropagation();
            if (!currentJobId) return;

            cancelJobBtn.disabled = true;
            cancelJobBtn.textContent = "Cancelling...";

            try {
                const response = await fetch("/api/jobs/cancel", { method: "POST" });
                const data = await response.json();
                if (data.success) {
                    addLogLine(`--- Cancel signal sent for job ${currentJobId}. ---`);
                } else {
                    throw new Error(data.error || "Failed to send cancel signal.");
                }
            } catch (error) {
                console.error("Failed to cancel job:", error);
                cancelJobBtn.disabled = false;
                cancelJobBtn.textContent = "Cancel Job";
            }
        });
    }

    if (clearReportBtn) {
        clearReportBtn.addEventListener("click", (event) => {
            event.stopPropagation();
            const finishedItems = processingList.querySelectorAll(".success, .error, .cancelled");
            finishedItems.forEach((item) => item.remove());
            clearReportBtn.style.display = "none";

            if (processingList.children.length === 0) {
                processingPanel.classList.remove("open");
                if (processingPanelTitle) processingPanelTitle.textContent = "Job Status";
                if (processingPanelHeader) {
                    processingPanelHeader.addEventListener("click", toggleProcessingPanel);
                    processingPanelHeader.style.cursor = "pointer";
                }
            } else {
                if (processingPanelTitle) processingPanelTitle.textContent = "Job Status";
            }
        });
    }

    if (processingPanelHeader) {
        processingPanelHeader.addEventListener("click", toggleProcessingPanel);
    }

    // The license-error (?) buttons are added and removed with the panel items,
    // so one delegated listener on the list handles them all.
    if (processingList) {
        processingList.addEventListener("click", (event) => {
            const helpButton = event.target.closest("[data-license-help]");
            if (!helpButton) return;
            event.stopPropagation();
            window.showLicenseErrorHelp([panelItemTitle(helpButton.closest(".processing-item"))]);
        });
    }
});
