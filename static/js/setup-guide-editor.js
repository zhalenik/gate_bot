'use strict';
(() => {
    const byId = id => document.getElementById('guide' + id);
    const editor = byId('Editor');
    const guide = JSON.parse(editor.dataset.guide);
    const list = byId('Steps'), stage = byId('Stage'), page = byId('Page');
    const canvas = stage.querySelector('.guide-desktop'), preview = canvas.querySelector('.branch-tour');
    const fields = {title:byId('Title'), text:byId('Text'), endpoint:page, x:byId('X'), y:byId('Y')};
    const save = byId('Save'), status = byId('Status');
    let index = 0, dirty = false;
    const current = () => index === 0 ? guide.intro : guide.steps[index - 1];

    function describe(button, i) {
        const name = i ? guide.steps[i-1].title || 'Новый шаг' : 'Приветствие';
        button.querySelector('strong').textContent = name;
        button.title = name;
    }
    function select(i) {
        index = i;
        list.replaceChildren();
        [guide.intro, ...guide.steps].forEach((_, n) => {
            const button = document.createElement('button');
            button.type = 'button';
            button.innerHTML = '<span></span><strong></strong>';
            button.firstElementChild.textContent = n || '✦';
            describe(button, n);
            if (n === index) button.setAttribute('aria-current', 'step');
            button.onclick = () => {
                select(n);
                list.children[n].focus({preventScroll:true});
            };
            list.append(button);
        });
        const active = list.children[index];
        list.scrollTop = active.offsetTop - (list.clientHeight - active.offsetHeight) / 2;
        for (const [name, field] of Object.entries(fields)) {
            GateBotForms.clear(field);
            field.value = current()[name] ?? '';
        }
        byId('Heading').textContent = i ? 'Шаг ' + i + ' из ' + guide.steps.length : 'Приветствие';
        for (const key of ['Actions','PageField','Placement','DragHint']) byId(key).hidden = !i;
        for (const button of editor.querySelectorAll('[data-move]')) {
            const target = index + Number(button.dataset.move);
            button.disabled = target < 1 || target > guide.steps.length;
        }
        stage.classList.toggle('movable', !!i);
        render();
    }

    function render() {
        const step = current();
        preview.querySelector('small').textContent = index ? byId('Heading').textContent : 'Гид по настройке';
        preview.querySelector('h2').textContent = step.title || 'Заголовок';
        preview.querySelector('p').textContent = step.text || 'Текст подсказки';
        preview.querySelector('[data-back]').hidden = index <= 1;
        preview.querySelector('[data-next]').textContent = !index ? 'Начать' : index < guide.steps.length ? 'Далее' : 'Готово';
        byId('ScreenTitle').textContent = index ? page.selectedOptions[0].dataset.label : 'Клиенты';
        const hints = {
            '/admin/settings#phones':'В конце подсказки появятся номера модемов этого филиала.',
            '/admin/settings#appearance':'Этот шаг видят только филиалы с персонализацией.',
            '/admin/integrations':'Этот шаг видят только филиалы с доступом к интеграциям.'
        };
        const hint = byId('PageHint');
        hint.textContent = index ? hints[step.endpoint] || '' : guide.steps.length
            ? 'Приветствие открывается при первом входе. Нажатие «Начать» ведёт на первый шаг.'
            : 'Пока в гиде нет шагов, он не показывается.';
        hint.hidden = !hint.textContent;
        preview.dataset.arrow = step.arrow || 'none';
        for (const choice of editor.querySelectorAll('[data-arrow-choice]')) {
            choice.setAttribute('aria-pressed', String(choice.dataset.arrowChoice === step.arrow));
        }
        preview.style.setProperty('--guide-x', (step.x ?? 50) / 100);
        preview.style.setProperty('--guide-y', (step.y ?? 50) / 100);
    }
    function changed() {
        dirty = true;
        save.disabled = false;
        status.textContent = 'Есть изменения';
        status.classList.remove('guide-error');
    }
    for (const [name, field] of Object.entries(fields)) field.oninput = () => {
        if (field.type === 'number' && !field.validity.valid) {
            field.value = Math.max(0, Math.min(100, Math.round(field.valueAsNumber || 0)));
        }
        current()[name] = field.type === 'number' ? field.valueAsNumber : field.value;
        describe(list.children[index], index);
        changed();
        render();
    };
    for (const choice of editor.querySelectorAll('[data-arrow-choice]')) choice.onclick = () => {
        current().arrow = choice.dataset.arrowChoice;
        changed();
        render();
    };
    for (const button of editor.querySelectorAll('[data-move]')) button.onclick = () => {
        const destination = index + Number(button.dataset.move);
        guide.steps.splice(destination - 1, 0, guide.steps.splice(index - 1, 1)[0]);
        changed();
        select(destination);
    };
    byId('Add').onclick = () => {
        guide.steps.push({title:'', text:'', endpoint:'/admin/users', x:50, y:50, arrow:'none'});
        changed();
        select(guide.steps.length);
        fields.title.focus();
    };
    byId('Remove').onclick = () => {
        if (!confirm('Удалить шаг ' + index + '?')) return;
        guide.steps.splice(index - 1, 1);
        changed();
        select(Math.min(index, guide.steps.length));
    };
    byId('Reset').onclick = () => {
        if (!confirm('Заменить все шаги стандартными? Для публикации нужно будет сохранить гид.')) return;
        Object.assign(guide, JSON.parse(editor.dataset.defaults));
        changed();
        select(0);
    };

    // Scale a desktop viewport, preserving the same available space and insets as the real dialog.
    new ResizeObserver(() => {
        canvas.style.transform = 'scale(' + stage.clientWidth / canvas.offsetWidth + ')';
    }).observe(stage);
    let drag;
    stage.onpointerdown = event => {
        if (!index || event.button !== 0 || !event.isPrimary) return;
        const box = preview.getBoundingClientRect();
        const onCard = preview.contains(event.target);
        drag = {
            dx:onCard ? event.clientX - box.left : box.width / 2,
            dy:onCard ? event.clientY - box.top : box.height / 2
        };
        stage.setPointerCapture(event.pointerId);
        if (!onCard) move(event);
    };
    function move(event) {
        if (!drag || !stage.hasPointerCapture(event.pointerId)) return;
        const rect = canvas.getBoundingClientRect();
        const scale = rect.width / canvas.offsetWidth;
        const inset = parseFloat(getComputedStyle(preview).getPropertyValue('--guide-inset'));
        const percent = (position, space) => space <= 2*inset ? 50 :
            Math.round(Math.max(0, Math.min(1, (position / scale - inset) / (space - 2*inset))) * 100);
        current().x = percent(event.clientX - rect.left - drag.dx, canvas.offsetWidth - preview.offsetWidth);
        current().y = percent(event.clientY - rect.top - drag.dy, canvas.offsetHeight - preview.offsetHeight);
        fields.x.value = current().x;
        fields.y.value = current().y;
        changed();
        render();
    }
    stage.onpointermove = move;
    stage.onlostpointercapture = () => {drag = null;};

    window.addEventListener('beforeunload', event => {
        if (dirty) {event.preventDefault(); event.returnValue = true;}
    });
    save.onclick = async () => {
        for (const [i, step] of [guide.intro, ...guide.steps].entries()) {
            for (const name of ['title','text']) {
                if (!step[name].trim()) {
                    select(i);
                    fields[name].focus();
                    GateBotForms.show(fields[name], 'Заполните поле');
                    return;
                }
            }
        }
        editor.inert = true;
        save.disabled = true;
        status.textContent = 'Сохраняем…';
        try {
            const response = await fetch('/admin/api/setup-guide', {
                method:'POST',
                headers:{'Content-Type':'application/json','X-CSRF-Token':document.querySelector('meta[name=csrf-token]').content},
                body:JSON.stringify(guide)
            });
            if (response.status === 413) throw new Error('Гид слишком большой. Сократите текст или количество шагов.');
            const result = await response.json().catch(() => ({}));
            if (!response.ok || !Number.isInteger(result.revision)) throw new Error(result.message || 'Не удалось сохранить гид.');
            guide.revision = result.revision;
            dirty = false;
            status.textContent = 'Гид сохранён';
            status.classList.remove('guide-error');
        } catch (error) {
            save.disabled = false;
            status.textContent = error.message || 'Не удалось сохранить гид.';
            status.classList.add('guide-error');
        } finally {
            editor.inert = false;
        }
    };
    select(guide.steps.length ? 1 : 0);
})();
