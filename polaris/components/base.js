// Ainara AI Companion Framework Project
// Copyright (C) 2025 Rubén Gómez - khromalabs.org
//
// This file is dual-licensed under:
// 1. GNU Lesser General Public License v3.0 (LGPL-3.0)
//    (See the included LICENSE_LGPL3.txt file or look into
//    <https://www.gnu.org/licenses/lgpl-3.0.html> for details)
// 2. Commercial license
//    (Contact: rgomez@khromalabs.org for licensing options)
//
// You may use, distribute and modify this code under the terms of either license.
// This notice must be preserved in all copies or substantial portions of the code.
//
// This program is distributed in the hope that it will be useful,
// but WITHOUT ANY WARRANTY; without even the implied warranty of
// MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See the GNU
// Lesser General Public License for more details.

const { shell, clipboard } = require('electron');
const { marked } = require('marked');
const DOMPurify = require('dompurify');
const Tablesort = require('tablesort');
const ConfigManager = require('../framework/config');

class BaseComponent extends HTMLElement {
    constructor() {
        super();
        this.attachShadow({ mode: 'open' });
        this.state = {};
        this._eventHandlers = new Map();
        this.config = new ConfigManager();

        // Open external links in the default browser
        this.delegate('click', 'a', (event, target) => {
            const href = target.getAttribute('href');
            if (href && (href.startsWith('http://') || href.startsWith('https://'))) {
                event.preventDefault();
                shell.openExternal(href);
            }
        });

        // Message-artifacts section (reserved 'artifacts' skill result
        // field): mechanical artifacts — report files, article URLs —
        // rendered from the persisted _orakle_message_artifacts_ record
        // (legacy _orakle_message_links_ records render identically).
        // Local files
        // open via shell.openPath (no navigation); http(s) rides the
        // generic external-link handler above. Framework-written
        // records, so the values are trustworthy — still entity-escaped
        // at render time like every other mechanical surface.
        this.delegate('click', 'a[data-file-path]', (event, target) => {
            event.preventDefault();
            const p = target.getAttribute('data-file-path');
            if (p) {
                shell.openPath(p);
            }
        });

        // Code-block "Copy" buttons (generated markdown): use Electron's sync
        // clipboard API — navigator.clipboard silently fails when the window
        // is unfocused. Delegated so it works for dynamically injected blocks.
        this.delegate('click', '.copy-btn', (event, target) => {
            const code = target.nextElementSibling?.textContent || '';
            if (code) {
                clipboard.writeText(code);
            }
            target.textContent = 'Done!';
            setTimeout(() => (target.textContent = 'Copy'), 1200);
        });

        // TODO Replace local markdown processing with marked
        // // Configure marked
        // marked.setOptions({
        //     gfm: true,
        //     breaks: true,
        // });
    }

    // Utility methods
    assert(condition, message) {
        if (!condition) {
            throw new Error(`Fatal ${this.constructor.name} Error: ${message}`);
        }
        return condition;
    }

    async requireFetch(url) {
       console.log('Attempting to fetch:', url);
         try {
             const response = await fetch(url);
             console.log('Fetch response:', response.status, response.statusText);
             if (!response.ok) {
                 throw new Error(`Failed to fetch ${url}: ${response.status} ${response.statusText}`);
             }
             return response;
         } catch (error) {
             console.error('Fetch error details:', error);
             throw error;
         }
    }

    async loadStyles(cssPath) {
        const styleSheet = new CSSStyleSheet();
        const css = await (await this.requireFetch(cssPath)).text();
        styleSheet.replaceSync(css);
        this.shadowRoot.adoptedStyleSheets = [styleSheet];
        return styleSheet;
    }

    requireTemplate(templateId) {
        return this.assert(
            document.getElementById(templateId),
            `Template #${templateId} not found in document`
        );
    }

    // Error handling
    showError(error) {
        console.error(`${this.constructor.name} Stack:`, error.stack);
        this.emitEvent('error', { error: error.message });

        this.shadowRoot.innerHTML = `
            <div style="color: red; padding: 10px; border: 1px solid red; border-radius: 4px;">
                ${error.message}
            </div>
        `;
    }

    // Event handling
    emitEvent(eventName, detail = {}) {
        const fullEventName = `${this.constructor.name.toLowerCase()}-${eventName}`;
        this.dispatchEvent(new CustomEvent(fullEventName, {
            detail,
            bubbles: true,
            composed: true
        }));
    }

    delegate(eventName, selector, handler) {
        const wrappedHandler = (event) => {
            const target = event.target.closest(selector);
            if (target) {
                handler.call(this, event, target);
            }
        };

        this.shadowRoot.addEventListener(eventName, wrappedHandler);

        // Store for cleanup
        if (!this._eventHandlers.has(eventName)) {
            this._eventHandlers.set(eventName, new Map());
        }
        this._eventHandlers.get(eventName).set(selector, wrappedHandler);
    }

    // State management
    setState(newState) {
        const oldState = { ...this.state };
        this.state = { ...this.state, ...newState };

        this.stateChanged(this.state, oldState);
        this.render();

        this.emitEvent('state-changed', {
            newState: this.state,
            oldState
        });
    }

    // stateChanged(newState, oldState) {
    stateChanged() {
        // Override in child classes if needed
    }

    // Lifecycle methods
    disconnectedCallback() {
        // Clean up event listeners
        this._eventHandlers.forEach((handlersMap, eventName) => {
            handlersMap.forEach((handler) => {
                this.shadowRoot.removeEventListener(eventName, handler);
            });
        });
        this._eventHandlers.clear();

        this.cleanup();
    }

    cleanup() {
        // Override in child classes if needed
    }

    // Slot management
    getSlotContent(slotName) {
        const slot = this.shadowRoot.querySelector(`slot[name="${slotName}"]`);
        return slot?.assignedElements() || [];
    }

    // Template rendering - override in child classes
    render() {
        throw new Error('Component must implement render method');
    }

    renderSortableTable(markdownTable) {
        const html = marked.parse(markdownTable);
        const tempDiv = document.createElement('div');
        tempDiv.innerHTML = html;
        const table = tempDiv.querySelector('table');
        if (!table) return '<p>No table found in markdown.</p>';

        // Mark this as a sortable table and add data-sort to headers
        table.classList.add('sortable-table');
        const headers = table.querySelectorAll('th');
        headers.forEach((th, index) => {
            th.setAttribute('data-sort', `col-${index}`);
            th.classList.add('sortable-header'); // For styling/click targeting
        });

        // Add zebra classes
        const rows = table.querySelectorAll('tbody tr, tr:not(:first-child)');
        rows.forEach((row, index) => {
            if (index % 2 === 0) row.classList.add('zebra-even');
            else row.classList.add('zebra-odd');
        });

        // Return enhanced HTML ready for later JS initialization
        return table.outerHTML;
    }

    // Initialize all sortable tables once DOM is ready
    initAllSortableTables() {
        // Find all shadow roots and search inside them
        const allShadowHosts = document.querySelectorAll('*');
        let totalTables = 0;

        allShadowHosts.forEach(host => {
            if (host.shadowRoot) {
                const tables = host.shadowRoot.querySelectorAll('.sortable-table');
                console.log(`Found ${tables.length} tables in shadow root of`, host);
                totalTables += tables.length;

                tables.forEach(table => {
                    if (!table._tablesortInitialized) {
                        new Tablesort(table, { asc: '▲', desc: '▼' });
                    }
                });
            }
        });

        console.log(`Total tables initialized: ${totalTables}`);
    }

    parseMarkdown(text, isChatLog = false) {
        if (isChatLog) {
            // Split by timestamp pattern to process messages individually
            // Pattern looks for `HH:MM:SS` **U:** or **A:**
            // We use lookahead to split without consuming the delimiter
            const parts = text.split(/(?=`\d{2}:\d{2}:\d{2}` \*\*[UA]:\*\*)/);
            return parts.map(part => {
                try {
                    const html = this._processMarkdownBlock(part, true);
                    // Role-tagged block wrapper: every chat-history message
                    // becomes its own block element carrying a role class,
                    // so the document view can style user turns apart from
                    // assistant ones. The role letter comes from the
                    // framework-written history header (ChatMemory's
                    // format_messages_to_markdown) — trusted mechanical
                    // input, never model-authored. Preamble fragments
                    // (the day heading, leading blanks before the first
                    // message) match no header and render unwrapped.
                    const role = part.match(/^`\d{2}:\d{2}:\d{2}` \*\*([UA]):\*\*/);
                    if (!role) {
                        return html;
                    }
                    const roleClass = role[1] === 'U' ? 'user' : 'assistant';
                    return `<div class="history-msg history-msg-${roleClass}">${html}</div>`;
                } catch (error) {
                    console.error('Error parsing chat log part:', error);
                    return `<div class="parse-error">${this.sanitizeText(part)}</div>`;
                }
            }).join('');
        }
        return this._processMarkdownBlock(text, isChatLog);
    }

    _processMarkdownBlock(text, isChatLog = false) {
         // Store code blocks temporarily
        const codeBlocks = [];
        let blockIndex = 0;

        // Sanitize HTML to prevent XSS attacks
        text = this.sanitizeText(text);

        // Blocks extracted to prevent markdown parsing on them
        // Extract ORAKLE skills blocks
        text = text.replace(/_orakle_loading_signal_\|([^ \n]+)/gm, (text,skill) => {
            codeBlocks.push(`<span class="orakle-skill" title="Orakle Skill">${skill}</span>`);
            return `%%CODEBLOCK${blockIndex++}%%`;
        });

        // Command trace records: the persisted trace of an executed
        // command (_orakle_command_trace_|skill_id|query[|facts][|src]).
        // Rendered as the same skill pill as the legacy loading-signal
        // markers, with the executed query in the tooltip — fields
        // after the query (mechanical facts, the command-echo src blob)
        // stay out of the tooltip. Framework-written (model-authored
        // imitations are killed by the guardrail), so what is rendered
        // here is trustworthy.
        text = text.replace(/_orakle_command_trace_\|([^|\n]+)\|([^|\n]+)(?:\|[^\n]+)?/gm, (text, skill, query) => {
            const tooltip = query.replace(/"/g, "&quot;").replace(/\s+/g, " ").trim();
            codeBlocks.push(`<span class="orakle-skill" title="Orakle command: ${tooltip}">${skill}</span>`);
            return `%%CODEBLOCK${blockIndex++}%%`;
        });

        // Mechanical-record escape helper: entity-escapes untrusted
        // content before it enters rendered HTML. Defined before every
        // consumer below (trail records, message artifacts). Quotes are
        // escaped too so values are safe in attribute positions
        // (href, data-file-path) as well as text nodes.
        const escapeTrail = (s) =>
            String(s || '')
                .replace(/&/g, '&amp;')
                .replace(/</g, '&lt;')
                .replace(/>/g, '&gt;')
                .replace(/"/g, '&quot;');

        // Consent-card mechanical records (#26 P2): rendered as
        // receipts, never raw — the history view is for final users.
        // The markers are framework-written (model output is killed by
        // the guardrail), so what is rendered here is trustworthy.
        text = text.replace(/_orakle_consent_card_\|([A-Za-z0-9_]+)/gm, () => {
            codeBlocks.push(
                `<span class="consent-record consent-card-record">Authorization requested</span>`
            );
            return `%%CODEBLOCK${blockIndex++}%%`;
        });

        // Mechanical artifacts/sources records (shared renderer):
        // a clickable section — entries stay in history, one click
        // away, never spoken. Payload is the framework-normalized
        // entry list ({target, kind, label}); labels: skill-supplied
        // (+ domain for URLs) → basename for files → full host+path
        // for URLs (never domain-only). Artifacts (🔗) are produced
        // deliverables; sources (📚 SOURCES) are the model-curated
        // references the answer draws on. Framework-written records
        // rendered through the same escape as trail bodies.
        const hostOf = (t) => {
            const m = String(t).match(/^https?:\/\/([^/?#]+)/i);
            // www. stripped for the label: "Title (wired.com)".
            return m ? m[1].replace(/^www\./i, '') : '';
        };
        const renderArtifactRecord = (prefix) => (text, payload) => {
            let entries;
            try {
                entries = JSON.parse(payload);
            } catch {
                return '';
            }
            if (!Array.isArray(entries)) {
                return '';
            }
            const items = entries
                .map((entry) => {
                    if (
                        !entry ||
                        typeof entry.target !== 'string' ||
                        !entry.target.trim()
                    ) {
                        return null;
                    }
                    const target = entry.target.trim();
                    const safe = escapeTrail(target);
                    const safeLabel = escapeTrail(entry.label || '');
                    const isFile = entry.kind
                        ? entry.kind !== 'url'
                        : !/^https?:\/\//i.test(target);
                    let label;
                    if (safeLabel) {
                        // Skill-supplied label; URLs keep the domain
                        // visible next to it: "Title (wired.com)".
                        label = isFile
                            ? safeLabel
                            : `${safeLabel} (${escapeTrail(hostOf(target))})`;
                    } else if (isFile) {
                        label = safe.split('/').filter(Boolean).pop() || safe;
                    } else {
                        // No skill label: never domain-only — show
                        // host + path, truncated when very long.
                        label = safe.replace(/^https?:\/\//i, '');
                        if (label.length > 72) {
                            label = label.slice(0, 71) + '…';
                        }
                    }
                    if (isFile) {
                        return `<a href="#" data-file-path="${safe}" class="message-link message-link-file">${label}</a>`;
                    }
                    return `<a href="${safe}" class="message-link">${label}</a>`;
                })
                .filter(Boolean);
            if (!items.length) {
                return '';
            }
            codeBlocks.push(
                `<span class="message-links"><span class="message-links-header">${prefix}</span>${items.join('')}</span>`
            );
            return `%%CODEBLOCK${blockIndex++}%%`;
        };
        text = text.replace(
            /_orakle_message_artifacts_\|([^\n]+)/gm,
            renderArtifactRecord('🔗 ARTIFACTS')
        );
        text = text.replace(
            /_orakle_message_sources_\|([^\n]+)/gm,
            renderArtifactRecord('📚 SOURCES')
        );

        // Legacy message-links records (_orakle_message_links_|url|url,
        // pre-rename history): same rendering contract as artifacts
        // above, pipe-joined payload. Values are percent-safe (the
        // framework encoded '|' as %7C). Kept only so older history
        // keeps rendering; new records always use the artifacts form.
        text = text.replace(
            /_orakle_message_links_\|([^\n]+)/gm,
            (text, joined) => {
                const links = joined
                    .split('|')
                    .map((s) => s.trim())
                    .filter(Boolean)
                    .map((s) => s.replace(/%7C/g, '|'));
                if (!links.length) {
                    return '';
                }
                const items = links.map((link) => {
                    const safe = escapeTrail(link);
                    const isFile = !/^https?:\/\//i.test(link);
                    let label;
                    if (isFile) {
                        label = safe.split('/').filter(Boolean).pop() || safe;
                    } else {
                        // Never domain-only: show host + path, truncated
                        // when very long (same fallback as artifacts).
                        label = safe.replace(/^https?:\/\//i, '');
                        if (label.length > 72) {
                            label = label.slice(0, 71) + '…';
                        }
                    }
                    if (isFile) {
                        return `<a href="#" data-file-path="${safe}" class="message-link message-link-file">${label}</a>`;
                    }
                    return `<a href="${safe}" class="message-link">${label}</a>`;
                });
                codeBlocks.push(
                    `<span class="message-links"><span class="message-links-header">🔗 ARTIFACTS</span>${items.join('')}</span>`
                );
                return `%%CODEBLOCK${blockIndex++}%%`;
            }
        );
        text = text.replace(
            /_orakle_consent_decision_\|([A-Za-z0-9_]+)\|(approved|denied|dismissed)/gm,
            (text, id, outcome) => {
                const labels = {
                    approved: 'Analysis authorized',
                    denied: 'Analysis declined',
                    dismissed: 'Offer dismissed',
                };
                codeBlocks.push(
                    `<span class="consent-record consent-decision-${outcome}">${labels[outcome]}</span>`
                );
                return `%%CODEBLOCK${blockIndex++}%%`;
            }
        );

        // Offload digest trail records (#37): the digest body follows
        // the marker as a fenced note; the marker line renders as a
        // receipt pill naming what was recorded. Framework-written
        // (model output is killed by the guardrail), so the hoisted
        // title is trustworthy — and already HTML-escaped with the
        // rest of the text before this pass.
        // Agent + digest report trails (#37/#35): marker + fenced body
        // rendered as a record pill and a COLLAPSED report — the trail
        // keeps the evidence in history without wall-of-text dumps; the
        // conversation carries only the interpretation. Bodies are
        // untrusted content: entity-escaped, never raw HTML.
        const trailRecord = (pillHtml, body) => {
            const safeBody = escapeTrail(body);
            codeBlocks.push(
                pillHtml +
                    '<details class="trail-details"><summary>View report</summary>' +
                    `<pre class="trail-body">${safeBody}</pre></details>`
            );
            return `%%CODEBLOCK${blockIndex++}%%`;
        };

        text = text.replace(
            /_orakle_offload_digest_\|([a-f0-9]+)(?:\|([^\n|]*))?\n```\n([\s\S]*?)\n```/g,
            (text, key, title, body) => {
                const safeTitle = escapeTrail(title);
                const label = safeTitle
                    ? `Analysis recorded: ${safeTitle}`
                    : 'Analysis recorded';
                return trailRecord(
                    `<span class="consent-record offload-digest-record">${label}</span>`,
                    body
                );
            }
        );

        // Fallback for digest markers whose body is missing/malformed:
        // the pill alone, body dropped (nothing unrendered leaks).
        text = text.replace(
            /_orakle_offload_digest_\|[a-f0-9]+(?:\|([^\n|]*))?/gm,
            (text, title) => {
                const safeTitle = escapeTrail(title);
                const label = safeTitle
                    ? `Analysis recorded: ${safeTitle}`
                    : 'Analysis recorded';
                codeBlocks.push(
                    `<span class="consent-record offload-digest-record">${label}</span>`
                );
                return `%%CODEBLOCK${blockIndex++}%%`;
            }
        );

        // Mechanical status signals (#37 generated-guidance seam): the
        // fail-to-signal fallback when a guidance generation fails —
        // a framework-composed status pill, never speech. Framework-
        // written markers only (model output is killed by the
        // guardrail), same trust basis as the consent records.
        // Run-journal progress markers (#26/#35) are transformed too:
        // they are framework-written records that must never appear as
        // raw text in a transcript (live ones ride the signal channel
        // and never persist; older transcripts may carry the leak).
        text = text.replace(
            /_orakle_status_\|([a-z_]+)/gm,
            (text, kind) => {
                const labels = {
                    oversized_result: 'Data too large to read in one pass',
                    approved_analysis_failed: 'Analysis did not complete',
                    request_failed: 'Could not handle that request',
                    app_data_invalid: 'App returned unreadable data',
                    consent_denied: 'Analysis declined',
                    agent_cancelled: 'Agent run stopped',
                    chat_cancelled: 'Answer stopped',
                };
                const label = labels[kind] || 'Notice';
                codeBlocks.push(
                    `<span class="consent-record orakle-status-record orakle-status-${kind}">${label}</span>`
                );
                return `%%CODEBLOCK${blockIndex++}%%`;
            }
        );

        // Run-journal progress records (#26/#35): framework-written step
        // markers (run_id|label, or label-only in the pre-#35 format).
        // Rendered as pills, never raw text — the live channel is the
        // com-ring signal; these are the transcript's honest trail.
        text = text.replace(
            /_orakle_agent_progress_\|([^\n|]+)(?:\|([^\n]*))?/gm,
            (text, runId, label) => {
                const step = (label || '').trim();
                codeBlocks.push(
                    `<span class="consent-record agent-progress-record">${
                        step ? `Agent: ${escapeTrail(step)}` : 'Agent step'
                    }</span>`
                );
                return `%%CODEBLOCK${blockIndex++}%%`;
            }
        );

        // Agent report trail (#35): the skill-agent's dossier persists
        // as evidence; collapsed like the digest trail.
        text = text.replace(
            /_orakle_agent_dossier_(?:\|([^\n]*))?\n```\n([\s\S]*?)\n```/g,
            (text, title, body) => {
                const safeTitle = title ? escapeTrail(title) : '';
                const label = safeTitle
                    ? `Report recorded: ${safeTitle}`
                    : 'Report recorded';
                return trailRecord(
                    `<span class="consent-record agent-dossier-record">${label}</span>`,
                    body
                );
            }
        );
        text = text.replace(
            /_orakle_agent_dossier_(?:\|[^\n]*)?/gm,
            () => {
                codeBlocks.push(
                    `<span class="consent-record agent-dossier-record">Report recorded</span>`
                );
                return `%%CODEBLOCK${blockIndex++}%%`;
            }
        );

        // Extract ORAKLE data blocks
        text = text.replace(/_orakle_nexus_data_\|([^\n]+)/gm, (text, skill) => {
            try {
                const orakleUrl = this.config.get('orakle.api_url');
                const json = JSON.parse(skill);

                // Render inline ceiling (#26 P2, §6.8): payloads above
                // the inline ceiling are stored as persistent render
                // blobs; the transcript carries data_ref + preview and
                // the frame hydrates by id at render time (via the
                // document-view attachment resolver). ChatMemory never
                // held the bytes, so replay cannot inline them either.
                if (json.data_ref && !json.data) {
                    const refSrc = `${orakleUrl}${json.component_path}`;
                    const refOutput = `<iframe class='nexus-frame' src='${refSrc}' data-nexus-ref='${json.data_ref}' sandbox='allow-scripts allow-same-origin allow-forms'></iframe>`;
                    codeBlocks.push(refOutput);
                    return `%%CODEBLOCK${blockIndex++}%%`;
                }

                // Encode data to be safe in HTML attribute
                const encodedData = encodeURIComponent(JSON.stringify(json.data));
                const src = `${orakleUrl}${json.component_path}`;
                
                const output = `<iframe class='nexus-frame' src='${src}' data-nexus-data='${encodedData}' sandbox='allow-scripts allow-same-origin allow-forms'></iframe>`;
                codeBlocks.push(output);
            } catch (error) {
                console.error('Error details:', error);
            }
            return `%%CODEBLOCK${blockIndex++}%%`;
        });

        if (isChatLog) {
            // generate links in the format expected by the chat log view
            text = text.replace(/```([^ \n]*)([\s\S]*?)```/gm, (match, codetype, content) => {
                // TODO Disabled markdown table process by now
                // if (this.isMarkdownTable(content)) {
                //     let html_content = this.renderSortableTable(content);
                //     codeBlocks.push(`<div class="code-block-wrapper">
                //     <span class="code-type">markdown2html</span>
                //     <button class="copy-btn" onclick="navigator.clipboard.writeText(this.nextElementSibling.textContent)">Copy</button>
                //     <div>${html_content}</div>
                // </div>`);
                codeBlocks.push(`<div class="code-block-wrapper">
                    <span class="code-type">${codetype}</span>
                    <button class="copy-btn">Copy</button>
                    <code>${content}</code>
                </div>`);
                return `%%CODEBLOCK${blockIndex++}%%`;
            });
            // Extract and replace single backtick inline code
            text = text.replace(/`([\s\S]*?)`/gm, (match, content) => {
                codeBlocks.push(`<div class="code-block-wrapper-inline">
                    <code>${content}</code>
                </div>`);
                return `%%CODEBLOCK${blockIndex++}%%`;
            });
            // Process links
            text = text.replace(
                /(http(s)?:\/\/.)(www\.)?[-a-zA-Z0-9@:%._+~#=]{2,256}\.[a-z]{2,6}\b([-a-zA-Z0-9@:%_+.~#?&//=]*)/gm, (match) => {
                let link = isChatLog ?
                    `<a href="${match}">${match}</a>` :
                    match;
                codeBlocks.push(link);
                return `%%CODEBLOCK${blockIndex++}%%`;
            });
        }

        // Extract and replace triple backtick code blocks
        // Define patterns as an array of [regex, replacement] pairs
        const markdownPatterns = [
            [/\*\*(.*?)\*\*|__(.*?)__/gm, '<strong>$1$2</strong>'], // Bold
            [/\*(.*?)\*|_(.*?)_/gm, '<em>$1$2</em>'], // Italic
            [/\n/gm, '<br>'], // Line breaks (CR)
            [/^### (.*?)\n/gm, '<h3>$1</h3>'], // H3
            [/^## (.*?)\n/gm, '<h2>$1</h2>'], // H2
            [/^# (.*?)\n/gm, '<h1>$1</h1>'], // H1
        ];

        // Apply all replacements efficiently
        text = markdownPatterns.reduce((acc, [pattern, repl]) => {
            return acc.replace(pattern, repl);
        }, text);

        // Restore code blocks
        text = text.replace(/%%CODEBLOCK(\d+)%%/g, (match, index) => {
            return codeBlocks[parseInt(index)];
        });

        // TODO Replace markdown processing with marked (?)
        // text = marked.parse(text);

        return text;
    }

    sanitizeText(text) {
        return DOMPurify.sanitize(text);
    }

    // Function to detect if content is a markdown table
    isMarkdownTable(content) {
      // Clean up whitespace and normalize line endings
      const lines = content.trim().split(/\r?\n/).filter(line => line.trim());

      if (lines.length < 3) return false; // Need at least header, separator, and one row

      // Check header: starts with | and has pipes separating columns
      const header = lines[0].trim();
      if (!header.startsWith('|') || !header.endsWith('|')) return false;

      // Check separator row: |---| patterns (allow spaces around dashes)
      const separator = lines[1].trim();
      if (!separator.startsWith('|') || !separator.endsWith('|')) return false;
      const hasDashes = separator.split('|').slice(1, -1).every(cell =>
        cell.trim().split('-').length > 1 || cell.trim().includes('---')
      );
      if (!hasDashes) return false;

      // Check data rows: similar pipe structure to header
      const dataRows = lines.slice(2);
      if (dataRows.length === 0) return false;

      const colCount = header.split('|').length - 1; // Account for edge pipes
      return dataRows.every(row => {
        const trimmed = row.trim();
        return trimmed.startsWith('|') && trimmed.endsWith('|') &&
               trimmed.split('|').length - 1 === colCount;
      });
    }
}


module.exports = BaseComponent;
