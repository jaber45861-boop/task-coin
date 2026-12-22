/**
 * Adsun SDK host — runs ONLY inside the sandboxed ad frame served by
 * GET /api/adsun/frame (inlined there; the app page never loads it).
 *
 * The frame has an opaque origin and gets the launch data without its
 * `hash`.  It reports progress to the app page, which only updates the
 * UI: rewards are confirmed by Adsun's server calling our backend.
 */
(function () {
    'use strict';

    var CHANNEL = 'tc-adsun';
    var SDK_URL = 'https://api.adsun.io/sdk.js';
    var SDK_TIMEOUT_MS = 15000;
    var session = null;

    function send(type, extra) {
        var message = Object.assign({}, extra, {
            channel: CHANNEL,
            session: session,
            type: type
        });
        // The app page is our only listener; nothing sent is sensitive.
        window.parent.postMessage(message, '*');
    }

    function parseLaunchData(initData) {
        var unsafe = {};
        new URLSearchParams(initData).forEach(function (value, key) {
            unsafe[key] = value;
        });
        ['user', 'receiver', 'chat'].forEach(function (key) {
            if (unsafe[key]) {
                try {
                    unsafe[key] = JSON.parse(unsafe[key]);
                } catch (error) {
                    delete unsafe[key];
                }
            }
        });
        return unsafe;
    }

    function atLeast(current, wanted) {
        var have = String(current).split('.');
        var need = String(wanted).split('.');
        for (var i = 0; i < Math.max(have.length, need.length); i++) {
            var diff = (Number(have[i]) || 0) - (Number(need[i]) || 0);
            if (diff !== 0) {
                return diff > 0;
            }
        }
        return true;
    }

    /** The part of Telegram.WebApp the SDK reads, backed by our data. */
    function telegramStub(data) {
        var noop = function () {};
        var version = String(data.version || '6.0');
        var noInset = { top: 0, bottom: 0, left: 0, right: 0 };
        return {
            initData: String(data.initData || ''),
            initDataUnsafe: parseLaunchData(String(data.initData || '')),
            platform: data.platform || 'unknown',
            version: version,
            colorScheme: data.colorScheme || 'dark',
            themeParams: data.themeParams || {},
            safeAreaInset: data.safeAreaInset || noInset,
            contentSafeAreaInset: data.contentSafeAreaInset || noInset,
            viewportHeight: window.innerHeight,
            viewportStableHeight: window.innerHeight,
            isExpanded: true,
            isFullscreen: false,
            isVersionAtLeast: function (wanted) {
                return atLeast(version, wanted);
            },
            // Ad clicks: the sandbox opens nothing; the app page does.
            openLink: function (url) {
                send('open_link', { url: String(url) });
            },
            ready: noop,
            expand: noop,
            onEvent: noop,
            offEvent: noop,
            HapticFeedback: {
                impactOccurred: noop,
                notificationOccurred: noop,
                selectionChanged: noop
            }
        };
    }

    /** Show one ad with the loaded SDK and report how it ended once. */
    function play(blockId, finish) {
        var seen = {};
        // debug is never set: production ads only.
        var controller = window.Adsun.init({ blockId: blockId });

        controller.addEventListener('onStart', function () {
            send('started');
        });
        controller.addEventListener('onReward', function () {
            seen.onReward = true;
            send('reward');
        });
        // Listening to every outcome also keeps the SDK's own popups off.
        ['onSkip', 'onComplete', 'onNotSuitable', 'onBannerNotFound',
            'onNonStopShow', 'onTooLongSession', 'onError'].forEach(function (name) {
            controller.addEventListener(name, function () {
                seen[name] = true;
            });
        });

        send('showing');
        controller.show().then(function (result) {
            // done:true also covers anti-fraud rejections, and is never a
            // reward by itself: the app page asks the server.
            if (seen.onNotSuitable) {
                finish('not_suitable');
            } else if (result && result.done) {
                finish('done');
            } else {
                finish('skipped');
            }
        }, function () {
            if (seen.onReward) {
                finish('done');
            } else if (seen.onBannerNotFound) {
                finish('no_ad');
            } else if (seen.onNonStopShow) {
                finish('too_soon');
            } else if (seen.onTooLongSession) {
                finish('session_expired');
            } else if (seen.onSkip) {
                finish('skipped');
            } else {
                finish('error');
            }
        });
    }

    function run(data) {
        var finished = false;
        function finish(outcome) {
            if (!finished) {
                finished = true;
                send('result', { outcome: outcome });
            }
        }

        window.Telegram = { WebApp: telegramStub(data) };

        var script = document.createElement('script');
        var timer = setTimeout(function () {
            finish('load_failed');
        }, SDK_TIMEOUT_MS);
        script.onload = function () {
            clearTimeout(timer);
            if (finished) {
                return;
            }
            if (!window.Adsun || typeof window.Adsun.init !== 'function') {
                finish('load_failed');
                return;
            }
            try {
                play(String(data.blockId), finish);
            } catch (error) {
                finish('error');
            }
        };
        script.onerror = function () {
            clearTimeout(timer);
            finish('load_failed');
        };
        script.src = SDK_URL;
        document.head.appendChild(script);
    }

    window.addEventListener('message', function (event) {
        var data = event.data;
        if (event.source !== window.parent || session !== null
                || !data || data.channel !== CHANNEL || data.type !== 'start') {
            return;
        }
        session = String(data.session);
        run(data);
    });

    send('frame_ready');
})();
