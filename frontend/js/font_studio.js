/**
 * ✍️ Font Studio - iPad & Apple Pencil Hand-Drawing & TrueType Synthesis Controller
 * Enables drawing Devanagari and Latin characters with pressure-sensitive pencil strokes,
 * compiling into custom TrueType font, live previewing, and Windows installation.
 */

(function () {
    'use strict';

    // State Variables
    let characters = [];
    let currentIndex = 0;
    let currentCategory = 'all';
    let isDrawing = false;
    let strokes = []; // Array of stroke objects
    let currentStroke = [];
    let undoStack = []; // Image snapshots for undo
    let isWatermarkVisible = true;
    let hasUnsavedChanges = false;
    let fontVersion = Date.now();
    let currentMode = 'phrases'; // 'phrases' or 'glyphs' (default to phrases for natural writing)
    let currentGlyphTool = 'pen'; // 'pen' or 'eraser'
    let currentPhraseTool = 'pen'; // 'pen' or 'eraser'

    // Phrase Practice State
    let phrases = [];
    let currentPhraseIndex = 0;
    let isPhraseDrawing = false;
    let phraseStrokes = [];
    let currentPhraseStroke = [];
    let phraseUndoStack = [];
    let isPhraseWatermarkVisible = true;
    let hasUnsavedPhraseChanges = false;

    // DOM Elements - Glyphs
    const canvas = document.getElementById('drawingCanvas');
    const ctx = canvas.getContext('2d');
    const currentCharDisplay = document.getElementById('currentCharDisplay');
    const currentCharLabel = document.getElementById('currentCharLabel');
    const currentCategoryPill = document.getElementById('currentCategoryPill');
    const drawnStatusText = document.getElementById('drawnStatusText');
    const canvasWatermark = document.getElementById('canvasWatermark');
    const matraRefGuide = document.getElementById('matraRefGuide');
    const matraRefInstruction = document.getElementById('matraRefInstruction');
    const progressFill = document.getElementById('progressFill');
    const progressText = document.getElementById('progressText');
    const progressPercent = document.getElementById('progressPercent');
    const charGrid = document.getElementById('charGrid');
    const sandboxInput = document.getElementById('sandboxInput');
    const sandboxOutput = document.getElementById('sandboxOutput');
    const compilationStatusSub = document.getElementById('compilationStatusSub');
    const activeFontBadge = document.getElementById('activeFontBadge');
    const fontVersionText = document.getElementById('fontVersionText');
    const toastBox = document.getElementById('toastBox');
    const toastIcon = document.getElementById('toastIcon');
    const toastMessage = document.getElementById('toastMessage');

    // DOM Elements - Mode Sections & Phrases
    const tabModeGlyphs = document.getElementById('tabModeGlyphs');
    const tabModePhrases = document.getElementById('tabModePhrases');
    const sectionGlyphMode = document.getElementById('sectionGlyphMode');
    const sectionPhraseMode = document.getElementById('sectionPhraseMode');

    const phraseCanvas = document.getElementById('phraseDrawingCanvas');
    const phraseCtx = phraseCanvas ? phraseCanvas.getContext('2d') : null;
    const phraseCurrentDisplay = document.getElementById('phraseCurrentDisplay');
    const phraseCurrentLabel = document.getElementById('phraseCurrentLabel');
    const phraseDrawnStatus = document.getElementById('phraseDrawnStatus');
    const phraseWatermark = document.getElementById('phraseWatermark');
    const phraseProgressText = document.getElementById('phraseProgressText');
    const phraseProgressPercent = document.getElementById('phraseProgressPercent');
    const phraseProgressFill = document.getElementById('phraseProgressFill');
    const aiScoreBadge = document.getElementById('aiScoreBadge');
    const aiFeedbackText = document.getElementById('aiFeedbackText');
    const phraseListContainer = document.getElementById('phraseListContainer');

    // Extract auth token from URL query or localStorage
    const urlParams = new URLSearchParams(window.location.search);
    const adminToken = urlParams.get('admin_token') || localStorage.getItem('font_studio_admin_token') || '';
    if (adminToken) {
        localStorage.setItem('font_studio_admin_token', adminToken);
    }

    // Helper: Authenticated fetch
    async function apiFetch(endpoint, options = {}) {
        options.headers = options.headers || {};
        if (adminToken) {
            options.headers['x-admin-token'] = adminToken;
        }
        let url = endpoint;
        if (adminToken && !url.includes('admin_token')) {
            const separator = url.includes('?') ? '&' : '?';
            url = `${url}${separator}admin_token=${encodeURIComponent(adminToken)}`;
        }
        const resp = await fetch(url, options);
        if (resp.status === 401 || resp.status === 403) {
            showToast('⚠️ पहुँच अस्वीकृत: कृपया सुपर एडमिन के रूप में लॉगिन करें या वैध QR कोड स्कैन करें।', '⚠️');
            throw new Error('Unauthorized');
        }
        return resp;
    }

    // Initialize Canvas Dimensions with Retina Sharpness
    function initCanvas() {
        // High-DPI 512x512 internal buffer
        canvas.width = 512;
        canvas.height = 512;

        ctx.lineCap = 'round';
        ctx.lineJoin = 'round';
        ctx.strokeStyle = '#0F172A'; // Deep black ink
        saveUndoSnapshot();
    }

    // Canvas Coordinates Resolver (normalizes CSS to 512x512)
    function getCanvasCoordinates(e) {
        const rect = canvas.getBoundingClientRect();
        const clientX = e.clientX || (e.touches && e.touches[0] ? e.touches[0].clientX : 0);
        const clientY = e.clientY || (e.touches && e.touches[0] ? e.touches[0].clientY : 0);

        const x = ((clientX - rect.left) / rect.width) * canvas.width;
        const y = ((clientY - rect.top) / rect.height) * canvas.height;
        // Pressure from Apple Pencil (0.0 to 1.0)
        let pressure = e.pressure !== undefined && e.pressure > 0 ? e.pressure : 0.5;
        return { x, y, pressure };
    }

    // Tool Selection (Pen vs Eraser)
    window.setGlyphTool = function (tool) {
        currentGlyphTool = tool;
        const btnPen = document.getElementById('btnGlyphPen');
        const btnEraser = document.getElementById('btnGlyphEraser');
        if (btnPen && btnEraser) {
            btnPen.classList.toggle('active-tool', tool === 'pen');
            btnEraser.classList.toggle('active-tool', tool === 'eraser');
        }
        canvas.style.cursor = tool === 'eraser' ? 'cell' : 'crosshair';
        showToast(tool === 'eraser' ? '🧹 रबर टूल सक्रिय (Eraser)' : '✏️ पेन टूल सक्रिय (Pen)', tool === 'eraser' ? '🧹' : '✏️');
    };

    window.setPhraseTool = function (tool) {
        currentPhraseTool = tool;
        const btnPen = document.getElementById('btnPhrasePen');
        const btnEraser = document.getElementById('btnPhraseEraser');
        if (btnPen && btnEraser) {
            btnPen.classList.toggle('active-tool', tool === 'pen');
            btnEraser.classList.toggle('active-tool', tool === 'eraser');
        }
        if (phraseCanvas) {
            phraseCanvas.style.cursor = tool === 'eraser' ? 'cell' : 'crosshair';
        }
        showToast(tool === 'eraser' ? '🧹 रबर टूल सक्रिय (Eraser)' : '✏️ पेन टूल सक्रिय (Pen)', tool === 'eraser' ? '🧹' : '✏️');
    };

    function applyGlyphDrawingStyle(pressure) {
        if (currentGlyphTool === 'eraser') {
            ctx.globalCompositeOperation = 'destination-out';
            ctx.lineWidth = Math.max(22, Math.min(48, 32 * (0.8 + pressure * 0.4)));
        } else {
            ctx.globalCompositeOperation = 'source-over';
            ctx.strokeStyle = '#0F172A';
            applyPressureWidth(pressure);
        }
    }

    // Stylus & Palm Rejection State
    let inputFilterMode = localStorage.getItem('font_studio_input_mode') || 'smart_stylus';
    let isPalmGuardActive = false;
    let palmGuardHeight = 150;
    let activeGlyphPointerId = null;
    let activePhrasePointerId = null;

    // Smart Stylus & Palm Rejection Filter for DIGIROOT and iPad Stylus
    function shouldAcceptPointer(e, canvasElem, currentActiveId) {
        // Multi-touch suppression: if a stroke is already in progress, reject any secondary touch (e.g. palm resting)
        if (currentActiveId !== null && e.pointerId !== currentActiveId) {
            return false;
        }

        // Strict Hardware Pen Mode: accepts ONLY genuine stylus
        if (inputFilterMode === 'pen_only') {
            return e.pointerType === 'pen';
        }

        // Open All-Touch Mode: allows finger and stylus without filter
        if (inputFilterMode === 'all_touch') {
            return true;
        }

        // 'smart_stylus' Mode (Optimized for DIGIROOT Stylus & Apple Pencil)
        // 1. If iPad detects direct hardware pen: 100% accept immediately
        if (e.pointerType === 'pen') {
            return true;
        }

        // 2. Mouse on desktop
        if (e.pointerType === 'mouse') {
            return true;
        }

        // 3. For capacitive styluses (DIGIROOT universal stylus):
        // Filter out palm by contact size & geometry!
        // Palm resting produces large contact area (width > 24px, height > 24px, area > 550)
        // A stylus disc/fine tip produces a small contact area (width <= 18px, height <= 18px)
        const w = e.width || 0;
        const h = e.height || 0;
        const area = w * h;

        if (w > 24 || h > 24 || area > 550) {
            // Discard broad palm touch!
            return false;
        }

        // 4. Palm Rest Guard Zone check:
        if (isPalmGuardActive && canvasElem) {
            const rect = canvasElem.getBoundingClientRect();
            const relY = e.clientY - rect.top;
            if (relY >= rect.height - palmGuardHeight) {
                // Hand landed inside the physical palm rest zone!
                return false;
            }
        }

        return true;
    }

    // Set Input Mode
    window.setInputMode = function (mode) {
        inputFilterMode = mode;
        localStorage.setItem('font_studio_input_mode', mode);

        const modes = ['SmartStylus', 'PenOnly', 'AllTouch'];
        const map = { 'smart_stylus': 'SmartStylus', 'pen_only': 'PenOnly', 'all_touch': 'AllTouch' };
        modes.forEach(m => {
            const btn = document.getElementById(`btnMode${m}`);
            if (btn) btn.classList.toggle('active', map[mode] === m);
        });

        const badge = document.getElementById('pointerStatusBadge');
        if (badge) {
            if (mode === 'smart_stylus') {
                badge.innerText = '🛡️ DIGIROOT पाम रिजेक्शन सक्रिय';
                badge.style.background = '#DCFCE7';
                badge.style.color = '#15803D';
                badge.style.borderColor = '#86EFAC';
            } else if (mode === 'pen_only') {
                badge.innerText = '🎯 केवल पेन (हाथ 100% ब्लॉक)';
                badge.style.background = '#EFF6FF';
                badge.style.color = '#1E40AF';
                badge.style.borderColor = '#93C5FD';
            } else {
                badge.innerText = '🖐️ पेन + उंगली दोनों चालू';
                badge.style.background = '#F1F5F9';
                badge.style.color = '#475569';
                badge.style.borderColor = '#CBD5E1';
            }
        }

        const msgs = {
            'smart_stylus': '🛡️ DIGIROOT पाम रिजेक्शन सक्रिय: हथेली का चौड़ा स्पर्श स्वतः ब्लॉक होगा।',
            'pen_only': '🎯 केवल पेन मोड सक्रिय: केवल डिजिटल पेन से लिखा जाएगा।',
            'all_touch': '🖐️ पेन + उंगली मोड सक्रिय।'
        };
        showToast(msgs[mode] || 'मोड बदला गया', '🖊️');
    };

    // Toggle Palm Rest Guard
    window.togglePalmGuard = function () {
        isPalmGuardActive = !isPalmGuardActive;
        const guard = document.getElementById('palmRestGuard');
        const btn = document.getElementById('btnTogglePalmGuard');
        if (guard) {
            guard.style.display = isPalmGuardActive ? 'flex' : 'none';
        }
        if (btn) {
            btn.classList.toggle('active-tool', isPalmGuardActive);
            btn.style.background = isPalmGuardActive ? '#1E40AF' : '';
            btn.style.color = isPalmGuardActive ? '#FFFFFF' : '';
        }
        showToast(isPalmGuardActive ? '🛡️ हथेली विश्राम पैड चालू (नीचे हाथ टिकाएं)' : 'हथेली विश्राम पैड बंद', '🛡️');
    };

    // Pointer Event Handlers for Apple Pencil & Touch
    canvas.addEventListener('pointerdown', (e) => {
        e.preventDefault();
        if (!shouldAcceptPointer(e, canvas, activeGlyphPointerId)) {
            return;
        }

        activeGlyphPointerId = e.pointerId;
        try { canvas.setPointerCapture(e.pointerId); } catch (_) {}
        isDrawing = true;
        const pt = getCanvasCoordinates(e);
        currentStroke = [pt];

        ctx.beginPath();
        ctx.moveTo(pt.x, pt.y);
        applyGlyphDrawingStyle(pt.pressure);
        ctx.lineTo(pt.x + 0.1, pt.y + 0.1);
        ctx.stroke();

        if (e.pointerType === 'pen') {
            const badge = document.getElementById('pointerStatusBadge');
            if (badge && inputFilterMode === 'smart_stylus') {
                badge.innerText = '🖊️ पेन सिग्नल डिटेक्टेड (Active)';
            }
        }
    });

    canvas.addEventListener('pointermove', (e) => {
        e.preventDefault();
        if (!isDrawing || e.pointerId !== activeGlyphPointerId) return;
        const pt = getCanvasCoordinates(e);
        currentStroke.push(pt);

        // Smooth Quadratic Bézier Curve
        if (currentStroke.length >= 3) {
            const len = currentStroke.length;
            const p0 = currentStroke[len - 3];
            const p1 = currentStroke[len - 2];
            const p2 = currentStroke[len - 1];

            const midX1 = (p0.x + p1.x) / 2;
            const midY1 = (p0.y + p1.y) / 2;
            const midX2 = (p1.x + p2.x) / 2;
            const midY2 = (p1.y + p2.y) / 2;

            ctx.beginPath();
            ctx.moveTo(midX1, midY1);
            ctx.quadraticCurveTo(p1.x, p1.y, midX2, midY2);
            applyGlyphDrawingStyle(p1.pressure);
            ctx.stroke();
        } else {
            ctx.lineTo(pt.x, pt.y);
            applyGlyphDrawingStyle(pt.pressure);
            ctx.stroke();
        }
        hasUnsavedChanges = true;
    });

    canvas.addEventListener('pointerup', (e) => {
        if (e.pointerId !== activeGlyphPointerId) return;
        activeGlyphPointerId = null;
        if (!isDrawing) return;
        isDrawing = false;
        try {
            canvas.releasePointerCapture(e.pointerId);
        } catch (_) {}

        if (currentStroke.length > 0) {
            strokes.push(currentStroke);
            currentStroke = [];
            saveUndoSnapshot();
        }
    });

    canvas.addEventListener('pointercancel', (e) => {
        if (e.pointerId === activeGlyphPointerId) {
            activeGlyphPointerId = null;
            isDrawing = false;
            currentStroke = [];
        }
    });

    function applyPressureWidth(pressure) {
        // Natural ink variation: 10px minimum to 22px maximum based on Apple Pencil pressure
        const baseWidth = 16;
        ctx.lineWidth = Math.max(10, Math.min(22, baseWidth * (0.6 + pressure * 0.8)));
    }

    // Undo & Snapshot Management
    function saveUndoSnapshot() {
        if (undoStack.length >= 20) {
            undoStack.shift();
        }
        undoStack.push(ctx.getImageData(0, 0, canvas.width, canvas.height));
    }

    window.undoStroke = function () {
        if (undoStack.length > 1) {
            undoStack.pop(); // Remove current
            const prevState = undoStack[undoStack.length - 1];
            ctx.putImageData(prevState, 0, 0);
            hasUnsavedChanges = true;
            showToast('↩️ पिछला स्ट्रोक पूर्ववत किया गया', '↩️');
        } else {
            clearCanvas();
        }
    };

    window.clearCanvas = function () {
        ctx.clearRect(0, 0, canvas.width, canvas.height);
        undoStack = [];
        saveUndoSnapshot();
        hasUnsavedChanges = true;
        showToast('🗑️ कैनवास साफ़ किया गया', '🗑️');
    };

    window.toggleWatermark = function () {
        isWatermarkVisible = !isWatermarkVisible;
        canvasWatermark.style.display = isWatermarkVisible ? 'flex' : 'none';
        const btn = document.getElementById('btnToggleWatermark');
        if (btn) {
            btn.style.color = isWatermarkVisible ? '#334155' : '#94A3B8';
        }
    };

    // Load Studio Characters & State
    async function loadStudioData() {
        try {
            const resp = await apiFetch('/api/font-studio/info');
            const data = await resp.json();

            characters = data.characters || [];
            updateProgress(data.drawn_characters, data.total_characters);
            updateCompilationStatus(data);

            renderCategoryTabs();
            renderCharGrid();
            selectCharacter(0);

            // Load initial live font
            refreshLiveFont();
        } catch (err) {
            console.error('Error loading font studio data:', err);
        }
    }

    function updateProgress(drawn, total) {
        const pct = total > 0 ? Math.round((drawn / total) * 100) : 0;
        progressText.innerText = `${drawn} / ${total} वर्ण तैयार`;
        progressPercent.innerText = `${pct}%`;
        progressFill.style.width = `${pct}%`;
    }

    function updateCompilationStatus(data) {
        if (data.last_compiled_at) {
            compilationStatusSub.innerText = `अंतिम कंपाइल: ${data.last_compiled_at} (${data.compiled_glyph_count} वर्ण शामिल)`;
        } else {
            compilationStatusSub.innerText = 'फ़ॉन्ट अभी तक कंपाइल नहीं हुआ है';
        }

        const isActive = data.active_handwriting_font === 'custom';
        activeFontBadge.innerText = isActive ? '✅ आपकी हस्तलिपि सक्रिय' : '✍️ डिफ़ॉल्ट कलम फ़ॉन्ट सक्रिय';
        activeFontBadge.style.background = isActive ? '#DCFCE7' : '#FEF3C7';
        activeFontBadge.style.color = isActive ? '#15803D' : '#92400E';

        const btnAct = document.getElementById('btnActivateFont');
        if (btnAct) {
            btnAct.innerText = isActive ? 'डिफ़ॉल्ट कलम पर लौटें' : 'ऐप में सक्रिय करें';
            btnAct.className = isActive ? 'big-action-btn btn-compile' : 'big-action-btn btn-activate';
        }

        if (data.boldness_level) {
            const b = data.boldness_level;
            document.getElementById('btnBoldRegular')?.classList.toggle('active', b === 'regular');
            document.getElementById('btnBoldMedium')?.classList.toggle('active', b === 'medium_bold');
            document.getElementById('btnBoldExtra')?.classList.toggle('active', b === 'extra_bold');
        }

        const geminiBadge = document.getElementById('geminiStatusBadge');
        const geminiInput = document.getElementById('geminiApiKeyInput');
        if (geminiBadge) {
            if (data.has_gemini_key) {
                geminiBadge.innerText = '✅ Gemini 2.0 AI सक्रिय';
                geminiBadge.className = 'ai-status-badge active';
                if (geminiInput && data.masked_gemini_key) {
                    geminiInput.placeholder = `सक्रिय की: ${data.masked_gemini_key}`;
                }
            } else {
                geminiBadge.innerText = 'लोकल AI सक्रिय (कुंजी सेट नहीं)';
                geminiBadge.className = 'ai-status-badge';
                if (geminiInput) {
                    geminiInput.placeholder = 'यहाँ Gemini API Key (उदा. AIzaSy...) पेस्ट करें';
                }
            }
        }
    }

    // Toggle Gemini Settings Drawer
    window.toggleGeminiSettings = function () {
        const drawer = document.getElementById('geminiKeyDrawer');
        if (drawer) {
            const isHidden = drawer.style.display === 'none';
            drawer.style.display = isHidden ? 'flex' : 'none';
            if (isHidden) {
                document.getElementById('geminiApiKeyInput')?.focus();
            }
        }
    };

    // Save Gemini API Key
    window.saveGeminiApiKey = async function () {
        const input = document.getElementById('geminiApiKeyInput');
        const key = (input ? input.value : '').trim();
        if (!key) {
            showToast('कृपया पहले Gemini API Key दर्ज करें।', '⚠️');
            return;
        }

        try {
            const resp = await apiFetch('/api/font-studio/set-gemini-key', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ api_key: key })
            });
            const res = await resp.json();
            if (resp.ok && res.success) {
                showToast(`🎉 ${res.message}`, '✨');
                const badge = document.getElementById('geminiStatusBadge');
                if (badge) {
                    badge.innerText = '✅ Gemini 2.0 AI सक्रिय';
                    badge.className = 'ai-status-badge active';
                }
                if (input) {
                    input.value = '';
                    input.placeholder = `सक्रिय की: ${res.masked_key}`;
                }
            } else {
                showToast(`❌ ${res.detail || 'API Key सहेजने में विफल'}`, '❌');
            }
        } catch (err) {
            showToast('API Key सहेजने में त्रुटि आई।', '❌');
        }
    };

    // Clear Gemini API Key
    window.clearGeminiApiKey = async function () {
        try {
            const resp = await apiFetch('/api/font-studio/set-gemini-key', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ api_key: '' })
            });
            const res = await resp.json();
            if (resp.ok && res.success) {
                showToast('🗑️ Gemini API Key हटा दी गई। लोकल AI सक्रिय है।', 'ℹ️');
                const badge = document.getElementById('geminiStatusBadge');
                if (badge) {
                    badge.innerText = 'लोकल AI सक्रिय (कुंजी सेट नहीं)';
                    badge.className = 'ai-status-badge';
                }
                const input = document.getElementById('geminiApiKeyInput');
                if (input) {
                    input.value = '';
                    input.placeholder = 'यहाँ Gemini API Key (उदा. AIzaSy...) पेस्ट करें';
                }
            }
        } catch (err) {
            showToast('API Key हटाने में त्रुटि आई।', '❌');
        }
    };

    // Category Filtering
    window.filterCategory = function (cat, btnElem) {
        currentCategory = cat;
        document.querySelectorAll('.tab-btn').forEach(b => b.classList.remove('active'));
        if (btnElem) btnElem.classList.add('active');
        renderCharGrid();
    };

    function renderCategoryTabs() {
        // Handled in HTML buttons
    }

    // Character Grid Rendering
    function renderCharGrid() {
        charGrid.innerHTML = '';
        characters.forEach((c, idx) => {
            if (currentCategory !== 'all' && c.category !== currentCategory) {
                return;
            }

            const cell = document.createElement('div');
            cell.className = `char-cell ${idx === currentIndex ? 'active' : ''} ${c.drawn ? 'drawn' : ''}`;
            cell.innerText = c.char;
            cell.onclick = () => selectCharacter(idx);

            if (c.drawn) {
                const badge = document.createElement('div');
                badge.className = 'drawn-badge';
                cell.appendChild(badge);
            }

            charGrid.appendChild(cell);
        });
    }

    // Select Character to Draw
    async function selectCharacter(index) {
        if (index < 0 || index >= characters.length) return;

        // Auto-save previous character if drawn
        if (hasUnsavedChanges && !isCanvasBlank()) {
            await saveCurrentGlyph(false);
        }

        currentIndex = index;
        const c = characters[currentIndex];

        currentCharDisplay.innerText = c.char;
        currentCharLabel.innerText = c.label;
        currentCategoryPill.innerText = formatCategoryName(c.category);
        canvasWatermark.innerText = c.char;

        drawnStatusText.innerText = c.drawn ? '✅ यह वर्ण बनाया जा चुका है (पुनः ड्रा कर सकते हैं)' : '⏳ अभी तक नहीं बनाया गया';
        drawnStatusText.style.color = c.drawn ? '#16A34A' : '#64748B';

        // Clear canvas
        ctx.clearRect(0, 0, canvas.width, canvas.height);
        undoStack = [];
        saveUndoSnapshot();
        hasUnsavedChanges = false;

        // If character already drawn, load its saved image onto the canvas
        if (c.drawn && c.thumbnail_url) {
            const img = new Image();
            img.crossOrigin = 'anonymous';
            img.onload = () => {
                ctx.drawImage(img, 0, 0, canvas.width, canvas.height);
                saveUndoSnapshot();
            };
            img.src = `${c.thumbnail_url}?t=${Date.now()}`;
        }

        // Matra Guide Adjustment (shows reference consonant for precise stem alignment)
        const isAboveMatra = ['े', 'ै', 'ं', 'ँ'].includes(c.char) || ['dev_matra_e', 'dev_matra_ai', 'dev_mark_anusvara', 'dev_mark_chandrabindu'].includes(c.id);
        const isBelowMatra = ['ु', 'ू', 'ृ', '्', '़'].includes(c.char) || ['dev_matra_u', 'dev_matra_oo', 'dev_matra_ri', 'dev_mark_virama', 'dev_mark_nukta'].includes(c.id);

        if (matraRefGuide && matraRefInstruction) {
            if (isAboveMatra) {
                matraRefGuide.style.display = 'flex';
                matraRefInstruction.innerText = "⬆️ मात्रा को 'क' की खड़ी पाई के ऊपर बनाएं";
                matraRefInstruction.style.top = '10%';
                matraRefInstruction.style.bottom = 'auto';
            } else if (isBelowMatra) {
                matraRefGuide.style.display = 'flex';
                matraRefInstruction.innerText = "⬇️ मात्रा को 'क' की खड़ी पाई के नीचे बनाएं";
                matraRefInstruction.style.top = 'auto';
                matraRefInstruction.style.bottom = '10%';
            } else {
                matraRefGuide.style.display = 'none';
            }
        }

        // Highlight in grid
        renderCharGrid();
    }

    function formatCategoryName(cat) {
        const map = {
            'vowel': 'स्वर',
            'consonant': 'व्यंजन',
            'conjunct': 'संयुक्त',
            'matra': 'मात्रा',
            'digit_eng': 'अंक (0-9)',
            'digit_dev': 'अंक (०-९)',
            'eng_upper': 'अंग्रेजी A-Z',
            'eng_lower': 'अंग्रेजी a-z',
            'symbol': 'चिह्न',
        };
        return map[cat] || cat;
    }

    window.nextCharacter = async function () {
        if (currentIndex < characters.length - 1) {
            await selectCharacter(currentIndex + 1);
        } else {
            showToast('🎉 आप अंतिम वर्ण तक पहुँच चुके हैं! अब "फ़ॉन्ट कंपाइल करें" दबाएं।', '🎉');
        }
    };

    window.prevCharacter = async function () {
        if (currentIndex > 0) {
            await selectCharacter(currentIndex - 1);
        }
    };

    // Keyboard Shortcuts (Left / Right Arrow)
    window.addEventListener('keydown', (e) => {
        if (e.target.tagName === 'INPUT' || e.target.tagName === 'TEXTAREA') return;
        if (e.key === 'ArrowRight') {
            nextCharacter();
        } else if (e.key === 'ArrowLeft') {
            prevCharacter();
        } else if ((e.metaKey || e.ctrlKey) && e.key === 'z') {
            e.preventDefault();
            undoStroke();
        }
    });

    function isCanvasBlank() {
        const pixelData = ctx.getImageData(0, 0, canvas.width, canvas.height).data;
        for (let i = 3; i < pixelData.length; i += 4) {
            if (pixelData[i] > 20) return false;
        }
        return true;
    }

    // Save Current Glyph to Backend
    window.saveCurrentGlyph = async function (showToastFeedback = true) {
        const c = characters[currentIndex];
        if (!c) return;

        if (isCanvasBlank()) {
            if (showToastFeedback) {
                showToast('कैनवास खाली है! कृपया पहले अक्षर लिखें।', '⚠️');
            }
            return;
        }

        const dataUrl = canvas.toDataURL('image/png');

        try {
            const resp = await apiFetch('/api/font-studio/save-glyph', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({
                    char_id: c.id,
                    image_base64: dataUrl
                })
            });

            if (resp.ok) {
                c.drawn = true;
                c.thumbnail_url = `/api/font-studio/glyph-image/${c.id}`;
                hasUnsavedChanges = false;
                drawnStatusText.innerText = '✅ यह वर्ण सहेज लिया गया है!';
                drawnStatusText.style.color = '#16A34A';

                const totalDrawn = characters.filter(x => x.drawn).length;
                updateProgress(totalDrawn, characters.length);
                renderCharGrid();

                if (showToastFeedback) {
                    showToast(`✅ वर्ण '${c.char}' सफलतापूर्वक सहेजा गया!`, '💾');
                }
            }
        } catch (err) {
            console.error('Error saving glyph:', err);
            if (showToastFeedback) {
                showToast('वर्ण सहेजने में त्रुटि आई।', '❌');
            }
        }
    };

    // Compile Font Action
    window.compileFont = async function () {
        const btn = document.getElementById('btnCompileFont');
        const icon = document.getElementById('compileBtnIcon');
        const txt = document.getElementById('compileBtnText');

        btn.disabled = true;
        icon.innerHTML = '<div class="spinner"></div>';
        txt.innerText = 'कंपाइल हो रहा है...';

        try {
            const resp = await apiFetch('/api/font-studio/compile', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' }
            });
            const res = await resp.json();

            if (resp.ok) {
                showToast(`🎉 ${res.message}`, '⚡');
                compilationStatusSub.innerText = `अंतिम कंपाइल: ${res.last_compiled_at} (${res.compiled_glyphs} वर्ण शामिल)`;

                // Refresh font face
                fontVersion = Date.now();
                refreshLiveFont();
            } else {
                showToast(`❌ त्रुटि: ${res.detail || 'कंपाइल विफल'}`, '❌');
            }
        } catch (err) {
            showToast('कंपाइल प्रक्रिया में समस्या आई।', '❌');
        } finally {
            btn.disabled = false;
            icon.innerHTML = '⚡';
            txt.innerText = 'फ़ॉन्ट कंपाइल करें';
        }
    };

    // Refresh Live Font Face in Browser
    function refreshLiveFont() {
        const fontUrl = `/api/font-studio/font.ttf?t=${fontVersion}`;
        const newFontFace = new FontFace('UserHandwritingPreview', `url('${fontUrl}')`);

        newFontFace.load().then((loadedFace) => {
            document.fonts.add(loadedFace);
            // Force redraw of sandbox and mockup
            updateLivePreview();
            fontVersionText.innerText = `v${new Date().toLocaleTimeString()} (Active Live Preview)`;
            console.log('UserHandwritingPreview loaded successfully into browser.');
        }).catch((err) => {
            console.warn('Could not load custom font into browser yet:', err);
        });
    }

    // Activate Font in Application
    window.activateFontInApp = async function () {
        const isCurrentlyCustom = activeFontBadge.innerText.includes('आपकी');
        const targetMode = isCurrentlyCustom ? 'kalam' : 'custom';

        try {
            const resp = await apiFetch('/api/font-studio/activate', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ mode: targetMode })
            });

            if (resp.ok) {
                const isCustom = (targetMode === 'custom');
                activeFontBadge.innerText = isCustom ? '✅ आपकी हस्तलिपि सक्रिय' : '✍️ डिफ़ॉल्ट कलम फ़ॉन्ट सक्रिय';
                activeFontBadge.style.background = isCustom ? '#DCFCE7' : '#FEF3C7';
                activeFontBadge.style.color = isCustom ? '#15803D' : '#92400E';

                const btnAct = document.getElementById('btnActivateFont');
                btnAct.innerText = isCustom ? 'डिफ़ॉल्ट कलम पर लौटें' : 'ऐप में सक्रिय करें';
                btnAct.className = isCustom ? 'big-action-btn btn-compile' : 'big-action-btn btn-activate';

                showToast(isCustom ? '🎉 आपकी हस्तलिपि फ़ॉन्ट को मुख्य ऐप प्रिंटआउट हेतु सक्रिय कर दिया गया!' : 'डिफ़ॉल्ट कलम फ़ॉन्ट सक्रिय किया गया।', '💾');
            }
        } catch (err) {
            showToast('सक्रिय करने में त्रुटि आई।', '❌');
        }
    };

    // Download .TTF
    window.downloadFontFile = function () {
        const a = document.createElement('a');
        a.href = `/api/font-studio/font.ttf?t=${Date.now()}`;
        a.download = 'UserHandwriting.ttf';
        document.body.appendChild(a);
        a.click();
        document.body.removeChild(a);
        showToast('📥 फ़ॉन्ट डाउनलोड शुरू हो गया...', '📥');
    };

    // Set AI Boldness Level
    window.setBoldness = async function (level) {
        document.getElementById('btnBoldRegular')?.classList.toggle('active', level === 'regular');
        document.getElementById('btnBoldMedium')?.classList.toggle('active', level === 'medium_bold');
        document.getElementById('btnBoldExtra')?.classList.toggle('active', level === 'extra_bold');

        try {
            const resp = await apiFetch('/api/font-studio/set-boldness', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ boldness: level })
            });
            if (resp.ok) {
                const names = { 'regular': 'सामान्य (1x)', 'medium_bold': 'मध्यम बोल्ड (1.3x)', 'extra_bold': 'गहरा बोल्ड (1.6x)' };
                showToast(`🖋️ AI लिखावट मोटाई '${names[level] || level}' पर सेट हो गई। फ़ॉन्ट पुनः कंपाइल हो रहा है...`, '🖋️');
                await compileFont();
            }
        } catch (err) {
            showToast('मोटाई बदलने में समस्या आई।', '❌');
        }
    };

    // Auto-Extract Glyphs from All Notebook Phrases
    window.autoExtractAllGlyphs = async function () {
        const badge = document.getElementById('geminiStatusBadge');
        const isGemini = badge && badge.innerText.includes('Gemini');
        showToast(
            isGemini
                ? '✨ Gemini 2.0 Flash विज़न AI द्वारा लिखावट से 100% स्पष्ट व एकल अक्षर निकाले जा रहे हैं...'
                : '⚡ उन्नत लोकल AI द्वारा लिखावट से अक्षरों का संरेखण व निष्कर्षण हो रहा है...',
            '🤖'
        );
        try {
            const resp = await apiFetch('/api/font-studio/auto-extract-all', {
                method: 'POST'
            });
            const res = await resp.json();
            if (resp.ok && res.success) {
                showToast(`🎉 ${res.message}`, '⚡');
                await loadStudioData();
                await compileFont();
            } else {
                showToast(`⚠️ ${res.message || res.detail}`, '⚠️');
            }
        } catch (err) {
            showToast('AI अक्षर निकालने में त्रुटि आई।', '❌');
        }
    };

    // Install Font into Windows PC
    window.installFontToWindows = async function () {
        try {
            const resp = await apiFetch('/api/font-studio/install-windows', {
                method: 'POST'
            });
            const res = await resp.json();
            if (resp.ok && res.success) {
                showToast(`💻 ${res.message}`, '💻');
            } else {
                showToast(`❌ ${res.message || res.detail}`, '❌');
            }
        } catch (err) {
            showToast('कंप्यूटर में फ़ॉन्ट इंस्टॉल करने में त्रुटि।', '❌');
        }
    };

    // Sandbox & Live Preview
    window.updateLivePreview = function () {
        const text = sandboxInput.value || 'राम शरण वर्मा 45 वर्ष';
        sandboxOutput.innerText = text;

        // Also update mockup slip
        const parts = text.split(' ');
        if (parts.length >= 2) {
            document.getElementById('mockupVoterName').innerText = parts.slice(0, 2).join(' ');
        }
    };

    window.setSandboxText = function (text) {
        sandboxInput.value = text;
        updateLivePreview();
    };

    // Toast Notification Display
    let toastTimeout;
    function showToast(msg, icon = 'ℹ️') {
        clearTimeout(toastTimeout);
        toastIcon.innerText = icon;
        toastMessage.innerText = msg;
        toastBox.classList.add('show');
        toastTimeout = setTimeout(() => {
            toastBox.classList.remove('show');
        }, 3500);
    }

    // Mode Switcher
    window.switchStudioMode = function (mode) {
        currentMode = mode;
        if (mode === 'glyphs') {
            tabModeGlyphs.classList.add('active');
            tabModePhrases.classList.remove('active');
            sectionGlyphMode.style.display = 'flex';
            sectionPhraseMode.style.display = 'none';
        } else {
            tabModeGlyphs.classList.remove('active');
            tabModePhrases.classList.add('active');
            sectionGlyphMode.style.display = 'none';
            sectionPhraseMode.style.display = 'flex';
            if (phrases.length === 0) {
                loadPhrasesData();
            }
        }
    };

    // Phrase Canvas Initialization (Large Spacious Ruled Notebook Canvas)
    function initPhraseCanvas() {
        if (!phraseCanvas || !phraseCtx) return;
        phraseCanvas.width = 2800;
        phraseCanvas.height = 1300;
        phraseCtx.lineCap = 'round';
        phraseCtx.lineJoin = 'round';
        phraseCtx.strokeStyle = '#0F172A';
        savePhraseUndoSnapshot();
    }

    function getPhraseCanvasCoordinates(e) {
        const rect = phraseCanvas.getBoundingClientRect();
        const clientX = e.clientX || (e.touches && e.touches[0] ? e.touches[0].clientX : 0);
        const clientY = e.clientY || (e.touches && e.touches[0] ? e.touches[0].clientY : 0);
        const x = ((clientX - rect.left) / rect.width) * phraseCanvas.width;
        const y = ((clientY - rect.top) / rect.height) * phraseCanvas.height;
        let pressure = e.pressure !== undefined && e.pressure > 0 ? e.pressure : 0.5;
        return { x, y, pressure };
    }

    function applyPhrasePressureWidth(pressure) {
        // High-DPI 2800x1300 buffer line width for natural Apple Pencil handwriting
        const baseWidth = 26;
        phraseCtx.lineWidth = Math.max(16, Math.min(42, baseWidth * (0.6 + pressure * 0.8)));
    }

    function applyPhraseDrawingStyle(pressure) {
        if (currentPhraseTool === 'eraser') {
            phraseCtx.globalCompositeOperation = 'destination-out';
            phraseCtx.lineWidth = Math.max(48, Math.min(115, 75 * (0.8 + pressure * 0.4)));
        } else {
            phraseCtx.globalCompositeOperation = 'source-over';
            phraseCtx.strokeStyle = '#0F172A';
            applyPhrasePressureWidth(pressure);
        }
    }

    function savePhraseUndoSnapshot() {
        if (!phraseCtx) return;
        if (phraseUndoStack.length >= 20) {
            phraseUndoStack.shift();
        }
        phraseUndoStack.push(phraseCtx.getImageData(0, 0, phraseCanvas.width, phraseCanvas.height));
    }

    if (phraseCanvas) {
        phraseCanvas.addEventListener('pointerdown', (e) => {
            e.preventDefault();
            if (!shouldAcceptPointer(e, phraseCanvas, activePhrasePointerId)) {
                return;
            }

            activePhrasePointerId = e.pointerId;
            try { phraseCanvas.setPointerCapture(e.pointerId); } catch (_) {}
            isPhraseDrawing = true;
            const pt = getPhraseCanvasCoordinates(e);
            currentPhraseStroke = [pt];
            phraseCtx.beginPath();
            phraseCtx.moveTo(pt.x, pt.y);
            applyPhraseDrawingStyle(pt.pressure);
            phraseCtx.lineTo(pt.x + 0.1, pt.y + 0.1);
            phraseCtx.stroke();

            if (e.pointerType === 'pen') {
                const badge = document.getElementById('pointerStatusBadge');
                if (badge && inputFilterMode === 'smart_stylus') {
                    badge.innerText = '🖊️ पेन सिग्नल डिटेक्टेड (Active)';
                }
            }
        });

        phraseCanvas.addEventListener('pointermove', (e) => {
            e.preventDefault();
            if (!isPhraseDrawing || e.pointerId !== activePhrasePointerId) return;
            const pt = getPhraseCanvasCoordinates(e);
            currentPhraseStroke.push(pt);
            if (currentPhraseStroke.length >= 3) {
                const len = currentPhraseStroke.length;
                const p0 = currentPhraseStroke[len - 3];
                const p1 = currentPhraseStroke[len - 2];
                const p2 = currentPhraseStroke[len - 1];
                const midX1 = (p0.x + p1.x) / 2;
                const midY1 = (p0.y + p1.y) / 2;
                const midX2 = (p1.x + p2.x) / 2;
                const midY2 = (p1.y + p2.y) / 2;
                phraseCtx.beginPath();
                phraseCtx.moveTo(midX1, midY1);
                phraseCtx.quadraticCurveTo(p1.x, p1.y, midX2, midY2);
                applyPhraseDrawingStyle(p1.pressure);
                phraseCtx.stroke();
            } else {
                phraseCtx.lineTo(pt.x, pt.y);
                applyPhraseDrawingStyle(pt.pressure);
                phraseCtx.stroke();
            }
            hasUnsavedPhraseChanges = true;
        });

        phraseCanvas.addEventListener('pointerup', (e) => {
            if (e.pointerId !== activePhrasePointerId) return;
            activePhrasePointerId = null;
            if (!isPhraseDrawing) return;
            isPhraseDrawing = false;
            try {
                phraseCanvas.releasePointerCapture(e.pointerId);
            } catch (_) {}
            if (currentPhraseStroke.length > 0) {
                phraseStrokes.push(currentPhraseStroke);
                currentPhraseStroke = [];
                savePhraseUndoSnapshot();
            }
        });

        phraseCanvas.addEventListener('pointercancel', (e) => {
            if (e.pointerId === activePhrasePointerId) {
                activePhrasePointerId = null;
                isPhraseDrawing = false;
                currentPhraseStroke = [];
            }
        });
    }

    // Palm Rest Guard Drag Resizing & Touch Shield
    const palmGuardElem = document.getElementById('palmRestGuard');
    const palmHandleElem = document.getElementById('palmRestHandle');
    let isDraggingPalmGuard = false;
    let dragStartY = 0;
    let dragStartH = 150;

    if (palmHandleElem && palmGuardElem) {
        palmHandleElem.addEventListener('pointerdown', (e) => {
            e.preventDefault();
            e.stopPropagation();
            isDraggingPalmGuard = true;
            dragStartY = e.clientY;
            dragStartH = palmGuardElem.offsetHeight;
            try { palmHandleElem.setPointerCapture(e.pointerId); } catch (_) {}
        });

        palmHandleElem.addEventListener('pointermove', (e) => {
            if (!isDraggingPalmGuard) return;
            e.preventDefault();
            e.stopPropagation();
            const deltaY = dragStartY - e.clientY;
            const newH = Math.max(70, Math.min(320, dragStartH + deltaY));
            palmGuardElem.style.height = `${newH}px`;
            palmGuardHeight = newH;
        });

        palmHandleElem.addEventListener('pointerup', (e) => {
            isDraggingPalmGuard = false;
            try { palmHandleElem.releasePointerCapture(e.pointerId); } catch (_) {}
        });

        palmHandleElem.addEventListener('pointercancel', () => {
            isDraggingPalmGuard = false;
        });

        palmGuardElem.addEventListener('pointerdown', (e) => {
            e.preventDefault();
            e.stopPropagation();
        });
        palmGuardElem.addEventListener('touchstart', (e) => {
            e.preventDefault();
            e.stopPropagation();
        }, { passive: false });
    }

    // Prevent default contextmenu and text selection on both drawing surfaces
    [canvas, phraseCanvas].forEach(c => {
        if (!c) return;
        c.addEventListener('contextmenu', (e) => e.preventDefault());
        c.addEventListener('selectstart', (e) => e.preventDefault());
        c.addEventListener('touchstart', (e) => e.preventDefault(), { passive: false });
        c.addEventListener('touchmove', (e) => e.preventDefault(), { passive: false });
        c.addEventListener('touchend', (e) => e.preventDefault(), { passive: false });
    });

    window.undoPhraseStroke = function () {
        if (phraseUndoStack.length > 1) {
            phraseUndoStack.pop();
            const prevState = phraseUndoStack[phraseUndoStack.length - 1];
            phraseCtx.putImageData(prevState, 0, 0);
            hasUnsavedPhraseChanges = true;
            showToast('↩️ पिछला स्ट्रोक पूर्ववत किया गया', '↩️');
        } else {
            clearPhraseCanvas();
        }
    };

    window.clearPhraseCanvas = function () {
        if (!phraseCtx) return;
        phraseCtx.clearRect(0, 0, phraseCanvas.width, phraseCanvas.height);
        phraseUndoStack = [];
        savePhraseUndoSnapshot();
        hasUnsavedPhraseChanges = true;
        showToast('🗑️ पंक्ति कैनवास साफ़ किया गया', '🗑️');
    };

    window.togglePhraseWatermark = function () {
        isPhraseWatermarkVisible = !isPhraseWatermarkVisible;
        phraseWatermark.style.display = isPhraseWatermarkVisible ? 'flex' : 'none';
        const btn = document.getElementById('btnTogglePhraseWatermark');
        if (btn) {
            btn.style.color = isPhraseWatermarkVisible ? '#334155' : '#94A3B8';
        }
    };

    async function loadPhrasesData() {
        try {
            const resp = await apiFetch('/api/font-studio/phrases');
            const data = await resp.json();
            phrases = data.phrases || [];
            updatePhraseProgress(data.drawn_phrases, data.total_phrases);
            renderPhraseList();
            selectPhrase(0);
        } catch (err) {
            console.error('Error loading phrases:', err);
        }
    }

    function updatePhraseProgress(drawn, total) {
        const pct = total > 0 ? Math.round((drawn / total) * 100) : 0;
        if (phraseProgressText) phraseProgressText.innerText = `${drawn} / ${total} वाक्य तैयार`;
        if (phraseProgressPercent) phraseProgressPercent.innerText = `${pct}%`;
        if (phraseProgressFill) phraseProgressFill.style.width = `${pct}%`;
    }

    function renderPhraseList() {
        if (!phraseListContainer) return;
        phraseListContainer.innerHTML = '';
        phrases.forEach((p, idx) => {
            const row = document.createElement('div');
            row.style.display = 'flex';
            row.style.alignItems = 'center';
            row.style.justifyContent = 'space-between';
            row.style.padding = '8px 12px';
            row.style.borderRadius = '8px';
            row.style.background = idx === currentPhraseIndex ? '#EFF6FF' : '#FFFFFF';
            row.style.border = idx === currentPhraseIndex ? '1.5px solid #3B82F6' : '1px solid #E2E8F0';
            row.style.cursor = 'pointer';

            row.innerHTML = `
                <div style="display: flex; align-items: center; gap: 8px;">
                    <span style="font-size: 0.8rem; font-weight: 700; color: #1E40AF;">${idx + 1}.</span>
                    <div>
                        <div style="font-size: 0.88rem; font-weight: 700; color: #1E293B;">${p.text}</div>
                        <div style="font-size: 0.72rem; color: #64748B;">${p.label}</div>
                    </div>
                </div>
                <div style="font-size: 0.72rem; font-weight: 700; padding: 2px 8px; border-radius: 12px; background: ${p.drawn ? '#DCFCE7' : '#F1F5F9'}; color: ${p.drawn ? '#15803D' : '#64748B'};">
                    ${p.drawn ? '✅ सहेजा गया' : '⏳ बाक़ी'}
                </div>
            `;
            row.onclick = () => selectPhrase(idx);
            phraseListContainer.appendChild(row);
        });
    }

    async function selectPhrase(index) {
        if (index < 0 || index >= phrases.length) return;
        if (hasUnsavedPhraseChanges && !isPhraseCanvasBlank()) {
            await saveCurrentPhrase(false);
        }

        currentPhraseIndex = index;
        const p = phrases[currentPhraseIndex];

        if (phraseCurrentDisplay) phraseCurrentDisplay.innerText = p.text;
        if (phraseCurrentLabel) phraseCurrentLabel.innerText = `${p.label} (${p.hint})`;
        if (phraseWatermark) phraseWatermark.innerText = p.text;

        const notebookPageNum = document.getElementById('notebookPageNum');
        if (notebookPageNum) {
            notebookPageNum.innerText = `पृष्ठ संख्या: ${String(index + 1).padStart(2, '0')} / ${String(phrases.length).padStart(2, '0')}`;
        }
        const notebookDateDisplay = document.getElementById('notebookDateDisplay');
        if (notebookDateDisplay) {
            notebookDateDisplay.innerText = `दिनांक: ${new Date().toLocaleDateString('en-GB')}`;
        }

        if (phraseDrawnStatus) {
            phraseDrawnStatus.innerText = p.drawn ? '✅ सहेजा गया' : '⏳ बाक़ी';
            phraseDrawnStatus.style.background = p.drawn ? '#DCFCE7' : '#FEF3C7';
            phraseDrawnStatus.style.color = p.drawn ? '#15803D' : '#92400E';
        }

        if (aiScoreBadge && p.shirorekha_score) {
            aiScoreBadge.innerText = `निरंतरता: ${p.shirorekha_score}%`;
        }
        if (aiFeedbackText && p.ai_feedback) {
            aiFeedbackText.innerText = p.ai_feedback;
        }

        // Clear phrase canvas
        if (phraseCtx) {
            phraseCtx.clearRect(0, 0, phraseCanvas.width, phraseCanvas.height);
            phraseUndoStack = [];
            savePhraseUndoSnapshot();
            hasUnsavedPhraseChanges = false;

            if (p.drawn && p.thumbnail_url) {
                const img = new Image();
                img.crossOrigin = 'anonymous';
                img.onload = () => {
                    phraseCtx.drawImage(img, 0, 0, phraseCanvas.width, phraseCanvas.height);
                    savePhraseUndoSnapshot();
                };
                img.src = `${p.thumbnail_url}?t=${Date.now()}`;
            }
        }

        renderPhraseList();
    }

    function isPhraseCanvasBlank() {
        if (!phraseCtx) return true;
        const pixelData = phraseCtx.getImageData(0, 0, phraseCanvas.width, phraseCanvas.height).data;
        for (let i = 3; i < pixelData.length; i += 4) {
            if (pixelData[i] > 20) return false;
        }
        return true;
    }

    window.saveCurrentPhrase = async function (showToastFeedback = true) {
        const p = phrases[currentPhraseIndex];
        if (!p || !phraseCanvas) return;

        if (isPhraseCanvasBlank()) {
            if (showToastFeedback) {
                showToast('कैनवास खाली है! कृपया पहले पंक्ति लिखें।', '⚠️');
            }
            return;
        }

        const dataUrl = phraseCanvas.toDataURL('image/png');

        try {
            const resp = await apiFetch('/api/font-studio/save-phrase', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({
                    phrase_id: p.id,
                    image_base64: dataUrl
                })
            });

            if (resp.ok) {
                const res = await resp.json();
                p.drawn = true;
                p.thumbnail_url = `/api/font-studio/phrase-image/${p.id}`;
                p.shirorekha_score = res.shirorekha_score;
                p.ai_feedback = res.ai_feedback;
                hasUnsavedPhraseChanges = false;

                if (phraseDrawnStatus) {
                    phraseDrawnStatus.innerText = '✅ सहेजा गया';
                    phraseDrawnStatus.style.background = '#DCFCE7';
                    phraseDrawnStatus.style.color = '#15803D';
                }

                if (aiScoreBadge) {
                    aiScoreBadge.innerText = `निरंतरता: ${res.shirorekha_score}%`;
                }
                if (aiFeedbackText) {
                    aiFeedbackText.innerText = res.ai_feedback;
                }

                const totalDrawn = phrases.filter(x => x.drawn).length;
                updatePhraseProgress(totalDrawn, phrases.length);
                renderPhraseList();

                if (showToastFeedback) {
                    showToast(`✅ पंक्ति '${p.text}' सहेजी गई! AI निरंतरता: ${res.shirorekha_score}%`, '🤖');
                }
            }
        } catch (err) {
            console.error('Error saving phrase:', err);
            if (showToastFeedback) {
                showToast('पंक्ति सहेजने में त्रुटि आई।', '❌');
            }
        }
    };

    window.nextPhrase = async function () {
        if (currentPhraseIndex < phrases.length - 1) {
            await selectPhrase(currentPhraseIndex + 1);
        } else {
            showToast('🎉 आप अंतिम अभ्यास पंक्ति तक पहुँच चुके हैं!', '🎉');
        }
    };

    window.prevPhrase = async function () {
        if (currentPhraseIndex > 0) {
            await selectPhrase(currentPhraseIndex - 1);
        }
    };

    // Startup Initialization
    initCanvas();
    initPhraseCanvas();
    loadStudioData();
    switchStudioMode('phrases');
    setInputMode(inputFilterMode);

})();
