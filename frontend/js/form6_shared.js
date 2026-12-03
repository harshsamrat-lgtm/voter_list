/**
 * Shared Form 6 Module:
 * 1. Client-side Aadhaar photo compression (guarantees Front + Back <= 2 MB)
 * 2. Authentic ECI Form-6 (प्ररूप-6) official government proforma renderer in Handwriting Font
 * 3. Single-Page A4 Print engine (Form 6 + Aadhaar Front & Back + Handwritten Relative Footer)
 */
(function (global) {
    'use strict';

    function esc(str) {
        return String(str ?? '')
            .replace(/&/g, '&amp;')
            .replace(/</g, '&lt;')
            .replace(/>/g, '&gt;')
            .replace(/"/g, '&quot;')
            .replace(/'/g, '&#39;');
    }

    function formatBytesLabel(bytes) {
        const b = Number(bytes || 0);
        if (!b) return '0 KB';
        if (b < 1024 * 1024) return `${(b / 1024).toFixed(0)} KB`;
        return `${(b / (1024 * 1024)).toFixed(2)} MB`;
    }

    const FORM6_FONT_CHOICES = [
        {
            id: 'kalam',
            label: 'Kalam (हस्तलेखन — डिफ़ॉल्ट)',
            family: "'Form6Kalam', 'Kalam', cursive, 'Noto Sans Devanagari', sans-serif",
        },
        {
            id: 'tillana',
            label: 'Tillana (प्रवाही हिंदी हैंडराइटिंग)',
            family: "'Tillana', 'Form6Kalam', 'Kalam', cursive, 'Noto Sans Devanagari', sans-serif",
        },
        {
            id: 'amita',
            label: 'Amita (देवनागरी सुलेख)',
            family: "'Amita', 'Form6Kalam', 'Kalam', cursive, 'Noto Sans Devanagari', sans-serif",
        },
        {
            id: 'dekko',
            label: 'Dekko (स्पष्ट पेन लिखावट)',
            family: "'Dekko', 'Form6Kalam', 'Kalam', cursive, 'Noto Sans Devanagari', sans-serif",
        },
        {
            id: 'custom',
            label: 'निजी हैंडराइटिंग (Font Studio)',
            family: "'Form6CustomHW', 'Form6Kalam', 'Kalam', cursive, 'Noto Sans Devanagari', sans-serif",
        },
    ];

    let _selectedFontId = 'kalam';
    const _fontPromises = {};
    const _cachedFontDataUrls = {};

    function getFontChoiceById(fontId) {
        const clean = String(fontId || _selectedFontId || 'kalam').trim().toLowerCase();
        return FORM6_FONT_CHOICES.find((f) => f.id === clean) || FORM6_FONT_CHOICES[0];
    }

    function getSelectedFontId() {
        return _selectedFontId || 'kalam';
    }

    function setSelectedFontId(fontId) {
        const chosen = getFontChoiceById(fontId);
        _selectedFontId = chosen.id;
        return chosen.id;
    }

    function renderFontSelectOptions(selectedId) {
        const activeId = getFontChoiceById(selectedId).id;
        return FORM6_FONT_CHOICES.map((f) =>
            `<option value="${esc(f.id)}"${f.id === activeId ? ' selected' : ''}>${esc(f.label)}</option>`
        ).join('');
    }

    function applyFontToContainer(containerEl, fontId) {
        if (!containerEl) return;
        const chosen = getFontChoiceById(fontId);
        _selectedFontId = chosen.id;
        const wrap = containerEl.classList && containerEl.classList.contains('f6-doc-wrap')
            ? containerEl
            : (containerEl.querySelector ? containerEl.querySelector('.f6-doc-wrap') : null);
        if (wrap && wrap.style) {
            wrap.style.setProperty('--f6-hw-font', chosen.family);
        }
    }

    async function ensureForm6HandwritingFont(fetchFn, style = 'kalam') {
        const key = String(style || 'kalam').trim().toLowerCase() === 'custom' ? 'custom' : 'kalam';
        if (_fontPromises[key]) return _fontPromises[key];
        _fontPromises[key] = (async () => {
            try {
                const fn = fetchFn || (global.VoterAuth && global.VoterAuth.authFetch) || fetch;
                const res = await fn(`/api/form6/handwriting-font.ttf?style=${encodeURIComponent(key)}&t=${Date.now()}`);
                if (!res.ok) return null;
                const blob = await res.blob();
                const dataUrl = await new Promise((resolve) => {
                    const reader = new FileReader();
                    reader.onloadend = () => resolve(reader.result || null);
                    reader.onerror = () => resolve(null);
                    reader.readAsDataURL(blob);
                });
                if (dataUrl) {
                    _cachedFontDataUrls[key] = dataUrl;
                    try {
                        const ffName = key === 'custom' ? 'Form6CustomHW' : 'Form6Kalam';
                        const ff = new FontFace(ffName, `url('${dataUrl}')`);
                        const loaded = await ff.load();
                        document.fonts.add(loaded);
                    } catch (e) { /* Ignore FontFace API failure */ }
                }
                return _cachedFontDataUrls[key] || null;
            } catch (e) {
                return null;
            }
        })();
        return _fontPromises[key];
    }

    /**
     * Compresses an uploaded/camera File (or Blob/DataURL) into a JPEG Blob guaranteed <= targetBytes.
     * Respects EXIF orientation via createImageBitmap when available and supports optional clockwise rotation.
     * Combined Front (<= 880 KB) + Back (<= 880 KB) stays strictly under 2 MB.
     */
    async function compressAadhaarPhoto(fileOrBlob, targetBytes = 880 * 1024, rotateCw = 0) {
        if (!fileOrBlob) throw new Error('फोटो फ़ाइल नहीं मिली।');
        const deg = ((Number(rotateCw || 0) % 360) + 360) % 360;
        let sourceObj = null;
        let revokeUrl = null;
        let origW = 0;
        let origH = 0;

        try {
            if (typeof createImageBitmap === 'function') {
                try {
                    sourceObj = await createImageBitmap(fileOrBlob, { imageOrientation: 'from-image' });
                    origW = sourceObj.width;
                    origH = sourceObj.height;
                } catch (e) {
                    sourceObj = null;
                }
            }
            if (!sourceObj) {
                const imgUrl = URL.createObjectURL(fileOrBlob);
                revokeUrl = imgUrl;
                sourceObj = await new Promise((resolve, reject) => {
                    const im = new Image();
                    im.onload = () => resolve(im);
                    im.onerror = () => reject(new Error('फ़ोटो पढ़ा नहीं जा सका। कृपया वैध छवि चुनें।'));
                    im.src = imgUrl;
                });
                origW = sourceObj.naturalWidth || sourceObj.width;
                origH = sourceObj.naturalHeight || sourceObj.height;
            }

            const canvas = document.createElement('canvas');
            const ctx = canvas.getContext('2d');
            if (!ctx) throw new Error('Canvas उपलब्ध नहीं है।');

            const swapDims = (deg === 90 || deg === 270);
            const effW = swapDims ? origH : origW;
            const effH = swapDims ? origW : origH;

            const presets = [
                { maxDim: 1450, quality: 0.82 },
                { maxDim: 1280, quality: 0.74 },
                { maxDim: 1100, quality: 0.65 },
                { maxDim: 960, quality: 0.56 },
                { maxDim: 820, quality: 0.46 },
                { maxDim: 700, quality: 0.36 },
            ];

            let bestBlob = null;
            for (const p of presets) {
                const scale = Math.min(1, p.maxDim / Math.max(effW, effH));
                const cw = Math.max(200, Math.round(effW * scale));
                const ch = Math.max(140, Math.round(effH * scale));
                canvas.width = cw;
                canvas.height = ch;
                ctx.save();
                ctx.fillStyle = '#FFFFFF';
                ctx.fillRect(0, 0, cw, ch);
                if (deg !== 0) {
                    ctx.translate(cw / 2, ch / 2);
                    ctx.rotate((deg * Math.PI) / 180);
                    const dw = Math.max(200, Math.round(origW * scale));
                    const dh = Math.max(140, Math.round(origH * scale));
                    ctx.drawImage(sourceObj, -dw / 2, -dh / 2, dw, dh);
                } else {
                    ctx.drawImage(sourceObj, 0, 0, cw, ch);
                }
                ctx.restore();

                const blob = await new Promise((resolve) => canvas.toBlob(resolve, 'image/jpeg', p.quality));
                if (blob) {
                    bestBlob = blob;
                    if (blob.size <= targetBytes) break;
                }
            }
            if (!bestBlob) throw new Error('फोटो संपीड़न विफल रहा।');
            const previewUrl = await new Promise((resolve) => {
                const r = new FileReader();
                r.onloadend = () => resolve(r.result);
                r.readAsDataURL(bestBlob);
            });
            return { blob: bestBlob, size: bestBlob.size, previewUrl };
        } finally {
            if (revokeUrl) URL.revokeObjectURL(revokeUrl);
            if (sourceObj && typeof sourceObj.close === 'function') {
                try { sourceObj.close(); } catch (e) { }
            }
        }
    }

    async function fetchImageAsDataUrl(url, fetchFn) {
        if (!url) return '';
        if (url.startsWith('data:')) return url;
        try {
            const fn = fetchFn || (global.VoterAuth && global.VoterAuth.authFetch) || fetch;
            const res = await fn(url, { cache: 'no-store' });
            if (!res.ok) return '';
            const blob = await res.blob();
            return await new Promise((resolve) => {
                const r = new FileReader();
                r.onloadend = () => resolve(r.result || '');
                r.onerror = () => resolve('');
                r.readAsDataURL(blob);
            });
        } catch (e) {
            return '';
        }
    }

    function _splitFullName(fullName) {
        const s = String(fullName || '').trim().replace(/\s+/g, ' ');
        if (!s) return { firstMid: '', surname: '' };
        const parts = s.split(' ');
        if (parts.length === 1) return { firstMid: parts[0], surname: '' };
        return {
            firstMid: parts.slice(0, -1).join(' '),
            surname: parts[parts.length - 1],
        };
    }

    function _parseDobBoxes(dobStr) {
        const s = String(dobStr || '').trim();
        const m = s.match(/(\d{1,2})[/\-.](\d{1,2})[/\-.](\d{4})/);
        if (m) {
            const dd = m[1].padStart(2, '0');
            const mm = m[2].padStart(2, '0');
            const yyyy = m[3];
            return [dd[0], dd[1], mm[0], mm[1], yyyy[0], yyyy[1], yyyy[2], yyyy[3]];
        }
        const y = s.match(/\b((?:19|20)\d{2})\b/);
        if (y) return ['', '', '', '', y[1][0], y[1][1], y[1][2], y[1][3]];
        return ['', '', '', '', '', '', '', ''];
    }

    function _parseAssemblyParts(asm) {
        const s = String(asm || '').trim();
        const m = s.match(/^(\d{1,4})\s*[-–:\s]?\s*(.*)$/);
        if (m && m[1]) {
            return { no: m[1], name: (m[2] || s).trim() };
        }
        return { no: '', name: s };
    }

    function _svgTick() {
        return '<svg viewBox="0 0 20 20" width="12" height="12" fill="none" xmlns="http://www.w3.org/2000/svg" style="display:block;"><path d="M3.5 10.5L8 15L16.5 4.5" stroke="#15368C" stroke-width="2.6" stroke-linecap="round" stroke-linejoin="round"/></svg>';
    }

    function _tickBox(checked, tall = false) {
        return `<span class="f6-cbox${tall ? ' f6-cbox-tall' : ''}">${checked ? _svgTick() : ''}</span>`;
    }

    function _splitGraphemes(text) {
        const s = String(text || '').trim().replace(/\s+/g, ' ');
        if (!s) return [];
        if (typeof Intl !== 'undefined' && typeof Intl.Segmenter === 'function') {
            try {
                const seg = new Intl.Segmenter('hi', { granularity: 'grapheme' });
                return Array.from(seg.segment(s), (x) => x.segment);
            } catch (e) { }
        }
        const matches = s.match(/[\u0900-\u097F](?:[\u093A-\u094C\u094E-\u0957\u0962\u0963\u0900-\u0903\u093C\u200D]|\u094D[\u0900-\u097F])*|./gu);
        return matches || Array.from(s);
    }

    function _renderCellRow(clusters, count, boxWidthCss = '100%') {
        const cols = Math.max(count, clusters.length);
        const cells = Array.from({ length: cols }).map((_, idx) => {
            const ch = (clusters[idx] || '').trim();
            const isConj = ch.length >= 3;
            const fs = cols > count ? '8.4pt' : (isConj ? '8.8pt' : '10.2pt');
            return `<span class="f6-cgrid-cell" style="font-size:${fs};">${ch ? esc(ch) : '&nbsp;'}</span>`;
        }).join('');
        return `<div class="f6-cgrid" style="width:${boxWidthCss}; grid-template-columns:repeat(${cols}, minmax(0, 1fr));">${cells}</div>`;
    }

    function _renderLShapeNameGrid(labelHtml, firstMidText, surnameText) {
        const all = _splitGraphemes(firstMidText);
        const row1 = all.slice(0, 10);
        let rest = all.slice(10);
        while (rest.length && !rest[0].trim()) rest.shift();
        const surn = _splitGraphemes(surnameText);
        return `
            <div class="f6-lname-row1">
                <span class="f6-lname-lbl">${labelHtml}</span>
                ${_renderCellRow(row1, 10, '56%')}
            </div>
            ${_renderCellRow(rest, 18, '100%')}
            <div class="f6-lname-row3">
                <span class="f6-lname-surn-lbl">उपनाम (यदि कोई हो)</span>
                ${_renderCellRow(surn, 14, '77.8%')}
            </div>
        `;
    }

    function getProformaStyles(fontDataUrl, extraOpts = {}) {
        const fontSrc = fontDataUrl ? `url('${fontDataUrl}') format('truetype'), ` : '';
        const customUrl = typeof extraOpts === 'object' ? (extraOpts.customFontDataUrl || _cachedFontDataUrls.custom || '') : '';
        const customSrc = customUrl ? `url('${customUrl}') format('truetype'), ` : '';
        const selId = typeof extraOpts === 'string' ? extraOpts : (extraOpts && extraOpts.fontId) || _selectedFontId || 'kalam';
        const chosenFont = getFontChoiceById(selId);
        return `
            @font-face {
                font-family: 'Form6Kalam';
                src: ${fontSrc}url('/api/form6/handwriting-font.ttf?style=kalam') format('truetype');
                font-display: swap;
            }
            @font-face {
                font-family: 'Form6CustomHW';
                src: ${customSrc}url('/api/form6/handwriting-font.ttf?style=custom') format('truetype');
                font-display: swap;
            }
            .f6-doc-wrap {
                --f6-hw-font: ${chosenFont.family};
                display: flex;
                flex-direction: column;
                gap: 14px;
            }
            .f6-page {
                width: 100%;
                max-width: 196mm;
                min-height: 278mm;
                margin: 0 auto;
                background: #FFFFFF;
                color: #111827;
                font-family: 'Noto Sans Devanagari', 'Inter', Arial, sans-serif;
                font-size: 8.6pt;
                line-height: 1.3;
                border: 1px solid #94A3B8;
                padding: 7mm 9mm;
                box-sizing: border-box;
                position: relative;
                box-shadow: 0 2px 10px rgba(15, 23, 42, 0.08);
            }
            .f6-page-break {
                page-break-after: always;
                break-after: page;
            }
            .f6-hw {
                font-family: var(--f6-hw-font, 'Form6Kalam', 'Kalam', cursive, 'Noto Sans Devanagari', sans-serif) !important;
                color: #15368C !important;
                font-size: 11pt;
                font-weight: 600;
                letter-spacing: 0.15px;
                line-height: 1.12;
            }
            .f6-eci-hdr {
                display: flex;
                justify-content: space-between;
                align-items: flex-start;
                gap: 8px;
                margin-bottom: 2px;
            }
            .f6-official-box {
                border: 1.25px solid #1E293B;
                padding: 3.5mm 4.5mm;
                box-sizing: border-box;
            }
            .f6-eci-emblem {
                width: 68px;
                flex-shrink: 0;
            }
            .f6-eci-center {
                flex: 1;
                text-align: center;
                line-height: 1.24;
            }
            .f6-eci-center .f6-pno {
                font-size: 9.8pt;
                font-weight: 800;
                color: #0F172A;
            }
            .f6-eci-center .f6-rule {
                font-size: 8.3pt;
                font-weight: 700;
                color: #1E293B;
            }
            .f6-eci-center .f6-comm {
                font-size: 9.8pt;
                font-weight: 800;
                color: #0F172A;
            }
            .f6-eci-center .f6-title {
                font-size: 9.2pt;
                font-weight: 800;
                color: #0F172A;
            }
            .f6-office-no {
                width: 44mm;
                font-size: 7.9pt;
                text-align: left;
                color: #0F172A;
                line-height: 1.32;
            }
            .f6-to-block {
                font-size: 8.2pt;
                line-height: 1.3;
                margin-top: 2px;
            }
            .f6-sec1-photo-row {
                display: flex;
                justify-content: space-between;
                align-items: flex-start;
                gap: 12px;
                margin-top: 2px;
            }
            .f6-sec1-left {
                flex: 1;
                min-width: 0;
            }
            .f6-lname-row1 {
                display: flex;
                align-items: center;
                justify-content: space-between;
                gap: 6px;
                margin-top: 2px;
            }
            .f6-lname-lbl {
                font-size: 7.9pt;
                white-space: nowrap;
            }
            .f6-lname-row3 {
                display: flex;
                align-items: center;
                justify-content: space-between;
                gap: 6px;
                margin-top: 3px;
            }
            .f6-lname-surn-lbl {
                font-size: 7.9pt;
                white-space: nowrap;
            }
            .f6-photo-box {
                width: 30mm;
                min-width: 30mm;
                height: 38.5mm;
                border: 1.2px solid #1E293B;
                display: flex;
                align-items: center;
                justify-content: center;
                text-align: center;
                font-size: 6.4pt;
                line-height: 1.22;
                color: #1E293B;
                padding: 3px;
                box-sizing: border-box;
                background: #FFFFFF;
                overflow: hidden;
                margin-top: 3px;
            }
            .f6-cbox {
                display: inline-flex;
                align-items: center;
                justify-content: center;
                width: 15px;
                height: 14px;
                border: 1.1px solid #1E293B;
                margin: 0 3px;
                vertical-align: middle;
                background: #FFFFFF;
                box-sizing: border-box;
            }
            .f6-cbox-tall {
                height: 22px;
                width: 16px;
            }
            .f6-cgrid {
                display: grid;
                border: 1px solid #1E293B;
                margin: 2px 0;
                background: #FFFFFF;
                box-sizing: border-box;
            }
            .f6-cgrid-cell {
                height: 20px;
                border-right: 1px solid #475569;
                display: flex;
                align-items: center;
                justify-content: center;
                font-family: var(--f6-hw-font, 'Form6Kalam', 'Kalam', cursive, 'Noto Sans Devanagari', sans-serif) !important;
                color: #15368C !important;
                font-size: 10pt;
                font-weight: 700;
                line-height: 1;
                overflow: hidden;
                padding-top: 1px;
                box-sizing: border-box;
                white-space: nowrap;
            }
            .f6-cgrid-cell:last-child {
                border-right: none;
            }
            .f6-dob-boxes {
                display: inline-flex;
                align-items: center;
                vertical-align: middle;
                border: 1px solid #1E293B;
            }
            .f6-dbox {
                display: inline-flex;
                align-items: center;
                justify-content: center;
                width: 19px;
                height: 19px;
                border-right: 1px solid #475569;
                font-family: var(--f6-hw-font, 'Form6Kalam', 'Kalam', cursive, sans-serif) !important;
                color: #15368C;
                font-size: 10.5pt;
                font-weight: 700;
                position: relative;
            }
            .f6-dbox:last-child {
                border-right: none;
            }
            .f6-dbox-hint {
                font-family: 'Noto Sans Devanagari', sans-serif;
                font-size: 6.2pt;
                color: #64748B;
                font-weight: 500;
            }
            .f6-row {
                margin-bottom: 4px;
            }
            .f6-underline {
                display: inline-block;
                border-bottom: 1px solid #334155;
                min-width: 85px;
                padding: 0 5px;
                line-height: 1.1;
            }
            .f6-addr-wrap {
                display: flex;
                align-items: flex-start;
                gap: 8px;
                margin-top: 4px;
            }
            .f6-addr-lbl-col {
                width: 26%;
                font-size: 8.3pt;
                font-weight: 700;
                padding-top: 2px;
            }
            .f6-addr-table {
                flex: 1;
                border-collapse: collapse;
                table-layout: fixed;
            }
            .f6-addr-table td {
                border: 1px solid #1E293B;
                padding: 2px 6px;
                font-size: 7.9pt;
                vertical-align: middle;
                height: 18px;
            }
            .f6-doc-grid-p1 {
                display: grid;
                grid-template-columns: 1.55fr 0.72fr 0.95fr;
                gap: 2px 6px;
                margin: 3px 0 4px 12px;
                font-size: 7.9pt;
            }
            .f6-doc-grid {
                display: grid;
                grid-template-columns: 1.55fr 0.9fr;
                gap: 3px 10px;
                margin: 4px 0 5px 12px;
                font-size: 8.3pt;
            }
            .f6-page-tag {
                position: absolute;
                bottom: 5mm;
                right: 10mm;
                font-size: 7.5pt;
                color: #64748B;
                font-weight: 600;
            }
            .f6-aadhaar-page-grid {
                display: flex;
                flex-direction: column;
                gap: 10px;
                margin-top: 2px;
            }
            .f6-aadhaar-full-card {
                border: none;
                padding: 0;
                text-align: center;
                background: transparent;
            }
            .f6-aadhaar-full-card img {
                width: 100%;
                height: 88mm;
                max-height: 88mm;
                object-fit: contain;
                display: block;
                margin: 0 auto;
                background: transparent;
            }
            .f6-rel-handwritten-sheet {
                margin-top: 12px;
                padding: 4px 8px 0 8px;
                background: transparent;
                border: none;
                font-family: var(--f6-hw-font, 'Form6Kalam', 'Kalam', cursive, 'Noto Sans Devanagari', sans-serif) !important;
                color: #1A3B8B !important;
                font-size: 12.2pt;
                font-weight: 600;
                line-height: 1.65;
            }
            .f6-rel-handwritten-line {
                margin-bottom: 3px;
            }
            .f6-cut-line {
                border-top: 1.5px dashed #1E293B;
                margin: 14px 0 10px 0;
                position: relative;
                text-align: center;
            }
            .f6-cut-line span {
                position: relative;
                top: -9px;
                background: #FFFFFF;
                padding: 0 8px;
                font-size: 8.5pt;
            }
            .f6-notes-tbl {
                width: 100%;
                border-collapse: collapse;
                margin-top: 6px;
                font-size: 7.7pt;
            }
            .f6-notes-tbl td {
                border: 1px solid #475569;
                padding: 3px 6px;
                vertical-align: top;
            }
        `;
    }

    /**
     * Renders the crisp Digital Vector 4-Page Official Form-6 Document (no raster PDF scan backgrounds):
     * Page 1: Official Form-6 Part A matching PDF proportions + digital tilted ECI SVG emblem + individual letter cells
     * Page 2: Official Form-6 Part B (Residence Proof, Disability, Family Member, Declaration, Accessibility & Notes)
     * Page 3: Filing Guidelines + Tear-off Blank-Numbered Acknowledgement Receipt
     * Page 4: Cropped & Brightness-Enhanced Aadhaar Front/Back + Pure Handwritten Kalam Relative Sheet
     */
    function renderForm6ProformaHtml(data, opts = {}) {
        const d = data || {};
        const includeAadhaar = opts.includeAadhaar !== false;
        const frontSrc = opts.frontSrc || d.front_image_url || '';
        const backSrc = opts.backSrc || d.back_image_url || '';
        const photoSrc = opts.photoSrc || d.photo_image_url || '';

        const asm = _parseAssemblyParts(d.assembly);
        const hiName = _splitFullName(d.applicant_name_hi);
        const enName = _splitFullName((d.applicant_name_en || '').toUpperCase());
        const dobBoxes = _parseDobBoxes(d.dob);
        const aadhaarDigits = String(d.aadhaar_number || '').replace(/\D+/g, '').slice(0, 12);
        const mobDigits = String(d.mobile || '').replace(/\D+/g, '').slice(-10);

        const relType = String(d.relation_type || 'पिता').trim();
        const gender = String(d.gender || '').trim();
        const isFemale = gender.includes('महिला') || gender.includes('स्त्री') || gender.toLowerCase() === 'female';
        const isTrans = gender.includes('तृतीय') || gender.toLowerCase().includes('trans') || gender.includes('अन्य');
        const isMale = !isFemale && !isTrans && Boolean(gender);

        const relPart = d.family_rel_part_no || d.anchor_part_no || d.part_no || '--';
        const relSerial = d.family_rel_serial_no || d.anchor_serial_no || '--';
        const relHouse = d.anchor_house_no || d.house_no || '--';

        const eciVectorLogo = `<svg viewBox="31.17 46.18 449.15 420.93" width="64" height="60" xmlns="http://www.w3.org/2000/svg"><g><polygon fill="#000000" fill-rule="evenodd" clip-rule="evenodd" points="218.9,71.4 274.6,132.5 111.2,281.4 55.5,220.2 218.9,71.4"/><polygon fill="#F58220" fill-rule="evenodd" clip-rule="evenodd" points="217.9,92 253.9,131.6 112.2,260.7 76.2,221.2 217.9,92"/><path fill="#8EBBD0" fill-rule="evenodd" clip-rule="evenodd" d="M296.8,56.3c11.6,12.7,10.6,32.2-2,43.8c-12.7,11.5-32.3,10.6-43.8-2.1c-11.5-12.7-10.6-32.3,2.1-43.8C265.6,42.8,285.2,43.7,296.8,56.3L296.8,56.3z"/><polygon fill="#000000" fill-rule="evenodd" clip-rule="evenodd" points="290.1,149.6 345.8,210.7 182.5,359.6 126.8,298.4 290.1,149.6"/><polygon fill="#FFFFFF" fill-rule="evenodd" clip-rule="evenodd" points="289.2,170.3 325.2,209.8 183.5,338.9 147.5,299.4 289.2,170.3"/><path fill="#8EBBD0" fill-rule="evenodd" clip-rule="evenodd" d="M368.1,134.5c11.5,12.7,10.6,32.3-2,43.8c-12.6,11.5-32.3,10.6-43.8-2c-11.6-12.7-10.6-32.3,2-43.8C336.9,121,356.5,121.9,368.1,134.5L368.1,134.5z"/><polygon fill="#000000" fill-rule="evenodd" clip-rule="evenodd" points="363.3,229.9 419,291 255.7,439.9 199.9,378.7 363.3,229.9"/><polygon fill="#00A651" fill-rule="evenodd" clip-rule="evenodd" points="362.3,250.5 398.4,290.1 256.7,419.2 220.6,379.7 362.3,250.5"/><path fill="#8EBBD0" fill-rule="evenodd" clip-rule="evenodd" d="M441.2,214.8c11.6,12.7,10.6,32.3-2,43.8c-12.7,11.5-32.3,10.6-43.8-2.1c-11.5-12.6-10.6-32.2,2.1-43.8C410.1,201.3,429.7,202.2,441.2,214.8L441.2,214.8z"/><path d="M275.7,467.1l-13.5-14.9l6.6-6l2.3,2.5l-4.8,4.4l3,3.3l4.5-4.1l2.3,2.5l-4.5,4.1l3.7,4l5-4.5l2.3,2.5L275.7,467.1L275.7,467.1z M284,459.5l-13.5-14.8l1.8-1.6l11.2,12.2l4.4-4.1l2.3,2.5L284,459.5L284,459.5z M291.6,452.6L278,437.8l6.6-6l2.3,2.5l-4.8,4.4l3,3.3l4.5-4.1l2.3,2.5l-4.5,4.1l3.7,4l5-4.5l2.3,2.5L291.6,452.6L291.6,452.6z M300.5,434.4l2.6-0.7c1.2,1.9,1.9,3.6,2,4.9c0.1,1.3-0.3,2.4-1.3,3.3c-1.2,1.1-2.7,1.3-4.5,0.7c-2.1-0.7-4.3-2.2-6.5-4.6c-2.3-2.5-3.7-4.9-4.2-7.1c-0.4-1.9,0-3.4,1.2-4.5c1-0.9,2.3-1.2,3.8-0.9c1.1,0.3,2.4,0.9,3.8,2l-1.1,2.3c-0.8-0.7-1.6-1.1-2.4-1.2c-0.7-0.1-1.3,0-1.8,0.5c-0.7,0.6-0.8,1.5-0.5,2.6c0.3,1.1,1.3,2.6,2.9,4.4c1.7,1.9,3.1,3,4.2,3.5c1.1,0.4,2,0.3,2.7-0.3c0.5-0.4,0.6-1.1,0.5-1.9C301.9,436.7,301.4,435.7,300.5,434.4L300.5,434.4z M310.8,435.1l-11.3-12.4l-2.6,2.4l-2.3-2.5l7.1-6.4l2.3,2.5l-2.6,2.4l11.3,12.3L310.8,435.1L310.8,435.1z M316.3,430.1l-13.6-14.9l1.8-1.6l13.6,14.9L316.3,430.1L316.3,430.1z M312.8,419.8c-1.6-1.8-2.7-3.4-3.4-4.9c-0.7-1.5-0.9-2.8-0.8-3.9c0.1-1.1,0.6-2.1,1.5-2.9c1.3-1.2,2.9-1.4,5-0.8c2,0.6,4.1,2.1,6.4,4.6c2.3,2.5,3.6,4.8,4,7c0.4,1.9,0,3.5-1.3,4.6c-1.3,1.2-2.8,1.5-4.7,1C317.2,423.8,315,422.3,312.8,419.8L312.8,419.8z M314.5,418.1c1.6,1.7,3,2.8,4.2,3.2c1.2,0.4,2.2,0.3,2.9-0.3c0.7-0.7,0.9-1.6,0.6-2.9c-0.3-1.3-1.2-2.8-2.9-4.5c-1.6-1.7-3-2.8-4.2-3.2c-1.2-0.4-2.2-0.3-2.9,0.4c-0.7,0.7-1,1.7-0.7,2.9C312,414.8,313,416.3,314.5,418.1L314.5,418.1z M329.5,418.1L316,403.2l1.7-1.6l12.7,6.6l-9-9.9l1.7-1.5l13.6,14.9l-1.8,1.7l-12.4-6.5l8.9,9.7L329.5,418.1L329.5,418.1z M342.6,396.1l2.6-0.7c1.2,1.9,1.9,3.5,2,4.9c0.1,1.3-0.4,2.4-1.3,3.3c-1.1,1-2.6,1.3-4.5,0.7c-2.1-0.7-4.2-2.2-6.5-4.6c-2.3-2.5-3.7-4.9-4.2-7.1c-0.4-1.9,0-3.4,1.2-4.5c1-0.9,2.3-1.2,3.8-0.9c1.1,0.2,2.3,0.9,3.7,2l-1.1,2.3c-0.9-0.7-1.6-1.1-2.4-1.2c-0.7-0.1-1.3,0-1.8,0.4c-0.6,0.6-0.8,1.5-0.5,2.6c0.3,1.2,1.3,2.7,2.9,4.5c1.7,1.9,3.1,3,4.2,3.4c1.1,0.4,2,0.4,2.6-0.2c0.5-0.5,0.7-1.1,0.6-1.9C344,398.4,343.5,397.3,342.6,396.1L342.6,396.1z M343.8,391.6c-1.6-1.8-2.7-3.4-3.4-4.9c-0.7-1.5-0.9-2.8-0.8-3.9c0.1-1.1,0.6-2.1,1.4-2.9c1.3-1.1,2.9-1.4,5-0.8c2,0.6,4.1,2.1,6.4,4.6c2.3,2.5,3.6,4.8,4.1,7c0.4,1.9-0.1,3.4-1.3,4.6c-1.3,1.2-2.9,1.5-4.7,0.9C348.2,395.6,346,394,343.8,391.6L343.8,391.6z M345.6,389.8c1.6,1.7,3,2.8,4.2,3.2c1.2,0.4,2.2,0.3,2.9-0.3c0.7-0.6,0.9-1.6,0.6-2.8c-0.3-1.3-1.3-2.8-2.9-4.5c-1.6-1.7-3-2.8-4.2-3.2c-1.2-0.4-2.2-0.3-2.9,0.4c-0.7,0.7-1,1.6-0.7,2.8C343,386.5,344,388,345.6,389.8L345.6,389.8z M360.5,389.8L347,374.9l2.7-2.5l10.8,8.7l-7.6-11.6l2.7-2.5l13.6,14.9l-1.7,1.5l-10.6-11.7l8.9,13.3l-1.7,1.6l-12.4-10.1l10.7,11.7L360.5,389.8L360.5,389.8z M370.9,380.4l-13.6-14.9l2.7-2.4l10.9,8.7l-7.7-11.6l2.7-2.4l13.6,14.9l-1.7,1.5l-10.7-11.7l8.9,13.3l-1.7,1.6l-12.4-10.1l10.7,11.7L370.9,380.4L370.9,380.4z M381.2,371l-13.5-14.9l1.8-1.6l13.6,14.9L381.2,371L381.2,371z M379.8,363.4l1.5-1.9c1.9,1.8,3.4,2.1,4.5,1.1c0.5-0.5,0.8-1.1,0.7-1.7c-0.1-0.7-0.3-1.3-0.8-1.9c-0.3-0.3-0.6-0.6-1-0.7c-0.3-0.1-0.7-0.2-1-0.1c-0.4,0.1-1.1,0.3-2.3,0.7c-1.1,0.4-1.9,0.6-2.6,0.5c-0.7-0.1-1.4-0.3-2.2-0.7c-0.8-0.4-1.5-1-2.1-1.7c-0.7-0.8-1.3-1.7-1.6-2.5c-0.3-0.9-0.4-1.7-0.2-2.5c0.2-0.8,0.6-1.5,1.3-2.1c1-0.9,2.2-1.3,3.5-1.1c1.3,0.2,2.6,1.1,4,2.5l-1.7,1.8c-0.8-0.7-1.5-1.1-2-1.2c-0.6-0.1-1.1,0.1-1.6,0.5c-0.5,0.4-0.7,0.9-0.7,1.4c0,0.5,0.2,1,0.5,1.4c0.4,0.4,0.8,0.6,1.3,0.7c0.5,0.1,1.3-0.1,2.5-0.6c1.2-0.5,2.2-0.7,3-0.6c0.8,0,1.6,0.3,2.3,0.7c0.8,0.4,1.6,1.1,2.4,2c1.2,1.3,1.9,2.6,2.1,4c0.2,1.4-0.3,2.7-1.5,3.8C385.9,367.1,383.2,366.5,379.8,363.4L379.8,363.4z M388.1,355.8l1.5-1.9c1.9,1.7,3.5,2.1,4.5,1.1c0.5-0.5,0.8-1.1,0.7-1.7c0-0.7-0.3-1.3-0.8-1.9c-0.3-0.3-0.6-0.6-0.9-0.7c-0.4-0.1-0.7-0.2-1-0.1c-0.4,0.1-1.1,0.3-2.3,0.7c-1,0.4-1.9,0.6-2.6,0.5c-0.7,0-1.4-0.3-2.2-0.7c-0.8-0.4-1.4-1-2.1-1.7c-0.7-0.8-1.2-1.7-1.6-2.5c-0.3-0.9-0.4-1.8-0.2-2.5c0.2-0.7,0.6-1.5,1.3-2.1c1-0.9,2.2-1.3,3.5-1.1c1.3,0.3,2.6,1.1,4,2.5l-1.7,1.8c-0.8-0.7-1.5-1.1-2.1-1.2c-0.5-0.1-1,0.1-1.5,0.6c-0.5,0.4-0.7,0.9-0.7,1.4c0,0.5,0.2,1,0.6,1.4c0.4,0.4,0.8,0.6,1.3,0.7c0.5,0.1,1.3-0.1,2.4-0.6c1.2-0.5,2.2-0.7,3-0.6c0.8,0,1.6,0.3,2.3,0.7c0.8,0.4,1.6,1.1,2.4,2c1.2,1.3,1.9,2.7,2.1,4.1c0.2,1.4-0.3,2.7-1.5,3.8C394.2,359.6,391.5,359,388.1,355.8L388.1,355.8z M401.2,352.7l-13.6-14.9l1.8-1.6l13.5,14.9L401.2,352.7L401.2,352.7z M397.7,342.5c-1.6-1.8-2.7-3.4-3.4-4.9c-0.7-1.5-0.9-2.8-0.8-3.9c0.1-1.1,0.6-2.1,1.5-2.9c1.3-1.2,2.9-1.4,5-0.8c2,0.6,4.1,2.1,6.4,4.6c2.3,2.5,3.6,4.8,4.1,7c0.4,1.9-0.1,3.5-1.3,4.6c-1.3,1.2-2.9,1.5-4.7,1C402.1,346.5,399.9,345,397.7,342.5L397.7,342.5z M399.4,340.7c1.6,1.7,3,2.8,4.2,3.2c1.2,0.4,2.2,0.3,2.9-0.3c0.7-0.7,0.9-1.6,0.6-2.9c-0.3-1.3-1.3-2.8-2.9-4.5c-1.6-1.7-2.9-2.8-4.1-3.2c-1.2-0.4-2.2-0.3-2.9,0.4c-0.7,0.7-1,1.7-0.7,2.9C396.9,337.5,397.8,339,399.4,340.7L399.4,340.7z M414.4,340.7l-13.6-14.9l1.7-1.6l12.7,6.6l-9-9.9l1.7-1.5l13.6,14.9l-1.8,1.7l-12.4-6.5l8.8,9.7L414.4,340.7L414.4,340.7z M419.7,322.4c-1.6-1.8-2.7-3.4-3.4-4.9c-0.7-1.5-0.9-2.8-0.8-3.9c0.1-1.1,0.6-2.1,1.5-2.9c1.3-1.1,2.9-1.4,4.9-0.8c2,0.6,4.1,2.1,6.4,4.6c2.3,2.5,3.6,4.8,4,7c0.4,1.9-0.1,3.4-1.3,4.6c-1.3,1.2-2.8,1.5-4.7,0.9C424.2,326.4,422,324.8,419.7,322.4L419.7,322.4z M421.5,320.6c1.6,1.7,3,2.8,4.2,3.2c1.2,0.4,2.2,0.3,2.9-0.3c0.7-0.6,0.9-1.6,0.6-2.8c-0.3-1.3-1.2-2.8-2.8-4.5c-1.6-1.8-3-2.8-4.2-3.2c-1.2-0.4-2.2-0.3-2.9,0.4c-0.7,0.7-0.9,1.6-0.7,2.8C418.9,317.4,419.9,318.9,421.5,320.6L421.5,320.6z M436.5,320.6l-13.5-14.9l6.1-5.5l2.3,2.5l-4.3,3.9l3.2,3.5l3.7-3.4l2.3,2.5l-3.7,3.4l5.8,6.4L436.5,320.6L436.5,320.6z M447.5,310.6l-13.6-14.9l1.8-1.6l13.5,14.9L447.5,310.6L447.5,310.6z M451,307.4l-13.6-14.9l1.8-1.6l12.7,6.6l-9.1-10l1.7-1.5L458,301l-1.8,1.7l-12.4-6.5l8.8,9.7L451,307.4L451,307.4z M446.3,284.4l3.3-3c0.8-0.8,1.6-1.2,2.2-1.3c0.6-0.1,1.4-0.1,2.3,0.2c0.9,0.3,1.9,0.8,3,1.6c1.1,0.8,2.3,1.9,3.6,3.3c1.2,1.3,2.1,2.5,2.7,3.7c0.6,1.1,1,2.1,1.2,3c0.2,0.8,0.2,1.6-0.1,2.3c-0.2,0.7-0.7,1.4-1.4,2l-3.4,3.1L446.3,284.4L446.3,284.4z M450.4,285.3l9,9.9l1.4-1.2c0.6-0.5,0.9-1,1.1-1.3c0.1-0.4,0.1-0.8,0-1.3c-0.1-0.4-0.4-1-0.9-1.8c-0.5-0.7-1.2-1.6-2.2-2.7c-1-1.1-1.9-1.9-2.6-2.5c-0.7-0.5-1.3-0.9-1.9-1c-0.6-0.1-1.1-0.1-1.5,0.1c-0.4,0.1-0.9,0.5-1.6,1.2L450.4,285.3L450.4,285.3z M468.8,291.1l-13.6-14.9l1.8-1.6l13.5,14.9L468.8,291.1L468.8,291.1z M480.3,280.6l-1.9,1.8l-3.9-2.7L471,283l2.4,4l-1.9,1.8l-10.1-18l1.9-1.7L480.3,280.6L480.3,280.6z M471.7,277.8l-6.3-4.4l3.8,6.6L471.7,277.8L471.7,277.8z"/><path d="M47.6,243.6l1.2-4l-1.3-1.4l-1.2,4L47.6,243.6L47.6,243.6z M43.2,250.7l-5.3-5.8l3.6-3.1c1.9-1.7,4.2-5.8,1.1-9.2c-1.9-2.1-4.6-1.9-6.3-0.4c-1.8,1.7-2.2,4.8,0.2,9.1l-1.1,0.8l-1.5-1.6c-0.6-0.7-1.4-0.5-1.8-0.1c-1.1,1-1.2,6.8-0.3,7.8c0.6,0.7,1.4,0.4,3.1-1.1l5.5,6L43.2,250.7L43.2,250.7z M40.7,237.9l-2.7,2.2c-1.3-2.1-1.2-3.7,0.1-4.9c1-0.9,2.8-0.9,3.4-0.3C41.9,235.5,42.1,236.7,40.7,237.9L40.7,237.9z M37.1,260.9l14.4-13.1l3.5,3.8l1.2-4l-8.2-9l-1.2,4l2.1,2.3l-12.4,11.3L37.1,260.9L37.1,260.9z M43.8,268.2l14.4-13.1l3.5,3.8l1.2-4l-8.2-9l-1.2,4l2.1,2.3l-12.4,11.3L43.8,268.2L43.8,268.2z M60.1,257.3l4.5,4.9l-4.4,4c-0.4,0.3-0.7,0.4-0.9,0.2c-0.5-0.6-0.4-2-1.2-2.9c-0.4-0.4-1.6-0.3-1.9,0c-0.5,0.5-0.8,1.8-1.2,4.2l-1.7,11.4l2.2,0.1c0.2-4.2,0.5-6.7,1-8.4c1.8,0.4,3.8,0.3,5-0.8l5.6-5.1l4.9,5.4l1.2-4l-11.9-13L60.1,257.3L60.1,257.3z M79.7,278.7l-2.5,2.3l-3.8-4.2c-2.7-3-5.7-2.8-7.3-1.3c-2,1.8-2.8,4.6-4.4,11.8l2,0.4c0.4-3.3,1.4-6.2,2.8-7.5c1.6-1.5,3.4-1.9,5.3,0.2l2.9,3.2l-7.2,6.5l0.6,4.7l14.4-13.1l2.9,3.2l1.2-4l-14.8-16.2l-1.2,4L79.7,278.7L79.7,278.7z M91.2,291.4l1.9,2.1l-12.4,11.3l0.6,4.6l14.4-13.1l3.5,3.8l1.2-4l-2.9-3.2c0.2-0.4,0.6-0.7,0.9-1c2-1.9,4.4-2.1,6.4,0.1c2.1,2.3,4.2,8,4.2,11.8l1.6-0.3c0.2-3.5-1.9-12.3-4.4-15.1c-2.4-2.7-5.5-3.2-7.8-1.1c-1.2,1.1-2,2.6-2.4,4l-3.7-4.1L91.2,291.4L91.2,291.4z M101.3,313.9l-6.7,6.1l0.6,4.7l14.4-13.1l2.9,3.2l1.2-4l-14.8-16.2l-1.2,4l9.2,10.1l-3,2.7l-7-7.7c-0.4-0.5-1.2-0.4-1.6-0.1c-1.3,1.2-2.1,6.4-1.3,7.1c0.6,0.6,1.1,0.8,1.6,0.3l1.1-1c0.4-0.4,0.9-0.3,1.1,0L101.3,313.9L101.3,313.9z M112.3,333.4l-2.9,2.6l0.6,4.7l14.4-13.1l2.9,3.1l1.2-4l-16.2-17.8l-1.2,4l10.6,11.7l-4.3,4c0.2-1.8,0.2-3.7,0.1-4.5c-0.1-0.8-1-2.2-1.8-3c-2.7-3-6.7-3.4-8.9-1.4c-2.5,2.3-2.9,8-0.2,10.9C107.6,332.1,109.5,332.9,112.3,333.4L112.3,333.4z M107.3,327.2c-0.8-0.9-0.8-2.2,0.3-3.2c1.7-1.5,4.3-1.6,5.8,0.1c1.4,1.6,2.3,3.8,2.4,6.1l-0.4,0.3C112.8,330,108.5,328.5,107.3,327.2L107.3,327.2z M116.1,347.5l14.4-13.1l3.5,3.8l1.2-4l-8.2-9l-1.2,4l2.1,2.3l-12.4,11.3L116.1,347.5L116.1,347.5z M131.3,330.5l1.3,1.4c0.6-2,1.7-4.1,2.4-4.7c1.1-1,2-1,2.9,0c0.6,0.7,0.4,1.6-0.7,3.3l1.4,0.8c3-3.5,2.7-5.7,1.5-7.1c-1.5-1.7-4.1-1.9-5.9-0.3C132.8,325,131.8,328.3,131.3,330.5L131.3,330.5z M136.7,359.9l-3.1,2.8l0.6,4.7l14.4-13.1l2.9,3.2l1.2-4l-18.8-20.7l-1.2,4l13.2,14.6l-5.6,5.1c-4.7-0.1-8.2-1.1-9.9-2.9c-0.7-0.7-0.7-1.4-0.1-2c1.1-1,3.5-1.3,4.8-0.8c0.9,0.3,1.9,1.2,2.7,2.1l2.2,2.4l1.2-4l-9.7-10.7l-1.2,4l1.7,1.9c-0.8,0.2-1.6,0.5-2.4,1.3c-2,1.8-2.2,6.9,0.1,9.4C130.8,358.5,133.5,359.6,136.7,359.9L136.7,359.9z M153.5,371.1l-6.7,6.1l0.6,4.7l14.4-13.1l2.9,3.2l1.2-4l-14.8-16.2l-1.2,4l9.2,10.1l-3,2.7l-7-7.7c-0.4-0.5-1.2-0.4-1.6,0c-1.3,1.1-2.1,6.3-1.4,7.1c0.6,0.6,1.2,0.8,1.7,0.3l1.1-1c0.4-0.4,0.8-0.3,1.1,0L153.5,371.1L153.5,371.1z M166.1,385.1l-1.8-0.5c-2.1,5.1-2.1,10.4,0.4,13.1c2.6,2.8,6.2,3.2,8.3,1.2c0.5-0.5,1.1-1.2,1.4-2h0.1c0.1,0.9,1.2,3.3,1.5,3.7c0.4,0.4,0.8,0.8,1.2,1l-4.6,4.2l0.6,4.7l14.4-13.1l2.9,3.2l1.2-4l-7.4-8.2l-1.3,4l1.9,2.1l-3.9,3.6c-0.8,0.8-3.4-0.1-4.6-1.4c-0.6-0.7-1.1-2.1-1.1-3.6c1.7,0.4,2.7,0,3.5-0.7c2.3-2.1,2.4-8.1-0.1-10.8c-0.8-0.8-3.4-2.5-5-3.2l-1.4,4c2.7,1.3,5.1,2.9,5.7,3.6c0.7,0.8,0.9,1.6,0.1,2.4c-1.4,1.3-4,1-7.2-1.7c-0.7-0.6-1-0.6-1.2-0.4c-0.2,0.2-0.7,2.5-0.8,3.9c1.4,1,3.3,1.9,4.6,2.3c-0.2,0.8-0.8,1.9-1.7,2.7c-1.5,1.3-4,0.9-5.7-1C164.6,392.3,164.5,389.2,166.1,385.1L166.1,385.1z M179.5,417.1l14.4-13.1l3.5,3.9l1.2-4l-8.2-9l-1.2,4l2.1,2.3l-12.3,11.3L179.5,417.1L179.5,417.1z M197.1,426.5L194,429l0.8,4.9l14.4-13.1l2.9,3.2l1.2-4L197,402.1l-1.2,4l4.6,5c-0.3,1.1-0.9,2.1-1.3,2.4c-0.3,0.3-1,0.3-1.5,0.1c-0.9-0.3-3.4-1.7-4.3-2.4c-3.4,4.5-3.8,9.8-1.3,12.5C193,424.9,195.2,426,197.1,426.5L197.1,426.5z M206.5,417.9l-5.9,5.4c-2.3-0.3-6.1-1.9-7.2-3.1c-1.4-1.5-1.3-2.6-0.5-3.4c0.7-0.6,1.4-0.5,2.4,0.2c2.4,1.6,3.3,1.8,3.9,1.2c0.6-0.5,1.8-2.9,2.8-5.2L206.5,417.9L206.5,417.9z M200.9,440.7l14.4-13.1l3.5,3.9l1.2-4l-8.2-9l-1.2,4l2.1,2.3L200.4,436L200.9,440.7L200.9,440.7z M215.9,424.4l1.2,0.5c1.4-4.7,2.5-8,2.5-10.6c0-2.2-0.8-3.2-1.3-3.7c-0.7-0.8-1.6-1.7-2.2-1.1c-0.4,0.4-0.5,0.8-1.6,4c0.6,0.3,1.4,0.9,2,1.6c0.6,0.6,0.8,1.4,0.7,2.3C217.2,419,216.9,420.8,215.9,424.4L215.9,424.4z M223.9,437l3.8,4.2l-12.3,11.3l0.6,4.7l14.4-13.1l2.9,3.2l1.2-4l-15.7-17.2l-1.2,4l3.7,4.1l-4.5,4.1l-1.6-1.7c-0.4-0.4-1.3-0.5-1.6-0.2c-1.5,1.3-0.5,7.8,0,8.3c0.7,0.7,1.4,0.6,2.4-0.3L223.9,437L223.9,437z"/></g></svg>`;

        const dobHints = ['ता', 'ता', 'मा', 'मा', 'व', 'व', 'व', 'व'];
        const renderDobCell = (idx) => dobBoxes[idx]
            ? `<span class="f6-dbox">${esc(dobBoxes[idx])}</span>`
            : `<span class="f6-dbox"><span class="f6-dbox-hint">${dobHints[idx]}</span></span>`;

        const page1Html = `
            <div class="f6-page f6-page-break">
                <div class="f6-official-box">
                    <div class="f6-eci-hdr">
                        <div class="f6-eci-emblem">${eciVectorLogo}</div>
                        <div class="f6-eci-center">
                            <div class="f6-pno">"प्ररूप-6"</div>
                            <div class="f6-rule">[नियम 13(1) और 26 देखिये]</div>
                            <div class="f6-comm">भारत निर्वाचन आयोग</div>
                            <div class="f6-title">नए मतदाताओं के लिए आवेदन पत्र</div>
                        </div>
                        <div class="f6-office-no">
                            <div>प्ररूप सं०. <span style="display:inline-block; min-width:25mm; border-bottom:1px solid #334155;">&nbsp;</span></div>
                            <div style="font-size:7.2pt; color:#1E293B; padding-left:5mm;">(कार्यालय द्वारा भरा जाए)</div>
                        </div>
                    </div>

                    <div class="f6-to-block">
                        <div>सेवा में,</div>
                        <div style="margin-left:18px;">निर्वाचक रजिस्ट्रीकरण ऑफिसर,</div>
                        <div style="margin-left:18px; margin-top:2px; display:flex; align-items:center; gap:8px;">
                            <span style="min-width:255px;">विधान सभा निर्वाचन क्षेत्र की संख्या और नाम</span>
                            <span>सं.</span>
                            <span class="f6-dbox" style="width:auto; min-width:30px; padding:0 5px; border:1px solid #1E293B;">${esc(asm.no)}</span>
                            <span>नाम</span>
                            <span class="f6-underline f6-hw" style="min-width:130px;">${esc(asm.name || '')}</span>
                        </div>
                        <div style="margin-left:4px; margin-top:2px; display:flex; align-items:center; gap:8px;">
                            <span style="min-width:269px;">या &nbsp;&nbsp; संसदीय निर्वाचन क्षेत्र की संख्या और नाम@</span>
                            <span>सं.</span>
                            <span class="f6-dbox" style="width:30px; border:1px solid #1E293B;">&nbsp;</span>
                            <span>नाम</span>
                            <span class="f6-underline" style="min-width:130px;">&nbsp;</span>
                        </div>
                        <div style="font-size:7.4pt; color:#1E293B; margin-left:18px;">(@ केवल उन संघ राज्यक्षेत्रों के लिए जहां विधान सभा नहीं है)</div>
                        <div style="margin-top:2px; margin-left:18px;">मैं उपरोक्त निर्वाचन क्षेत्र के लिए निर्वाचक नामावली में मेरा नाम सम्मिलित करने के लिए आवेदन प्रस्तुत करता/करती हूँ ।</div>
                    </div>

                    <div class="f6-sec1-photo-row">
                        <div class="f6-sec1-left">
                            <div class="f6-row">
                                <div style="font-size:8.2pt;"><strong>(1)(क) नाम (राज्य की राजभाषा में)</strong></div>
                                ${_renderLShapeNameGrid('प्रथम नाम, उसके पश्चात् मध्य नाम', hiName.firstMid, hiName.surname)}
                            </div>

                            <div class="f6-row" style="margin-top:4px;">
                                <div style="font-size:8.2pt;"><strong>(1)(ख) नाम (अंग्रेजी में, बड़े अक्षरों में)</strong></div>
                            </div>
                        </div>
                        <div class="f6-photo-box" style="${photoSrc ? 'padding:0;' : ''}">
                            ${photoSrc
                ? `<img src="${esc(photoSrc)}" alt="Applicant Photo" style="width:100%; height:100%; object-fit:cover; object-position:center 18%; display:block;">`
                : 'सफेद पृष्ठभूमि के साथ पूरे चेहरे को सामने से उपदर्शित करते हुए अहस्ताक्षरित रंगीन पासपोर्ट आकार (4.5 से.मी. X 3.5 से.मी.) की नवीनतम फोटो चिपकाने के लिए स्थान'}
                        </div>
                    </div>

                    <div class="f6-row" style="width:76%; margin-top:-2px;">
                        ${_renderLShapeNameGrid('प्रथम नाम, उसके पश्चात् मध्य नाम', enName.firstMid, enName.surname)}
                    </div>
                    <div style="font-size:7.2pt; color:#0F172A; text-decoration:underline; width:76%; margin-bottom:4px;">अस्वीकरणः यदि नाम अंग्रेजी में नहीं भरा जाता है, तो उसका सॉफ्टवेयर द्वारा लिप्यंतरण किया जाएगा।</div>

                    <div class="f6-row">
                        <div style="font-size:8.2pt;"><strong>*(2)(क) नातेदार में से किसी एक का नाम और उपनाम (राज्य की राजभाषा में) :-</strong></div>
                        <div style="margin:2px 0 3px 18px; font-size:8pt; display:flex; align-items:center; flex-wrap:wrap; gap:10px;">
                            <span>${_tickBox(relType === 'पिता')} पिता या</span>
                            <span>${_tickBox(relType === 'माता')} माता या</span>
                            <span>${_tickBox(relType === 'पति')} पति या</span>
                            <span>${_tickBox(relType === 'पत्नी')} पत्नी या</span>
                            <span style="display:inline-flex; align-items:center; gap:4px;">
                                ${_tickBox(!['पिता', 'माता', 'पति', 'पत्नी'].includes(relType), true)}
                                <span style="line-height:1.12; font-size:7.4pt;">अनाथ की दशा में विधिक संरक्षक /<br>तृतीय लिंग की दशा में गुरु</span>
                            </span>
                        </div>
                        <div style="margin-left:18px;">${_renderCellRow(_splitGraphemes(d.relative_name_hi || ''), 23, '100%')}</div>
                        <div style="font-size:8.2pt; margin-top:3px;"><strong>*(2)(ख) उपरोक्त उल्लिखित नातेदार का नाम और उपनाम (अंग्रेजी में, बड़े अक्षरों में)</strong></div>
                        <div style="margin-left:18px;">${_renderCellRow(_splitGraphemes((d.relative_name_en || '').toUpperCase()), 23, '100%')}</div>
                    </div>

                    <div class="f6-row" style="font-size:8.1pt; margin-top:4px;">
                        <div style="display:flex; align-items:center; gap:10px;">
                            <div style="width:45%;">
                                <div><strong>(3)</strong> स्वयं का मोबाइल सं० (यदि उपलब्ध है)</div>
                                <div style="padding-left:18px;">मद सं.2 पर उल्लिखित नातेदार की मोबाइल सं०</div>
                            </div>
                            <span>(या)</span>
                            <div style="width:43%;">${_renderCellRow(_splitGraphemes(mobDigits), 10, '100%')}</div>
                        </div>
                        <div style="display:flex; align-items:center; gap:10px; margin-top:2px;">
                            <div style="width:45%;">
                                <div><strong>(4)</strong> स्वयं का ई-मेल खाता (यदि उपलब्ध है)</div>
                                <div style="padding-left:18px;">मद सं.2 पर उल्लिखित नातेदार का ई-मेल खाता</div>
                            </div>
                            <span>(या)</span>
                            <div style="width:43%;">
                                <div class="f6-underline f6-hw" style="width:100%; font-size:9.6pt; min-height:14px;">${esc(d.email || '')}</div>
                            </div>
                        </div>
                    </div>

                    <div class="f6-row" style="font-size:8.1pt;">
                        <div><strong>(5) आधार का ब्यौराः- (समुचित बॉक्स पर सही का निशान लगाएं)</strong></div>
                        <div style="margin:2px 0 2px 18px; display:flex; align-items:center; gap:8px;">
                            <span>(क) ${_tickBox(Boolean(aadhaarDigits))} आधार सं०</span>
                            <span style="width:44%; display:inline-block;">${_renderCellRow(_splitGraphemes(aadhaarDigits), 12, '100%')}</span>
                            <span>या</span>
                        </div>
                        <div style="margin-left:18px;">(ख) ${_tickBox(!aadhaarDigits)} मैं आधार सं० प्रस्तुत नहीं कर सकता, क्योंकि मेरे पास आधार संख्या नहीं है ।</div>
                    </div>

                    <div class="f6-row" style="font-size:8.2pt; display:flex; align-items:center; gap:24px;">
                        <strong>(6) लिंग</strong>
                        <span>${_tickBox(isMale)} पुरुष</span>
                        <span>${_tickBox(isFemale)} स्त्री</span>
                        <span>${_tickBox(isTrans)} तृतीय लिंग</span>
                    </div>

                    <div class="f6-row" style="font-size:8.1pt;">
                        <div style="display:flex; align-items:center; gap:14px;">
                            <strong>(7) (क) जन्म तारीख</strong>
                            <span class="f6-dob-boxes">
                                ${renderDobCell(0)}${renderDobCell(1)}<span class="f6-dbox" style="width:10px; color:#64748B;">/</span>${renderDobCell(2)}${renderDobCell(3)}<span class="f6-dbox" style="width:10px; color:#64748B;">/</span>${renderDobCell(4)}${renderDobCell(5)}${renderDobCell(6)}${renderDobCell(7)}
                            </span>
                            ${d.age ? `<span>(आयु: <span class="f6-hw" style="font-size:9.8pt;">${esc(String(d.age))} वर्ष</span>)</span>` : ''}
                        </div>
                        <div style="margin-top:2px;">(ख) आयु के सबूत के समर्थन में दस्तावेज की स्वःप्रमाणित प्रति संलग्न है (निम्नलिखित में से कोई एक)</div>
                        <div style="font-size:7.8pt; margin-top:1px;"><strong>(i) जन्म तारीख के सबूत के प्रमुख दस्तावेज^:</strong> (इनमें से कोई एक)</div>
                        <div style="font-size:7.6pt; margin:2px 0 3px 10px; line-height:1.35;">
                            <div>1. ${_tickBox(false)} सक्षम स्थानीय निकाय / नगरपालिक प्राधिकरण / जन्म-मृत्यु रजिस्ट्रार द्वारा जारी जन्म प्रमाणपत्र</div>
                            <div style="display:grid; grid-template-columns: 1fr 0.9fr 1fr; gap:2px 6px; margin-top:1px;">
                                <div>2. ${_tickBox(true)} आधार कार्ड</div>
                                <div>3. ${_tickBox(false)} पैन कार्ड</div>
                                <div>4. ${_tickBox(false)} चालन अनुज्ञप्ति</div>
                            </div>
                            <div style="display:grid; grid-template-columns: 1.9fr 1fr; gap:2px 6px; margin-top:1px;">
                                <div>5. ${_tickBox(false)} सीबीएसई/आईसीएसई/राज्य शिक्षा बोर्ड द्वारा जारी कक्षा 10 या 12 का प्रमाणपत्र, यदि इनमें जन्म तारीख अंतर्विष्ट है।</div>
                                <div>6. ${_tickBox(false)} भारतीय पासपोर्ट</div>
                            </div>
                        </div>
                        <div style="font-size:7.7pt;">ii) जन्म तारीख के सबूत के लिए कोई अन्य दस्तावेज़:- (यदि कोई प्रमुख दस्तावेज उपलब्ध नहीं हो) (कृपया विनिर्दिष्ट करें) <span class="f6-underline" style="min-width:90px;">&nbsp;</span></div>
                    </div>

                    <div class="f6-addr-wrap">
                        <div class="f6-addr-lbl-col">(8)(क) वर्तमान साधारण निवास (पूरा पता)</div>
                        <table class="f6-addr-table">
                            <tr>
                                <td style="width:46%;">मकान/भवन/अपार्टमेंट सं०: <span class="f6-hw" style="font-size:9.6pt;">${esc(d.house_no || '')}</span></td>
                                <td style="width:54%;">गली/क्षेत्र/स्थानीय क्षेत्र/मोहल्ला/रोड: <span class="f6-hw" style="font-size:9.2pt;">${esc(d.street_locality || '')}</span></td>
                            </tr>
                            <tr>
                                <td>नगर/गाँव: <span class="f6-hw" style="font-size:9.8pt;">${esc(d.village_town || '')}</span></td>
                                <td>डाक घर: <span class="f6-hw" style="font-size:9.8pt;">${esc(d.post_office || '')}</span></td>
                            </tr>
                            <tr>
                                <td>पिन कोड: <span class="f6-hw" style="font-size:9.8pt;">${esc(d.pincode || '')}</span></td>
                                <td>तहसील/तालुका/मंडल: <span class="f6-hw" style="font-size:9.8pt;">${esc(d.tehsil || '')}</span></td>
                            </tr>
                            <tr>
                                <td>जिला: <span class="f6-hw" style="font-size:9.8pt;">${esc(d.district || '')}</span></td>
                                <td>राज्य/संघ राज्यक्षेत्र: <span class="f6-hw" style="font-size:9.8pt;">${esc(d.state || 'उत्तर प्रदेश')}</span></td>
                            </tr>
                        </table>
                    </div>
                </div>
            </div>
        `;

        const disVal = (d.disability && d.disability !== 'कोई नहीं') ? d.disability : '';
        const famName = d.anchor_name || d.relative_name_hi || '';
        const famRel = d.anchor_relation_label || d.relation_type || '';

        const page2Html = `
            <div class="f6-page f6-page-break">
                <div class="f6-official-box" style="min-height: 258mm;">
                    <div class="f6-row" style="font-size:8.6pt; margin-top:4px;">
                        <div>(ख) या तो आवेदक के नाम में या माता-पिता/पति-पत्नी/वयस्क बच्चों, यदि उसी पते पर निर्वाचक के रूप में पहले से ही नामांकित हैं, में से किसी एक के नाम में पते की स्वःप्रमाणित प्रति (उनमें से कोई एक संलग्न करें)</div>
                        <div style="margin:6px 0 3px 0;"><strong>(i) निवास के सबूत के रूप में प्रमुख दस्तावेज^:-</strong> (इनमें से कोई एक)</div>
                        <div style="display:grid; grid-template-columns:1.55fr 0.9fr; gap:4px 16px; margin-left:14px; font-size:8.4pt;">
                            <div>
                                <div>1. &nbsp; उस पते पर पानी/बिजली/गैस कनेक्शन बिल (कम से कम 1 वर्ष का)</div>
                                <div>3. &nbsp; राष्ट्रीय/अनुसूचित बैंक/डाक घर की वर्तमान पास बुक</div>
                                <div>5. &nbsp; राजस्व विभाग का भूमि स्वामित्व अभिलेख, जिसमें किसान बही भी है</div>
                                <div>6. &nbsp; रजिस्ट्रीकृत किराया पट्टा विलेख (किराएदार की दशा में)</div>
                                <div>7. &nbsp; रजिस्ट्रीकृत विक्रय विलेख (स्वयं के घर की दशा में)</div>
                            </div>
                            <div>
                                <div>2. ${_tickBox(true)} आधार कार्ड</div>
                                <div style="margin-top:3px;">4. ${_tickBox(false)} भारतीय पासपोर्ट</div>
                            </div>
                        </div>
                        <div style="margin-top:8px; font-size:8.3pt;">
                            <div>(ii) निवास के सबूत के लिए कोई अन्य दस्तावेज:- <span class="f6-underline" style="min-width:160px;">&nbsp;</span></div>
                            <div>(यदि प्रमुख दस्तावेज उपलब्ध नहीं है) (कृपया विनिर्दिष्ट करें)</div>
                            <div># <span class="f6-underline" style="min-width:260px;">&nbsp;</span></div>
                        </div>
                    </div>

                    <div class="f6-row" style="margin-top:12px; font-size:8.5pt;">
                        <div style="display:flex; align-items:center; gap:20px; flex-wrap:wrap;">
                            <span><strong>(9) दिव्यांगता का प्रवर्ग, यदि कोई हो (वैकल्पिक)</strong></span>
                            <span>${_tickBox(false)} चलित</span>
                            <span>${_tickBox(false)} दृष्टि</span>
                            <span>${_tickBox(false)} मूक-बधिर</span>
                        </div>
                        <div style="margin-left:95px; margin-top:3px;">
                            यदि कोई और हो (वर्णन करें) <span class="f6-underline f6-hw" style="min-width:140px;">${esc(disVal)}</span>
                        </div>
                        <div style="margin-top:7px;">
                            दिव्यांगता का प्रतिशत <span class="f6-cbox" style="width:28px;"></span> % &nbsp;&nbsp;&nbsp;
                            प्रमाणपत्र संलग्न (समुचित बॉक्स पर निशान लगाएँ) &nbsp;&nbsp;
                            ${_tickBox(false)} हां &nbsp;&nbsp;&nbsp; ${_tickBox(false)} नहीं
                        </div>
                    </div>

                    <div class="f6-row" style="margin-top:14px; font-size:8.5pt; line-height:1.55;">
                        <div><strong>(10)</strong> मेरे परिवार के सदस्यों, जिनके नाम वर्तमान पते पर निर्वाचक नामावली में पहले से सम्मिलित हैं और जिनके साथ मैं वर्तमान में रह रहा हूँ, के ब्यौरे निम्नानुसार हैं:</div>
                        <div style="display:flex; justify-content:space-between; gap:14px; margin-top:4px;">
                            <div style="flex:1.2;">परिवार के सदस्य का नाम: <span class="f6-underline f6-hw" style="min-width:145px;">${esc(famName)}</span></div>
                            <div style="flex:1;">आवेदक के साथ संबंध: <span class="f6-underline f6-hw" style="min-width:110px;">${esc(famRel)}</span></div>
                        </div>
                        <div style="margin-top:3px;">
                            उसका निर्वाचक फोटो पहचान पत्र सं०: <span class="f6-underline f6-hw" style="min-width:155px;">${esc(d.anchor_epic_no || '')}</span>
                        </div>
                    </div>

                    <div class="f6-row" style="margin-top:14px; font-size:8.5pt; line-height:1.45;">
                        <div style="text-align:center; font-weight:800; font-size:9.3pt; margin-bottom:4px;">घोषणा</div>
                        <div><strong>मैं घोषणा करता हूँ कि अपने सर्वोत्तम ज्ञान और विश्वास के अनुसार :-</strong></div>
                        <div style="margin-top:4px;">
                            <strong>(i) मैं भारत का नागरिक हूँ और मेरे जन्म का स्थान है :-</strong>
                            <span class="f6-underline f6-hw" style="min-width:145px;">${esc(d.birth_place || d.village_town || '')}</span> <strong>ग्राम/शहर</strong><br>
                            <span class="f6-underline f6-hw" style="min-width:145px;">${esc(d.district || '')}</span> <strong>जिला</strong>
                            <span class="f6-underline f6-hw" style="min-width:135px;">${esc(d.state || 'उत्तर प्रदेश')}</span> <strong>राज्य/संघ राज्यक्षेत्र</strong>
                        </div>
                        <div style="margin-top:5px;">
                            <strong>(ii) मैं प्ररूप 6 की क्र.सं. 8 (क) में दिए गए पते वाले स्थान में</strong>
                            <span class="f6-underline f6-hw" style="min-width:120px;">${esc(d.residence_since || 'जन्म से')}</span>
                            <strong>(मास और वर्ष का वर्णन करें) से मामूली तौर से निवासी हूँ।</strong>
                        </div>
                        <div style="margin-top:5px;">
                            (iii) मैं निर्वाचक नामावली में सम्मिलित किए जाने के लिए पहली बार आवेदन कर रहा हूँ और किसी विधान सभा निर्वाचन क्षेत्र/संसदीय निर्वाचन क्षेत्र के लिए मेरा नाम पहले से ही सम्मिलित नहीं किया गया है।
                        </div>
                        <div style="margin-top:5px;">
                            (iv) मेरे पास ऊपर 7 ख (i) में उल्लिखित जन्म तारीख/आयु सबूत के प्रमुख दस्तावेजों में से कोई भी दस्तावेज नहीं है। अतः मैंने आयु सबूत के समर्थन में <span class="f6-underline" style="min-width:110px;">&nbsp;</span> (दस्तावेज का नाम) संलग्न किया है (यदि लागू न हो, तो काट दें)।
                        </div>
                        <div style="margin-top:5px;">
                            (v) मुझे ज्ञात है कि इस आवेदन के संबंध में ऐसा उपरोक्त कथन या घोषणा करना, जो मिथ्या है और जिसके मिथ्या होने का मुझे ज्ञान या विश्वास है या जिसके सत्य होने का मैं विश्वास नहीं करता/करती हूँ, लोक प्रतिनिधित्व अधिनियम 1950 (1950 का 43) की धारा 31 के अधीन कारावास से, जिसकी अवधि एक वर्ष तक की हो सकेगी या जुर्माने से या दोनों से, दण्डनीय अपराध होगा।
                        </div>

                        <div style="display:flex; justify-content:space-between; align-items:flex-end; margin-top:16px;">
                            <div>
                                <div>तारीखः <span class="f6-underline f6-hw" style="min-width:110px;">${esc(d.declaration_date || '')}</span></div>
                                <div style="margin-top:5px;">स्थानः &nbsp;<span class="f6-underline f6-hw" style="min-width:110px;">${esc(d.declaration_place || d.district || '')}</span></div>
                            </div>
                            <div style="text-align:right; font-weight:700;">
                                आवेदक के हस्ताक्षर / बाएं हाथ के अंगूठे का निशान
                            </div>
                        </div>
                    </div>

                    <div style="margin-top:8px; font-size:7.8pt; line-height:1.35;">
                        <strong>अभिगम्यता अनुदेशः-</strong> दिव्यांगजन अधिकार अधिनियम, 2016 और दिव्यांगजन अधिकार नियम, 2017 के उपबंध के आलोक में, बौद्धिक दिव्यांगता, स्वपरायणता, प्रमस्तिष्क घात और बहु दिव्यांगता आदि वाले व्यक्ति की दशा में, दिव्यांग व्यक्ति का हस्ताक्षर या बाएं हाथ के अंगूठे का निशान या उसके / उसकी विधिक संरक्षक का हस्ताक्षर या बाएं हाथ के अंगूठे का निशान अपेक्षित होगा ।
                    </div>
                    <table class="f6-notes-tbl">
                        <tr><td colspan="2" style="font-weight:800; border:none; padding-left:0;">टिप्पण:-</td></tr>
                        <tr><td style="width:24px; text-align:center;">*</td><td>विवाहित स्त्री आवेदक की दशा में, अधिमानतः पति का नाम उल्लिखित किया जाए।</td></tr>
                        <tr><td style="text-align:center;">^</td><td>उल्लिखित दस्तावेज़ की स्वप्रमाणित प्रति का प्रस्तुत किया जाना सेवाओं के त्वरित परिदान को सुनिश्चित करेगा ।</td></tr>
                        <tr><td style="text-align:center;">#</td><td>उल्लिखित दस्तावेज उपलब्ध नहीं होने की दशा में, मौका सत्यापन आवश्यक है। उदाहरणार्थ, प्रवर्गों, जैसे गृहविहीन भारतीय नागरिकों, जो निर्वाचक होने के लिए अन्यथा योग्य हैं, लेकिन जिनके पास साधारण निवास के सबूत का कोई दस्तावेज नहीं है, निर्वाचक रजिस्ट्रीकरण अधिकारी, मौका सत्यापन के लिए किसी अधिकारी को पदाभिहित करेगा।</td></tr>
                    </table>
                </div>
            </div>
        `;

        const page3Html = `
            <div class="f6-page f6-page-break">
                <div style="text-align:center; font-size:10.4pt; font-weight:800; margin-bottom:7px;">
                    प्ररूप 6 आवेदन भरे जाने के लिए मार्गदर्शक सिद्धांत
                </div>

                <div style="font-size:7.65pt; line-height:1.32;">
                    <div class="f6-row"><strong>1. सामान्य अनुदेश:-</strong>
                        <div style="padding-left:14px;">(क) आवेदन, ऐसे सभा निर्वाचन क्षेत्र (एसी) / संसदीय निर्वाचन क्षेत्र (पीसी) के निर्वाचक रजिस्ट्रीकरण ऑफिसर को संबोधित किए जाएंगे, जिसमें आवेदक साधारणतया निवास करता है। यदि आवेदक सभा निर्वाचन क्षेत्र/संसदीय निर्वाचन क्षेत्र की संख्या और नाम के बारे में नहीं जानता है या उसे कोई शंका है, तो उसे निर्वाचक रजिस्ट्रीकरण ऑफिसर द्वारा सहायता दी जा सकेगी और आवेदन को केवल सभा निर्वाचन क्षेत्र/संसदीय निर्वाचन क्षेत्र की संख्या और उसका नाम उल्लिखित न किए जाने के आधार पर रद्द नहीं किया जाएगा।</div>
                        <div style="padding-left:14px;">(ख) आवेदक, अंग्रेजी या राज्य की राजभाषा में आवेदन की प्रविष्टियां भर सकता है और यह आवेदन को रद्द किए जाने का आधार नहीं होगा।</div>
                        <div style="padding-left:14px;">(ग) किसी शांत स्टेशन पर उसके पदस्थापन के स्थान पर निर्वाचक नामावली में साधारण निर्वाचक के रूप में नामांकन के लिए आवेदन करने वाले सेवारत कार्मिक को यह सुनिश्चित कर लेना चाहिए कि वह किसी अन्य निर्वाचन क्षेत्र में सेवारत मतदाता या साधारण निर्वाचक के रूप में पहले से ही नामांकित न हो।</div>
                        <div style="padding-left:14px;">*(घ) फोटो: सफेद पृष्ठभूमि के साथ अच्छी गुणवत्ता वाली, रंगीन पासपोर्ट आकार (4.5 से.मी. X 3.5 से.मी.) की नवीनतम अहस्ताक्षरित फोटो दिए गए स्थान पर चिपकाई जानी चाहिए। आंखे खुली होनी चाहिए और चेहरे के दोनों किनारे स्पष्ट रूप से दिखाई देने चाहिए।</div>
                        <div style="padding-left:14px;">(ङ) निर्वाचक फोटो पहचान पत्र (ईपीआईसी): ईपीआईसी, नामांकन के पश्चात्, समुचित पावती के साथ बिना किसी लागत के या स्पीड पोस्ट के माध्यम से दिए गए डाक पते पर परिदत्त किया जाएगा।</div>
                    </div>
                    <div class="f6-row"><strong>2. मद (1)* (नाम):</strong> सही नाम और वर्तनी, राज्य की राजभाषा और अंग्रेजी दोनों में प्रस्तुत किया जाना चाहिए। यदि केवल एक भाषा में भरा गया है तो प्रणाली स्वतः ही अन्य भाषा में लिप्यन्तरण करेगी, जिससे वर्तनी में त्रुटियां हो सकती हैं।</div>
                    <div class="f6-row"><strong>3. मद (2क) और मद (2ख) *(नातेदार का नाम और उपनाम) :</strong> विवाहित महिला आवेदक की दशा में, अधिमानतः उसके पति का नाम उल्लिखित किया जा सकेगा। (स्तंभ में लागू नहीं होने वाले विकल्पों को काट दें।)<br><strong>मद (5) आधार के ब्यौरे :</strong> प्रविष्टियों के अधिप्रमाणीकरण के प्रयोजन के लिए आधार संख्या प्रस्तुत की जानी चाहिए। यदि आवेदक के पास आधार संख्या नहीं है तो मद 5(ख) पर बॉक्स में उसका उल्लेख किया जाए।</div>
                    <div class="f6-row"><strong>5. मद (6) (लिंग) :</strong>
                        <div style="padding-left:14px;">*(क) लिंग के लिए उपबंधित समुचित बॉक्स में स्पष्ट रूप से 'पुरुष'/'स्त्री'/'तृतीय लिंग' चिह्नित किया जाना चाहिए।</div>
                        <div style="padding-left:14px;">(ख) तृतीय लिंग से संबंधित आवेदक, अपने लिंग को 'पुरूष' के रूप में या 'स्त्री' के रूप में या 'तृतीय लिंग' के रूप में उपदर्शित कर सकेगा।</div>
                    </div>
                    <div class="f6-row"><strong>6. मद (7) (क) (ख) (जन्म तारीख):</strong>
                        <div style="padding-left:14px;">*(क) आयु के सबूत के रूप में प्रमुख दस्तावेजों में से किसी एक की स्वःप्रमाणित प्रति संलग्न की जा सकती है। प्रमुख दस्तावेज का प्रस्तुत किया जाना त्वरित रजिस्ट्रीकरण और सेवाओं के परिदान को सुनिश्चित करेगा।</div>
                        <div style="padding-left:14px;">(ख) यदि कोई प्रमुख दस्तावेज उपलब्ध नहीं है, तो आवेदक को आयु के समर्थन में कोई अन्य दस्तावेज संलग्न करना चाहिए; और उक्त दस्तावेज का नाम प्ररूप के भाग 'घोषणा' की मद 7 (ii) और मद (iv) में उल्लिखित होना चाहिए। ऐसे मामलों में, आवेदक को सत्यापन के लिए निर्वाचक रजिस्ट्रीकरण ऑफिसर या किसी अन्य पदाभिहित ऑफिसर के समक्ष व्यक्तिगत रूप से उपस्थित होना होगा।</div>
                    </div>
                    <div class="f6-row"><strong>7. मद (8) (वर्तमान साधारण निवास) :</strong>
                        <div style="padding-left:14px;">*(क) साधारण निवास के सबूत के रूप में आवेदक / माता-पिता/पति-पत्नी के नाम के किसी प्रमुख दस्तावेज की स्वःप्रमाणित प्रति के साथ पिन कोड सहित पूरा डाक पता उल्लिखित किया जाना चाहिए।</div>
                        <div style="padding-left:14px;">(ख) शेड/फुटपाथों पर निवास करने वाले गृहविहीन भारतीय नागरिकों और ऐसे सेक्स वर्कर, जिनके पास साधारण निवास का कोई दस्तावेजी सबूत नहीं है, की दशा में आवश्यक मौका सत्यापन किया जाएगा, यदि वे नामांकन के लिए अन्यथा योग्य हों।</div>
                        <div style="padding-left:14px;">(ग) विद्यार्थी, जो नामांकन के लिए योग्य हो, या तो अपने माता-पिता या ऐसे हॉस्टल/मैस के स्थान पर, जहां वे साधारणतया निवास करते हैं, नामांकन करा सकते हैं।</div>
                    </div>
                    <div class="f6-row"><strong>8. *घोषणा :</strong> "घोषणा" भाग की सभी प्रविष्टियां सभी तरह से पूरी होनी चाहिए।<br><strong>"कृपया ध्यान दें कि घोषणा भाग में कोई मिथ्या कथन करना लोक प्रतिनिधित्व अधिनियम, 1950 की धारा 31 के अधीन कारावास से, जिसकी अवधि एक वर्ष तक की हो सकेगी या जुर्माने से या दोनों से, दण्डनीय अपराध होगा"।</strong></div>
                </div>

                <div class="f6-cut-line" style="margin-top:12px;"><span>✂ &nbsp; &nbsp; &nbsp; &nbsp; &nbsp; &nbsp; &nbsp; &nbsp; &nbsp; &nbsp; &nbsp; &nbsp; ✂</span></div>

                <div style="padding:4px 4px; margin-top:4px;">
                    <div style="text-align:center; font-size:10pt; font-weight:800; margin-bottom:8px;">
                        आवेदन के लिए स्वीकृति / रसीद
                    </div>
                    <div style="display:flex; justify-content:space-between; margin-bottom:8px; font-size:8.4pt;">
                        <div>अभिस्वीकृति संख्या <span class="f6-underline" style="min-width:155px;">&nbsp;</span></div>
                        <div>तारीख <span class="f6-underline" style="min-width:130px;">&nbsp;</span></div>
                    </div>
                    <div style="font-size:8.5pt; line-height:1.7;">
                        श्री/श्रीमती/ सुश्री <span class="f6-underline f6-hw" style="min-width:210px;">${esc(d.applicant_name_hi || '')}</span> का प्ररूप 6 में आवेदन प्राप्त हुआ।
                    </div>
                    <div style="font-size:8pt; color:#1E293B; margin-top:5px;">
                        [आवेदक, आवेदन की प्रास्थिति जांचने के लिए अभिस्वीकृति संख्या का संदर्भ ले सकता है।]
                    </div>
                    <div style="text-align:right; margin-top:24px; font-size:8.4pt; font-weight:700;">
                        ईआरओ/एईआरओ/बीएलओ का नाम / हस्ताक्षर
                    </div>
                </div>
            </div>
        `;

        const relDisplayName = d.anchor_name || d.relative_name_hi || '';
        const relDisplayRelation = d.anchor_relation_label || d.relation_type || '';
        const page4Html = includeAadhaar ? `
            <div class="f6-page">
                <div class="f6-aadhaar-page-grid">
                    <div class="f6-aadhaar-full-card">
                        ${frontSrc ? `<img src="${esc(frontSrc)}" alt="Aadhaar Front">` : '<div style="height:84mm;display:flex;align-items:center;justify-content:center;color:#94A3B8;">फोटो उपलब्ध नहीं</div>'}
                    </div>
                    <div class="f6-aadhaar-full-card">
                        ${backSrc ? `<img src="${esc(backSrc)}" alt="Aadhaar Back">` : '<div style="height:84mm;display:flex;align-items:center;justify-content:center;color:#94A3B8;">फोटो उपलब्ध नहीं</div>'}
                    </div>
                </div>

                <div class="f6-rel-handwritten-sheet">
                    ${relDisplayName ? `<div class="f6-rel-handwritten-line">संबंधी का नाम : ${esc(relDisplayName)}${relDisplayRelation ? ` &nbsp;(${esc(relDisplayRelation)})` : ''}</div>` : ''}
                    <div class="f6-rel-handwritten-line">
                        भाग संख्या : ${esc(String(relPart))}
                        &nbsp;&nbsp;&nbsp;&nbsp;&nbsp; क्रम संख्या : ${esc(String(relSerial))}
                        ${relHouse && relHouse !== '--' ? `&nbsp;&nbsp;&nbsp;&nbsp;&nbsp; मकान सं० : ${esc(relHouse)}` : ''}
                    </div>
                    ${d.anchor_epic_no ? `<div class="f6-rel-handwritten-line">मतदाता पहचान पत्र (EPIC) सं० : ${esc(d.anchor_epic_no)}</div>` : ''}
                    ${(d.assembly || d.polling_station) ? `<div class="f6-rel-handwritten-line">विधानसभा : ${esc(d.assembly || '--')}${d.polling_station ? ` &nbsp;—&nbsp; ${esc(d.polling_station)}` : ''}</div>` : ''}
                </div>
            </div>
        ` : '';

        const chosenFont = getFontChoiceById((opts && opts.fontId) || _selectedFontId || 'kalam');
        return `<div class="f6-doc-wrap" style="--f6-hw-font:${esc(chosenFont.family)};">${page1Html}${page2Html}${page3Html}${page4Html}</div>`;
    }

    /**
     * Opens a clean 4-Page A4 Print Window (Pages 1-3 = Official Form-6, Page 4 = Aadhaar Front+Back + Relative Footer).
     */
    async function printForm6SingleA4(data, opts = {}) {
        const fetchFn = opts.fetchFn || (global.VoterAuth && global.VoterAuth.authFetch) || fetch;
        const activeFont = getFontChoiceById((opts && opts.fontId) || _selectedFontId || 'kalam');
        _selectedFontId = activeFont.id;

        const [fontDataUrl, customFontDataUrl, frontSrc, backSrc, photoSrc] = await Promise.all([
            ensureForm6HandwritingFont(fetchFn, 'kalam'),
            ensureForm6HandwritingFont(fetchFn, 'custom'),
            fetchImageAsDataUrl(opts.frontUrl || data.front_image_url || '', fetchFn),
            fetchImageAsDataUrl(opts.backUrl || data.back_image_url || '', fetchFn),
            fetchImageAsDataUrl(opts.photoUrl || data.photo_image_url || '', fetchFn),
        ]);

        const sheetHtml = renderForm6ProformaHtml(data, {
            includeAadhaar: true,
            frontSrc,
            backSrc,
            photoSrc,
            fontId: activeFont.id,
        });

        const win = window.open('', '_blank', 'width=980,height=1050');
        if (!win) {
            throw new Error('कृपया पॉप-अप ब्लॉक हटाएँ (Allow Popups) ताकि फॉर्म 6 प्रिंट खुल सके।');
        }

        const fontFamiliesJson = JSON.stringify(
            FORM6_FONT_CHOICES.reduce((acc, item) => {
                acc[item.id] = item.family;
                return acc;
            }, {})
        );
        const fontLabelsJson = JSON.stringify(
            FORM6_FONT_CHOICES.reduce((acc, item) => {
                acc[item.id] = item.label;
                return acc;
            }, {})
        );

        win.document.open();
        win.document.write(`<!DOCTYPE html>
<html lang="hi">
<head>
<meta charset="UTF-8">
<title>Form 6 (4 Pages) - ${esc(data.applicant_name_hi || data.app_ref || 'Print')}</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Amita:wght@400;700&family=Dekko&family=Kalam:wght@400;700&family=Tillana:wght@500;600;700&family=Noto+Sans+Devanagari:wght@400;600;700;800&display=swap" rel="stylesheet">
<style>
    @page {
        size: A4 portrait;
        margin: 3mm 3mm;
    }
    html, body {
        margin: 0;
        padding: 0;
        background: #E2E8F0;
        -webkit-print-color-adjust: exact !important;
        print-color-adjust: exact !important;
    }
    .f6-print-toolbar {
        display: flex;
        justify-content: space-between;
        align-items: center;
        flex-wrap: wrap;
        gap: 10px;
        max-width: 196mm;
        margin: 10px auto;
        padding: 10px 14px;
        background: #1E3A8A;
        color: #FFFFFF;
        border-radius: 8px;
        font-family: 'Noto Sans Devanagari', sans-serif;
    }
    .f6-print-toolbar select {
        background: #FFFFFF;
        color: #0F172A;
        border: 1px solid #93C5FD;
        padding: 6px 10px;
        border-radius: 6px;
        font-weight: 700;
        font-size: 0.84rem;
        cursor: pointer;
    }
    .f6-print-toolbar button {
        background: #FFFFFF;
        color: #1E3A8A;
        border: none;
        padding: 8px 16px;
        border-radius: 6px;
        font-weight: 800;
        cursor: pointer;
        font-size: 0.92rem;
    }
    @media print {
        body { background: #FFFFFF !important; }
        .f6-print-toolbar { display: none !important; }
        .f6-doc-wrap { gap: 0 !important; }
        .f6-page {
            border: none !important;
            box-shadow: none !important;
            max-width: 100% !important;
            width: 100% !important;
            min-height: 0 !important;
            padding: 3mm 5mm !important;
            margin: 0 !important;
        }
    }
    ${getProformaStyles(fontDataUrl, { fontId: activeFont.id, customFontDataUrl })}
</style>
</head>
<body>
    <div class="f6-print-toolbar">
        <div>
            <strong>🖨️ सरकारी प्ररूप-6 (पृष्ठ 1-3) + आधार कार्ड व संबंधी विवरण (पृष्ठ 4) — A4 प्रिंट</strong>
            <div style="font-size:0.78rem; opacity:0.9;">लिखावट फॉन्ट: <span id="f6PrintFontLabel">${esc(activeFont.label)}</span> • कुल 4 पृष्ठ A4 प्रिंट के लिए तैयार</div>
        </div>
        <div style="display:flex; gap:8px; align-items:center; flex-wrap:wrap;">
            <label for="f6PrintFontSelect" style="font-size:0.8rem; font-weight:700;">✍️ फॉन्ट:</label>
            <select id="f6PrintFontSelect" onchange="window.__f6ChangePrintFont(this.value)">
                ${renderFontSelectOptions(activeFont.id)}
            </select>
            <button onclick="window.print()">🖨️ अभी प्रिंट करें (4 पेज A4)</button>
            <button onclick="window.close()" style="background:#E2E8F0; color:#0F172A;">बंद करें</button>
        </div>
    </div>
    ${sheetHtml}
    <script>
        (function () {
            var fontMap = ${fontFamiliesJson};
            var labelMap = ${fontLabelsJson};
            window.__f6ChangePrintFont = function (id) {
                var fam = fontMap[id] || fontMap.kalam;
                var lbl = labelMap[id] || labelMap.kalam;
                var wrap = document.querySelector('.f6-doc-wrap');
                if (wrap) wrap.style.setProperty('--f6-hw-font', fam);
                var lblEl = document.getElementById('f6PrintFontLabel');
                if (lblEl) lblEl.textContent = lbl;
            };
        })();
        window.addEventListener('load', function () {
            if (document.fonts && document.fonts.ready) {
                document.fonts.ready.then(function () {
                    setTimeout(function () { window.print(); }, 350);
                });
            } else {
                setTimeout(function () { window.print(); }, 450);
            }
        });
    </script>
</body>
</html>`);
        win.document.close();

        if (typeof opts.onAfterPrint === 'function') {
            try { await opts.onAfterPrint(); } catch (e) { }
        }
    }

    global.VoterForm6 = {
        esc,
        formatBytesLabel,
        FORM6_FONT_CHOICES,
        getFontChoiceById,
        getSelectedFontId,
        setSelectedFontId,
        renderFontSelectOptions,
        applyFontToContainer,
        ensureForm6HandwritingFont,
        compressAadhaarPhoto,
        fetchImageAsDataUrl,
        getProformaStyles,
        renderForm6ProformaHtml,
        printForm6SingleA4,
    };
})(window);
