/**
 * Entry interstitial («إعلان الدخول») — placement `miniapp_entry`
 * --------------------------------------------------------------
 * One Adsun Interstitial when the Mini App opens, before the app and its
 * tasks can be used.  The Ad Placement Manager (ad-placements.js) runs
 * it with its own server setting (ADSUN_INTERSTITIAL_BLOCK_ID), blocking
 * screen and limits.  It never credits, checks or promises money.
 */
const EntryAd = (() => {
    function start() {
        // Without the manager the app simply opens.
        if (typeof AdPlacements !== 'undefined') {
            AdPlacements.run('miniapp_entry');
        }
    }

    return { start };
})();
