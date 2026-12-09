(() => {
    const social = document.querySelector('.lm-social');
    if (!social) return;

    social.addEventListener('submit', async event => {
            const form = event.target;
            if (!form.matches('[data-like-form]')) return;
            event.preventDefault();
            const button = form.querySelector('button');
            if (button.disabled) return;
            button.disabled = true;
            let feedback = form.querySelector('[role=status]');
            if (!feedback) {
                feedback = document.createElement('span');
                feedback.setAttribute('role', 'status');
                form.appendChild(feedback);
            }
            feedback.textContent = '';
            try {
                const data = new URLSearchParams(new FormData(form));
                data.set('action', button.value);
                const response = await fetch(form.getAttribute('action'), { method: 'POST', body: data,
                    headers: { Accept: 'application/json' } });
                if (!response.ok || !response.headers.get('content-type')?.includes('application/json')) {
                    throw Error('No pudimos actualizar el corazón. Comprueba tu sesión e inténtalo otra vez.');
                }
                const result = await response.json();
                button.value = result.liked ? 'remove' : 'add';
                button.setAttribute('aria-pressed', String(result.liked));
                button.setAttribute('aria-label', result.liked ? 'Quitar Me gusta' : 'Me gusta');
                button.querySelector('[data-heart]').textContent = result.liked ? '♥' : '♡';
                button.querySelector('[data-like-count]').textContent = result.count;
                if (!result.liked && data.get('action') === 'add') {
                    feedback.textContent = 'Habilita tu perfil público en Configuración para participar.';
                }
            } catch (error) { feedback.textContent = error.message; }
            finally { button.disabled = false; }
    });
    for (const link of social.querySelectorAll('[data-reply-to]')) {
        link.addEventListener('click', () => {
            const input = social.querySelector('#comment-form textarea[name=body]');
            if (input) {
                input.form.elements.reply_to.value = link.dataset.replyId || '';
                const prefix = '@' + link.dataset.replyTo + ' ';
                if (!input.value.startsWith(prefix)) input.value = prefix + input.value;
                input.focus();
                input.setSelectionRange(input.value.length, input.value.length);
            }
        });
    }

    function hideBrokenCovers(container) {
        for (const image of container.querySelectorAll('[data-cover-image]')) {
            if (image.complete && image.naturalWidth <= 1) image.hidden = true;
        }
    }
    for (const type of ['error', 'load']) {
        social.addEventListener(type, event => {
            const image = event.target;
            if (image.matches('[data-cover-image]') && image.naturalWidth <= 1) image.hidden = true;
        }, true);
    }
    hideBrokenCovers(social);
    for (const button of social.querySelectorAll('[data-share]')) {
        button.hidden = false;
        button.addEventListener('click', async () => {
            const url = new URL(button.dataset.share, location.origin).href;
            const feedback = social.querySelector('[data-share-status]');
            try {
                await navigator.clipboard.writeText(url);
                feedback.textContent = 'Enlace copiado.';
            } catch {
                feedback.textContent = url;
            }
        });
    }
    const searchForm = social.querySelector('[data-review-search]');
    if (searchForm) {
        const results = social.querySelector('[data-review-search-results]');
        const status = social.querySelector('[data-search-status]');
        let pending;
        async function loadResults(url) {
            pending?.abort();
            const signaler = new AbortController();
            pending = signaler;
            url.searchParams.set('fragment', '1');
            results.setAttribute('aria-busy', 'true');
            status.textContent = 'Buscando en el catálogo…';
            try {
                const response = await fetch(url, {signal: signaler.signal, cache: 'no-store'});
                if (!response.ok || response.redirected) throw Error('Búsqueda no disponible');
                const fragment = new DOMParser().parseFromString(await response.text(), 'text/html')
                    .querySelector('[data-review-search-results]');
                if (!fragment || pending !== signaler) return;
                results.replaceChildren(...fragment.childNodes);
                hideBrokenCovers(results);
                status.textContent = 'Resultados actualizados.';
            } catch (error) {
                if (error.name !== 'AbortError') status.textContent = 'No pudimos buscar. Inténtalo nuevamente.';
            } finally {
                if (pending === signaler) results.removeAttribute('aria-busy');
            }
        }
        searchForm.addEventListener('submit', event => {
            event.preventDefault();
            const url = new URL(location.pathname, location.origin);
            url.searchParams.set('q', searchForm.elements.q.value);
            loadResults(url);
        });
        social.addEventListener('click', event => {
            if (event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
            const pagination = event.target.closest('[data-review-search-pages] a');
            if (pagination) {
                event.preventDefault();
                loadResults(new URL(pagination.href));
                return;
            }
            const link = event.target.closest('[data-choose-book]');
            if (!link) return;
            event.preventDefault();
            const input = social.querySelector('[name=catalogue_id]');
            const card = social.querySelector('[data-selected-cover]');
            const remove = social.querySelector('[data-choose-book=""]');
            const choice = link.closest('li')?.querySelector('[data-choice-card]');
            input.value = link.dataset.chooseBook;
            social.querySelector('[data-book-selected]').textContent = input.value
                ? 'Libro seleccionado · ' + link.dataset.bookLabel : 'Selecciona un libro para continuar';
            card.replaceChildren(...(choice ? [choice.firstElementChild.cloneNode(true)] : []));
            card.hidden = remove.hidden = !input.value;
            if (!input.value) searchForm.elements.q.focus();
        });
    }
    for (const form of social.querySelectorAll('[data-submit-once]')) {
        form.addEventListener('submit', event => {
            if (form.dataset.submitting) event.preventDefault();
            form.dataset.submitting = 'true';
            form.querySelector('button[type=submit], button:not([type])')?.setAttribute('aria-disabled', 'true');
        });
        window.addEventListener('pageshow', () => {
            delete form.dataset.submitting;
            form.querySelector('[aria-disabled=true]')?.removeAttribute('aria-disabled');
        });
    }
    const feed = social.querySelector('[data-review-feed]');
    if (feed) {
        let loading = false;
        async function refreshFeed() {
            if (document.hidden || loading || feed.matches(':focus-within') || feed.querySelector('details[open]')) return;
            loading = true;
            try {
                const response = await fetch(feed.dataset.reviewFeed, { cache: 'no-store' });
                if (!response.ok) return;
                const next = new DOMParser().parseFromString(await response.text(), 'text/html')
                    .querySelector('[data-review-feed]');
                if (!next || next.dataset.reviewKeys === feed.dataset.reviewKeys ||
                    feed.matches(':focus-within') || feed.querySelector('details[open]')) return;
                feed.replaceChildren(...next.childNodes);
                feed.dataset.reviewKeys = next.dataset.reviewKeys;
                hideBrokenCovers(feed);
                social.querySelector('[data-review-update]').textContent = 'Se actualizaron las reseñas.';
            } catch (_) {
                // Mantener las tarjetas visibles y volver a consultar en el siguiente intervalo.
            } finally { loading = false; }
        }
        window.setInterval(refreshFeed, 8000);
        document.addEventListener('visibilitychange', refreshFeed);
    }
    const profile = social.querySelector('[data-profile-form]');
    if (!profile) return;
    const inputs = [...profile.querySelectorAll('input[type=file]')];
    const status = profile.querySelector('[data-upload-status]');
    const focus = profile.querySelector('[name=cover_focus]');
    const position = { center: '50% 50%', top: '50% 0%', bottom: '50% 100%', left: '0% 50%', right: '100% 50%' };
    focus?.addEventListener('change', () => {
        profile.querySelector('[data-preview=cover]').style.objectPosition = position[focus.value] || position.center;
    });
    const validateSize = () => {
        const message = 'Cada imagen puede pesar hasta 10 MB.';
        for (const input of inputs) input.setCustomValidity(input.files[0]?.size > 10_000_000 ? message : '');
        status.textContent = inputs.some(input => !input.validity.valid) ? message : '';
    };
    for (const input of inputs) {
        const preview = profile.querySelector('[data-preview=' + input.name + ']');
        const original = preview.getAttribute('src');
        let blob = null;
        input.addEventListener('change', () => {
            validateSize();
            if (blob) URL.revokeObjectURL(blob);
            blob = input.validity.valid && input.files[0] ? URL.createObjectURL(input.files[0]) : null;
            const source = blob || original;
            preview.hidden = !source;
            if (source) preview.src = source;
            else preview.removeAttribute('src');
        });
    }
})();
