let initialized = false;

function init(ctx) {
    if (initialized) return;
    initialized = true;

    const config = ctx.config;
    const modifiedFields = ctx.modifiedFields;
    if (!modifiedFields.shortcuts) modifiedFields.shortcuts = new Set();

    const showInput = document.getElementById('show-shortcut');
    const hideInput = document.getElementById('hide-shortcut');
    const showDisplay = document.getElementById('show-key-display');
    const hideDisplay = document.getElementById('hide-key-display');

    // The separate push-to-talk key is retired: the show key doubles as
    // push-to-talk (summon when hidden, hold-to-talk when visible). The
    // legacy `shortcuts.trigger` config key is inert.
    if (!showInput || !hideInput || !showDisplay || !hideDisplay) {
        return;
    }

    const currentShow = config.get('shortcuts.show', 'F1');
    const currentHide = config.get('shortcuts.hide', 'Escape');

    showInput.value = currentShow;
    hideInput.value = currentHide;
    // The show key is referenced twice in the usage instructions (summon
    // and push-to-talk) — update every instance, not just the first
    document.querySelectorAll('[id="show-key-display"]').forEach(el => {
        el.textContent = currentShow;
    });
    hideDisplay.textContent = currentHide;

    function captureKey(input, displayElement) {
        input.addEventListener('focus', () => {
            input.value = 'Press a key...';
            input.classList.add('capturing');
        });

        input.addEventListener('blur', () => {
            if (input.value === 'Press a key...') {
                input.value = displayElement.textContent;
            }
            input.classList.remove('capturing');
        });

        input.addEventListener('keydown', (e) => {
            e.preventDefault();

            let keyName;
            if (e.key === ' ') {
                keyName = 'Space';
            } else if (e.key === 'Escape') {
                keyName = displayElement.textContent;
            } else {
                keyName = e.key;
            }

            if (e.ctrlKey && e.key !== 'Control') keyName = 'Ctrl+' + keyName;
            if (e.altKey && e.key !== 'Alt') keyName = 'Alt+' + keyName;
            if (e.shiftKey && e.key !== 'Shift') keyName = 'Shift+' + keyName;

            input.value = keyName;
            displayElement.textContent = keyName;
            input.blur();
        });
    }

    captureKey(showInput, showDisplay);
    captureKey(hideInput, hideDisplay);

    showInput.addEventListener('input', () => {
        showDisplay.textContent = showInput.value;
        modifiedFields.shortcuts.add('show-shortcut');
    });

    hideInput.addEventListener('input', () => {
        hideDisplay.textContent = hideInput.value;
        modifiedFields.shortcuts.add('hide-shortcut');
    });
}

function save(ctx) {
    const modifiedFields = ctx.modifiedFields;
    if (!modifiedFields.shortcuts || modifiedFields.shortcuts.size === 0) {
        return true;
    }

    try {
        const showShortcut = document.getElementById('show-shortcut').value.trim();
        const hideShortcut = document.getElementById('hide-shortcut').value.trim();

        if (showShortcut && modifiedFields.shortcuts.has('show-shortcut')) {
            ctx.config.set('shortcuts.show', showShortcut);
        }
        if (hideShortcut && modifiedFields.shortcuts.has('hide-shortcut')) {
            ctx.config.set('shortcuts.hide', hideShortcut);
        }

        ctx.config.saveConfig();
        modifiedFields.shortcuts.clear();
        return true;
    } catch (error) {
        console.error('Error saving shortcuts config:', error);
        return false;
    }
}

module.exports = { id: 'shortcuts', init, save };
