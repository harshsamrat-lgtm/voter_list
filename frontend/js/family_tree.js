/**
 * Shared Admin Family Tree Renderer (Pedigree Diagram + Generation Table)
 * Accessible ONLY to Admin / Super-Admin users viewing voter family details.
 */
(function (global) {
    function esc(str) {
        if (str === null || str === undefined) return '';
        return String(str)
            .replace(/&/g, '&amp;')
            .replace(/</g, '&lt;')
            .replace(/>/g, '&gt;')
            .replace(/"/g, '&quot;')
            .replace(/'/g, '&#039;');
    }

    function ensureTreeStyles() {
        if (document.getElementById('voterFamilyTreeStyles')) return;
        const style = document.createElement('style');
        style.id = 'voterFamilyTreeStyles';
        style.textContent = `
            .ft-view-tabs {
                display: flex;
                gap: 8px;
                flex-wrap: wrap;
                margin-bottom: 12px;
                background: #f1f5f9;
                padding: 5px;
                border-radius: 10px;
                border: 1px solid #cbd5e1;
            }
            .ft-tab-btn {
                flex: 1;
                min-width: 150px;
                padding: 8px 14px;
                border: none;
                border-radius: 8px;
                font-weight: 700;
                font-size: 0.85rem;
                cursor: pointer;
                background: transparent;
                color: #475569;
                transition: all 0.18s ease;
                display: inline-flex;
                align-items: center;
                justify-content: center;
                gap: 6px;
            }
            .ft-tab-btn.active {
                background: #ffffff;
                color: #1e3a8a;
                box-shadow: 0 2px 6px rgba(15, 23, 42, 0.1);
            }
            .ft-tree-canvas-wrap {
                background: linear-gradient(180deg, #f8fafc 0%, #ffffff 100%);
                border: 1.5px solid #cbd5e1;
                border-radius: 12px;
                padding: 16px 14px;
                margin-bottom: 16px;
                overflow-x: auto;
            }
            .ft-canvas-hdr {
                display: flex;
                justify-content: space-between;
                align-items: center;
                flex-wrap: wrap;
                gap: 8px;
                margin-bottom: 12px;
                padding-bottom: 8px;
                border-bottom: 1px dashed #cbd5e1;
            }
            .ft-tree ul {
                padding-top: 20px;
                position: relative;
                display: flex;
                justify-content: center;
                margin: 0;
                padding-left: 0;
                list-style: none;
            }
            .ft-tree li {
                float: none;
                text-align: center;
                list-style-type: none;
                position: relative;
                padding: 20px 8px 0 8px;
                display: flex;
                flex-direction: column;
                align-items: center;
            }
            .ft-tree li::before, .ft-tree li::after {
                content: '';
                position: absolute;
                top: 0;
                right: 50%;
                border-top: 2px solid #94a3b8;
                width: 50%;
                height: 20px;
            }
            .ft-tree li::after {
                right: auto;
                left: 50%;
                border-left: 2px solid #94a3b8;
            }
            .ft-tree li:only-child::after, .ft-tree li:only-child::before {
                display: none;
            }
            .ft-tree li:only-child {
                padding-top: 0;
            }
            .ft-tree li:first-child::before, .ft-tree li:last-child::after {
                border: 0 none;
            }
            .ft-tree li:last-child::before {
                border-right: 2px solid #94a3b8;
                border-radius: 0 6px 0 0;
            }
            .ft-tree li:first-child::after {
                border-radius: 6px 0 0 0;
            }
            .ft-tree ul ul::before {
                content: '';
                position: absolute;
                top: 0;
                left: 50%;
                border-left: 2px solid #94a3b8;
                width: 0;
                height: 20px;
            }
            .ft-virtual-root {
                display: inline-flex;
                flex-direction: column;
                align-items: center;
                padding: 8px 16px;
                border-radius: 10px;
                border: 2px dashed #d97706;
                background: #fffbeb;
                color: #92400e;
                font-weight: 800;
                font-size: 0.88rem;
                box-shadow: 0 2px 6px rgba(217, 119, 6, 0.12);
            }
            .ft-unit-card {
                display: inline-flex;
                align-items: stretch;
                gap: 6px;
                background: #ffffff;
                border: 1.5px solid #cbd5e1;
                border-radius: 10px;
                padding: 6px;
                box-shadow: 0 2px 8px rgba(15, 23, 42, 0.06);
                max-width: 100%;
            }
            .ft-unit-card.has-anchor {
                border-color: #2563eb;
                background: #eff6ff;
            }
            .ft-person-box {
                min-width: 132px;
                max-width: 175px;
                padding: 6px 8px;
                border-radius: 7px;
                background: #f8fafc;
                border: 1px solid #e2e8f0;
                text-align: left;
                cursor: pointer;
                transition: transform 0.12s ease, border-color 0.12s ease;
            }
            .ft-person-box:hover {
                border-color: #4f46e5;
                transform: translateY(-1px);
            }
            .ft-person-box.is-anchor {
                background: #dbeafe;
                border-color: #2563eb;
            }
            .ft-person-box.is-cross {
                background: #fffbeb;
                border-color: #f59e0b;
            }
            .ft-person-box.is-deleted {
                opacity: 0.72;
                border-color: #fca5a5;
            }
            .ft-person-box.is-virtual {
                background: #fffbeb;
                border: 1.5px dashed #d97706;
                cursor: default;
            }
            .ft-person-box.is-virtual:hover {
                transform: none;
                border-color: #d97706;
            }
            .ft-spouse-link {
                display: flex;
                align-items: center;
                font-size: 0.85rem;
                color: #ec4899;
                font-weight: 800;
                padding: 0 2px;
            }
            .ft-gen-table-wrap {
                border: 1.5px solid #cbd5e1;
                border-radius: 12px;
                overflow: hidden;
                background: #ffffff;
                margin-bottom: 14px;
            }
            .ft-gen-table-wrap table {
                width: 100%;
                border-collapse: collapse;
                font-size: 0.8rem;
            }
            .ft-gen-table-wrap th {
                background: #1e293b;
                color: #ffffff;
                padding: 8px 10px;
                text-align: left;
                font-weight: 700;
                white-space: nowrap;
            }
            .ft-gen-table-wrap td {
                padding: 7px 10px;
                border-bottom: 1px solid #e2e8f0;
                vertical-align: middle;
            }
            .ft-gen-table-wrap tr.ft-row-anchor {
                background: #eff6ff;
            }
            .ft-gen-table-wrap tr.ft-row-cross {
                background: #fffbeb;
            }
            .ft-mini-slip-backdrop {
                position: fixed;
                top: 0;
                left: 0;
                width: 100vw;
                height: 100vh;
                height: 100dvh;
                margin: 0;
                box-sizing: border-box;
                z-index: 100080;
                background: rgba(15, 23, 42, 0.48);
                backdrop-filter: blur(2px);
                display: flex;
                align-items: center;
                justify-content: center;
                padding: 14px;
                animation: ftSlipFadeIn 0.14s ease-out;
            }
            #ftMobileRotatedPortal .ft-mini-slip-backdrop {
                position: fixed;
                inset: 0;
                width: 100vw;
                height: 100dvh;
                z-index: 100080;
                padding: 0;
            }
            #ftMobileRotatedPortal .ft-mini-slip-card {
                transform: rotate(90deg);
                transform-origin: center center;
                width: min(384px, 88vh);
                width: min(384px, 88dvh);
                max-width: none;
                max-height: 88vw;
                overflow-y: auto;
            }
            @keyframes ftSlipFadeIn {
                from { opacity: 0; }
                to { opacity: 1; }
            }
            .ft-mini-slip-card {
                width: 100%;
                max-width: 384px;
                max-height: 90dvh;
                overflow-y: auto;
                margin: auto;
                background: #ffffff;
                border-radius: 14px;
                border: 2px solid #1e3a8a;
                border-top: 5px solid #ff9933;
                box-shadow: 0 20px 44px rgba(15, 23, 42, 0.34);
                color: #0f172a;
                font-family: 'Noto Sans Devanagari', 'Inter', sans-serif;
            }
            .ft-mini-slip-hdr {
                background: linear-gradient(135deg, #0f172a 0%, #1e3a8a 100%);
                color: #ffffff;
                padding: 9px 12px;
                display: flex;
                align-items: center;
                justify-content: space-between;
                gap: 8px;
                border-bottom: 3px solid #138808;
            }
            .ft-mini-slip-body {
                padding: 12px 14px 10px;
                background: #ffffff;
            }
            .ft-mini-slip-grid {
                display: grid;
                grid-template-columns: minmax(0, 1.25fr) minmax(0, 1fr);
                gap: 8px 12px;
                background: #f8fafc;
                border: 1px solid #e2e8f0;
                border-radius: 10px;
                padding: 9px 11px;
                margin-top: 8px;
            }
            .ft-mini-slip-cell-label {
                font-size: 0.67rem;
                color: #64748b;
                font-weight: 700;
                line-height: 1.2;
            }
            .ft-mini-slip-cell-val {
                font-size: 0.86rem;
                color: #0f172a;
                font-weight: 800;
                line-height: 1.3;
                word-break: break-word;
            }
            .ft-mini-slip-footer {
                padding: 8px 12px 10px;
                background: #f1f5f9;
                border-top: 1px solid #e2e8f0;
                display: flex;
                align-items: center;
                justify-content: space-between;
                flex-wrap: wrap;
                gap: 6px;
            }
            .ft-canvas-actions {
                display: flex;
                align-items: center;
                gap: 8px;
                flex-wrap: wrap;
            }
            .ft-rotate-btn {
                background: #eff6ff !important;
                border: 1.5px solid #60a5fa !important;
                color: #1d4ed8 !important;
                font-weight: 700 !important;
                padding: 5px 11px !important;
                font-size: 0.78rem !important;
                border-radius: 8px !important;
                cursor: pointer;
                display: inline-flex;
                align-items: center;
                gap: 5px;
            }
            .ft-rotate-btn.is-active {
                background: #1d4ed8 !important;
                color: #ffffff !important;
                border-color: #1e40af !important;
            }
            #ftMobileRotatedPortal {
                position: fixed;
                inset: 0;
                z-index: 100000;
                background: #ffffff;
                overflow: hidden;
            }
            #ftMobileRotatedPortal .ft-tree-canvas-wrap.is-rotated {
                position: fixed;
                top: 50%;
                left: 50%;
                width: 100vh;
                width: 100dvh;
                height: 100vw;
                max-width: none;
                max-height: none;
                margin: 0;
                padding: 12px 14px 20px;
                border: none;
                border-radius: 0;
                background: #ffffff;
                transform: translate(-50%, -50%) rotate(90deg);
                transform-origin: center center;
                overflow: auto;
                -webkit-overflow-scrolling: touch;
                box-sizing: border-box;
            }
            #ftMobileRotatedPortal .ft-canvas-hdr {
                position: sticky;
                top: 0;
                left: 0;
                z-index: 5;
                background: rgba(255, 255, 255, 0.96);
                backdrop-filter: blur(4px);
                padding-top: 2px;
            }
            .ft-mini-toggle {
                position: relative;
                display: inline-flex;
                align-items: center;
                gap: 5px;
                cursor: pointer;
                user-select: none;
                background: #f8fafc;
                border: 1px solid #cbd5e1;
                border-radius: 999px;
                padding: 2px 8px 2px 5px;
                font-size: 0.7rem;
                font-weight: 700;
                color: #334155;
                vertical-align: middle;
                margin-left: 4px;
            }
            .ft-mini-toggle input {
                position: absolute;
                opacity: 0;
                width: 0;
                height: 0;
            }
            .ft-mini-toggle-dot {
                width: 24px;
                height: 14px;
                border-radius: 999px;
                background: #dc2626;
                position: relative;
                display: inline-block;
                transition: background 0.18s ease;
            }
            .ft-mini-toggle-dot::after {
                content: '';
                position: absolute;
                top: 2px;
                left: 2px;
                width: 10px;
                height: 10px;
                border-radius: 50%;
                background: #ffffff;
                transition: transform 0.18s ease;
            }
            .ft-mini-toggle input:checked + .ft-mini-toggle-dot {
                background: #16a34a;
            }
            .ft-mini-toggle input:checked + .ft-mini-toggle-dot::after {
                transform: translateX(10px);
            }
            @media (max-width: 768px) {
                .ft-tab-btn {
                    min-width: 120px;
                    padding: 7px 10px;
                    font-size: 0.78rem;
                }
                .ft-tree-canvas-wrap {
                    padding: 10px 8px;
                }
                .ft-person-box {
                    min-width: 112px;
                    max-width: 148px;
                    padding: 5px 6px;
                }
                .ft-tree li {
                    padding: 16px 5px 0 5px;
                }
                .ft-gen-table-wrap table {
                    font-size: 0.74rem;
                }
            }
        `;
        document.head.appendChild(style);
    }

    function renderPersonBoxHtml(person, opts) {
        if (!person) return '';
        if (person.is_virtual_node) {
            return `
                <div class="ft-person-box is-virtual" title="नियम 2 से जुड़ी शाखा के अभिभावक">
                    <div style="display:flex;justify-content:space-between;align-items:center;gap:4px;margin-bottom:2px;">
                        <span style="background:#fef3c7;color:#92400e;border:1px solid #fcd34d;padding:0 5px;border-radius:4px;font-size:0.63rem;font-weight:800;">नियम 2 शाखा</span>
                    </div>
                    <div style="font-weight:800;font-size:0.81rem;color:#92400e;line-height:1.25;">👴 ${esc(person.name || '--')}</div>
                    <div style="font-size:0.66rem;color:#b45309;font-weight:700;margin-top:2px;">
                        ${esc(person.family_role || 'अभिभावक (सूची से बाहर)')}
                    </div>
                </div>
            `;
        }
        const onFamilyFn = (opts && opts.onFamilyClick) || '';
        const classes = ['ft-person-box'];
        if (person.is_anchor) classes.push('is-anchor');
        if (person.family_scope === 'cross_part') classes.push('is-cross');
        if (person.is_deleted) classes.push('is-deleted');

        const genColor = person.gender === 'महिला' ? '#be185d' : '#1d4ed8';
        const scopeTag = person.family_scope === 'cross_part'
            ? `<span style="background:#fef3c7;color:#92400e;border:1px solid #fcd34d;padding:0 4px;border-radius:4px;font-size:0.64rem;font-weight:700;">भाग ${esc(person.part_no)}</span>`
            : `<span style="background:#e2e8f0;color:#334155;padding:0 4px;border-radius:4px;font-size:0.64rem;font-weight:700;">क्र० ${esc(person.serial_no || '--')}</span>`;

        const clickAttr = `onclick="window.showTreeMiniVoterSlip(${Number(person.id)}, event)"`;
        return `
            <div class="${classes.join(' ')}" ${clickAttr} title="इनकी वोटर स्लिप देखने के लिए क्लिक करें">
                <div style="display:flex;justify-content:space-between;align-items:center;gap:4px;margin-bottom:2px;">
                    ${scopeTag}
                    ${person.is_anchor ? '<span style="background:#1d4ed8;color:#fff;padding:0 4px;border-radius:4px;font-size:0.62rem;font-weight:800;">मुख्य</span>' : ''}
                    ${person.is_deleted ? '<span style="background:#fee2e2;color:#b91c1c;padding:0 4px;border-radius:4px;font-size:0.62rem;font-weight:700;">विलोपित</span>' : ''}
                </div>
                <div style="font-weight:800;font-size:0.81rem;color:#0f172a;line-height:1.25;">${esc(person.name || '--')}</div>
                <div style="font-size:0.69rem;color:${genColor};font-weight:700;margin-top:2px;">
                    ${esc(person.family_role || 'सदस्य')} ${person.age ? `• ${esc(person.age)} व०` : ''}
                </div>
                <div style="font-size:0.66rem;color:#64748b;margin-top:1px;">
                    मकान ${esc(person.house_no || '--')}
                </div>
            </div>
        `;
    }

    function renderUnitNodeHtml(unit, opts) {
        if (!unit) return '';
        const hasAnchor = Boolean((unit.primary && unit.primary.is_anchor) || (unit.spouse && unit.spouse.is_anchor));
        const primaryHtml = renderPersonBoxHtml(unit.primary, opts);
        const spouseHtml = unit.spouse
            ? `<div class="ft-spouse-link" title="पति-पत्नी">💑</div>${renderPersonBoxHtml(unit.spouse, opts)}`
            : '';
        const children = Array.isArray(unit.children) ? unit.children : [];
        const childrenHtml = children.length
            ? `<ul>${children.map(ch => renderUnitNodeHtml(ch, opts)).join('')}</ul>`
            : '';
        return `
            <li>
                <div class="ft-unit-card ${hasAnchor ? 'has-anchor' : ''}">
                    ${primaryHtml}
                    ${spouseHtml}
                </div>
                ${childrenHtml}
            </li>
        `;
    }

    function renderAdminFamilyTreeHtml(data, opts) {
        ensureTreeStyles();
        const tree = data && data.family_tree;
        if (!tree || (!tree.tree_units?.length && !tree.table_rows?.length)) {
            return `<div style="padding:20px;text-align:center;color:#64748b;">परिवार ट्री के लिए पर्याप्त संबंध डेटा उपलब्ध नहीं है।</div>`;
        }

        _registerTreePersons(tree, opts);

        const rootUnits = tree.tree_units || [];
        const virtualAncestors = tree.virtual_ancestors || [];
        const virtMap = {};
        virtualAncestors.forEach(va => { virtMap[va.id] = va; });

        // Group top roots under their virtual ancestor (if shared) or render directly
        const byVirt = {};
        const directRoots = [];
        rootUnits.forEach(u => {
            if (u.virtual_ancestor_id && virtMap[u.virtual_ancestor_id]) {
                if (!byVirt[u.virtual_ancestor_id]) byVirt[u.virtual_ancestor_id] = [];
                byVirt[u.virtual_ancestor_id].push(u);
            } else {
                directRoots.push(u);
            }
        });

        let diagramForestHtml = '';
        Object.entries(byVirt).forEach(([vid, units]) => {
            const va = virtMap[vid];
            diagramForestHtml += `
                <div class="ft-tree" style="margin-bottom: 18px;">
                    <ul style="padding-top: 0;">
                        <li style="padding-top: 0;">
                            <div class="ft-virtual-root">
                                <span>👴 ${esc(va.name)}</span>
                                <span style="font-size:0.68rem;font-weight:600;color:#b45309;">${esc(va.role || 'पूर्वज / अभिभावक')}</span>
                            </div>
                            <ul>
                                ${units.map(u => renderUnitNodeHtml(u, opts)).join('')}
                            </ul>
                        </li>
                    </ul>
                </div>
            `;
        });
        if (directRoots.length) {
            diagramForestHtml += `
                <div class="ft-tree">
                    <ul style="padding-top: 0;">
                        ${directRoots.map(u => renderUnitNodeHtml(u, opts)).join('')}
                    </ul>
                </div>
            `;
        }

        const onFamilyFn = (opts && opts.onFamilyClick) || '';
        const onSlipFn = (opts && opts.onSlipClick) || '';
        const onExcludeFn = (opts && opts.onExcludeToggle) || '';
        const rows = tree.table_rows || [];
        const tableRowsHtml = rows.map(r => {
            const rowCls = r.is_anchor ? 'ft-row-anchor' : (r.family_scope === 'cross_part' ? 'ft-row-cross' : '');
            const genBadge = `<span style="background:#e0e7ff;color:#3730a3;padding:2px 7px;border-radius:999px;font-weight:800;font-size:0.72rem;">पीढ़ी ${esc(r.generation)}</span>`;
            const scopeTag = r.family_scope === 'cross_part'
                ? `<span style="background:#fef3c7;color:#92400e;padding:1px 6px;border-radius:4px;font-size:0.68rem;font-weight:700;">अन्य भाग ${esc(r.part_no)}</span>`
                : `भाग ${esc(r.part_no || '--')}`;
            const excludeToggleHtml = onExcludeFn && !r.is_anchor
                ? `<label class="ft-mini-toggle" title="गलत मतदाता जुड़ा हो तो बंद करके परिवार से बाहर करें">
                        <input type="checkbox" checked data-voter-id="${Number(r.id)}" data-scope="${esc(r.family_scope || '')}" data-reason="${esc(r.family_reason || '')}" onchange="${onExcludeFn}(this)">
                        <span class="ft-mini-toggle-dot"></span>
                        <span>परिवार में</span>
                   </label>`
                : '';
            return `
                <tr class="${rowCls}">
                    <td>${genBadge}</td>
                    <td>
                        <strong style="color:#0f172a;">${esc(r.name || '--')}</strong>
                        ${r.is_anchor ? '<span style="background:#1d4ed8;color:#fff;padding:1px 5px;border-radius:4px;font-size:0.66rem;font-weight:700;margin-left:4px;">चयनित</span>' : ''}
                        ${r.is_deleted ? '<span style="background:#fee2e2;color:#b91c1c;padding:1px 5px;border-radius:4px;font-size:0.66rem;font-weight:700;margin-left:4px;">विलोपित</span>' : ''}
                    </td>
                    <td>${r.spouse_name ? `💑 ${esc(r.spouse_name)}` : '<span style="color:#94a3b8;">--</span>'}</td>
                    <td>${esc(r.parent_display || '--')} <small style="color:#64748b;">(${esc(r.relation_type || 'पिता')})</small></td>
                    <td><span style="background:#eef2ff;color:#4338ca;padding:2px 7px;border-radius:999px;font-size:0.72rem;font-weight:700;">${esc(r.family_role || 'सदस्य')}</span></td>
                    <td>${r.age ? `${esc(r.age)} वर्ष` : '--'} • ${esc(r.gender || '--')}</td>
                    <td>${scopeTag} • मकान ${esc(r.house_no || '--')}</td>
                    <td style="font-family:monospace;font-weight:700;">${esc(r.serial_no || '--')}</td>
                    <td style="white-space:nowrap;">
                        ${onSlipFn ? `<button type="button" class="btn btn-outline" style="padding:3px 7px;font-size:0.72rem;" onclick="${onSlipFn}(${Number(r.id)})">📱 पर्ची</button>` : ''}
                        ${onFamilyFn && !r.is_anchor ? `<button type="button" class="btn btn-outline" style="padding:3px 7px;font-size:0.72rem;border-color:#c7d2fe;color:#3730a3;" onclick="${onFamilyFn}(${Number(r.id)})">🌳 ट्री</button>` : ''}
                        ${excludeToggleHtml}
                    </td>
                </tr>
            `;
        }).join('');

        return `
            <div class="ft-tree-canvas-wrap">
                <div class="ft-canvas-hdr">
                    <div>
                        <strong style="color:#1e3a8a;font-size:0.94rem;">🌳 पारिवारिक वंश-वृक्ष चित्र (Family Tree Diagram)</strong>
                        <div style="font-size:0.75rem;color:#64748b;">कुल ${rows.length} सदस्य • ${esc(tree.max_generation || 1)} पीढ़ियाँ (किसी सदस्य पर क्लिक कर उसकी वोटर स्लिप देखें)</div>
                    </div>
                    <div class="ft-canvas-actions">
                        <button type="button" class="btn btn-outline ft-rotate-btn" onclick="window.toggleFamilyTreeMobileRotate(this)">
                            🔄 रोटेट व्यू (Landscape)
                        </button>
                        <button type="button" class="btn btn-outline" onclick="window.printAdminFamilyTreeView()" style="padding:5px 11px;font-size:0.78rem;border-color:#94a3b8;color:#0f172a;background:#fff;">
                            🖨️ ट्री व तालिका प्रिंट करें
                        </button>
                    </div>
                </div>
                <div style="min-width: max-content; margin: 0 auto; padding: 6px 4px;">
                    ${diagramForestHtml}
                </div>
            </div>

            <div class="ft-gen-table-wrap">
                <div style="background:#f8fafc;padding:9px 14px;border-bottom:1px solid #cbd5e1;font-weight:800;color:#0f172a;font-size:0.86rem;">
                    📑 पीढ़ी-वार परिवार विवरण तालिका (Generation Table)
                </div>
                <div style="overflow-x:auto;">
                    <table>
                        <thead>
                            <tr>
                                <th>पीढ़ी</th>
                                <th>मतदाता का नाम</th>
                                <th>जीवनसाथी (Spouse)</th>
                                <th>पिता / पति / माता</th>
                                <th>सम्बन्ध</th>
                                <th>आयु / लिंग</th>
                                <th>भाग व मकान नं०</th>
                                <th>क्र० सं०</th>
                                <th>कार्रवाई</th>
                            </tr>
                        </thead>
                        <tbody>${tableRowsHtml}</tbody>
                    </table>
                </div>
            </div>
        `;
    }

    function _syncRotateButton(wrap, isRotated) {
        if (!wrap) return;
        const btn = wrap.querySelector('.ft-rotate-btn');
        if (!btn) return;
        btn.classList.toggle('is-active', Boolean(isRotated));
        btn.innerHTML = isRotated
            ? '📱 सामान्य दृश्य (Normal)'
            : '🔄 रोटेट व्यू (Landscape)';
    }

    const _treePersonMap = {};
    let _treeOpts = {};

    function _registerTreePersons(tree, opts) {
        Object.keys(_treePersonMap).forEach(k => delete _treePersonMap[k]);
        _treeOpts = opts || {};
        (tree.table_rows || []).forEach(r => {
            if (r && r.id) _treePersonMap[String(r.id)] = r;
        });
        function _walkUnit(u) {
            if (!u) return;
            if (u.primary && !u.primary.is_virtual_node && u.primary.id && !_treePersonMap[String(u.primary.id)]) {
                _treePersonMap[String(u.primary.id)] = u.primary;
            }
            if (u.spouse && !u.spouse.is_virtual_node && u.spouse.id && !_treePersonMap[String(u.spouse.id)]) {
                _treePersonMap[String(u.spouse.id)] = u.spouse;
            }
            if (Array.isArray(u.children)) u.children.forEach(_walkUnit);
        }
        (tree.tree_units || []).forEach(_walkUnit);
    }

    function hideTreeMiniVoterSlip() {
        const existing = document.getElementById('ftMiniSlipBackdrop');
        if (existing) existing.remove();
    }

    function showTreeMiniVoterSlip(voterId, ev) {
        if (ev && typeof ev.stopPropagation === 'function') ev.stopPropagation();
        ensureTreeStyles();
        hideTreeMiniVoterSlip();

        const p = _treePersonMap[String(voterId)];
        if (!p) return;

        const onFamilyFn = (_treeOpts && _treeOpts.onFamilyClick) || '';
        const onSlipFn = (_treeOpts && _treeOpts.onSlipClick) || '';
        const backdrop = document.createElement('div');
        backdrop.id = 'ftMiniSlipBackdrop';
        backdrop.className = 'ft-mini-slip-backdrop';
        backdrop.onclick = function (e) {
            if (e.target === backdrop) hideTreeMiniVoterSlip();
        };

        const serialPad = p.serial_no ? String(p.serial_no) : '--';
        const delBadge = p.is_deleted
            ? '<span style="background:#fee2e2;color:#b91c1c;padding:1px 6px;border-radius:4px;font-size:0.68rem;font-weight:800;">विलोपित</span>'
            : '';
        const anchorBadge = p.is_anchor
            ? '<span style="background:#dbeafe;color:#1e40af;padding:1px 6px;border-radius:4px;font-size:0.68rem;font-weight:800;">मुख्य</span>'
            : '';
        const roleBadge = `<span style="background:#eef2ff;color:#4338ca;padding:2px 8px;border-radius:999px;font-size:0.72rem;font-weight:800;">${esc(p.family_role || 'सदस्य')}</span>`;

        const slipBtnHtml = onSlipFn
            ? `<button type="button" class="btn btn-outline" style="padding:4px 9px;font-size:0.74rem;background:#fff;border-color:#94a3b8;color:#0f172a;" onclick="window.hideTreeMiniVoterSlip(); ${onSlipFn}(${Number(p.id)})">📱 पूरी पर्ची</button>`
            : '';
        const treeBtnHtml = (onFamilyFn && !p.is_anchor)
            ? `<button type="button" class="btn btn-outline" style="padding:4px 9px;font-size:0.74rem;background:#eef2ff;border-color:#c7d2fe;color:#3730a3;" onclick="window.hideTreeMiniVoterSlip(); ${onFamilyFn}(${Number(p.id)})">🌳 इनका ट्री</button>`
            : '';

        backdrop.innerHTML = `
            <div class="ft-mini-slip-card" role="dialog" aria-label="मिनी वोटर स्लिप" onclick="event.stopPropagation()">
                <div class="ft-mini-slip-hdr">
                    <div style="display:flex;align-items:center;gap:6px;">
                        <span style="font-size:0.95rem;">🇮🇳</span>
                        <strong style="font-size:0.86rem;letter-spacing:0.2px;">वोटर स्लिप</strong>
                        <span style="background:rgba(255,255,255,0.18);padding:2px 7px;border-radius:999px;font-size:0.74rem;font-weight:800;">क्र० ${esc(serialPad)}</span>
                    </div>
                    <button type="button" onclick="window.hideTreeMiniVoterSlip()" aria-label="बंद करें" style="background:rgba(255,255,255,0.16);border:none;color:#fff;width:26px;height:26px;border-radius:999px;font-size:0.9rem;font-weight:800;cursor:pointer;line-height:1;">✕</button>
                </div>
                <div class="ft-mini-slip-body">
                    <div style="display:flex;align-items:center;justify-content:space-between;gap:6px;flex-wrap:wrap;">
                        <div style="font-size:1.12rem;font-weight:900;color:#0f172a;line-height:1.25;">${esc(p.name || '--')}</div>
                        <div style="display:flex;align-items:center;gap:4px;flex-wrap:wrap;">${anchorBadge}${delBadge}${roleBadge}</div>
                    </div>
                    <div class="ft-mini-slip-grid">
                        <div>
                            <div class="ft-mini-slip-cell-label">${esc(p.relation_type || 'पिता/पति')} का नाम</div>
                            <div class="ft-mini-slip-cell-val">${esc(p.relation_name || '--')}</div>
                        </div>
                        <div>
                            <div class="ft-mini-slip-cell-label">आयु / लिंग</div>
                            <div class="ft-mini-slip-cell-val">${p.age ? `${esc(p.age)} वर्ष` : '--'} • ${esc(p.gender || '--')}</div>
                        </div>
                        <div>
                            <div class="ft-mini-slip-cell-label">भाग संख्या</div>
                            <div class="ft-mini-slip-cell-val">${esc(p.part_no || '--')}</div>
                        </div>
                        <div>
                            <div class="ft-mini-slip-cell-label">क्रम संख्या</div>
                            <div class="ft-mini-slip-cell-val" style="color:#1e3a8a;">${esc(serialPad)}</div>
                        </div>
                        <div>
                            <div class="ft-mini-slip-cell-label">मकान संख्या</div>
                            <div class="ft-mini-slip-cell-val">${esc(p.house_no || '--')}</div>
                        </div>
                        <div>
                            <div class="ft-mini-slip-cell-label">EPIC नं०</div>
                            <div class="ft-mini-slip-cell-val" style="font-family:monospace;color:#1e3a8a;">${esc(p.epic_no || '--')}</div>
                        </div>
                    </div>
                    ${p.polling_station ? `<div style="margin-top:8px;font-size:0.74rem;color:#334155;line-height:1.35;"><strong>📍 मतदान स्थल:</strong> ${esc(p.polling_station)}</div>` : ''}
                    ${p.assembly ? `<div style="margin-top:3px;font-size:0.72rem;color:#64748b;"><strong>🏛️ विधानसभा:</strong> ${esc(p.assembly)}</div>` : ''}
                </div>
                <div class="ft-mini-slip-footer">
                    <span style="font-size:0.69rem;color:#64748b;font-weight:600;">बाहर क्लिक करने पर स्लिप हट जाएगी</span>
                    <div style="display:flex;gap:6px;align-items:center;">
                        ${slipBtnHtml}
                        ${treeBtnHtml}
                    </div>
                </div>
            </div>
        `;

        const rotatedPortal = document.getElementById('ftMobileRotatedPortal');
        (rotatedPortal || document.body).appendChild(backdrop);
    }

    function resetFamilyTreeRotation() {
        hideTreeMiniVoterSlip();
        const portal = document.getElementById('ftMobileRotatedPortal');
        const placeholder = document.getElementById('ftRotatePlaceholder');
        if (portal) {
            const wrap = portal.querySelector('.ft-tree-canvas-wrap');
            if (wrap) {
                wrap.classList.remove('is-rotated');
                _syncRotateButton(wrap, false);
                if (placeholder && placeholder.parentNode) {
                    placeholder.parentNode.replaceChild(wrap, placeholder);
                }
            }
            portal.remove();
        }
        if (placeholder && placeholder.parentNode) {
            placeholder.remove();
        }
        document.querySelectorAll('.ft-tree-canvas-wrap.is-rotated').forEach(w => {
            w.classList.remove('is-rotated');
            _syncRotateButton(w, false);
        });
    }

    function toggleFamilyTreeMobileRotate(triggerOrWrap, forceState) {
        ensureTreeStyles();
        let wrap = null;
        if (triggerOrWrap && triggerOrWrap.classList) {
            wrap = triggerOrWrap.classList.contains('ft-tree-canvas-wrap')
                ? triggerOrWrap
                : triggerOrWrap.closest('.ft-tree-canvas-wrap');
        }
        if (!wrap) {
            wrap = document.querySelector('.ft-printable-area .ft-tree-canvas-wrap') || document.querySelector('.ft-tree-canvas-wrap');
        }
        if (!wrap) return false;

        const currentlyRotated = wrap.classList.contains('is-rotated');
        const targetState = typeof forceState === 'boolean' ? forceState : !currentlyRotated;
        if (targetState === currentlyRotated) return targetState;

        if (!targetState) {
            resetFamilyTreeRotation();
            return false;
        }

        resetFamilyTreeRotation();
        const placeholder = document.createElement('div');
        placeholder.id = 'ftRotatePlaceholder';
        placeholder.style.display = 'none';
        if (wrap.parentNode) {
            wrap.parentNode.insertBefore(placeholder, wrap);
        }

        const portal = document.createElement('div');
        portal.id = 'ftMobileRotatedPortal';
        wrap.classList.add('is-rotated');
        _syncRotateButton(wrap, true);
        portal.appendChild(wrap);
        document.body.appendChild(portal);
        return true;
    }

    function autoRotateFamilyTreeOnMobile(panelEl) {
        if (!panelEl) return;
        const isMobilePortrait = window.innerWidth <= 768 && window.innerHeight > window.innerWidth;
        if (!isMobilePortrait) return;
        const wrap = panelEl.querySelector('.ft-tree-canvas-wrap');
        if (wrap && !wrap.classList.contains('is-rotated')) {
            toggleFamilyTreeMobileRotate(wrap, true);
        }
    }

    global.VoterFamilyTree = {
        renderAdminFamilyTreeHtml: renderAdminFamilyTreeHtml,
        toggleMobileRotate: toggleFamilyTreeMobileRotate,
        resetMobileRotate: resetFamilyTreeRotation,
        showMiniSlip: showTreeMiniVoterSlip,
        hideMiniSlip: hideTreeMiniVoterSlip,
        printTreeContainer: function (containerSelector) {
            resetFamilyTreeRotation();
            const el = document.querySelector(containerSelector);
            if (!el) return;
            const win = window.open('', '_blank', 'width=1100,height=800');
            if (!win) {
                window.print();
                return;
            }
            const styleEl = document.getElementById('voterFamilyTreeStyles');
            win.document.write(`<!DOCTYPE html><html lang="hi"><head><meta charset="UTF-8"><title>परिवार ट्री रिपोर्ट</title><style>body{font-family:sans-serif;padding:16px;} button,.ft-mini-toggle{display:none!important;} ${styleEl ? styleEl.textContent : ''}</style></head><body>${el.innerHTML}</body></html>`);
            win.document.close();
            setTimeout(() => { win.focus(); win.print(); }, 350);
        }
    };
    global.printAdminFamilyTreeView = function () {
        global.VoterFamilyTree.printTreeContainer('.ft-printable-area');
    };
    global.toggleFamilyTreeMobileRotate = toggleFamilyTreeMobileRotate;
    global.autoRotateFamilyTreeOnMobile = autoRotateFamilyTreeOnMobile;
    global.resetFamilyTreeRotation = resetFamilyTreeRotation;
    global.showTreeMiniVoterSlip = showTreeMiniVoterSlip;
    global.hideTreeMiniVoterSlip = hideTreeMiniVoterSlip;
    document.addEventListener('keydown', function (e) {
        if (e.key === 'Escape') hideTreeMiniVoterSlip();
    });
})(window);
