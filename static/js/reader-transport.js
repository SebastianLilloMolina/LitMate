/* Sólo lo carga el perfil optativo de cuentas. El servidor decide las cuotas. */
(() => {
    'use strict';
    document.documentElement.classList.add('lm-reader-chat');
    const nativeFetch = window.fetch.bind(window);
    function showActions(message) {
        let actions = document.getElementById('reader-actions');
        if (!actions) {
            const body = document.getElementById('floating-chat-body');
            if (!body) return;
            actions = document.createElement('div');
            actions.id = 'reader-actions';
            for (const [label, href] of [['Iniciar sesión', '/login/'], ['Crear cuenta', '/registro/'], ['Ver planes', '/suscripciones/planes/']]) {
                const link = document.createElement('a');
                link.className = 'btn btn-outline-primary btn-sm m-1';
                link.textContent = label; link.href = href;
                actions.appendChild(link);
            }
            body.appendChild(actions);
        }
        actions.hidden = false;
        const quota = document.getElementById('reader-quota');
        if (quota) quota.textContent = message;
    }
    async function refreshQuota() {
        try {
            const response = await nativeFetch('/api/cuota-ia/');
            const data = await response.json();
            const quota = document.getElementById('reader-quota');
            if (!quota) return;
            if (data.cuota) {
                const q = data.cuota;
                quota.textContent = q.plan + ': ' + q.usadas + ' utilizadas' +
                    (q.es_ilimitado ? ' · Sin límite diario' : ' · ' + q.restantes + ' disponibles') +
                    (q.invitado ? ' en total como invitado.' : ' hoy (hora de Chile).');
                if (q.renovacion) {
                    quota.textContent += ' Próxima renovación: ' + new Date(q.renovacion).toLocaleString('es-CL', {
                        timeZone: q.zona_horaria, day: '2-digit', month: '2-digit', hour: '2-digit', minute: '2-digit'
                    }) + ' (Chile).';
                }
            } else quota.textContent = data.response || '';
        } catch (_) { /* No impedir el chat por el indicador informativo. */ }
    }
    window.fetch = async (input, options) => {
        const url = new URL(typeof input === 'string' ? input : input.url, location.href);
        const query = url.origin === location.origin && url.pathname === '/chatbot_query/';
        if (query && options && typeof options.body === 'string') {
            const body = JSON.parse(options.body);
            body.request_id = body.request_id || crypto.randomUUID();
            options = {...options, body: JSON.stringify(body)};
        }
        const response = await nativeFetch(input, options);
        if (url.origin === location.origin && ['/chatbot_query/', '/chatbot_finalize/'].includes(url.pathname)) {
            if (!response.ok) {
                try {
                    const data = await response.clone().json();
                    if (['guest_limit', 'quota_exceeded', 'plan_required'].includes(data.error)) {
                        showActions(data.response);
                    }
                } catch (_) { /* El cliente existente gestiona los demás errores. */ }
            }
            void refreshQuota();
        }
        return response;
    };
    document.addEventListener('DOMContentLoaded', () => {
        void refreshQuota();
        const footer = document.getElementById('chat-footer-page');
        for (const id of ['reader-quota', 'reader-actions']) {
            const element = document.getElementById(id);
            if (footer && element && element.parentElement !== footer) {
                footer.insertBefore(element, document.getElementById('chat-form'));
            }
        }
        const scroller = document.getElementById('chat-body-page');
        if (!scroller) return;
        // Son como máximo seis tarjetas por respuesta. Evitar que la carga
        // diferida del navegador deje vacías portadas dentro del scroll anidado.
        function loadCovers() {
            scroller.querySelectorAll('.lm-chat-book-cover img[loading="lazy"]').forEach(image => { image.loading = 'eager'; });
        }
        new MutationObserver(loadCovers).observe(scroller, {childList: true, subtree: true});
        loadCovers();
        const viewport = window.visualViewport;
        const navigation = document.getElementById('mainNav');
        function resize() {
            document.documentElement.style.setProperty('--lm-viewport-height', (viewport?.height || window.innerHeight) + 'px');
            if (navigation) {
                document.documentElement.style.setProperty('--lm-chat-nav-height', navigation.getBoundingClientRect().height + 'px');
            }
        }
        if (navigation && window.ResizeObserver) new ResizeObserver(resize).observe(navigation);
        viewport?.addEventListener('resize', resize);
        window.addEventListener('resize', resize);
        resize();
    });
})();
