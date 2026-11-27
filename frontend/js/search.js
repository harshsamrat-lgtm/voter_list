/**
 * Public Voter Search Portal - Frontend Logic
 * Handles real-time search, filters, pagination, and official voter slip modal.
 */

// Global Authenticated Fetch Interceptor
if (window.VoterAuth) {
    const origFetch = window.fetch;
    window.fetch = function (url, opts = {}) {
        opts = opts || {};
        opts.headers = opts.headers || {};
        if (opts.headers instanceof Headers) {
            if (!opts.headers.has('ngrok-skip-browser-warning')) opts.headers.set('ngrok-skip-browser-warning', 'true');
        } else {
            opts.headers['ngrok-skip-browser-warning'] = 'true';
        }
        const token = window.VoterAuth.getToken();
        if (token) {
            if (opts.headers instanceof Headers) {
                if (!opts.headers.has('Authorization')) opts.headers.set('Authorization', 'Bearer ' + token);
            } else {
                if (!opts.headers['Authorization']) opts.headers['Authorization'] = 'Bearer ' + token;
                if (!opts.headers['x-auth-token']) opts.headers['x-auth-token'] = token;
            }
        }
        return origFetch(url, opts).then(response => {
            if (response.status === 401 && !url.includes('/api/auth/')) {
                // Session expired or unauthenticated -> lock screen immediately
                if (typeof applyAuthState === 'function') {
                    applyAuthState(null);
                }
            }
            return response;
        });
    };
}

// State
const state = {
    page: 1,
    limit: 30,
    totalRecords: 0,
    totalFiltered: 0,
    totalPages: 1,
    records: [],
    currentSlip: null
};

// DOM Elements
const elements = {
    mainSearchBarContainer: document.getElementById('mainSearchBarContainer'),
    mainSearchInput: document.getElementById('mainSearchInput'),
    searchBtn: document.getElementById('searchBtn'),
    toggleFiltersBtn: document.getElementById('toggleFiltersBtn'),
    advancedPanel: document.getElementById('advancedPanel'),

    // Filter fields
    filterName: document.getElementById('filterName'),
    filterRelName: document.getElementById('filterRelName'),
    filterEpic: document.getElementById('filterEpic'),
    filterPart: document.getElementById('filterPart'),
    filterAssembly: document.getElementById('filterAssembly'),
    filterHouse: document.getElementById('filterHouse'),
    filterGender: document.getElementById('filterGender'),
    filterMinAge: document.getElementById('filterMinAge'),
    filterMaxAge: document.getElementById('filterMaxAge'),
    resetFiltersBtn: document.getElementById('resetFiltersBtn'),

    // Stats Pills
    statTotalVoters: document.getElementById('statTotalVoters'),
    statTotalParts: document.getElementById('statTotalParts'),

    // Results
    resultsTitle: document.getElementById('resultsTitle'),
    exportExcelBtn: document.getElementById('exportExcelBtn'),
    desktopTableBody: document.getElementById('desktopTableBody'),
    mobileCardsContainer: document.getElementById('mobileCardsContainer'),

    // Pagination
    paginationInfo: document.getElementById('paginationInfo'),
    pageIndicator: document.getElementById('pageIndicator'),
    prevBtn: document.getElementById('prevBtn'),
    nextBtn: document.getElementById('nextBtn'),

    // Slip Modal
    slipModal: document.getElementById('slipModal'),
    slipAssembly: document.getElementById('slipAssembly'),
    slipPartNo: document.getElementById('slipPartNo'),
    slipStation: document.getElementById('slipStation'),
    slipSerial: document.getElementById('slipSerial'),
    slipName: document.getElementById('slipName'),
    slipRelType: document.getElementById('slipRelType'),
    slipRelName: document.getElementById('slipRelName'),
    slipEpic: document.getElementById('slipEpic'),
    slipGenderAge: document.getElementById('slipGenderAge'),
    slipHouse: document.getElementById('slipHouse'),
    slipShareWaBtn: document.getElementById('slipShareWaBtn'),
    slipPrintBtn: document.getElementById('slipPrintBtn'),
    slipCloseBtn: document.getElementById('slipCloseBtn')
};

// Initialize
document.addEventListener('DOMContentLoaded', async () => {
    setupGateEventListener();
    setupAuthEventListeners();
    setupEventListeners();

    // Check for Public QR Search Token first (allows searching without login!)
    const urlParams = new URLSearchParams(window.location.search);
    const publicToken = urlParams.get('token');
    if (publicToken) {
        const pNav = document.getElementById('panchayatSearchNavBtn');
        if (pNav) pNav.style.display = 'none';
        const isPublicLoaded = await initPublicSearch(publicToken);
        if (isPublicLoaded) {
            return;
        }
        if (pNav) pNav.style.display = 'inline-flex';
    }

    // Check existing session on load
    try {
        const user = await window.VoterAuth.checkMe();
        applyAuthState(user);
        if (user) {
            renderInitialState();
        }
    } catch (e) {
        applyAuthState(null);
    }
});

function getOrCreateDeviceId() {
    let devId = localStorage.getItem('public_voter_device_id');
    if (!devId) {
        devId = 'dev_' + Math.random().toString(36).substring(2, 10) + Date.now().toString(36);
        localStorage.setItem('public_voter_device_id', devId);
        document.cookie = `device_id=${devId}; max-age=31536000; path=/; SameSite=Lax`;
    }
    return devId;
}

async function initPublicSearch(token) {
    try {
        const deviceId = getOrCreateDeviceId();
        const res = await fetch(`/api/public-search/info?token=${encodeURIComponent(token)}&device_id=${encodeURIComponent(deviceId)}&_t=${Date.now()}`, { cache: 'no-store' });
        const data = await res.json();

        if (!data.valid) {
            const gate = document.getElementById('portalLoginGate');
            const app = document.getElementById('portalMainApp');
            if (gate) gate.style.display = 'flex';
            if (app) app.style.display = 'none';
            const gateErr = document.getElementById('gateLoginError');
            if (gateErr) {
                gateErr.innerText = `⚠️ ${data.error || 'अमान्य सर्च टोकन'}`;
                gateErr.style.display = 'block';
            }
            return false;
        }

        // Token is valid! Set state and reveal search interface without login
        state.publicToken = token;
        state.publicInfo = data;
        state.remainingSearches = data.remaining_searches;
        state.searchLimit = data.search_limit;
        state.publicAssembly = data.assembly;
        state.publicShortCode = data.short_code || '';
        state.quotaRequested = Boolean(data.quota_requested);
        state.searcherRegistered = Boolean(data.searcher_registered);
        state.searcherName = data.searcher_name || '';
        state.searcherMobile = data.searcher_mobile || '';

        const gate = document.getElementById('portalLoginGate');
        const app = document.getElementById('portalMainApp');
        if (gate) gate.style.display = 'none';
        if (app) app.style.display = 'block';

        const authWidget = document.getElementById('portalAuthWidget');
        if (authWidget) {
            authWidget.innerHTML = `
                <div class="portal-user-badge" style="background:#EFF6FF; border:1px solid #BFDBFE;">
                    <span class="portal-role-tag" style="background:#DBEAFE; color:#1E40AF; border:1px solid #93C5FD; font-weight:700;">📱 सार्वजनिक खोज (QR एक्सेस)</span>
                    <span class="portal-user-name" style="color:#1E3A8A; font-weight:700;">🏛️ ${data.assembly}</span>
                </div>
            `;
        }

        const adminAction = document.getElementById('adminHeaderAction');
        if (adminAction) adminAction.style.display = 'none';
        const panchayatBtn = document.getElementById('panchayatSearchNavBtn');
        if (panchayatBtn) panchayatBtn.style.display = 'none';

        // Special Campaign QR: Hide universal textbox (logged-in only), keep Detailed Filter panel open
        if (elements.mainSearchBarContainer) elements.mainSearchBarContainer.style.display = 'none';
        if (elements.mainSearchInput) elements.mainSearchInput.value = '';
        if (elements.toggleFiltersBtn) elements.toggleFiltersBtn.style.display = 'none';
        if (elements.advancedPanel) elements.advancedPanel.style.display = 'grid';

        // Render Public Search Banner with remaining searches
        renderPublicBanner(data);
        renderInitialState();

        // Lock assembly filter if present
        if (elements.filterAssembly) {
            elements.filterAssembly.value = data.assembly;
            elements.filterAssembly.disabled = true;
        }

        // Setup Campaign First-Time Searcher & Notice Modal events
        setupCampaignSearcherListeners();
        if (!state.searcherRegistered) {
            openCampaignSearcherModal();
        }

        lucide.createIcons();
        return true;
    } catch (err) {
        console.error("Public search initialization failed:", err);
        return false;
    }
}

function renderPublicBanner(data) {
    const banner = document.getElementById('publicSearchBanner');
    if (!banner) return;
    banner.style.display = 'block';

    const titleEl = document.getElementById('publicSearchTitle');
    if (titleEl) titleEl.innerText = data.title || `${data.assembly} — सार्वजनिक मतदाता खोज`;

    const assemblyEl = document.getElementById('publicAssemblyText');
    if (assemblyEl) assemblyEl.innerText = data.assembly;

    const expiryEl = document.getElementById('publicExpiryText');
    if (expiryEl) expiryEl.innerText = data.valid_until_formatted || '--';

    const codeEl = document.getElementById('publicDeviceCodeText');
    if (codeEl) codeEl.innerText = data.short_code || '--';

    const searcherPill = document.getElementById('publicSearcherPill');
    const searcherInfoText = document.getElementById('publicSearcherInfoText');
    if (searcherPill && searcherInfoText) {
        if (data.searcher_name && data.searcher_mobile) {
            searcherInfoText.innerText = `${data.searcher_name} (${data.searcher_mobile})`;
            searcherPill.style.display = 'inline-flex';
        } else {
            searcherPill.style.display = 'none';
        }
    }

    const advStrip = document.getElementById('publicAdvisoryStrip');
    const advLimitText = document.getElementById('publicAdvisoryLimitText');
    const advExpiryText = document.getElementById('publicAdvisoryExpiryText');
    if (advStrip && advLimitText) {
        advLimitText.innerText = `${data.search_limit || 5}`;
        if (advExpiryText) advExpiryText.innerText = data.valid_until_formatted || '--';
        advStrip.style.display = 'block';
    }

    updateRemainingDisplay(data.remaining_searches, data.search_limit, data.is_expired, data.is_exhausted);
}

let _campaignModalWired = false;
function setupCampaignSearcherListeners() {
    if (_campaignModalWired) return;
    _campaignModalWired = true;

    const form = document.getElementById('campaignSearcherForm');
    if (form) {
        form.addEventListener('submit', async (e) => {
            e.preventDefault();
            const nameInp = document.getElementById('campaignSearcherName');
            const mobInp = document.getElementById('campaignSearcherMobile');
            const errEl = document.getElementById('campaignSearcherError');
            const btn = document.getElementById('campaignSearcherSubmitBtn');

            const sName = nameInp ? nameInp.value.trim() : '';
            const sMobile = mobInp ? mobInp.value.replace(/\D/g, '').slice(-10) : '';

            if (errEl) errEl.style.display = 'none';
            if (sName.length < 2) {
                if (errEl) {
                    errEl.innerText = 'कृपया अपना सही नाम (कम से कम 2 अक्षर) लिखें।';
                    errEl.style.display = 'block';
                }
                if (nameInp) nameInp.focus();
                return;
            }
            if (sMobile.length !== 10 || !/^[6-9]\d{9}$/.test(sMobile)) {
                if (errEl) {
                    errEl.innerText = 'कृपया 10 अंकों का मान्य मोबाइल नंबर लिखें।';
                    errEl.style.display = 'block';
                }
                if (mobInp) mobInp.focus();
                return;
            }

            if (btn) {
                btn.disabled = true;
                btn.innerText = 'सुरक्षित किया जा रहा है...';
            }
            try {
                const resp = await fetch('/api/public-search/register', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({
                        token: state.publicToken,
                        device_id: getOrCreateDeviceId(),
                        searcher_name: sName,
                        searcher_mobile: sMobile
                    })
                });
                const resData = await resp.json();
                if (!resp.ok || !resData.valid) {
                    throw new Error(resData.detail || resData.error || 'पंजीकरण सहेजा नहीं जा सका।');
                }

                state.publicInfo = resData;
                state.searcherRegistered = true;
                state.searcherName = resData.searcher_name || sName;
                state.searcherMobile = resData.searcher_mobile || sMobile;
                state.remainingSearches = resData.remaining_searches;
                state.searchLimit = resData.search_limit;
                renderPublicBanner(resData);

                const regModal = document.getElementById('campaignSearcherModal');
                if (regModal) regModal.style.display = 'none';
                openCampaignLimitNoticeModal(resData);
            } catch (err) {
                if (errEl) {
                    errEl.innerText = err.message || 'त्रुटि हुई, कृपया पुनः प्रयास करें।';
                    errEl.style.display = 'block';
                }
            } finally {
                if (btn) {
                    btn.disabled = false;
                    btn.innerText = 'आगे बढ़ें →';
                }
            }
        });
    }

    const contBtn = document.getElementById('campaignNoticeContinueBtn');
    if (contBtn) {
        contBtn.addEventListener('click', () => {
            const noticeModal = document.getElementById('campaignLimitNoticeModal');
            if (noticeModal) noticeModal.style.display = 'none';
            if (elements.filterName) elements.filterName.focus();
        });
    }
}

function openCampaignSearcherModal() {
    const modal = document.getElementById('campaignSearcherModal');
    if (!modal) return;
    modal.style.display = 'flex';
    setTimeout(() => {
        document.getElementById('campaignSearcherName')?.focus();
    }, 100);
}

function openCampaignLimitNoticeModal(info) {
    const modal = document.getElementById('campaignLimitNoticeModal');
    if (!modal) return;
    const limitVal = info.remaining_searches !== undefined ? info.remaining_searches : (info.search_limit || state.searchLimit || 5);
    const totalLimit = info.search_limit || limitVal;
    const greetEl = document.getElementById('noticeGreetingTitle');
    const limNumEl = document.getElementById('noticeLimitNumber');
    const limInEl = document.getElementById('noticeLimitInline');
    const expInEl = document.getElementById('noticeExpiryInline');
    const acEl = document.getElementById('noticeAssemblyName');
    const expEl = document.getElementById('noticeValidUntil');

    if (greetEl) greetEl.innerText = `🙏 नमस्ते ${info.searcher_name || state.searcherName || ''} जी!`;
    if (limNumEl) limNumEl.innerText = `${limitVal} / ${totalLimit} बार`;
    if (limInEl) limInEl.innerText = `${limitVal}`;
    if (expInEl) expInEl.innerText = info.valid_until_formatted || '--';
    if (acEl) acEl.innerText = info.assembly || state.publicAssembly || '--';
    if (expEl) expEl.innerText = info.valid_until_formatted || '--';

    modal.style.display = 'flex';
}

// Silent background re-sync so worker panel always matches admin panel in real time
let _lastSilentQuotaSync = 0;
async function silentSyncPublicQuota(force = false) {
    if (!state.publicToken) return;
    const now = Date.now();
    if (!force && now - _lastSilentQuotaSync < 4000) return;
    _lastSilentQuotaSync = now;
    try {
        const deviceId = getOrCreateDeviceId();
        const res = await fetch(`/api/public-search/info?token=${encodeURIComponent(state.publicToken)}&device_id=${encodeURIComponent(deviceId)}&_t=${now}`, { cache: 'no-store' });
        const data = await res.json();
        if (data && data.valid) {
            state.publicInfo = data;
            state.remainingSearches = data.remaining_searches;
            state.searchLimit = data.search_limit;
            renderPublicBanner(data);
        }
    } catch (e) { }
}
window.addEventListener('focus', () => silentSyncPublicQuota(true));
document.addEventListener('visibilitychange', () => {
    if (document.visibilityState === 'visible') silentSyncPublicQuota(true);
});
setInterval(() => {
    if (state.publicToken && document.visibilityState === 'visible') {
        silentSyncPublicQuota(false);
    }
}, 8000);

function updateRemainingDisplay(remaining, limit, isExpired, isExhausted) {
    const counterEl = document.getElementById('publicRemainingCounter');
    const alertEl = document.getElementById('publicAlertBar');
    const searchBtn = document.getElementById('searchBtn');
    const mainInput = document.getElementById('mainSearchInput');

    if (counterEl) {
        counterEl.innerText = `${remaining} / ${limit} बार शेष`;
        counterEl.className = 'psb-quota-value' + (remaining === 0 ? ' exhausted' : (remaining <= 2 ? ' warning' : ''));
    }

    if (isExpired) {
        if (alertEl) {
            alertEl.className = 'psb-alert-bar danger';
            alertEl.innerHTML = `<span>⏳ <strong>सर्च अवधि समाप्त:</strong> यह सार्वजनिक सर्च सुविधा निर्धारित दिनांक पर समाप्त हो चुकी है। अब इस लिंक से खोज नहीं की जा सकती।</span>`;
            alertEl.style.display = 'flex';
        }
        if (searchBtn) searchBtn.disabled = true;
        if (mainInput) mainInput.disabled = true;
    } else if (isExhausted || remaining <= 0) {
        if (alertEl) {
            alertEl.className = 'psb-alert-bar danger';
            alertEl.innerHTML = `<span>⚠️ <strong>सर्च सीमा पूर्ण:</strong> आपके मोबाइल की निर्धारित सर्च सीमा (${limit} बार) पूर्ण हो चुकी है। अब इस डिवाइस से और खोज नहीं की जा सकती।</span>`;
            alertEl.style.display = 'flex';
        }
        if (searchBtn) searchBtn.disabled = true;
        if (mainInput) mainInput.disabled = true;
    } else if (remaining === 1) {
        if (alertEl) {
            alertEl.className = 'psb-alert-bar warning';
            alertEl.innerHTML = `<span>⚠️ <strong>सावधानी:</strong> आपके पास केवल 1 अंतिम सर्च शेष बची है।</span>`;
            alertEl.style.display = 'flex';
        }
        if (searchBtn) searchBtn.disabled = false;
        if (mainInput) mainInput.disabled = false;
    } else {
        if (alertEl) alertEl.style.display = 'none';
        if (searchBtn) searchBtn.disabled = false;
        if (mainInput) mainInput.disabled = false;
    }
}

window.addEventListener('resize', checkDeviceDisplay);

// State applier: Toggles between locked Login Gate and full search app
function applyAuthState(user) {
    const gate = document.getElementById('portalLoginGate');
    const app = document.getElementById('portalMainApp');
    const authWidget = document.getElementById('portalAuthWidget');
    const adminAction = document.getElementById('adminHeaderAction');

    if (user) {
        // Authenticated: show search application, hide login gate
        if (gate) gate.style.display = 'none';
        if (app) app.style.display = 'block';

        // Show universal textbox ONLY to logged-in users; keep detailed filters open by default
        if (elements.mainSearchBarContainer) {
            elements.mainSearchBarContainer.style.display = state.publicToken ? 'none' : 'flex';
        }
        if (elements.toggleFiltersBtn) {
            elements.toggleFiltersBtn.style.display = 'none';
        }
        if (elements.advancedPanel) {
            elements.advancedPanel.style.display = 'grid';
        }

        const isAdmin = user.role === 'admin';
        const isOperator = user.role === 'operator';
        const canAccessPortal = isAdmin || isOperator;

        if (authWidget) {
            const roleBadgeHtml = isAdmin
                ? `<span class="portal-role-tag admin">👑 एडमिन</span>`
                : (isOperator
                    ? `<span class="portal-role-tag operator" style="background:#e0e7ff; color:#3730a3; border:1px solid #c7d2fe; font-weight:700;">📝 ऑपरेटर</span>`
                    : `<span class="portal-role-tag">👤 कार्यकर्ता</span>`);

            authWidget.innerHTML = `
                <div class="portal-user-badge">
                    ${roleBadgeHtml}
                    <span class="portal-user-name" title="${user.full_name || user.username}">👤 ${user.username}</span>
                    <button class="portal-btn-icon" id="portalChangePwdBtn" title="पासवर्ड बदलें">
                        <i data-lucide="key-round" style="width: 14px; height: 14px;"></i>
                    </button>
                    <button class="portal-btn-icon" id="portalLogoutBtn" title="लॉगआउट">
                        <i data-lucide="log-out" style="width: 14px; height: 14px;"></i>
                    </button>
                </div>
            `;
            document.getElementById('portalChangePwdBtn')?.addEventListener('click', openChangePwdModal);
            document.getElementById('portalLogoutBtn')?.addEventListener('click', handleLogout);
        }

        if (adminAction) {
            adminAction.style.display = canAccessPortal ? 'inline-flex' : 'none';
            const portalNavText = document.getElementById('portalNavText');
            const adminLinkBtn = document.getElementById('adminLinkBtn');
            if (portalNavText) {
                portalNavText.innerText = isAdmin ? 'एडमिन पैनल' : 'पोर्टल में जाएँ';
            }
            if (adminLinkBtn) {
                adminLinkBtn.title = isAdmin ? 'एडमिन PDF कनवर्टर व डेटाबेस' : 'डाटा ऑपरेटर कनवर्टर व संपादन पोर्टल';
            }
        }

        fetchStats();
    } else {
        // Unauthenticated: Strictly LOCK screen! Hide app, show login gate
        if (app) app.style.display = 'none';
        if (gate) gate.style.display = 'flex';
        if (elements.mainSearchBarContainer) elements.mainSearchBarContainer.style.display = 'none';
        if (elements.mainSearchInput) elements.mainSearchInput.value = '';

        if (authWidget) {
            authWidget.innerHTML = '';
        }
        if (adminAction) {
            adminAction.style.display = 'none';
        }

        const gateErr = document.getElementById('gateLoginError');
        if (gateErr) gateErr.style.display = 'none';
        const gateForm = document.getElementById('portalGateForm');
        if (gateForm) gateForm.reset();
    }
    lucide.createIcons();
}

function checkDeviceDisplay() {
    const adminAction = document.getElementById('adminHeaderAction');
    const user = window.VoterAuth ? window.VoterAuth.getUser() : null;
    const canAccessPortal = Boolean(user && (user.role === 'admin' || user.role === 'operator'));

    if (adminAction) {
        adminAction.style.display = canAccessPortal ? 'inline-flex' : 'none';
        const portalNavText = document.getElementById('portalNavText');
        const adminLinkBtn = document.getElementById('adminLinkBtn');
        if (portalNavText && user) {
            portalNavText.innerText = user.role === 'admin' ? 'एडमिन पैनल' : 'पोर्टल में जाएँ';
        }
        if (adminLinkBtn && user) {
            adminLinkBtn.title = user.role === 'admin' ? 'एडमिन PDF कनवर्टर व डेटाबेस' : 'डाटा ऑपरेटर कनवर्टर व संपादन पोर्टल';
        }
    }
}

function setupGateEventListener() {
    const gateForm = document.getElementById('portalGateForm');
    if (gateForm) {
        gateForm.addEventListener('submit', handleGateLoginSubmit);
    }
}

async function handleGateLoginSubmit(e) {
    e.preventDefault();
    const uInput = document.getElementById('gateLoginUsername');
    const pInput = document.getElementById('gateLoginPassword');
    const err = document.getElementById('gateLoginError');
    const btn = document.getElementById('gateSubmitBtn');

    const username = uInput ? uInput.value.trim() : '';
    const password = pInput ? pInput.value : '';

    if (!username || !password) return;

    if (err) err.style.display = 'none';
    if (btn) {
        btn.disabled = true;
        btn.innerHTML = `<i data-lucide="loader" class="spin"></i> लॉगिन हो रहा है...`;
        lucide.createIcons();
    }

    try {
        const data = await window.VoterAuth.login(username, password);
        applyAuthState(data.user);
        renderInitialState();
        showToast(`स्वागत है, ${data.user.full_name || data.user.username}!`, "info");
    } catch (error) {
        if (err) {
            err.innerText = error.message;
            err.style.display = 'block';
        }
    } finally {
        if (btn) {
            btn.disabled = false;
            btn.innerHTML = `<i data-lucide="log-in" style="width: 18px; height: 18px;"></i> <span>लॉगिन करें</span>`;
            lucide.createIcons();
        }
    }
}

function setupAuthEventListeners() {
    // Password Change Modal
    document.getElementById('closeChangeMyPwdModalBtn')?.addEventListener('click', closeChangePwdModal);
    document.getElementById('cancelChangeMyPwdBtn')?.addEventListener('click', closeChangePwdModal);
    document.getElementById('changeMyPwdModal')?.addEventListener('click', (e) => {
        if (e.target.id === 'changeMyPwdModal') closeChangePwdModal();
    });
    document.getElementById('changeMyPwdForm')?.addEventListener('submit', handleChangePwdSubmit);
}

function openChangePwdModal() {
    const modal = document.getElementById('changeMyPwdModal');
    const err = document.getElementById('changePwdError');
    if (err) err.style.display = 'none';
    document.getElementById('changeMyPwdForm')?.reset();
    if (modal) modal.style.display = 'flex';
    document.getElementById('myOldPassword')?.focus();
    lucide.createIcons();
}

function closeChangePwdModal() {
    const modal = document.getElementById('changeMyPwdModal');
    if (modal) modal.style.display = 'none';
}

async function handleChangePwdSubmit(e) {
    e.preventDefault();
    const oldPwd = document.getElementById('myOldPassword').value;
    const newPwd = document.getElementById('myNewPassword').value;
    const confirmPwd = document.getElementById('myConfirmPassword').value;
    const err = document.getElementById('changePwdError');

    if (newPwd !== confirmPwd) {
        if (err) {
            err.innerText = "नया पासवर्ड और पुष्टि पासवर्ड मेल नहीं खाते।";
            err.style.display = 'block';
        }
        return;
    }

    try {
        await window.VoterAuth.changePassword(newPwd, oldPwd);
        closeChangePwdModal();
        showToast("पासवर्ड सफलतापूर्वक बदल गया!", "info");
    } catch (error) {
        if (err) {
            err.innerText = error.message;
            err.style.display = 'block';
        }
    }
}

async function handleLogout() {
    await window.VoterAuth.logout();
    applyAuthState(null);
    showToast("सफलतापूर्वक लॉगआउट हो गया।", "info");
}

// Event Listeners
function setupEventListeners() {
    elements.searchBtn.addEventListener('click', () => {
        state.page = 1;
        performSearch();
    });

    if (elements.mainSearchInput) {
        elements.mainSearchInput.addEventListener('keypress', (e) => {
            if (e.key === 'Enter') {
                state.page = 1;
                performSearch();
            }
        });
    }

    // Trigger search on Enter inside any detailed filter input
    [
        elements.filterName,
        elements.filterRelName,
        elements.filterEpic,
        elements.filterPart,
        elements.filterAssembly,
        elements.filterHouse,
        elements.filterMinAge,
        elements.filterMaxAge
    ].forEach((inputEl) => {
        if (inputEl) {
            inputEl.addEventListener('keypress', (e) => {
                if (e.key === 'Enter') {
                    state.page = 1;
                    performSearch();
                }
            });
        }
    });

    if (elements.toggleFiltersBtn) {
        elements.toggleFiltersBtn.addEventListener('click', () => {
            if (elements.advancedPanel) {
                elements.advancedPanel.style.display = 'grid';
            }
        });
    }

    elements.resetFiltersBtn.addEventListener('click', resetFilters);

    if (elements.exportExcelBtn) {
        elements.exportExcelBtn.addEventListener('click', exportToExcel);
    }

    elements.prevBtn.addEventListener('click', () => {
        if (state.page > 1) {
            state.page--;
            performSearch();
        }
    });

    elements.nextBtn.addEventListener('click', () => {
        if (state.page < state.totalPages) {
            state.page++;
            performSearch();
        }
    });

    // Slip Modal Actions
    elements.slipCloseBtn.addEventListener('click', closeSlipModal);
    elements.slipModal.addEventListener('click', (e) => {
        if (e.target === elements.slipModal) closeSlipModal();
    });

    elements.slipPrintBtn.addEventListener('click', () => {
        window.print();
    });

    elements.slipShareWaBtn.addEventListener('click', shareSlipOnWhatsApp);

    // Portal Refresh Button
    const portalRefreshBtn = document.getElementById('portalRefreshBtn');
    if (portalRefreshBtn) {
        portalRefreshBtn.addEventListener('click', () => {
            portalRefreshBtn.classList.add('spinning');
            showToast('पोर्टल पुनः लोड हो रहा है...', 'info');
            setTimeout(() => {
                window.location.reload();
            }, 300);
        });
    }
}

// Fetch Global Statistics
async function fetchStats() {
    try {
        const tokParam = state.publicToken ? `?token=${encodeURIComponent(state.publicToken)}` : '';
        const statsRes = await fetch(`/api/database/stats${tokParam}`);
        if (statsRes.ok) {
            const data = await statsRes.json();
            if (elements.statTotalVoters) elements.statTotalVoters.innerText = (data.total_voters || 0).toLocaleString('hi-IN');
            if (elements.statTotalParts) elements.statTotalParts.innerText = (data.total_parts || 0).toLocaleString('hi-IN');
        }
        if (window.lucide) lucide.createIcons();
    } catch (e) {
        console.warn("Stats fetch failed", e);
    }
}

function isMainSearchBarVisible() {
    return Boolean(
        !state.publicToken &&
        elements.mainSearchBarContainer &&
        elements.mainSearchBarContainer.style.display !== 'none'
    );
}

// Build Search Query Parameters
function buildSearchParams() {
    const params = new URLSearchParams();
    params.append('page', state.page);
    params.append('limit', state.limit);

    const q = isMainSearchBarVisible() && elements.mainSearchInput ? elements.mainSearchInput.value.trim() : '';
    if (q) params.append('q', q);

    const name = elements.filterName.value.trim();
    if (name) params.append('name', name);

    const relName = elements.filterRelName.value.trim();
    if (relName) params.append('relation_name', relName);

    const epic = elements.filterEpic.value.trim();
    if (epic) params.append('epic_no', epic);

    const part = elements.filterPart.value.trim();
    if (part) params.append('part_no', part);

    const assembly = elements.filterAssembly.value.trim();
    if (assembly) params.append('assembly', assembly);

    const house = elements.filterHouse.value.trim();
    if (house) params.append('house_no', house);

    const gender = elements.filterGender.value;
    if (gender && gender !== 'all') params.append('gender', gender);

    const minAge = elements.filterMinAge.value.trim();
    if (minAge) params.append('min_age', minAge);

    const maxAge = elements.filterMaxAge.value.trim();
    if (maxAge) params.append('max_age', maxAge);

    // Explicitly identify online public portal search
    params.append('source', 'public');

    return params;
}

// Check if user has entered any search input or selected a filter
function hasSearchQuery() {
    const q = isMainSearchBarVisible() && elements.mainSearchInput ? elements.mainSearchInput.value.trim() : '';
    const name = elements.filterName ? elements.filterName.value.trim() : '';
    const relName = elements.filterRelName ? elements.filterRelName.value.trim() : '';
    const epic = elements.filterEpic ? elements.filterEpic.value.trim() : '';
    const part = elements.filterPart ? elements.filterPart.value.trim() : '';
    const assembly = elements.filterAssembly ? elements.filterAssembly.value.trim() : '';
    const house = elements.filterHouse ? elements.filterHouse.value.trim() : '';
    const gender = elements.filterGender ? elements.filterGender.value : 'all';
    const minAge = elements.filterMinAge ? elements.filterMinAge.value.trim() : '';
    const maxAge = elements.filterMaxAge ? elements.filterMaxAge.value.trim() : '';

    return Boolean(q || name || relName || epic || part || assembly || house || (gender && gender !== 'all') || minAge || maxAge);
}

// Render Initial Prompt (No voters shown until user searches)
function renderInitialState() {
    state.records = [];
    state.totalFiltered = 0;
    state.totalPages = 1;

    elements.resultsTitle.innerText = "मतदाता खोजें";

    const initialHtml = `
        <tr>
            <td colspan="8" style="text-align: center; padding: 55px 20px; color: var(--text-muted);">
                <div style="max-width: 480px; margin: 0 auto;">
                    <div style="width: 56px; height: 56px; border-radius: 50%; background: #fff7ed; display: flex; align-items: center; justify-content: center; margin: 0 auto 16px; border: 1px solid rgba(234, 88, 12, 0.25);">
                        <i data-lucide="search" style="width: 28px; height: 28px; stroke: #ea580c;"></i>
                    </div>
                    <h4 style="font-size: 1.1rem; font-weight: 700; color: #1e293b; margin-bottom: 8px;">
                        मतदाता खोजने के लिए ऊपर विवरण लिखें
                    </h4>
                    <p style="font-size: 0.9rem; color: #64748b; line-height: 1.5; margin: 0;">
                        सर्च बॉक्स में अपना नाम, पिता/पति का नाम या EPIC पहचान पत्र क्रमांक लिखें और <strong>"खोजें"</strong> बटन दबाएं।
                    </p>
                </div>
            </td>
        </tr>
    `;
    elements.desktopTableBody.innerHTML = initialHtml;

    elements.mobileCardsContainer.innerHTML = `
        <div style="text-align: center; padding: 45px 20px; background: #ffffff; border-radius: 12px; border: 1px solid var(--border-color); box-shadow: var(--shadow-sm);">
            <div style="width: 50px; height: 50px; border-radius: 50%; background: #fff7ed; display: flex; align-items: center; justify-content: center; margin: 0 auto 14px; border: 1px solid rgba(234, 88, 12, 0.25);">
                <i data-lucide="search" style="width: 24px; height: 24px; stroke: #ea580c;"></i>
            </div>
            <h4 style="font-size: 1rem; font-weight: 700; color: #1e293b; margin-bottom: 6px;">
                मतदाता खोजने के लिए विवरण लिखें
            </h4>
            <p style="font-size: 0.86rem; color: #64748b; line-height: 1.45; margin: 0;">
                नाम या EPIC नंबर लिखकर <strong>"खोजें"</strong> बटन दबाएं।
            </p>
        </div>
    `;

    if (elements.paginationInfo) {
        elements.paginationInfo.innerText = "खोज करने पर परिणाम यहाँ दिखेंगे";
    }
    if (elements.pageIndicator) {
        elements.pageIndicator.innerText = "पेज 1 / 1";
    }
    if (elements.prevBtn) elements.prevBtn.disabled = true;
    if (elements.nextBtn) elements.nextBtn.disabled = true;

    lucide.createIcons();
}

// Perform Search
async function performSearch() {
    const mainBarVisible = isMainSearchBarVisible();
    const qVal = mainBarVisible && elements.mainSearchInput ? elements.mainSearchInput.value.trim() : '';
    const nameVal = elements.filterName ? elements.filterName.value.trim() : '';
    const relVal = elements.filterRelName ? elements.filterRelName.value.trim() : '';
    const epicVal = elements.filterEpic ? elements.filterEpic.value.trim() : '';

    // Logged-in users may search via the universal textbox (qVal) or detailed filters;
    // Special Campaign / non-logged-in users must provide Name, Relative Name, or EPIC No.
    if (mainBarVisible) {
        if (!qVal && !nameVal && !relVal && !epicVal) {
            showToast("कृपया सर्च बॉक्स में या विस्तृत फ़िल्टर में कम से कम नाम, पिता/पति का नाम अथवा EPIC No भरें।", "error");
            if (elements.filterName) elements.filterName.focus();
            elements.resultsTitle.innerText = "अनिवार्य विवरण भरें (नाम / पिता-पति / EPIC)";
            return;
        }
    } else if (!nameVal && !relVal && !epicVal) {
        showToast("विस्तृत फ़िल्टर में कम से कम मतदाता का नाम, पिता/पति का नाम अथवा EPIC No भरना अनिवार्य है।", "error");
        if (elements.filterName) elements.filterName.focus();
        elements.resultsTitle.innerText = "अनिवार्य फ़िल्टर भरें (नाम / पिता-पति / EPIC)";
        return;
    }

    elements.resultsTitle.innerText = "मतदाता खोज जारी है...";
    renderSearchTableSkeleton();

    try {
        const params = buildSearchParams();

        // 📱 Handle Restricted Public QR Code Search with Device Limit Tracking
        if (state.publicToken) {
            if (!state.searcherRegistered) {
                openCampaignSearcherModal();
                elements.resultsTitle.innerText = "कृपया पहले अपना नाम और मोबाइल नंबर दर्ज करें";
                return;
            }
            params.append('token', state.publicToken);
            params.append('device_id', getOrCreateDeviceId());

            const res = await fetch(`/api/public-search/query?${params.toString()}`);
            const data = await res.json();

            if (data && data.error_code === 'REGISTRATION_REQUIRED') {
                state.searcherRegistered = false;
                openCampaignSearcherModal();
                elements.resultsTitle.innerText = data.error || "कृपया पहले अपना नाम व मोबाइल दर्ज करें।";
                return;
            }

            if (!res.ok || data.error) {
                const errMsg = data.error || "खोज परिणाम प्राप्त नहीं हो सके।";
                showToast(errMsg, data.error_code === 'SEARCH_LIMIT_EXHAUSTED' ? "warning" : "error");
                state.records = [];
                state.totalFiltered = 0;
                state.totalPages = 1;
                renderResults();
                elements.resultsTitle.innerText = errMsg;
                renderPagination();
                if (data.remaining_searches !== undefined) {
                    state.remainingSearches = data.remaining_searches;
                    updateRemainingDisplay(data.remaining_searches, state.searchLimit || 5, false, data.remaining_searches <= 0);
                }
                return;
            }

            // Update remaining search quota
            if (data.remaining_searches !== undefined) {
                state.remainingSearches = data.remaining_searches;
                updateRemainingDisplay(data.remaining_searches, data.search_limit || state.searchLimit || 5, false, data.remaining_searches <= 0);
            }
            if (data.is_repeat_query && state.currentPage === 1) {
                showToast("ℹ️ यह विवरण पहले ही खोजा जा चुका है — अतिरिक्त सर्च लिमिट खर्च नहीं हुई।", "info");
            }

            state.records = data.records || [];
            state.totalFiltered = data.total_filtered || 0;
            state.totalRecords = data.total_records || 0;
            state.totalPages = data.total_pages || 1;

            renderResults();
            renderPagination();
            return;
        }

        const fetchFn = (window.VoterAuth && window.VoterAuth.authFetch) ? window.VoterAuth.authFetch : fetch;
        const res = await fetchFn(`/api/database/search?${params.toString()}`);
        if (!res.ok) throw new Error("खोज परिणाम प्राप्त नहीं हो सके।");

        const data = await res.json();
        if (data.error) {
            showToast(data.error, "error");
            elements.resultsTitle.innerText = data.error;
            return;
        }

        state.records = data.records || [];
        state.totalFiltered = data.total_filtered || 0;
        state.totalRecords = data.total_records || 0;
        state.totalPages = data.total_pages || 1;

        renderResults();
        renderPagination();

    } catch (err) {
        elements.resultsTitle.innerText = "खोज में त्रुटि हुई।";
        showToast(err.message, "error");
    }
}

// Render search table and mobile card skeleton loaders
function renderSearchTableSkeleton(rowCount = 5) {
    if (elements.desktopTableBody) {
        elements.desktopTableBody.innerHTML = '';
        for (let i = 0; i < rowCount; i++) {
            const tr = document.createElement('tr');
            tr.className = 'skeleton-row';
            tr.innerHTML = `
                <td style="text-align:center;"><div class="skeleton-shimmer skeleton-badge" style="width:28px;height:20px;"></div></td>
                <td><div class="skeleton-shimmer skeleton-text" style="width:75%;"></div></td>
                <td><div class="skeleton-shimmer skeleton-text" style="width:65%;"></div></td>
                <td style="text-align:center;"><div class="skeleton-shimmer skeleton-badge" style="width:36px;height:20px;"></div></td>
                <td style="text-align:center;"><div class="skeleton-shimmer skeleton-badge" style="width:36px;height:20px;"></div></td>
                <td style="text-align:center;"><div class="skeleton-shimmer skeleton-epic"></div></td>
                <td style="text-align:center;"><div class="skeleton-shimmer skeleton-badge" style="width:40px;height:20px;"></div></td>
                <td style="text-align:center;"><div class="skeleton-shimmer skeleton-badge" style="width:70px;height:26px;border-radius:4px;"></div></td>
            `;
            elements.desktopTableBody.appendChild(tr);
        }
    }
    if (elements.mobileCardsContainer) {
        elements.mobileCardsContainer.innerHTML = '';
        for (let i = 0; i < 3; i++) {
            const card = document.createElement('div');
            card.className = 'skeleton-mobile-card';
            card.innerHTML = `
                <div style="display:flex; justify-content:space-between;">
                    <div class="skeleton-shimmer skeleton-text" style="width:60%;height:18px;"></div>
                    <div class="skeleton-shimmer skeleton-epic" style="height:18px;"></div>
                </div>
                <div class="skeleton-shimmer skeleton-text" style="width:80%;height:14px;margin-top:6px;"></div>
                <div style="display:flex; gap:8px; margin-top:6px;">
                    <div class="skeleton-shimmer skeleton-badge"></div>
                    <div class="skeleton-shimmer skeleton-badge"></div>
                </div>
            `;
            elements.mobileCardsContainer.appendChild(card);
        }
    }
}

// Render Results in Desktop Table & Mobile Cards
function renderResults() {
    const records = state.records;
    elements.desktopTableBody.innerHTML = '';
    elements.mobileCardsContainer.innerHTML = '';

    if (records.length === 0) {
        elements.resultsTitle.innerText = "कोई मतदाता रिकॉर्ड नहीं मिला";
        const emptyContentHtml = `
            <div class="empty-state-icon-box">
                <i data-lucide="user-x"></i>
            </div>
            <h4 class="empty-state-title">कोई मतदाता रिकॉर्ड नहीं मिला</h4>
            <p class="empty-state-desc">
                आपकी खोज के अनुसार कोई मतदाता नहीं मिला। कृपया नाम की वर्तनी (Spelling) या पहचान पत्र क्रमांक (EPIC) जांचें।
            </p>
            <div class="empty-state-eci-box">
                🗳️ <strong>यदि आपका वोट नहीं जुड़ा है</strong>, तो आप भारत निर्वाचन आयोग के आधिकारिक सरकारी पोर्टल
                (<a href="https://voters.eci.gov.in/login" target="_blank" rel="noopener noreferrer" style="color:#047857; font-weight:700; text-decoration:underline;">https://voters.eci.gov.in/login</a>)
                से <strong>ऑनलाइन नया वोट बनवा सकते हैं</strong>।
            </div>
            <div class="empty-state-actions">
                <a href="https://voters.eci.gov.in/login" target="_blank" rel="noopener noreferrer" class="empty-state-btn-eci">
                    <i data-lucide="external-link"></i> ऑनलाइन वोट बनवाएं (voters.eci.gov.in)
                </a>
                <button class="empty-state-btn-primary" onclick="window.clearSearchForm && window.clearSearchForm()">
                    <i data-lucide="rotate-ccw"></i> खोज साफ़ करें
                </button>
            </div>
        `;
        elements.desktopTableBody.innerHTML = `
            <tr>
                <td colspan="8">
                    <div class="empty-state-wrap">${emptyContentHtml}</div>
                </td>
            </tr>
        `;
        elements.mobileCardsContainer.innerHTML = `
            <div class="empty-state-wrap" style="margin: 20px auto;">${emptyContentHtml}</div>
        `;
        if (window.lucide) lucide.createIcons();
        return;
    }

    elements.resultsTitle.innerText = `कुल ${state.totalFiltered.toLocaleString('hi-IN')} मतदाता मिले`;

    records.forEach(v => {
        const genderClass = v.gender === 'महिला' ? 'gender-female-sm' : 'gender-male-sm';
        const epicHtml = v.epic_no
            ? `<span class="epic-code-badge">${escapeHtml(v.epic_no)}</span>`
            : `<span style="color: var(--text-muted);">--</span>`;

        const isDeleted = Boolean(v.is_deleted);
        const delBadge = isDeleted ? `<span class="badge-deleted" title="मतदाता सूची से विलोपित / DELETED">[विलोपित / DELETED]</span>` : '';
        const nameClass = isDeleted ? 'voter-name-deleted' : '';

        const familyBtnLabel = state.publicToken ? 'मेरे परिवार के सभी वोट दिखाओ' : 'परिवार के सभी वोट दिखाओ';

        // 1. Desktop Row
        const tr = document.createElement('tr');
        if (isDeleted) tr.classList.add('row-deleted');
        tr.innerHTML = `
            <td><span class="serial-badge-pill">${v.serial_no || '--'}</span></td>
            <td><strong class="${nameClass}">${escapeHtml(v.name)}</strong> ${delBadge}</td>
            <td><span style="font-size: 0.78rem; color: var(--text-muted);">${escapeHtml(v.relation_type || 'पिता')}:</span> ${escapeHtml(v.relation_name || '--')}</td>
            <td style="text-align: center;">${escapeHtml(v.house_no || '--')}</td>
            <td style="text-align: center;">${v.age ? v.age + ' वर्ष' : '--'}</td>
            <td style="text-align: center;"><span class="gender-pill-sm ${genderClass}">${escapeHtml(v.gender || 'पुरुष')}</span></td>
            <td style="text-align: center;">${epicHtml}</td>
            <td style="text-align: center;">
                <div class="table-actions-stack">
                    <button class="btn-view-slip" onclick="openSlipModal(${v.id})">
                        <i data-lucide="file-text" style="width:14px;height:14px;"></i> पर्ची देखें
                    </button>
                    <button class="btn-view-family" onclick="openFamilyModal(${v.id})" title="${familyBtnLabel}">
                        <i data-lucide="users" style="width:14px;height:14px;"></i> ${familyBtnLabel}
                    </button>
                </div>
            </td>
        `;
        elements.desktopTableBody.appendChild(tr);

        // 2. Mobile Card
        const card = document.createElement('div');
        card.className = `voter-mobile-card ${isDeleted ? 'row-deleted' : ''}`;
        card.innerHTML = `
            <div class="mobile-card-top">
                <span class="serial-badge-pill">क्रम सं० ${v.serial_no || '--'}</span>
                <span class="gender-pill-sm ${genderClass}">${escapeHtml(v.gender || 'पुरुष')} • ${v.age ? v.age + ' वर्ष' : ''}</span>
            </div>
            <div class="mobile-card-name"><span class="${nameClass}">${escapeHtml(v.name)}</span> ${delBadge}</div>
            <div class="mobile-card-info-grid">
                <div class="mobile-info-item">
                    <span>${escapeHtml(v.relation_type || 'सम्बन्धी')} का नाम</span>
                    <span>${escapeHtml(v.relation_name || '--')}</span>
                </div>
                <div class="mobile-info-item">
                    <span>मकान संख्या</span>
                    <span>${escapeHtml(v.house_no || '--')}</span>
                </div>
                <div class="mobile-info-item">
                    <span>पहचान पत्र (EPIC)</span>
                    <span style="font-family: monospace;">${escapeHtml(v.epic_no || 'उपलब्ध नहीं')}</span>
                </div>
                <div class="mobile-info-item">
                    <span>भाग संख्या (बूथ)</span>
                    <span>${escapeHtml(v.part_no || '--')}</span>
                </div>
            </div>
            ${v.polling_station ? `<div class="mobile-card-station"><i data-lucide="map-pin" style="width:12px;height:12px;display:inline;"></i> ${escapeHtml(v.polling_station)}</div>` : ''}
            <div class="mobile-card-actions">
                <button class="btn-view-slip" style="width: 100%; justify-content: center; padding: 10px;" onclick="openSlipModal(${v.id})">
                    <i data-lucide="file-text" style="width:16px;height:16px;"></i> मतदाता पर्ची देखें / प्रिंट करें
                </button>
                <button class="btn-view-family" style="width: 100%; justify-content: center; padding: 10px;" onclick="openFamilyModal(${v.id})">
                    <i data-lucide="users" style="width:16px;height:16px;"></i> ${familyBtnLabel}
                </button>
            </div>
        `;
        elements.mobileCardsContainer.appendChild(card);
    });

    lucide.createIcons();
}

// Render Pagination Controls
function renderPagination() {
    const start = state.totalFiltered === 0 ? 0 : (state.page - 1) * state.limit + 1;
    const end = Math.min(state.page * state.limit, state.totalFiltered);

    elements.paginationInfo.innerText = `दिखा रहे हैं ${start} - ${end} (कुल ${state.totalFiltered} में से)`;
    elements.pageIndicator.innerText = `पेज ${state.page} / ${Math.max(1, state.totalPages)}`;

    elements.prevBtn.disabled = state.page <= 1;
    elements.nextBtn.disabled = state.page >= state.totalPages;
}

// Reset All Filters
function resetFilters() {
    if (elements.mainSearchInput) elements.mainSearchInput.value = '';
    if (elements.filterName) elements.filterName.value = '';
    if (elements.filterRelName) elements.filterRelName.value = '';
    if (elements.filterEpic) elements.filterEpic.value = '';
    if (elements.filterPart) elements.filterPart.value = '';
    if (elements.filterAssembly) {
        elements.filterAssembly.value = (state.publicToken && state.publicAssembly) ? state.publicAssembly : '';
    }
    if (elements.filterHouse) elements.filterHouse.value = '';
    if (elements.filterGender) elements.filterGender.value = 'all';
    if (elements.filterMinAge) elements.filterMinAge.value = '';
    if (elements.filterMaxAge) elements.filterMaxAge.value = '';
    if (elements.advancedPanel) elements.advancedPanel.style.display = 'grid';
    state.page = 1;
    renderInitialState();
}

// Export Search Results to Excel
function exportToExcel() {
    if (!hasSearchQuery()) {
        showToast("कृपया पहले नाम या पहचान पत्र लिखकर खोज करें, उसके बाद Excel डाउनलोड करें।", "info");
        return;
    }
    const params = buildSearchParams();
    window.location.href = `/api/database/export?${params.toString()}`;
    showToast("खोज परिणामों की Excel फ़ाइल डाउनलोड हो रही है...", "info");
}

// =============================================================================
// OFFICIAL DIGITAL VOTER SLIP (MODAL LOGIC)
// =============================================================================

window.openSlipModal = async function (recordId) {
    try {
        const tokenParam = state.publicToken ? `&token=${encodeURIComponent(state.publicToken)}` : '';
        const res = await fetch(`/api/database/slip/${recordId}?source=public${tokenParam}`);
        if (!res.ok) throw new Error("मतदाता पर्ची डेटा लोड नहीं हुआ अथवा उपलब्ध नहीं है।");
        const data = await res.json();
        const v = data.slip;
        state.currentSlip = v;

        // Populate Slip Paper
        elements.slipAssembly.innerText = v.assembly || "विधान सभा";
        elements.slipPartNo.innerText = v.part_no ? `भाग संख्या: ${v.part_no}` : "--";
        elements.slipStation.innerText = v.polling_station || "मतदान स्थल सूची अनुसार";
        elements.slipSerial.innerText = String(v.serial_no || 0).padStart(4, '0');
        if (v.is_deleted) {
            elements.slipName.innerHTML = `<span class="voter-name-deleted">${escapeHtml(v.name || "--")}</span> <span class="badge-deleted">[विलोपित / DELETED]</span>`;
        } else {
            elements.slipName.innerText = v.name || "--";
        }
        elements.slipRelType.innerText = (v.relation_type || "पिता") + " का नाम:";
        elements.slipRelName.innerText = v.relation_name || "--";
        elements.slipEpic.innerText = v.epic_no || "--";
        elements.slipGenderAge.innerText = `${v.gender || 'पुरुष'} / ${v.age ? v.age + ' वर्ष' : '--'}`;
        elements.slipHouse.innerText = v.house_no || "--";

        // Show/configure Family Votes button inside Slip Modal
        const slipFamBtn = document.getElementById('slipFamilyBtn');
        const slipFamText = document.getElementById('slipFamilyBtnText');
        if (slipFamBtn) {
            slipFamBtn.style.display = 'inline-flex';
            if (slipFamText) {
                slipFamText.innerText = state.publicToken ? 'मेरे परिवार के सभी वोट दिखाओ' : 'परिवार के सभी वोट दिखाओ';
            }
        }

        // Show Modal
        elements.slipModal.style.display = 'flex';
        lucide.createIcons();

    } catch (e) {
        showToast("त्रुटि: " + e.message, "error");
    }
};

window.openFamilyFromCurrentSlip = function () {
    if (!state.currentSlip || !state.currentSlip.id) return;
    const vid = state.currentSlip.id;
    closeSlipModal();
    openFamilyModal(vid);
};

window.openFamilyModal = async function (voterId) {
    const modal = document.getElementById('familyVotesModal');
    const body = document.getElementById('familyModalBody');
    const titleEl = document.getElementById('familyModalTitle');
    if (!modal || !body) return;

    if (titleEl) {
        titleEl.innerText = state.publicToken
            ? 'मेरे परिवार के सभी वोट'
            : 'परिवार के सभी मतदाता सदस्य';
    }

    body.innerHTML = `<div style="padding: 32px; text-align: center; color: #4F46E5; font-weight: 700;">👨‍👩‍👧‍👦 परिवार व नगर/ग्राम के सभी मतदाता सदस्य खोजे जा रहे हैं...</div>`;
    modal.style.display = 'flex';
    document.body.style.overflow = 'hidden';
    body.scrollTop = 0;

    try {
        let data;
        if (state.publicToken) {
            const url = `/api/public-search/family?token=${encodeURIComponent(state.publicToken)}&device_id=${encodeURIComponent(getOrCreateDeviceId())}&voter_id=${encodeURIComponent(voterId)}`;
            const res = await fetch(url);
            data = await res.json();
            if (!res.ok || data.error) {
                throw new Error(data.error || data.detail || 'परिवार के वोट लोड नहीं हो सके।');
            }
        } else {
            const fetchFn = (window.VoterAuth && window.VoterAuth.authFetch) ? window.VoterAuth.authFetch : fetch;
            const res = await fetchFn(`/api/database/voter/${encodeURIComponent(voterId)}/family?include_cross_part=true`);
            data = await res.json();
            if (!res.ok || !data.success) {
                throw new Error(data.detail || data.error || 'परिवार के वोट लोड नहीं हो सके।');
            }
        }

        state.currentFamilyData = data;
        renderFamilyModalBody(data);
        if (window.lucide) lucide.createIcons();
    } catch (err) {
        body.innerHTML = `<div style="padding: 24px; text-align: center; color: #DC2626; font-weight: 700;">⚠️ ${escapeHtml(err.message)}</div>`;
        showToast(err.message, 'error');
    }
};

window.closeFamilyModal = function () {
    const modal = document.getElementById('familyVotesModal');
    if (modal) modal.style.display = 'none';
    document.body.style.overflow = '';
};

function _renderFamilyMemberCard(m, canChain) {
    const isDel = Boolean(m.is_deleted);
    const delBadge = isDel ? `<span class="badge-deleted">[विलोपित]</span>` : '';
    const chainBtn = canChain && !m.is_anchor
        ? `<button type="button" class="btn-view-family" style="padding:5px 9px; font-size:0.74rem;" onclick="openFamilyModal(${m.id})">👨‍👩‍👧‍👦 इनका परिवार</button>`
        : '';
    const scopeStr = escapeHtml(m.family_scope || '');
    const reasonStr = escapeHtml(m.family_reason || '');
    const toggleHtml = !m.is_anchor
        ? `
            <label class="family-exclude-toggle" title="गलत मतदाता जुड़ा हो तो बंद करके परिवार से अलग करें">
                <input type="checkbox" checked onchange="window.toggleFamilyMemberExclusion(${m.id}, '${scopeStr}', '${reasonStr}', !this.checked, this)">
                <span class="family-toggle-track"></span>
                <span>परिवार में है</span>
            </label>
          `
        : '';
    return `
        <div class="family-member-item ${m.is_anchor ? 'is-anchor' : ''}">
            <div style="flex: 1; min-width: 220px;">
                <div style="display:flex; align-items:center; gap:6px; flex-wrap:wrap; margin-bottom:4px;">
                    <span class="serial-badge-pill">क्र० ${m.serial_no || '--'}</span>
                    <strong style="font-size:0.95rem; color:#0F172A;">${escapeHtml(m.name)}</strong>
                    ${delBadge}
                    <span class="family-role-pill">${escapeHtml(m.family_role || 'सदस्य')}</span>
                    ${m.family_confidence ? `<span style="font-size:0.7rem; color:#059669; font-weight:700;">${m.family_confidence}% सटीक</span>` : ''}
                </div>
                <div style="font-size:0.79rem; color:#334155; display:flex; flex-wrap:wrap; gap:10px;">
                    <span>${escapeHtml(m.relation_type || 'पिता')}: <strong>${escapeHtml(m.relation_name || '--')}</strong></span>
                    <span>भाग: <strong>${escapeHtml(m.part_no || '--')}</strong></span>
                    <span>मकान नं०: <strong>${escapeHtml(m.house_no || '--')}</strong></span>
                    <span>${escapeHtml(m.gender || '')}${m.age ? ` • ${m.age} वर्ष` : ''}</span>
                    <span>EPIC: <strong style="font-family:monospace;">${escapeHtml(m.epic_no || '--')}</strong></span>
                </div>
                ${m.polling_station ? `<div style="font-size:0.72rem; color:#64748B; margin-top:2px;">📍 ${escapeHtml(m.polling_station)}</div>` : ''}
                ${m.family_reason ? `<div style="font-size:0.71rem; color:#4F46E5; font-weight:600; margin-top:2px;">📌 ${escapeHtml(m.family_reason)}</div>` : ''}
            </div>
            <div class="family-member-actions">
                ${toggleHtml}
                <button type="button" class="btn-view-slip" style="padding:6px 10px; font-size:0.76rem;" onclick="closeFamilyModal(); openSlipModal(${m.id});">
                    <i data-lucide="file-text" style="width:13px;height:13px;"></i> पर्ची देखें
                </button>
                ${chainBtn}
            </div>
        </div>
    `;
}

function renderFamilyModalBody(data) {
    const body = document.getElementById('familyModalBody');
    if (!body) return;

    const anchor = data.anchor_voter || {};
    const sameList = data.same_part_members || [];
    const crossList = data.cross_part_members || [];
    const excludedList = data.excluded_members || [];
    const canChain = Boolean(data.can_chain_family);
    const locName = data.locality_name || '';

    const summaryHtml = `
        <div class="family-summary-strip">
            <div>
                <div style="font-size:0.76rem; color:#4F46E5; font-weight:800;">मुख्य चयनित मतदाता</div>
                <div style="font-size:1rem; font-weight:800; color:#0F172A;">${escapeHtml(anchor.name || '--')} <span style="font-size:0.8rem; color:#475569; font-weight:600;">(${escapeHtml(anchor.relation_type || 'पिता')}: ${escapeHtml(anchor.relation_name || '--')})</span></div>
                <div style="font-size:0.76rem; color:#64748B;">भाग ${escapeHtml(anchor.part_no || '--')} • मकान नं० ${escapeHtml(anchor.house_no || '--')}${locName ? ` • नगर/ग्राम: <strong>${escapeHtml(locName)}</strong>` : ''}</div>
            </div>
            <div style="display:flex; gap:8px; flex-wrap:wrap;">
                <span style="background:#DBEAFE; color:#1E40AF; padding:5px 10px; border-radius:8px; font-size:0.78rem; font-weight:800;">🏠 समान भाग: ${sameList.length} वोट</span>
                <span style="background:#FEF3C7; color:#92400E; padding:5px 10px; border-radius:8px; font-size:0.78rem; font-weight:800;">🏘️ अन्य भाग (${escapeHtml(locName || 'नगर/ग्राम')}): ${crossList.length} संभावित</span>
            </div>
        </div>
    `;

    const feedbackPromptHtml = `
        <div class="family-feedback-prompt">
            💡 <strong>सही परिवार सूची बनाने में मदद करें:</strong> यदि यहाँ कोई ऐसा मतदाता शामिल हो गया है जो आपके परिवार का नहीं है, तो उसके आगे दिए <strong>"परिवार में है" टॉगल को बंद</strong> करके उसे अलग कर दें। सिस्टम इसे याद रखेगा और भविष्य में भी बेहतर व सटीक परिणाम दिखाएगा।
        </div>
    `;

    const sameCards = sameList.length
        ? sameList.map(m => _renderFamilyMemberCard(m, canChain)).join('')
        : `<div style="padding:14px; text-align:center; color:#64748B; font-size:0.84rem;">समान भाग संख्या में अन्य पारिवारिक सदस्य नहीं मिले।</div>`;

    const sameSectionHtml = `
        <div class="family-section-box">
            <div class="family-section-hdr">
                <span>🏠 समान भाग संख्या (${escapeHtml(anchor.part_no || '--')}) के पारिवारिक सदस्य</span>
                <span>कुल ${sameList.length}</span>
            </div>
            <div class="family-member-list">${sameCards}</div>
        </div>
    `;

    let crossSectionHtml = '';
    if (crossList.length > 0 || locName) {
        const crossCards = crossList.length
            ? crossList.map(m => _renderFamilyMemberCard(m, canChain)).join('')
            : `<div style="padding:14px; text-align:center; color:#78350F; font-size:0.82rem;">"${escapeHtml(locName)}" के अन्य भागों (${data.other_locality_parts_count || 0} बूथ) में कोई अन्य संभावित परिजन नहीं मिला।</div>`;
        crossSectionHtml = `
            <div class="family-section-box cross-part">
                <div class="family-section-hdr">
                    <span>🏘️ अलग से मिलान: "${escapeHtml(locName || 'समान नगर/ग्राम')}" के अन्य भाग संख्याओं से संभावित परिजन</span>
                    <span>${crossList.length} मिले</span>
                </div>
                <div class="family-member-list">${crossCards}</div>
            </div>
        `;
    }

    let excludedHtml = '';
    if (excludedList.length > 0) {
        const exCards = excludedList.map(m => `
            <div class="family-member-item" style="background:#FFFFFF; border-color:#FECACA; opacity:0.9;">
                <div style="flex:1; min-width:200px;">
                    <div style="display:flex; align-items:center; gap:6px; flex-wrap:wrap;">
                        <span class="serial-badge-pill">क्र० ${m.serial_no || '--'}</span>
                        <strong style="color:#991B1B; text-decoration:line-through;">${escapeHtml(m.name)}</strong>
                        <span style="font-size:0.72rem; color:#B91C1C; font-weight:700;">(परिवार से अलग किया गया)</span>
                    </div>
                    <div style="font-size:0.76rem; color:#64748B;">
                        ${escapeHtml(m.relation_type || 'पिता')}: ${escapeHtml(m.relation_name || '--')} • भाग: ${escapeHtml(m.part_no || '--')} • मकान: ${escapeHtml(m.house_no || '--')}
                    </div>
                </div>
                <label class="family-exclude-toggle" title="गलती से हटा दिया हो तो पुनः परिवार में जोड़ें">
                    <input type="checkbox" onchange="window.toggleFamilyMemberExclusion(${m.id}, '', '', !this.checked, this)">
                    <span class="family-toggle-track"></span>
                    <span>वापस जोड़ें</span>
                </label>
            </div>
        `).join('');
        excludedHtml = `
            <div class="family-excluded-box">
                <div class="family-excluded-hdr">
                    <span>🚫 परिवार से अलग किए गए मतदाता (${excludedList.length})</span>
                    <span style="font-size:0.72rem; font-weight:600;">भविष्य की खोजों में स्वतः अलग रहेंगे</span>
                </div>
                <div class="family-member-list">${exCards}</div>
            </div>
        `;
    }

    const portalBtnLabel = state.publicToken
        ? '🔍 विशेष अभियान पोर्टल पर पुनः खोजें →'
        : '🔍 मतदाता खोज पोर्टल पर पुनः खोजें →';

    const missingSearchHtml = `
        <div class="family-missing-search-box">
            <div style="flex:1; min-width:220px;">
                <div style="font-weight:800; color:#9A3412; font-size:0.88rem; margin-bottom:3px;">
                    🔎 कोई पारिवारिक सदस्य छूट गया है?
                </div>
                <div style="font-size:0.79rem; color:#78350F; line-height:1.45;">
                    यदि परिवार का कोई सदस्य किसी भी प्रकार से इस सूची में नहीं आया है, तो कृपया उसे नाम व पिता/पति के प्रथम नाम से पुनः खोजें।
                </div>
            </div>
            <button type="button" class="family-research-btn" onclick="window.focusPortalReSearch()">
                ${portalBtnLabel}
            </button>
        </div>
    `;

    body.innerHTML = summaryHtml + feedbackPromptHtml + sameSectionHtml + crossSectionHtml + excludedHtml + missingSearchHtml;
}

window.toggleFamilyMemberExclusion = async function (targetVoterId, scope, reason, isExcluded, checkboxEl) {
    const data = state.currentFamilyData;
    if (!data || !data.anchor_voter) return;
    const anchorId = data.anchor_voter.id;
    if (checkboxEl) checkboxEl.disabled = true;

    try {
        let resp;
        if (state.publicToken) {
            resp = await fetch('/api/public-search/family/feedback', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({
                    token: state.publicToken,
                    device_id: getOrCreateDeviceId(),
                    anchor_voter_id: anchorId,
                    target_voter_id: targetVoterId,
                    is_excluded: Boolean(isExcluded),
                    scope: scope || '',
                    reason: reason || ''
                })
            });
        } else {
            const fetchFn = (window.VoterAuth && window.VoterAuth.authFetch) ? window.VoterAuth.authFetch : fetch;
            resp = await fetchFn(`/api/database/voter/${encodeURIComponent(anchorId)}/family/feedback`, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({
                    target_voter_id: targetVoterId,
                    is_excluded: Boolean(isExcluded),
                    scope: scope || '',
                    reason: reason || ''
                })
            });
        }
        const resJson = await resp.json();
        if (!resp.ok || !resJson.success) {
            throw new Error(resJson.error || resJson.detail || 'प्रतिक्रिया सहेजी नहीं जा सकी।');
        }

        // Reload fresh graph so dependent hops & counts update cleanly
        const prevScroll = document.getElementById('familyModalBody')?.scrollTop || 0;
        await window.openFamilyModal(anchorId);
        const bodyEl = document.getElementById('familyModalBody');
        if (bodyEl) bodyEl.scrollTop = prevScroll;

        showToast(
            isExcluded
                ? 'मतदाता को परिवार से अलग कर दिया गया — भविष्य की खोजों के लिए सिस्टम ने इसे याद कर लिया है।'
                : 'मतदाता को पुनः परिवार सूची में जोड़ दिया गया।',
            'success'
        );
    } catch (err) {
        if (checkboxEl) {
            checkboxEl.checked = Boolean(isExcluded);
            checkboxEl.disabled = false;
        }
        showToast(err.message, 'error');
    }
};

window.focusPortalReSearch = function () {
    closeFamilyModal();
    const targetInput = (state.publicToken || !elements.mainSearchBarContainer || elements.mainSearchBarContainer.style.display === 'none')
        ? elements.filterName
        : elements.mainSearchInput;
    if (elements.filterName) elements.filterName.value = '';
    if (elements.filterRelName) elements.filterRelName.value = '';
    if (elements.mainSearchInput) elements.mainSearchInput.value = '';
    if (targetInput) {
        targetInput.scrollIntoView({ behavior: 'smooth', block: 'center' });
        setTimeout(() => targetInput.focus(), 250);
    } else {
        window.scrollTo({ top: 0, behavior: 'smooth' });
    }
};

window.shareFamilyOnWhatsApp = function () {
    const data = state.currentFamilyData;
    if (!data) return;
    const anchor = data.anchor_voter || {};
    const sameList = data.same_part_members || [];
    const crossList = data.cross_part_members || [];

    let txt = `👨‍👩‍👧‍👦 *पारिवारिक मतदाता सूची (${anchor.name || ''})*\n`;
    txt += `🏛️ *विधानसभा:* ${anchor.assembly || '--'} | *भाग:* ${anchor.part_no || '--'}\n\n`;
    txt += `🏠 *समान भाग के परिवार के वोट (${sameList.length}):*\n`;
    sameList.forEach((m, idx) => {
        txt += `${idx + 1}. *${m.name}* (${m.family_role || 'सदस्य'}) — क्र०: ${m.serial_no || '--'}, EPIC: ${m.epic_no || '--'}\n`;
    });
    if (crossList.length > 0) {
        txt += `\n🏘️ *अन्य भाग (${data.locality_name || 'नगर/ग्राम'}) से संभावित परिजन (${crossList.length}):*\n`;
        crossList.forEach((m, idx) => {
            txt += `${idx + 1}. *${m.name}* (भाग ${m.part_no}, क्र० ${m.serial_no || '--'}) — EPIC: ${m.epic_no || '--'}\n`;
        });
    }
    window.open(`https://api.whatsapp.com/send?text=${encodeURIComponent(txt)}`, '_blank');
};

function closeSlipModal() {
    elements.slipModal.style.display = 'none';
    state.currentSlip = null;
}

// Share Slip on WhatsApp
function shareSlipOnWhatsApp() {
    if (!state.currentSlip) return;
    const v = state.currentSlip;

    const message = `🇮🇳 *मतदाता सूचना पर्ची (Voter Information Slip)*\n` +
        `----------------------------------------\n` +
        `*मतदाता का नाम:* ${v.name}${v.is_deleted ? ' [विलोपित / DELETED]' : ''}\n` +
        `*${v.relation_type || 'पिता/पति'} का नाम:* ${v.relation_name || '--'}\n` +
        `*क्रम संख्या (Serial No):* ${v.serial_no}\n` +
        `*पहचान पत्र क्रमांक (EPIC):* ${v.epic_no || '--'}\n` +
        `*भाग संख्या (Part No):* ${v.part_no || '--'}\n` +
        `*विधानसभा क्षेत्र:* ${v.assembly || '--'}\n` +
        `*मकान संख्या:* ${v.house_no || '--'}\n` +
        `*मतदान स्थल (Polling Station):* ${v.polling_station || '--'}\n` +
        `----------------------------------------\n` +
        `🔗 *ऑनलाइन वोटर सर्च:* ${window.location.origin}/search\n` +
        `_कृपया मतदान दिवस पर पहचान पत्र साथ ले जाएं।_`;

    const waUrl = `https://api.whatsapp.com/send?text=${encodeURIComponent(message)}`;
    window.open(waUrl, '_blank');
}

// Utility: Escape HTML
function escapeHtml(str) {
    if (!str) return '';
    return String(str)
        .replace(/&/g, '&amp;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;')
        .replace(/"/g, '&quot;')
        .replace(/'/g, '&#039;');
}

// Simple Toast Notification
function showToast(msg, type = "info") {
    let toast = document.getElementById('searchToast');
    if (!toast) {
        toast = document.createElement('div');
        toast.id = 'searchToast';
        toast.style.position = 'fixed';
        toast.style.bottom = '24px';
        toast.style.left = '50%';
        toast.style.transform = 'translateX(-50%)';
        toast.style.padding = '12px 24px';
        toast.style.borderRadius = '30px';
        toast.style.fontSize = '0.9rem';
        toast.style.fontWeight = '700';
        toast.style.boxShadow = '0 10px 25px rgba(0,0,0,0.2)';
        toast.style.zIndex = '9999';
        toast.style.transition = 'all 0.3s ease';
        document.body.appendChild(toast);
    }

    if (type === 'error') {
        toast.style.background = '#ef4444';
        toast.style.color = '#ffffff';
    } else {
        toast.style.background = '#1e3a8a';
        toast.style.color = '#ffffff';
    }

    toast.innerText = msg;
    toast.style.opacity = '1';

    setTimeout(() => {
        toast.style.opacity = '0';
    }, 3500);
}
