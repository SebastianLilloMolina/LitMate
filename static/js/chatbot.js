/**
 * LitMate AI Chatbot - respuestas revisadas, streaming SSE, voz y control de volumen
 */

document.addEventListener('DOMContentLoaded', () => {

    const chatForm = document.getElementById('chat-form');
    const chatInput = document.getElementById('chat-input');
    const chatBody = document.getElementById('chat-body-page');
    const sendBtn = document.getElementById('send-btn');
    const micBtn = document.getElementById('mic-btn');
    const ttsToggleBtn = document.getElementById('tts-toggle-btn');
    const ttsIcon = document.getElementById('tts-icon');
    const volumeSlider = document.getElementById('tts-volume-slider');
    const volumeLabel = document.getElementById('tts-volume-label');
    const avatar = document.querySelector("#chat-character-page img");

    if (!chatForm || !chatInput || !chatBody || !window.LitMateSafe) return;

    const clearBtn = document.getElementById('clear-chat-btn');
    const clearDialog = document.getElementById('clear-chat-dialog');
    const options = document.querySelector('.lm-chat-menu');
    const optionsToggle = options?.querySelector('summary');
    const headingAvatar = document.getElementById('chat-heading-avatar');
    const back = document.querySelector('.lm-chat-back');
    if (back && document.referrer) {
        const previous = new URL(document.referrer);
        if (previous.origin === location.origin && previous.pathname !== location.pathname) {
            back.href = previous.href;
            back.setAttribute('aria-label', 'Volver a la página anterior');
        }
    }
    document.addEventListener('pointerdown', event => {
        if (options?.open && !clearDialog?.open && !options.contains(event.target)) options.open = false;
    });
    options?.addEventListener('keydown', event => {
        if (event.key === 'Escape' && options.open) {
            options.open = false;
            optionsToggle.focus();
        }
    });
    const restoreStatus = document.getElementById('chat-restore-status');
    const scroll = LitMateSafe.createChatScroll(chatBody, document.getElementById('chat-latest'));
    const scrollToBottom = scroll.paint;
    const greeting = chatBody.firstElementChild.cloneNode(true);
    let conversationId = null;
    let restoring = true;
    sendBtn.disabled = true;

    async function currentChat() {
        const response = await fetch('/api/chat/actual/', { cache: 'no-store' });
        if (!response.ok) throw Error('No pudimos recuperar el chat. Recarga la página para volver a intentarlo.');
        return response.json();
    }

    async function restoreChat() {
        restoring = true;
        sendBtn.disabled = true;
        if (clearBtn) clearBtn.disabled = true;
        try {
            const data = await currentChat();
            conversationId = data.conversation_id;
            chatBody.replaceChildren(greeting.cloneNode(true));
            for (const message of data.messages) {
                const node = appendMessage(message.text, message.role === 'user' ? 'user' : 'bot');
                if (message.role === 'assistant') {
                    LitMateSafe.renderBookCards(node, message.books || []);
                } else if (message.status === 'failed' || message.status === 'pending') {
                    node.appendChild(LitMateSafe.element('small', '', message.status === 'failed'
                        ? (message.error_message || 'La respuesta no se completó. Puedes volver a preguntar.')
                        : 'Consulta recibida. Respuesta pendiente.'));
                }
            }
            if (restoreStatus) {
                restoreStatus.hidden = !data.truncated;
                restoreStatus.textContent = 'Se muestran los últimos 200 mensajes. El historial completo está en Mi perfil → Configuración.';
            }
            restoring = false;
            sendBtn.disabled = false;
            if (clearBtn) clearBtn.disabled = false;
            scrollToBottom();
        } catch (error) {
            if (restoreStatus) restoreStatus.textContent = error.message;
        }
    }

    clearBtn?.addEventListener('click', () => {
        if (restoring || sendBtn.disabled) return;
        document.getElementById('clear-chat-error').textContent = '';
        if (options) options.open = false;
        clearDialog.showModal();
    });
    clearDialog?.addEventListener('close', () => {
        if (document.activeElement !== chatInput) optionsToggle?.focus({preventScroll: true});
    });
    document.getElementById('cancel-clear-chat')?.addEventListener('click', () => clearDialog.close());
    document.getElementById('confirm-clear-chat')?.addEventListener('click', async event => {
        const button = event.currentTarget;
        button.disabled = true;
        try {
            const response = await fetch('/api/chat/borrar/', {
                method: 'POST', headers: { 'X-CSRFToken': LitMateSafe.getCookie('csrftoken') },
                body: new URLSearchParams({ confirm: 'delete-current-conversation',
                    conversation_id: conversationId === null ? '' : String(conversationId) })
            });
            const data = await response.json();
            if (!response.ok) throw Error(data.response || 'No pudimos borrar el chat.');
            stopSpeaking();
            conversationId = null;
            chatInput.value = '';
            chatBody.replaceChildren(greeting.cloneNode(true));
            clearDialog.close();
            scroll.latest();
            chatInput.focus({preventScroll: true});
        } catch (error) { document.getElementById('clear-chat-error').textContent = error.message; }
        finally { button.disabled = false; }
    });

    const avatarController = LitMateSafe.createChatAvatar(avatar);

    // =====================================================================
    // 1. SÍNTESIS DE VOZ Y CONTROL DE VOLUMEN (HATSUNE MIKU)
    // =====================================================================
    function updateTTSUI(state) {
        headingAvatar?.classList.toggle('is-speaking', Boolean(state.speaking));
        if (volumeSlider) volumeSlider.value = state.volume;
        if (volumeLabel) volumeLabel.textContent = Math.round(state.volume * 100) + '%';
        if (!ttsToggleBtn || !ttsIcon) return;
        ttsIcon.className = state.enabled ? 'fa-solid fa-volume-high' : 'fa-solid fa-volume-xmark';
        ttsToggleBtn.title = state.error || (state.speaking ? 'Leyendo la respuesta (clic para silenciar)' : state.pending ? 'Preparando voz...' : state.enabled ? 'Voz activada (clic para silenciar)' : 'Voz silenciada (clic para activar)');
        ttsToggleBtn.setAttribute('aria-pressed', String(state.enabled));
        if (state.speaking) ttsToggleBtn.classList.add('speaking-pulse');
        else ttsToggleBtn.classList.remove('speaking-pulse');
    }

    const voice = LitMateSafe.createChatVoice({ useServer: document.body.dataset.chatServerVoice === '1', onChange: updateTTSUI,
        onStart: () => avatarController.speaking(true),
        onStop: () => avatarController.speaking(false),
        onEnd: () => { avatarController.speaking(false); avatarController.resetAfter(5000); }
    });
    function stopSpeaking() { voice.stop(); }
    function speakText(text) { return voice.speak(text); }
    if (volumeSlider) volumeSlider.addEventListener('input', event => voice.setVolume(event.target.value));
    if (ttsToggleBtn) ttsToggleBtn.addEventListener('click', event => {
        event.preventDefault(); event.stopPropagation(); voice.toggle();
    });

    // Dictado de voz, independiente de la lectura de las respuestas.
    const SpeechRecognitionConstructor = window.SpeechRecognition || window.webkitSpeechRecognition;
    let recognition = null;
    let isListening = false;
    let baseText = '';
    let finalTranscript = '';

    function resetMicUI() {
        if (!micBtn) return;
        micBtn.classList.remove('listening', 'error');
        micBtn.title = 'Hablar con micrófono';
        micBtn.innerHTML = '<i class="fa-solid fa-microphone"></i>';
        if (chatInput && chatInput.placeholder.includes('Escuchando')) {
            chatInput.placeholder = 'Pregúntame sobre un libro...';
        }
    }

    function setMicListeningUI() {
        if (!micBtn) return;
        micBtn.classList.add('listening');
        micBtn.title = 'Detener grabación';
        micBtn.innerHTML = '<i class="fa-solid fa-stop"></i>';
        if (chatInput) chatInput.placeholder = 'Escuchando... habla ahora';
    }

    if (micBtn && SpeechRecognitionConstructor) {
        recognition = new SpeechRecognitionConstructor();
        recognition.lang = 'es-CL';
        recognition.interimResults = true;
        recognition.continuous = true;

        micBtn.addEventListener('click', (e) => {
            e.preventDefault();
            stopSpeaking();
            if (isListening) {
                try { recognition.stop(); } catch(err) {}
                return;
            }
            try {
                baseText = chatInput && chatInput.value.trim() ? chatInput.value.trim() + ' ' : '';
                finalTranscript = '';
                recognition.start();
            } catch (error) {}
        });

        recognition.onstart = () => {
            isListening = true;
            setMicListeningUI();
            setAvatar("pensativa.png");
        };

        recognition.onresult = (event) => {
            let interimTranscript = '';
            for (let i = event.resultIndex; i < event.results.length; ++i) {
                if (event.results[i].isFinal) finalTranscript += event.results[i][0].transcript + ' ';
                else interimTranscript += event.results[i][0].transcript;
            }
            if (chatInput) {
                chatInput.value = baseText + finalTranscript + interimTranscript;
                chatInput.focus();
            }
        };

        recognition.onend = () => {
            isListening = false;
            resetMicUI();
        };

        recognition.onerror = () => {
            isListening = false;
            resetMicUI();
        };
    } else if (micBtn) {
        micBtn.disabled = true;
        micBtn.title = 'Este navegador no admite dictado de voz.';
    }

    // =====================================================================
    // 3. EXPRESIONES DEL AVATAR
    // =====================================================================
    function setAvatar(file) { avatarController.show(file); }
    function resetToDefault(delay = 12000) { avatarController.resetAfter(delay); }
    function beforeSend() { avatarController.stage('search'); }
    function onError() { avatarController.error(); avatarController.resetAfter(7000); }
    function applySmartEmotion(text, mood = '') { avatarController.emotion(text, mood); }

    // =====================================================================
    // 4. STREAMING SSE Y ENVÍO DE MENSAJES
    // =====================================================================
    async function sendMessage(e) {
        if (e) {
            e.preventDefault();
            e.stopPropagation();
        }

        const userMessage = chatInput ? chatInput.value.trim() : '';
        if (!userMessage || restoring || (sendBtn && sendBtn.disabled)) return false;

        stopSpeaking();

        appendMessage(userMessage, 'user');
        chatInput.value = '';
        if (sendBtn) sendBtn.disabled = true;
        if (clearBtn) clearBtn.disabled = true;

        beforeSend();

        const botMessageDiv = document.createElement('div');
        botMessageDiv.classList.add('chat-message', 'bot');
        const botParagraph = LitMateSafe.element('div', 'lm-chat-message-text');
        botParagraph.hidden = true;
        botMessageDiv.appendChild(botParagraph);
        const status = LitMateSafe.element('div', 'lm-chat-status');
        status.setAttribute('role', 'status');
        status.appendChild(LitMateSafe.element('span', 'lm-chat-status-dot'));
        const statusText = LitMateSafe.element('span', '', 'Preparando la consulta…');
        status.appendChild(statusText);
        const cancellation = new AbortController();
        const stop = LitMateSafe.element('button', 'lm-chat-stop', 'Detener');
        stop.type = 'button';
        stop.addEventListener('click', () => cancellation.abort(), { once: true });
        status.appendChild(stop);
        botMessageDiv.appendChild(status);
        chatBody.appendChild(botMessageDiv);
        scrollToBottom();

        let accumulatedText = "";
        let suggestedBooks = [];
        let answerMood = '', hasText = false;

        try {
            accumulatedText = await LitMateSafe.queryChat(userMessage, (value, previewBooks) => {
                if (!value.trim()) return;
                botParagraph.hidden = false;
                if (!hasText) { hasText = true; avatarController.stage('writing'); statusText.textContent = 'Escribiendo...'; }
                LitMateSafe.renderMessage(botParagraph, value);
                if (previewBooks?.length) LitMateSafe.linkCatalogueTitles(botParagraph, previewBooks, {preview:true});
                scrollToBottom();
            }, metadata => {
                if (Array.isArray(metadata.books)) suggestedBooks = metadata.books;
                if (metadata.mood) answerMood = metadata.mood;
                if (metadata.stage) {
                    statusText.textContent = metadata.message || ({ search: 'Buscando entre libros...', review: 'Revisando mi respuesta...', writing: 'Escribiendo...' })[metadata.stage];
                    avatarController.stage(metadata.stage);
                }
            }, { signal: cancellation.signal });

            status.hidden = true;
            LitMateSafe.renderBookCards(botMessageDiv, suggestedBooks, {
                onSelect: book => {
                    if (!chatInput || (sendBtn && sendBtn.disabled)) return;
                    chatInput.value = 'Háblame de ' + book.title + ' del autor ' + book.author;
                    return sendMessage();
                }
            });
            scrollToBottom();
            applySmartEmotion(userMessage + ' ' + accumulatedText, answerMood);
            resetToDefault(15000);
            speakText(accumulatedText);

        } catch (error) {
            console.error("Error en chatbot query:", error);
            status.hidden = true;
            botParagraph.hidden = false;
            LitMateSafe.renderMessage(botParagraph, cancellation.signal.aborted ? 'Consulta detenida.' : (
                error.message || 'No se pudo conectar con el asistente. Vuelve a intentar.'));
            onError();
        } finally {
            try { conversationId = (await currentChat()).conversation_id; }
            catch (_) { /* El servidor conserva el control de pertenencia al borrar. */ }
            if (sendBtn) sendBtn.disabled = false;
            if (clearBtn) clearBtn.disabled = false;
            if (chatInput) chatInput.focus();
            scrollToBottom();
        }

        return false;
    }

    if (chatForm) chatForm.addEventListener('submit', sendMessage);

    const getCookie = LitMateSafe.getCookie;

    function appendMessage(message, sender) {
        const messageDiv = document.createElement('div');
        messageDiv.classList.add('chat-message', sender);
        const p = LitMateSafe.element('div', 'lm-chat-message-text');
        LitMateSafe.renderMessage(p, message);
        messageDiv.appendChild(p);
        chatBody.appendChild(messageDiv);
        scrollToBottom();
        return messageDiv;
    }

    void restoreChat();
    window.addEventListener('pageshow', event => { if (event.persisted) void restoreChat(); });

    // =====================================================================
    // 5. PARALLAX 2.5D (SEGUIMIENTO DEL CURSOR)
    // =====================================================================
    const avatarWrapper = document.querySelector("#chat-character-page");
    if (avatarWrapper && avatar) {
        document.addEventListener('mousemove', (e) => {
            const { innerWidth, innerHeight } = window;
            const x = (e.clientX / innerWidth - 0.5) * 14;
            const y = (e.clientY / innerHeight - 0.5) * -14;

            avatar.style.transform = `perspective(600px) rotateY(${x}deg) rotateX(${y}deg)`;
        });

        document.addEventListener('mouseleave', () => {
            avatar.style.transform = 'perspective(600px) rotateY(0deg) rotateX(0deg)';
        });
    }
});
