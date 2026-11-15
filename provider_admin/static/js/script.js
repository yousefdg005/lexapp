// دوال مساعدة للهروب والتظليل الآمن ومنع ثغرات XSS
function escapeHtml(str) {
    if (str === null || str === undefined) return '';
    return String(str)
        .replace(/&/g, '&amp;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;')
        .replace(/"/g, '&quot;')
        .replace(/'/g, '&#039;');
}

// دالة بناء التعبير النمطي (RegExp) لدعم تطبيع الأحرف والتشكيل العربي والأحرف الإنجليزية
function buildHighlightRegex(query) {
    if (!query) return null;
    const cleanQuery = query.replace(/[\u064B-\u0652\u0670\u0640]/g, '').trim();
    if (!cleanQuery) return null;

    const tashkeel = '[\\u064B-\\u0652\\u0670\\u0640]*';
    let pattern = '';

    for (let i = 0; i < cleanQuery.length; i++) {
        const ch = cleanQuery[i];
        if (/[أإآاٱ]/.test(ch)) {
            pattern += '[أإآاٱ]' + tashkeel;
        } else if (/[يى]/.test(ch)) {
            pattern += '[يى]' + tashkeel;
        } else if (/[ةه]/.test(ch)) {
            pattern += '[ةه]' + tashkeel;
        } else if (/[.*+?^${}()|[\]\\]/.test(ch)) {
            pattern += '\\' + ch;
        } else if (/\s/.test(ch)) {
            pattern += '\\s+';
        } else {
            pattern += ch.replace(/[.*+?^${}()|[\]\\]/g, '\\$&') + tashkeel;
        }
    }

    try {
        return new RegExp('(' + pattern + ')', 'gi');
    } catch (e) {
        return null;
    }
}

// تطبيق التظليل الأصفر مع الحفاظ على النص الأصلي ومنع ثغرات XSS
function applyHighlight(cell, regex) {
    if (!cell) return false;

    if (!cell.hasAttribute('data-original-text')) {
        cell.setAttribute('data-original-text', cell.textContent);
    }

    const rawText = cell.getAttribute('data-original-text');
    if (!rawText || rawText.trim() === '' || rawText.trim() === '-') {
        cell.textContent = rawText;
        return false;
    }

    if (!regex) {
        cell.textContent = rawText;
        return false;
    }

    regex.lastIndex = 0;
    let match = regex.exec(rawText);
    if (!match) {
        cell.textContent = rawText;
        return false;
    }

    let result = '';
    let lastIndex = 0;
    regex.lastIndex = 0;

    while ((match = regex.exec(rawText)) !== null) {
        const before = rawText.substring(lastIndex, match.index);
        result += escapeHtml(before);
        result += '<mark class="search-highlight">' + escapeHtml(match[0]) + '</mark>';
        lastIndex = match.index + match[0].length;

        if (match[0].length === 0) {
            regex.lastIndex++;
        }
    }

    result += escapeHtml(rawText.substring(lastIndex));
    cell.innerHTML = result;
    return true;
}

document.addEventListener('DOMContentLoaded', function() {
    // إخفاء إشعارات الفلاش المؤقتة فقط (.alert-dismissible) بعد 5 ثوانٍ دون إخفاء التنبيهات الثابتة
    setTimeout(function() {
        const flashAlerts = document.querySelectorAll('.alert.alert-dismissible');
        flashAlerts.forEach(function(alertEl) {
            if (typeof bootstrap !== 'undefined' && bootstrap.Alert) {
                const bsAlert = bootstrap.Alert.getOrCreateInstance(alertEl);
                bsAlert.close();
            } else {
                alertEl.style.display = 'none';
            }
        });
    }, 5000);

    // 1. البحث والتصفية في صفحة القاموس العام (dictionary.html)
    const searchInput = document.getElementById('searchInput');
    const subjectFilter = document.getElementById('subjectFilter');
    const visibleCountBadge = document.getElementById('dictionaryVisibleCount');

    function filterDictionaryRows() {
        const query = searchInput ? searchInput.value.trim() : '';
        const selectedSubj = subjectFilter ? subjectFilter.value.trim() : '';
        const regex = buildHighlightRegex(query);
        const rows = document.querySelectorAll('.term-row');
        let visibleCount = 0;

        rows.forEach(function(row) {
            const enCell = row.querySelector('.en-term');
            const arCell = row.querySelector('.ar-term');
            const defCell = row.querySelector('.def-term');
            const rowSubj = (row.getAttribute('data-subject') || '').trim();

            const subjMatch = !selectedSubj || rowSubj === selectedSubj;

            if (!query) {
                applyHighlight(enCell, null);
                applyHighlight(arCell, null);
                applyHighlight(defCell, null);
                row.style.display = subjMatch ? "" : "none";
                if (subjMatch) visibleCount++;
                return;
            }

            const enMatch = applyHighlight(enCell, regex);
            const arMatch = applyHighlight(arCell, regex);
            const defMatch = applyHighlight(defCell, regex);

            if ((enMatch || arMatch || defMatch) && subjMatch) {
                row.style.display = "";
                visibleCount++;
            } else {
                row.style.display = "none";
            }
        });

        if (visibleCountBadge) {
            visibleCountBadge.textContent = visibleCount;
        }
    }

    if (searchInput) searchInput.addEventListener('input', filterDictionaryRows);
    if (subjectFilter) subjectFilter.addEventListener('change', filterDictionaryRows);

    // 2. البحث والتصفية في جدول المصطلحات المعتمدة بلوحة المحرر (editor.html)
    const approvedSearch = document.getElementById('approvedSearch');
    const approvedSubjectFilter = document.getElementById('approvedSubjectFilter');

    function filterEditorRows() {
        const query = approvedSearch ? approvedSearch.value.trim() : '';
        const selectedSubj = approvedSubjectFilter ? approvedSubjectFilter.value.trim() : '';
        const regex = buildHighlightRegex(query);
        const rows = document.querySelectorAll('#approvedTable .approved-row');

        rows.forEach(function(row) {
            const enCell = row.querySelector('.approved-english');
            const arCell = row.querySelector('.approved-arabic');
            const defCell = row.querySelector('.approved-definition');
            const rowSubj = (row.getAttribute('data-subject') || '').trim();

            const subjMatch = !selectedSubj || rowSubj === selectedSubj;

            if (!query) {
                applyHighlight(enCell, null);
                applyHighlight(arCell, null);
                applyHighlight(defCell, null);
                row.style.display = subjMatch ? "" : "none";
                if (!subjMatch) {
                    const cb = row.querySelector('.approved-checkbox');
                    if (cb) cb.checked = false;
                }
                return;
            }

            const enMatch = applyHighlight(enCell, regex);
            const arMatch = applyHighlight(arCell, regex);
            const defMatch = applyHighlight(defCell, regex);

            if ((enMatch || arMatch || defMatch) && subjMatch) {
                row.style.display = "";
            } else {
                row.style.display = "none";
                // إلغاء تحديد الصفوف المخفية لمنع حذفها بالخطأ عند استخدام "حذف المحدد"
                const cb = row.querySelector('.approved-checkbox');
                if (cb) cb.checked = false;
            }
        });
    }

    if (approvedSearch) approvedSearch.addEventListener('input', filterEditorRows);
    if (approvedSubjectFilter) approvedSubjectFilter.addEventListener('change', filterEditorRows);
});

function confirmAction(message) {
    return confirm(message);
}
