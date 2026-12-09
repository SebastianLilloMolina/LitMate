'use strict';

const researchPanel = document.querySelector('[data-research-panel]');
if (researchPanel) {
    async function refreshResearch() {
        if (document.hidden) return;
        try {
            const response = await fetch(researchPanel.dataset.researchPanel, {
                credentials: 'same-origin', cache: 'no-store', redirect: 'error',
            });
            if (!response.ok) return;
            const activity = new DOMParser().parseFromString(await response.text(), 'text/html')
                .getElementById('research-activity');
            const current = document.getElementById('research-activity');
            if (!activity || !current || current.contains(document.activeElement)) return;
            for (const [index, details] of current.querySelectorAll('details').entries()) {
                activity.querySelectorAll('details')[index]?.toggleAttribute('open', details.open);
            }
            current.replaceWith(activity);
        } catch {
            // Preserve the last successful reading during a temporary outage.
        }
    }
    window.setInterval(refreshResearch, 25000);
    document.addEventListener('visibilitychange', refreshResearch);
}
