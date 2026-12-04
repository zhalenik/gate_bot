'use strict';
(() => {
    const root = document.getElementById('proxyProfiles');
    if (!root) return;
    const dialog = root.querySelector('dialog'), form = dialog.querySelector('form');
    const note = root.querySelector('[role=status]'), table = root.querySelector('tbody');
    const timings = new Map();
    let rows = [], busy = false;
    async function request(body) {
        const options = {cache:'no-store'};
        if (body) Object.assign(options, {method:'POST', headers:{'Content-Type':'application/json','X-CSRF-Token':document.querySelector('meta[name=csrf-token]').content}, body:JSON.stringify(body)});
        const response = await fetch('/admin/api/system-settings/proxies',options);
        const data = await response.json();
        if (!response.ok) throw Error(data.message || 'Не удалось сохранить профили');
        if (data.profiles) rows = data.profiles;
        return data;
    }
    function render() {
        table.replaceChildren();
        for (const row of rows) {
            const tr = table.insertRow();
            tr.insertCell().textContent = row.address;
            tr.insertCell().textContent = !timings.has(row.id) ? '—' : timings.get(row.id) === null ? 'Недоступен' : timings.get(row.id)+' мс';
            const actions = tr.insertCell();
            for (const [action,label] of [['select', row.active?'Выбран':'Выбрать'],['remove','Удалить']]) {
                const button=document.createElement('button');
                button.className='btn-action'; button.textContent=label; button.type='button';
                button.disabled=row.active && action==='select';
                button.onclick=()=>run(async()=>{ await request({action,id:row.id}); });
                actions.append(button);
            }
        }
    }
    async function run(work) {
        if (busy) return;
        busy=true;
        try { note.textContent=''; await work(); }
        catch(error) { note.textContent=error.message; }
        finally { busy=false; render(); }
    }
    root.addEventListener('toggle',()=>{ if (root.open) run(()=>request()); });
    root.querySelector('[data-close]').onclick=()=>dialog.close();
    form.onsubmit=event=>{event.preventDefault();run(async()=>{await request({action:'add',...Object.fromEntries(new FormData(form))});form.reset();dialog.close();});};
    root.querySelector('[data-proxy=add]').onclick=()=>dialog.showModal();
    root.querySelector('[data-proxy=clear]').onclick=()=>{if(confirm('Удалить все профили прокси?')) run(()=>request({action:'clear'}));};
    async function checkAll() {
        for(const row of [...rows]){
            note.textContent='Проверяем '+row.address;
            timings.set(row.id,(await request({action:'check',id:row.id})).ms);render();
        }
        note.textContent='Проверка завершена.';
    }
    root.querySelector('[data-proxy=check]').onclick=()=>run(checkAll);
    root.querySelector('[data-proxy=prune]').onclick=()=>run(async()=>{
        await checkAll();
        const failed=rows.filter(row=>timings.get(row.id)===null);
        if(failed.length && confirm('Удалить недоступные профили ('+failed.length+')?'))
            for(const row of failed) await request({action:'remove',id:row.id});
    });
})();
