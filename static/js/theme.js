/* Applies the saved light/dark choice before the page paints (load this in
   <head>, not deferred), and exposes toggleTheme() for the toolbar button.
   With nothing saved, the page follows the device's own setting. */
(function () {
    var KEY = 'itegeko-theme';
    var root = document.documentElement;
    try {
        var saved = localStorage.getItem(KEY);
        if (saved === 'light' || saved === 'dark') root.setAttribute('data-theme', saved);
    } catch (e) { /* storage blocked: follow the system setting */ }

    function current() {
        var t = root.getAttribute('data-theme');
        if (t) return t;
        return window.matchMedia && window.matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light';
    }

    window.toggleTheme = function () {
        var next = current() === 'dark' ? 'light' : 'dark';
        root.setAttribute('data-theme', next);
        try { localStorage.setItem(KEY, next); } catch (e) {}
        var meta = document.querySelector('meta[name="theme-color"]');
        if (meta) meta.setAttribute('content', next === 'dark' ? '#1f1e1c' : '#faf9f5');
    };
})();
