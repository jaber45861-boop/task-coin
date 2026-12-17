/**
 * Telegram WebApp Integration Module
 * Handles initialization and theme synchronization
 */
const TelegramApp = (() => {
    let tg = null;
    let user = null;

    /**
     * Initialize the Telegram WebApp
     */
    function init() {
        if (typeof window.Telegram === 'undefined' || !window.Telegram.WebApp) {
            console.warn('Telegram WebApp SDK not available');
            return false;
        }

        tg = window.Telegram.WebApp;
        
        // Ready signal to Telegram
        tg.ready();
        
        // Expand to full height
        tg.expand();
        
        // Apply theme
        applyTheme();
        
        // Get user info
        user = tg.initDataUnsafe?.user || null;
        
        // Listen for theme changes
        tg.onEvent('themeChanged', applyTheme);
        
        return true;
    }

    /**
     * Apply the app's theme.
     *
     * The Mini App owns a FIXED brand theme (black & gold), so the
     * Telegram theme parameters are no longer copied over the palette:
     * doing that replaced the gold accents with whatever button colour
     * the user's Telegram client happened to use, and the interface
     * stopped matching the approved design.  Only the light/dark flag is
     * synced, and the client chrome (header/background) is asked to match
     * the brand black so the Telegram frame blends with the app.
     */
    function applyTheme() {
        if (!tg) return;

        const isDark = tg.colorScheme === 'dark';
        document.body.classList.toggle('dark', isDark);

        try {
            if (typeof tg.setHeaderColor === 'function') {
                tg.setHeaderColor('#070502');
            }
            if (typeof tg.setBackgroundColor === 'function') {
                tg.setBackgroundColor('#070502');
            }
        } catch (error) {
            // Older Telegram clients do not implement these calls — the
            // CSS theme still applies, so this is not an error state.
        }
    }

    /**
     * Get the current user info
     */
    function getUser() {
        return user;
    }

    /**
     * Get the WebApp instance
     */
    function getWebApp() {
        return tg;
    }

    /**
     * Get the init data for backend authentication
     */
    function getInitData() {
        return tg?.initData || '';
    }

    return {
        init,
        applyTheme,
        getUser,
        getWebApp,
        getInitData
    };
})();
