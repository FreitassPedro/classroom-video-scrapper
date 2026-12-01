// ============================================================================
// CONFIGURAÇÕES E ESTADO GLOBAL DO SERVICE WORKER
// ============================================================================
const MAX_CONCURRENT_DOWNLOADS = 3;
const CAPTURE_URL_PREFIX = 'https://workspacevideo-pa.clients6.google.com';
const DRIVE_URL_PREFIX = 'https://drive.google.com/';
const STORAGE_KEY_REQUESTS = 'capturedRequests';
const STORAGE_KEY_PROGRESS = 'downloadProgress';
const INTERRUPTED_EXPIRY_MS = 24 * 60 * 60 * 1000;

const ACTIVE_STATUSES = new Set(['starting', 'downloading', 'paused']);

let capturedRequests = {};
let downloadProgress = {};
let pollingTimers = {};
let autoPopupCount = {};
let extensionEnabled = false;
let autoDownloadEnabled = false;

const pendingTabs = new Set();
const attachedTabs = new Set();

function isActiveStatus(status) {
    return ACTIVE_STATUSES.has(status);
}

function isProtectedStatus(status) {
    return isActiveStatus(status) || status === 'completed';
}

// ============================================================================
// PERSISTÊNCIA E DEDUPLICAÇÃO DE ESTADO
// ============================================================================
function countActiveDownloads() {
    let count = 0;
    for (const rid in downloadProgress) {
        const entry = downloadProgress[rid];
        if (entry && isActiveStatus(entry.status)) {
            count++;
        }
    }
    return count;
}

function persistState() {
    try {
        chrome.storage.local.set({
            [STORAGE_KEY_REQUESTS]: capturedRequests,
            [STORAGE_KEY_PROGRESS]: downloadProgress
        });
    } catch (e) { }
}

function dedupePersistedRequests() {
    const seen = {};
    const toDelete = [];

    for (const rid in capturedRequests) {
        const req = capturedRequests[rid];
        if (!req.videoTitle || !req.lastItagUrl) continue;

        const key = `${req.videoTitle}||${req.lastItagUrl}`;
        if (!seen[key]) {
            seen[key] = rid;
            continue;
        }

        const keepRid = seen[key];
        const keepProgress = downloadProgress[keepRid];
        const dropProgress = downloadProgress[rid];
        const keepActive = keepProgress && isProtectedStatus(keepProgress.status);

        if (!keepActive && dropProgress && !keepProgress) {
            downloadProgress[keepRid] = dropProgress;
        }
        if (dropProgress) {
            delete downloadProgress[rid];
        }
        toDelete.push(rid);
    }

    toDelete.forEach(rid => delete capturedRequests[rid]);
    if (toDelete.length > 0) {
        persistState();
    }
}

function loadPersistedState(callback) {
    chrome.storage.local.get([STORAGE_KEY_REQUESTS, STORAGE_KEY_PROGRESS], (result) => {
        if (result[STORAGE_KEY_REQUESTS]) {
            capturedRequests = result[STORAGE_KEY_REQUESTS];
        }
        if (result[STORAGE_KEY_PROGRESS]) {
            const now = Date.now();
            Object.entries(result[STORAGE_KEY_PROGRESS]).forEach(([rid, progress]) => {
                if (progress && isActiveStatus(progress.status)) {
                    if (progress.lastUpdated && (now - progress.lastUpdated) < INTERRUPTED_EXPIRY_MS) {
                        progress.status = 'interrupted';
                        progress.error = 'Service worker restarted during download. Click Retry to restart.';
                    }
                }
                downloadProgress[rid] = progress;
            });
        }

        dedupePersistedRequests();
        if (callback) callback();
    });
}

chrome.storage.local.get(['extensionEnabled', 'autoDownloadEnabled'], (result) => {
    extensionEnabled = result.extensionEnabled || false;
    autoDownloadEnabled = result.autoDownloadEnabled || false;
    loadPersistedState();
});

// ============================================================================
// CONTROLE E DISPARO DE DOWNLOADS
// ============================================================================
function triggerDownloadForRequest(requestId) {
    const req = capturedRequests[requestId];
    if (!req || !req.lastItagUrl) {
        return { success: false, error: 'No URL captured for this request.' };
    }

    const existing = downloadProgress[requestId];
    if (existing && isActiveStatus(existing.status)) {
        return { success: false, error: 'Download already in progress.' };
    }

    if (countActiveDownloads() >= MAX_CONCURRENT_DOWNLOADS) {
        return {
            success: false,
            error: `Maximum ${MAX_CONCURRENT_DOWNLOADS} concurrent downloads.`,
            limitReached: true
        };
    }

    downloadProgress[requestId] = {
        status: 'starting',
        completed: 0,
        total: 0,
        percent: 0,
        error: null,
        title: req.videoTitle,
        quality: req.quality || '',
        lastUpdated: Date.now()
    };
    persistState();

    chrome.scripting.executeScript({
        target: { tabId: req.tabId },
        func: chunkedDownloadFn,
        args: [req.lastItagUrl, req.videoTitle, requestId]
    }).catch(err => {
        const entry = downloadProgress[requestId] || {};
        entry.status = 'error';
        entry.error = (err && err.message) ? err.message : String(err);
        entry.lastUpdated = Date.now();
        downloadProgress[requestId] = entry;
        persistState();
    });

    return { success: true };
}

function resumePendingDownloads() {
    if (!autoDownloadEnabled) return;
    if (countActiveDownloads() >= MAX_CONCURRENT_DOWNLOADS) return;

    for (const rid in capturedRequests) {
        const req = capturedRequests[rid];
        if (!req.lastItagUrl || !req.videoTitle) continue;

        const progress = downloadProgress[rid];
        if (progress && isProtectedStatus(progress.status)) continue;

        const result = triggerDownloadForRequest(rid);
        if (result.limitReached) break;
    }
}

// ============================================================================
// ROTEAMENTO DE MENSAGENS (POPUP / CONTENT / SCRIPT)
// ============================================================================
function handleSetEnabled(message, sendResponse) {
    extensionEnabled = message.enabled;
    chrome.storage.local.set({ extensionEnabled });

    if (!message.enabled) {
        autoPopupCount = {};
        pendingTabs.clear();
        Object.keys(pollingTimers).forEach(tabId => cleanupTabDebugger(Number(tabId)));
        sendResponse({ success: true });
        return false;
    }

    chrome.tabs.get(message.tabId, (tab) => {
        if (chrome.runtime.lastError || !tab) {
            sendResponse({ success: false });
            return;
        }
        if (tab.url && tab.url.includes('drive.google.com')) {
            startAutoCaptureForTab(message.tabId);
            pendingTabs.add(message.tabId);
            sendResponse({ success: true, isDriveTab: true });
        } else {
            sendResponse({ success: true, isDriveTab: false });
        }
    });
    return true; // Mantém canal aberto para sendResponse assíncrono
}

function handleDownloadControl(message) {
    const statusMap = {
        pauseDownload: 'paused',
        resumeDownload: 'downloading',
        cancelDownload: 'cancelled'
    };
    const rid = message.requestId;
    const req = capturedRequests[rid];

    if (downloadProgress[rid]) {
        downloadProgress[rid].status = statusMap[message.type];
        downloadProgress[rid].lastUpdated = Date.now();
        persistState();
    }

    if (req && req.tabId) {
        try {
            chrome.tabs.sendMessage(
                req.tabId,
                { type: message.type, requestId: rid },
                () => { void chrome.runtime.lastError; }
            );
        } catch (e) { }
    }
}

function handleClearHistory() {
    const activeRequestIds = new Set();
    Object.keys(downloadProgress).forEach(rid => {
        const entry = downloadProgress[rid];
        if (entry && isActiveStatus(entry.status)) {
            activeRequestIds.add(rid);
        } else {
            delete downloadProgress[rid];
        }
    });

    Object.keys(capturedRequests).forEach(rid => {
        if (!activeRequestIds.has(rid)) {
            delete capturedRequests[rid];
        }
    });

    persistState();
}

function handleProgressUpdate(message) {
    const rid = message.requestId;
    if (!downloadProgress[rid]) {
        downloadProgress[rid] = { status: 'starting', completed: 0, total: 0, percent: 0, error: null };
    }

    const entry = downloadProgress[rid];
    if (message.status) entry.status = message.status;
    if (typeof message.completed === 'number') entry.completed = message.completed;
    if (typeof message.total === 'number') entry.total = message.total;
    if (typeof message.percent === 'number') entry.percent = message.percent;
    if (message.error !== undefined) entry.error = message.error;
    entry.lastUpdated = Date.now();

    persistState();

    if (message.status === 'completed' || message.status === 'error') {
        setTimeout(resumePendingDownloads, 1000);
    }
}

chrome.runtime.onMessage.addListener((message, sender, sendResponse) => {
    switch (message.type) {
        case 'setEnabled':
            return handleSetEnabled(message, sendResponse);

        case 'setAutoDownload':
            autoDownloadEnabled = message.enabled;
            chrome.storage.local.set({ autoDownloadEnabled });
            sendResponse({ success: true });
            return;

        case 'getRequests':
            sendResponse({ requests: capturedRequests });
            return;

        case 'getProgress':
            sendResponse({ progress: downloadProgress });
            return;

        case 'startDownload':
            sendResponse(triggerDownloadForRequest(message.requestId));
            return;

        case 'pauseDownload':
        case 'resumeDownload':
        case 'cancelDownload':
            handleDownloadControl(message);
            sendResponse({ success: true });
            return;

        case 'clearHistory':
            handleClearHistory();
            sendResponse({ success: true });
            return;

        case 'downloadProgressUpdate':
            handleProgressUpdate(message);
            return;

        case 'showPopup':
            safeOpenPopup();
            return;
    }
});

// ============================================================================
// CICLO DE VIDA DE ABAS E DEBUGGER CDP
// ============================================================================
function safeOpenPopup() {
    try {
        const result = chrome.action.openPopup();
        if (result && typeof result.then === 'function') {
            result.catch(() => { });
        } else if (typeof result === 'undefined') {
            try {
                chrome.action.openPopup(() => { void chrome.runtime.lastError; });
            } catch (e) { }
        }
    } catch (e) { }
}

function cleanupTabDebugger(tabId) {
    if (pollingTimers[tabId]) {
        clearInterval(pollingTimers[tabId]);
        delete pollingTimers[tabId];
    }
    chrome.debugger.detach({ tabId }, () => {
        if (chrome.runtime.lastError) return;
    });
    pendingTabs.delete(tabId);
    attachedTabs.delete(tabId);
}

function cleanupTabResources(tabId) {
    cleanupTabDebugger(tabId);

    const closedTabRequestIds = new Set();
    Object.keys(capturedRequests).forEach(requestId => {
        if (capturedRequests[requestId].tabId === tabId) {
            closedTabRequestIds.add(requestId);
            delete capturedRequests[requestId];
        }
    });

    Object.keys(downloadProgress).forEach(rid => {
        if (!closedTabRequestIds.has(rid)) return;
        const entry = downloadProgress[rid];
        if (entry && isActiveStatus(entry.status)) {
            entry.status = 'interrupted';
            entry.error = 'Tab was closed during download. Click Retry to restart.';
            entry.lastUpdated = Date.now();
        }
    });

    delete autoPopupCount[tabId];
    persistState();
}

function startAutoCaptureForTab(tabId) {
    cleanupTabDebugger(tabId);

    const debuggee = { tabId };
    chrome.debugger.attach(debuggee, '1.3', () => {
        if (chrome.runtime.lastError) return;
        attachedTabs.add(tabId);

        chrome.debugger.sendCommand(debuggee, 'Network.enable', {}, () => {
            pollingTimers[tabId] = setInterval(() => {
                if (!attachedTabs.has(tabId)) return;

                let validCount = 0;
                for (const requestId in capturedRequests) {
                    const req = capturedRequests[requestId];
                    if (req.tabId === tabId && req.lastItagUrl && req.videoTitle) {
                        validCount++;
                    }
                }

                if (!autoPopupCount[tabId]) autoPopupCount[tabId] = 0;
                if (validCount > autoPopupCount[tabId]) {
                    autoPopupCount[tabId] = validCount;
                    safeOpenPopup();
                }
            }, 1000);
        });
    });
}

chrome.tabs.onUpdated.addListener((tabId, changeInfo, tab) => {
    if (changeInfo.status === 'complete' && tab.url && tab.url.startsWith(DRIVE_URL_PREFIX)) {
        if (extensionEnabled || pendingTabs.has(tabId)) {
            if (!pollingTimers[tabId]) {
                startAutoCaptureForTab(tabId);
            }
            pendingTabs.delete(tabId);
        }
    } else if (changeInfo.url && !changeInfo.url.startsWith(DRIVE_URL_PREFIX)) {
        if (pollingTimers[tabId]) {
            cleanupTabDebugger(tabId);
        }
    }
});

chrome.tabs.onRemoved.addListener(cleanupTabResources);

// ============================================================================
// CAPTURA E ANÁLISE DE STREAMS DE VÍDEO
// ============================================================================
function findDuplicateRequest(videoTitle, lastItagUrl, excludeRequestId) {
    if (!videoTitle || !lastItagUrl) return null;
    for (const rid in capturedRequests) {
        if (rid === excludeRequestId) continue;
        const req = capturedRequests[rid];
        if (req.videoTitle === videoTitle && req.lastItagUrl === lastItagUrl) {
            return rid;
        }
    }
    return null;
}

function findDuplicateByTitle(videoTitle, excludeRequestId) {
    if (!videoTitle) return null;
    for (const rid in capturedRequests) {
        if (rid === excludeRequestId) continue;
        if (capturedRequests[rid].videoTitle === videoTitle) {
            return rid;
        }
    }
    return null;
}

function parseVideoResponse(body) {
    const parsed = { title: null, url: null, quality: null, bitrate: null };
    try {
        const data = JSON.parse(body);
        const fsd = data.mediaStreamingData && data.mediaStreamingData.formatStreamingData;
        const transcodes = fsd && fsd.progressiveTranscodes;

        if (transcodes && transcodes.length > 0) {
            const best = transcodes[transcodes.length - 1];
            const meta = best.transcodeMetadata || {};
            const mimeType = meta.mimeType || '';

            parsed.url = best.url;
            if (mimeType.startsWith('audio/')) {
                parsed.quality = 'AUDIO';
            } else if (meta.height) {
                parsed.quality = `${meta.height}p`;
            } else if (meta.width) {
                parsed.quality = `${meta.width}p`;
            } else {
                parsed.quality = '';
            }

            if (meta.maxContainerBitrate) {
                parsed.bitrate = meta.maxContainerBitrate;
            }
        }

        if (data.mediaMetadata && data.mediaMetadata.title) {
            parsed.title = data.mediaMetadata.title;
        }
    } catch (e) { }
    return parsed;
}

function applyMetadataToRequest(req, parsed) {
    if (!req) return;
    if (parsed.url) req.lastItagUrl = parsed.url;
    if (parsed.quality !== null) req.quality = parsed.quality;
    if (parsed.bitrate) req.bitrate = parsed.bitrate;
    if (parsed.title) req.videoTitle = parsed.title;
}

function mergeDuplicateRequest(requestId, parsed) {
    if (!parsed.title || !parsed.url) return false;

    const dupId = findDuplicateRequest(parsed.title, parsed.url, requestId);
    if (dupId) {
        applyMetadataToRequest(capturedRequests[dupId], parsed);
        delete capturedRequests[requestId];

        if (downloadProgress[requestId]) {
            if (!downloadProgress[dupId]) {
                downloadProgress[dupId] = downloadProgress[requestId];
                downloadProgress[dupId].title = parsed.title;
            } else {
                const existingStatus = downloadProgress[dupId].status;
                const incomingStatus = downloadProgress[requestId].status;
                if (existingStatus !== 'completed' || incomingStatus === 'completed') {
                    if (!isActiveStatus(existingStatus)) {
                        downloadProgress[dupId] = Object.assign(
                            {},
                            downloadProgress[dupId],
                            downloadProgress[requestId],
                            { title: parsed.title }
                        );
                    }
                }
            }
            delete downloadProgress[requestId];
        }
        persistState();
        return true;
    }

    const dupTitleId = findDuplicateByTitle(parsed.title, requestId);
    if (!dupTitleId) return false;

    const existingProgress = downloadProgress[dupTitleId];
    if (existingProgress && isProtectedStatus(existingProgress.status)) {
        applyMetadataToRequest(capturedRequests[dupTitleId], parsed);
        delete capturedRequests[requestId];
        persistState();
        return true;
    }

    delete capturedRequests[dupTitleId];
    if (downloadProgress[dupTitleId] && !downloadProgress[requestId]) {
        downloadProgress[requestId] = downloadProgress[dupTitleId];
        downloadProgress[requestId].title = parsed.title;
    }
    delete downloadProgress[dupTitleId];
    return false;
}

function handleCapturedResponse(tabId, requestId) {
    chrome.debugger.sendCommand(
        { tabId },
        'Network.getResponseBody',
        { requestId },
        (result) => {
            if (chrome.runtime.lastError || !result || !result.body) return;
            const entry = capturedRequests[requestId];
            if (!entry) return;

            entry.responseBody = result.body;
            entry.base64Encoded = result.base64Encoded;

            const parsed = parseVideoResponse(result.body);
            const mergedAndDone = mergeDuplicateRequest(requestId, parsed);
            if (mergedAndDone) return;

            applyMetadataToRequest(capturedRequests[requestId], parsed);
            persistState();

            if (autoDownloadEnabled && parsed.url && parsed.title) {
                let targetId = requestId;
                if (!capturedRequests[targetId]) {
                    targetId = findDuplicateRequest(parsed.title, parsed.url, null);
                }
                if (targetId && capturedRequests[targetId]) {
                    triggerDownloadForRequest(targetId);
                }
            }
        }
    );
}

chrome.debugger.onEvent.addListener((debuggeeId, method, params) => {
    const tabId = debuggeeId.tabId;
    if (!extensionEnabled && !pendingTabs.has(tabId)) return;
    if (!attachedTabs.has(tabId)) return;

    if (method === 'Network.requestWillBeSent') {
        if (params.request.url.startsWith(CAPTURE_URL_PREFIX)) {
            capturedRequests[params.requestId] = {
                url: params.request.url,
                method: params.request.method,
                timestamp: params.timestamp,
                tabId,
                capturedAt: Date.now()
            };
            persistState();
        }
    } else if (method === 'Network.responseReceived' && capturedRequests[params.requestId]) {
        handleCapturedResponse(tabId, params.requestId);
    }
});

// ============================================================================
// FUNÇÃO INJETADA NA ABA PARA DOWNLOAD EM CHUNKS
// (Precisa ser 100% autocontida pois é serializada por chrome.scripting)
// ============================================================================
function chunkedDownloadFn(url, videoTitle, requestId) {
    const CHUNK_SIZE = 2 * 1024 * 1024; // 2 MB por requisição
    const CONCURRENCY = 8;
    const MAX_RETRIES = 4;
    const MIN_RELIABLE_SIZE = 256 * 1024;
    const STREAMING_MAX_RETRIES = 3;

    let isPaused = false;
    let isCancelled = false;

    const abortController = (typeof AbortController !== 'undefined')
        ? new AbortController()
        : null;

    const sanitizeTitle = (raw) => {
        let title = (raw || 'video')
            .replace(/[\\/:*?"<>|]/g, '_')
            .replace(/\s+/g, ' ')
            .replace(/^[\s.]+|[\s.]+$/g, '')
            .replace(/\.mp4$/i, '');
        if (title.length > 200) title = title.substring(0, 200);
        return `${title}.mp4`;
    };

    const safeTitle = sanitizeTitle(videoTitle);

    const report = (status, completedBytes, totalBytes, percent, error) => {
        try {
            chrome.runtime.sendMessage({
                type: 'downloadProgressUpdate',
                requestId,
                status,
                completed: completedBytes,
                total: totalBytes,
                percent,
                error
            }, () => { void chrome.runtime.lastError; });
        } catch (e) { }
    };

    const sleep = (ms) => new Promise(resolve => setTimeout(resolve, ms));

    const sleepCancellable = async (ms) => {
        const steps = Math.max(1, Math.floor(ms / 50));
        for (let i = 0; i < steps; i++) {
            if (isCancelled || isPaused) return;
            await sleep(50);
        }
    };

    const waitIfPaused = async () => {
        while (isPaused && !isCancelled) {
            await sleep(100);
        }
    };

    const messageListener = (msg) => {
        if (!msg || msg.requestId !== requestId) return;
        if (msg.type === 'pauseDownload') {
            isPaused = true;
        } else if (msg.type === 'resumeDownload') {
            isPaused = false;
        } else if (msg.type === 'cancelDownload') {
            isCancelled = true;
            isPaused = false;
            if (abortController) {
                try { abortController.abort(); } catch (e) { }
            }
        }
    };

    try { chrome.runtime.onMessage.addListener(messageListener); } catch (e) { }

    const beforeUnloadHandler = (event) => {
        event.preventDefault();
        event.returnValue = 'A video download is still in progress. Are you sure you want to leave?';
        try {
            chrome.runtime.sendMessage({ type: 'showPopup', requestId }, () => { void chrome.runtime.lastError; });
        } catch (e) { }
        return event.returnValue;
    };

    try { window.addEventListener('beforeunload', beforeUnloadHandler); } catch (e) { }

    const cleanup = () => {
        try { chrome.runtime.onMessage.removeListener(messageListener); } catch (e) { }
        try { window.removeEventListener('beforeunload', beforeUnloadHandler); } catch (e) { }
    };

    const triggerDownload = (blob) => {
        const downloadURL = URL.createObjectURL(blob);
        const link = document.createElement('a');
        link.href = downloadURL;
        link.download = safeTitle;
        document.body.appendChild(link);
        link.click();
        link.remove();
        setTimeout(() => { try { URL.revokeObjectURL(downloadURL); } catch (e) { } }, 60000);
    };

    const isUrlExpired = (response) => Boolean(response && (response.status === 403 || response.status === 410));

    const isAbortError = (err) => {
        if (!err) return false;
        if (err.name === 'AbortError') return true;
        if (err.name === 'TimeoutError') return false;
        const msg = (err.message || '').toLowerCase();
        return msg.includes('abort') || msg.includes('signal is aborted');
    };

    const makeChunkedRequest = async (chunkUrl, start, end) => {
        const localController = (typeof AbortController !== 'undefined') ? new AbortController() : null;
        const cancelChecker = setInterval(() => {
            if (isCancelled && localController) {
                try { localController.abort(); } catch (e) { }
            }
        }, 50);

        try {
            const response = await fetch(chunkUrl, {
                credentials: 'include',
                headers: {
                    Range: `bytes=${start}-${end}`,
                    'Cache-Control': 'no-cache',
                    Pragma: 'no-cache'
                },
                signal: localController ? localController.signal : undefined
            });
            return { response, controller: localController };
        } finally {
            clearInterval(cancelChecker);
        }
    };

    async function probeVideoSize() {
        let totalSize = 0;
        let rangeSupported = false;

        try {
            const probe = await fetch(url, {
                credentials: 'include',
                headers: { Range: 'bytes=0-0' },
                signal: abortController ? abortController.signal : undefined
            });

            if (isUrlExpired(probe)) {
                return { expired: true, totalSize: 0, rangeSupported: false };
            }

            if (probe.status === 206 || probe.ok) {
                if (probe.status === 206) rangeSupported = true;

                const contentRange = probe.headers.get('Content-Range');
                const rangeMatch = contentRange && contentRange.match(/\/(\d+)/);
                if (rangeMatch) {
                    totalSize = parseInt(rangeMatch[1], 10);
                    rangeSupported = true;
                }

                if (!totalSize) {
                    const contentLength = probe.headers.get('Content-Length');
                    const lengthNum = contentLength ? parseInt(contentLength, 10) : 0;
                    if (lengthNum > 1) {
                        totalSize = lengthNum;
                        rangeSupported = false;
                    }
                }
            }

            try { await probe.arrayBuffer(); } catch (e) { }
        } catch (err) {
            if (isCancelled) throw err;
        }

        return { expired: false, totalSize, rangeSupported };
    }

    async function streamingDownload() {
        let lastErr = null;

        for (let attempt = 1; attempt <= STREAMING_MAX_RETRIES; attempt++) {
            if (isCancelled) {
                report('cancelled', 0, 0, 0, null);
                cleanup();
                return;
            }

            let response;
            try {
                response = await fetch(url, {
                    credentials: 'include',
                    signal: abortController ? abortController.signal : undefined
                });
            } catch (e) {
                lastErr = e;
                if (isCancelled) {
                    report('cancelled', 0, 0, 0, null);
                    cleanup();
                    return;
                }
                if (attempt < STREAMING_MAX_RETRIES) {
                    await sleep(500 * attempt);
                    continue;
                }
                break;
            }

            if (isUrlExpired(response)) {
                report('error', 0, 0, 0, 'Video URL has expired. Reload the Drive tab to recapture a fresh URL.');
                cleanup();
                return;
            }

            if (!response.ok && response.status !== 206) {
                lastErr = new Error(`HTTP ${response.status}`);
                if (attempt < STREAMING_MAX_RETRIES) {
                    await sleep(500 * attempt);
                    continue;
                }
                break;
            }

            const contentLength = parseInt(response.headers.get('Content-Length') || '0', 10);
            const reader = response.body ? response.body.getReader() : null;

            if (!reader) {
                try {
                    const blob = await response.blob();
                    triggerDownload(blob);
                    report('completed', blob.size, blob.size, 100, null);
                } catch (e) {
                    report('error', 0, 0, 0, e && e.message ? e.message : String(e));
                }
                cleanup();
                return;
            }

            const chunks = [];
            let received = 0;

            try {
                while (true) {
                    if (isCancelled) {
                        try { reader.cancel(); } catch (e) { }
                        report('cancelled', received, contentLength, 0, null);
                        cleanup();
                        return;
                    }

                    if (isPaused) {
                        const pausedPct = contentLength > 0 ? Math.round((received / contentLength) * 100) : 0;
                        report('paused', received, contentLength, pausedPct, null);
                        await waitIfPaused();
                        if (isCancelled) {
                            try { reader.cancel(); } catch (e) { }
                            report('cancelled', received, contentLength, 0, null);
                            cleanup();
                            return;
                        }
                        report('downloading', received, contentLength, pausedPct, null);
                    }

                    const { done, value } = await reader.read();
                    if (done) break;

                    chunks.push(value);
                    received += value.byteLength;
                    const percent = contentLength > 0
                        ? Math.min(100, Math.round((received / contentLength) * 100))
                        : 0;
                    report('downloading', received, contentLength, percent, null);
                }

                const blob = new Blob(chunks, { type: 'video/mp4' });
                triggerDownload(blob);
                report('completed', blob.size, blob.size, 100, null);
                cleanup();
                return;
            } catch (e) {
                if (isCancelled) {
                    report('cancelled', received, contentLength, 0, null);
                    cleanup();
                    return;
                }
                if (isPaused) {
                    await waitIfPaused();
                    if (isCancelled) {
                        report('cancelled', received, contentLength, 0, null);
                        cleanup();
                        return;
                    }
                    const resumePct = contentLength > 0 ? Math.round((received / contentLength) * 100) : 0;
                    report('downloading', received, contentLength, resumePct, null);
                    continue;
                }
                if (isAbortError(e) && !isCancelled) continue;

                lastErr = e;
                if (attempt < STREAMING_MAX_RETRIES) {
                    await sleep(500 * attempt);
                    continue;
                }
                report('error', received, contentLength, 0, e && e.message ? e.message : String(e));
                cleanup();
                return;
            }
        }

        if (lastErr) {
            report(
                isCancelled ? 'cancelled' : 'error',
                0,
                0,
                0,
                isCancelled ? null : (lastErr.message || String(lastErr))
            );
        }
        cleanup();
    }

    async function chunkedDownload(totalSize) {
        const ranges = [];
        for (let start = 0; start < totalSize; start += CHUNK_SIZE) {
            ranges.push({ start, end: Math.min(start + CHUNK_SIZE - 1, totalSize - 1) });
        }

        report('downloading', 0, totalSize, 0, null);

        const chunks = new Array(ranges.length);
        let nextIndex = 0;
        let bytesDownloaded = 0;
        let lastReportTime = 0;

        async function downloadSingleChunk(index) {
            const { start, end } = ranges[index];
            const expected = end - start + 1;

            for (let attempt = 1; attempt <= MAX_RETRIES; attempt++) {
                if (isCancelled) return;
                if (isPaused) {
                    await waitIfPaused();
                    if (isCancelled) return;
                }

                let response = null;
                try {
                    const sep = url.includes('?') ? '&' : '?';
                    const chunkUrl = `${url}${sep}rn=${index}.${attempt}.${Date.now()}`;
                    const result = await makeChunkedRequest(chunkUrl, start, end);
                    response = result.response;

                    if (response.status === 200 && response.headers.get('Content-Range')) {
                        throw new Error('Server ignored Range header. Cannot safely download in chunks. Try again or use a different video.');
                    }

                    if (isUrlExpired(response)) {
                        throw new Error('Video URL has expired. Reload the Drive tab to recapture a fresh URL.');
                    }

                    if (!response.ok && response.status !== 206) {
                        response = null;
                    }
                } catch (e) {
                    if (isCancelled) return;
                    if (isPaused) {
                        await waitIfPaused();
                        if (isCancelled) return;
                        attempt--;
                        continue;
                    }
                    if (isAbortError(e) && !isCancelled) {
                        attempt--;
                        continue;
                    }
                    if (e.message && (e.message.includes('Range header') || e.message.includes('expired'))) {
                        throw e;
                    }
                    response = null;
                }

                if (!response) {
                    if (attempt < MAX_RETRIES) {
                        await sleepCancellable(200 * attempt);
                        continue;
                    }
                    throw new Error(`Chunk ${index + 1} failed after ${MAX_RETRIES} retries`);
                }

                let data;
                try {
                    data = await response.arrayBuffer();
                } catch (e) {
                    if (isCancelled) return;
                    if (isPaused) {
                        await waitIfPaused();
                        if (isCancelled) return;
                        attempt--;
                        continue;
                    }
                    if (isAbortError(e) && !isCancelled) {
                        attempt--;
                        continue;
                    }
                    if (attempt < MAX_RETRIES) {
                        await sleepCancellable(200 * attempt);
                        continue;
                    }
                    throw e;
                }

                if (isCancelled) return;

                if (data.byteLength < expected) {
                    if (attempt < MAX_RETRIES) {
                        await sleep(200 * attempt);
                        continue;
                    }
                    throw new Error(`Chunk ${index + 1} short read: ${data.byteLength}/${expected}`);
                }

                chunks[index] = data.byteLength > expected ? data.slice(0, expected) : data;
                bytesDownloaded += chunks[index].byteLength;

                const now = Date.now();
                if (now - lastReportTime > 100 || bytesDownloaded >= totalSize) {
                    lastReportTime = now;
                    const percent = Math.min(100, Math.round((bytesDownloaded / totalSize) * 100));
                    report('downloading', bytesDownloaded, totalSize, percent, null);
                }
                return;
            }

            throw new Error(`Chunk ${index + 1} failed after ${MAX_RETRIES} retries`);
        }

        async function worker() {
            while (true) {
                if (isCancelled) return;
                const index = nextIndex++;
                if (index >= ranges.length) return;
                await downloadSingleChunk(index);
            }
        }

        try {
            await Promise.all(
                Array.from({ length: Math.min(CONCURRENCY, ranges.length) }, () => worker())
            );

            if (isCancelled) {
                report('cancelled', bytesDownloaded, totalSize, Math.round((bytesDownloaded / totalSize) * 100), null);
                return;
            }

            const blob = new Blob(chunks, { type: 'video/mp4' });
            if (blob.size !== totalSize) {
                throw new Error(`Final size mismatch: ${blob.size}/${totalSize}`);
            }

            triggerDownload(blob);
            report('completed', blob.size, blob.size, 100, null);
        } catch (err) {
            const percent = totalSize > 0 ? Math.round((bytesDownloaded / totalSize) * 100) : 0;
            if (isCancelled) {
                report('cancelled', bytesDownloaded, totalSize, percent, null);
            } else {
                report('error', bytesDownloaded, totalSize, percent, err && err.message ? err.message : String(err));
            }
        } finally {
            cleanup();
        }
    }

    (async () => {
        try {
            report('starting', 0, 0, 0, null);

            if (isCancelled) {
                report('cancelled', 0, 0, 0, null);
                cleanup();
                return;
            }

            const probe = await probeVideoSize();
            if (probe.expired) {
                report('error', 0, 0, 0, 'Video URL has expired. Reload the Drive tab to recapture a fresh URL.');
                cleanup();
                return;
            }

            if (isCancelled) {
                report('cancelled', 0, 0, 0, null);
                cleanup();
                return;
            }

            if (!probe.totalSize || probe.totalSize < MIN_RELIABLE_SIZE || !probe.rangeSupported) {
                await streamingDownload();
                return;
            }

            await chunkedDownload(probe.totalSize);
        } catch (err) {
            if (isCancelled) {
                report('cancelled', 0, 0, 0, null);
            } else {
                report('error', 0, 0, 0, err && err.message ? err.message : String(err));
            }
            cleanup();
        }
    })();
}
