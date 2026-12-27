// Ainara AI Companion Framework Project
// Copyright (C) 2025 Rubén Gómez - khromalabs.org
//
// This file is dual-licensed under:
// 1. GNU Lesser General Public License v3.0 (LGPL-3.0)
// 2. Commercial license
// (see the repo LICENSE files; this notice is preserved in all copies)

/**
 * Accumulator join rules (stt-pipeline-rework §5.3): how a dictation
 * phrase continues whatever is already in the input box. Shared by every
 * composer surface (floating bar, document composer) so dictation reads
 * the same everywhere.
 *
 * Rules:
 * - Empty box: the phrase lands as-is (no leading space).
 * - Otherwise: single-space join (never double-spacing a box that
 *   already ends in whitespace).
 * - A sentence just ended in the draft (./!/?/…): the new phrase starts
 *   capitalized — raw phrases may arrive lowercase.
 */
module.exports = function joinDictation(current, incoming) {
    if (!incoming) return current;
    if (!current) return incoming;
    const sep = /\s$/.test(current) ? '' : ' ';
    let text = incoming;
    if (/[.!?…]\s*$/.test(current)) {
        text = text.charAt(0).toUpperCase() + text.slice(1);
    }
    return current + sep + text;
};
