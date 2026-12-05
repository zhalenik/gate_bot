'use strict';
(() => {
    const form = document.getElementById('statisticsFilters');
    if (!form) return;
    const byId = id => document.getElementById(id);
    const timeUnits = ['hour','day','week','month','year'];
    const dimensions = {hour:'Час',day:'День',week:'Неделя',month:'Месяц',year:'Год',branch:'Филиал',client:'Клиент',role:'Роль',gate:'Ворота',source:'Канал',status:'Результат'};
    const fields = {branch:'branches',client:'clients',role:'roles',gate:'gates',source:'sources',status:'statuses'};
    const columnNames = {time:'Время',user:'Пользователь',branch:'Филиал',role:'Роль',channel:'Канал',gate:'Ворота',status:'Результат'};
    const names = new Map(), syncPickers = new Map(), branchZones = new Map();
    const clockSwitch = byId('statisticsLocalTime');
    let storageKey;
    let activeTrend = 'day', lastReport, lastFilters, generation = 0, recordsGeneration = 0;
    let chartOffset = 0, detailPage = 1, sort = 'time', direction = 'desc', activePreset, clockWindows;
    function node(tag, text, cls) {
        const el = document.createElement(tag); if (text != null) el.textContent = text; if (cls) el.className = cls; return el;
    }
    function control(text, action, cls='stats-link') {
        const el = node('button', text, cls); el.type = 'button'; el.onclick = action; return el;
    }
    function notice(text, error=false) {
        const target = byId('productNotice'); target.textContent = text; target.className = text ? 'alert '+(error?'alert-error':'alert-info') : '';
    }
    function safe(fn) { return async event => { try { await fn(event); } catch (error) { notice(error.message,true); } }; }
    async function request(url, data, csv=false) {
        const options = {credentials:'same-origin',cache:'no-store'};
        if (data) Object.assign(options, {method:'POST',headers:{'Content-Type':'application/json','X-CSRF-Token':document.querySelector('meta[name=csrf-token]').content},body:JSON.stringify(data)});
        const response = await GateBotForms.fetch(url,options);
        if (!response.ok) throw Error((await response.json().catch(()=>({}))).message || 'Не удалось построить отчёт');
        return csv ? response.blob() : response.json();
    }
    function wallText(date) { return date.toISOString().slice(0,19); }
    function timeMode() { return clockSwitch && !clockSwitch.checked ? 'moscow' : 'local'; }
    function reportZones() {
        const selected = form.elements.branches?.selectedOptions;
        const zones = selected?.length ? Array.from(selected, item => branchZones.get(item.value)) : Array.from(branchZones.values());
        return timeMode()==='local' && zones.length ? Array.from(new Set(zones)) : ['Europe/Moscow'];
    }
    function wallNow(timeZone, instant) {
        const parts = new Intl.DateTimeFormat('sv-SE', {timeZone,year:'numeric',month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit',second:'2-digit',hourCycle:'h23'}).formatToParts(instant);
        const part = name => parts.find(item=>item.type===name).value;
        return new Date(Date.UTC(+part('year'),+part('month')-1,+part('day'),+part('hour'),+part('minute'),+part('second')));
    }
    function filters() {
        const result = {};
        for (const field of form.elements) {
            if (!field.name) continue;
            if (field.multiple) {
                const values = Array.from(field.selectedOptions, o=>o.value);
                if (values.length) result[field.name] = values;
            } else if (['from','to'].includes(field.name)) result[field.name] = field.value;
            else result[field.name] = field.type==='checkbox' ? field.checked : field.value;
        }
        result.trend = activeTrend;
        result.group_by = [activeTrend];
        result.time_mode = timeMode();
        if(clockWindows) result.clock_windows=clockWindows;
        return result;
    }
    function enhance(select) {
        const title=select.parentNode.firstChild.textContent.trim(), wrapper=node('div',null,'product-filter-field');
        select.parentNode.replaceWith(wrapper); select.hidden=true;
        const details=node('details',null,'multi-select'), summary=node('summary'), options=node('div',null,'multi-options'), search=node('input'), list=node('div',null,'multi-option-list');
        search.type='search'; search.placeholder='Найти'; search.setAttribute('aria-label','Поиск: '+title);
        wrapper.append(node('span',title),select,details); details.append(summary,options); options.append(search,list);
        function sync() {
            list.replaceChildren();
            for (const opt of select.options) {
                const label=node('label'), box=node('input'); box.type='checkbox'; box.checked=opt.selected;
                label.append(box,node('span',opt.textContent)); list.append(label);
                label.hidden=!opt.textContent.toLocaleLowerCase().includes(search.value.toLocaleLowerCase());
                box.onchange=()=>{
                    opt.selected=box.checked;
                    if(select.name==='branches' && activePreset) range(activePreset);
                    caption();
                };
            }
            caption();
        }
        function caption() {
            const chosen=select.selectedOptions;
            summary.textContent=chosen.length===1?chosen[0].textContent:chosen.length?'Выбрано: '+chosen.length:'Все';
            summary.setAttribute('aria-label',title+': '+summary.textContent);
        }
        search.oninput=sync; details.ontoggle=()=>{
            if (details.open) { for(const other of form.querySelectorAll('details[open]')) if(other!==details) other.open=false; search.focus(); }
        };
        syncPickers.set(select.name,sync); sync();
    }
    function setValues(name, values, missingLabel) {
        const field=form.elements[name]; if(!field) return;
        if(missingLabel && !Array.from(field.options).some(o=>o.value===values[0])) field.add(new Option(missingLabel,values[0]));
        for(const opt of field.options) opt.selected=values.includes(opt.value);
        syncPickers.get(name)?.();
    }
    function period(start,end) {
        form.elements.from.value=wallText(start); form.elements.to.value=wallText(end);
        form.elements.to.setCustomValidity('');
        form.elements.from.dataset.date=form.elements.from.value.slice(0,10);
    }
    function calendarRange(key, end) {
        const start=new Date(end);
        start.setUTCHours(0,0,0,0);
        if(key==='yesterday') { end.setTime(+start); start.setUTCDate(start.getUTCDate()-1); }
        if(key==='week') start.setUTCDate(start.getUTCDate()-6);
        if(key==='month') start.setUTCDate(start.getUTCDate()-29);
        if(key==='year') start.setUTCDate(start.getUTCDate()-364);
        if(key==='thisMonth') start.setUTCDate(1);
        if(key==='lastMonth') {start.setUTCDate(1); end.setTime(+start); start.setUTCMonth(start.getUTCMonth()-1);}
        if(key==='thisYear') start.setUTCMonth(0,1);
        return [start.getTime()/1000,Math.max(end.getTime(),start.getTime()+1000)/1000];
    }
    function applyWindows(windows) {
        const pairs=Object.values(windows);
        clockWindows=pairs.length>1 ? windows : null;
        if(pairs.length===1 && reportZones().length>1) clockWindows=windows;
        period(new Date(Math.min(...pairs.map(pair=>pair[0]))*1000),new Date(Math.max(...pairs.map(pair=>pair[1]))*1000));
    }
    function range(key) {
        activePreset=key;
        const instant=new Date();
        applyWindows(Object.fromEntries(reportZones().map(zone=>[zone,calendarRange(key,wallNow(zone,instant))])));
    }
    function drillPeriod(bounds, previous=false) {
        if(!bounds) return;
        activePreset=null;
        if(lastFilters.clock_windows) {
            const windows={};
            for(const [zone,[lo,hi]] of Object.entries(lastFilters.clock_windows)) {
                const start=Math.max(bounds[0],lo),end=Math.min(bounds[1],hi);
                const shift=previous ? hi-lo : 0;
                if(start<end) windows[zone]=[start-shift,end-shift];
            }
            if(Object.keys(windows).length) {applyWindows(windows);return report();}
        }
        clockWindows=null;
        period(new Date(bounds[0]*1000),new Date(bounds[1]*1000)); return report();
    }
    function drillFilter(dimension, value, text) {
        setValues(fields[dimension],[value],text); return report();
    }
    function display(dimension,value) {
        return names.get(dimension+':'+value) || value || '—';
    }
    function timeLabel(bounds,unit) {
        const opts={hour:{day:'2-digit',month:'2-digit',hour:'2-digit',minute:'2-digit'},day:{weekday:'short',day:'numeric',month:'short'},week:{day:'numeric',month:'short'},month:{month:'long',year:'numeric'},year:{year:'numeric'}};
        return new Date(bounds[0]*1000).toLocaleString('ru-RU',{...opts[unit],timeZone:lastReport.timezone});
    }
    function pager(target,index,total,change) {
        target.replaceChildren(); if(total<=1) return;
        const prev=control('Назад',safe(()=>change(index-1)),'stats-chip'), next=control('Далее',safe(()=>change(index+1)),'stats-chip');
        prev.disabled=index<=0; next.disabled=index>=total-1; target.append(prev,node('span',(index+1)+' / '+total),next);
    }
    function chart() {
        const bins=lastReport.trend, chart=byId('statisticsChart'); chart.replaceChildren();
        const visible=Math.max(1,Math.floor(chart.clientWidth/40));
        const slider=byId('chartScroll'),limit=Math.max(0,bins.length-visible);
        chartOffset=Math.min(chartOffset,limit); slider.max=limit; slider.value=chartOffset; slider.hidden=!limit;
        const bars=node('div',null,'stats-bars'), max=Math.max(1,...bins.map(b=>Math.max(b.commands,b.previous_commands||0)));
        for(const bin of bins.slice(chartOffset,chartOffset+visible)) {
            const label=timeLabel(bin.period,lastFilters.trend), col=node('div',null,'stats-column'), plot=node('div',null,'stats-plot');
            const current=control(String(bin.commands),safe(()=>drillPeriod(bin.period)),'stats-total'); current.title=label+' · перейти к периоду';
            const bar=control('',safe(()=>drillPeriod(bin.period)),'stats-current'); bar.setAttribute('aria-label',label+' · '+bin.commands);
            const comparable=Number.isFinite(bin.previous_commands), common=comparable?Math.min(bin.commands,bin.previous_commands):bin.commands;
            bar.style.height=common*100/max+'%'; if(common>0) plot.append(bar);
            if(comparable && bin.previous_commands!==bin.commands) {
                const diff=bin.commands-bin.previous_commands;
                const amount=(diff>0?'+':'')+diff.toLocaleString('ru-RU');
                const delta=control(amount,safe(()=>lastFilters.clock_windows?drillPeriod(bin.period,true):drillPeriod(bin.previous_period)),'stats-delta '+(diff>0?'gain':'loss'));
                delta.title='Предыдущий период: '+bin.previous_commands+' · '+amount;
                delta.style.height=Math.abs(diff)*100/max+'%'; plot.append(delta);
            }
            col.append(current,plot,control(label,safe(()=>drillPeriod(bin.period)),'stats-label')); bars.append(col);
        }
        chart.append(bars);
        for(const b of document.querySelectorAll('[data-unit]')) b.setAttribute('aria-pressed',String(b.dataset.unit===lastFilters.trend));
    }
    function summary(result) {
        const metrics={requests:'Запросов',new_branch_clients:'Новых клиентов',average_per_hour:'В среднем за час',average_per_day:'В среднем за сутки'};
        byId('statisticsSummary').replaceChildren(...Object.entries(metrics).map(([key,title])=>{
            const n=node('div',null,'stat-card'); n.append(node('div',title,'page-description'),node('strong',result.summary[key].toLocaleString('ru-RU',{maximumFractionDigits:2}))); return n;
        }));
        const head=node('tr'), body=byId('statisticsBody'), fragment=document.createDocumentFragment();
        for(const title of [...result.group_by.map(k=>dimensions[k]||k),'Запросы','Команды','Квота','Пользователи','Отказы']) head.append(node('th',title));
        byId('statisticsHead').replaceChildren(head);
        const periods=new Map(result.trend.map(b=>[b.key,b.period]));
        for(const group of result.groups) {
            const tr=node('tr');
            for(const dim of result.group_by) {
                const value=group.dimensions[dim], td=node('td');
                const bounds=group.period || (dim===lastFilters.trend && periods.get(value));
                if(bounds) td.append(control(timeLabel(bounds,dim),safe(()=>drillPeriod(bounds))));
                else if(form.elements[fields[dim]]) td.append(control(display(dim,value),safe(()=>drillFilter(dim,value,display(dim,value)))));
                else td.textContent=display(dim,value);
                tr.append(td);
            }
            for(const key of ['requests','commands','charged_commands','unique_people','denied']) {
                const td=node('td'); if(group.period) td.append(control(group[key],safe(()=>drillPeriod(group.period)))); else td.textContent=group[key]; tr.append(td);
            }
            fragment.append(tr);
        }
        body.replaceChildren(fragment);
    }
    async function records() {
        const id=++recordsGeneration, result=await request('/admin/api/statistics/records',{...lastFilters,commands_only:true,page:detailPage,sort,direction});
        if(id!==recordsGeneration) return;
        const head=byId('commandsHead'),body=byId('commandsBody'); head.replaceChildren(); body.replaceChildren();
        for(const [key,title] of Object.entries(columnNames)) {
            const th=node('th'); th.setAttribute('aria-sort',sort===key?(direction==='asc'?'ascending':'descending'):'none');
            th.append(control(title+(sort===key?(direction==='asc'?' ↑':' ↓'):''),safe(async()=>{direction=sort===key&&direction==='asc'?'desc':'asc'; sort=key;detailPage=1;await records();})));
            head.append(th);
        }
        for(const r of result.records) {
            const tr=node('tr'); tr.append(node('td',new Date(r.happened_at*1000).toLocaleString('ru-RU',{timeZone:r.timezone})));
            for(const [dim,key,text] of [['client',r.branch_client_id,r.user_name],['branch',r.branch_id,r.branch_name],['role',r.client_role,display('role',r.client_role)],['source',r.source,display('source',r.source)],['gate',r.gate_id,r.gate_name],['status',r.status,display('status',r.status)]]) {
                const td=node('td');
                if(key && form.elements[fields[dim]]) td.append(control(text,safe(()=>drillFilter(dim,key,text)))); else td.textContent=text;
                if(dim==='client'&&r.profile) {const a=node('a',null,'stats-profile'); a.href=r.profile; a.title='Карточка пользователя';a.setAttribute('aria-label','Карточка пользователя · '+text); a.append(byId('statsProfileIcon').content.cloneNode(true));td.append(a);}
                tr.append(td);
            }
            body.append(tr);
        }
        if(!result.total) {const td=node('td','За выбранный период команд нет.'); td.colSpan=7; const tr=node('tr');tr.append(td);body.append(tr);}
        pager(byId('commandPages'),detailPage-1,Math.ceil(result.total/100),index=>{detailPage=index+1;return records();});
    }
    async function report() {
        form.elements.to.setCustomValidity(form.elements.from.value>=form.elements.to.value ? 'Окончание должно быть позже начала периода' : '');
        if (!form.reportValidity()) return;
        const id=++generation, query=filters();
        ++recordsGeneration;
        const result=await request('/admin/api/statistics/query',query);
        if(id!==generation) return;
        lastReport=result;lastFilters=query;chartOffset=0;detailPage=1;notice('');
        summary(result); chart(); await records();
    }
    form.onsubmit=safe(event=>{event.preventDefault();return report();});
    for(const b of form.querySelectorAll('[data-period]')) b.onclick=safe(()=>{range(b.dataset.period);return report();});
    for(const b of document.querySelectorAll('[data-unit]')) b.onclick=safe(()=>{activeTrend=b.dataset.unit;return report();});
    if(clockSwitch) clockSwitch.onchange=safe(()=>{clockWindows=null;if(activePreset)range(activePreset);return report();});
    byId('chartScroll').oninput=event=>{chartOffset=Number(event.target.value);chart();};
    new ResizeObserver(()=>{if(lastReport)chart();}).observe(byId('statisticsChart'));
    for(const input of [form.elements.from,form.elements.to]) input.oninput=()=>{activePreset=null;clockWindows=null;form.elements.to.setCustomValidity('');};
    form.elements.from.onchange=({target})=>{
        const date=target.value.slice(0,10);
        if(date && date!==target.dataset.date) target.value=date+'T00:00';
        target.dataset.date=date;
    };
    document.addEventListener('click',event=>{for(const menu of form.querySelectorAll('details[open]')) if(!menu.contains(event.target)) menu.open=false;});
    byId('statisticsSave').onclick=safe(()=>{if(storageKey)localStorage.setItem(storageKey,JSON.stringify(filters()));notice('Фильтры сохранены в этом браузере');});
    byId('statisticsExport').onclick=safe(async()=>{const blob=await request('/admin/api/statistics/export',filters(),true),url=URL.createObjectURL(blob),a=node('a');a.href=url;a.download='gatebot-statistics.csv';a.click();setTimeout(()=>URL.revokeObjectURL(url),1000);});
    safe(async()=>{
        const catalog=await request('/admin/api/product/options');
        for(const branch of catalog.branches) branchZones.set(branch.id,branch.timezone);
        storageKey='gatebot-statistics-filters:'+ (catalog.is_super?'all':catalog.branches.map(b=>b.id).join(','));
        for(const [dim,key] of Object.entries(fields)) {
            const select=form.elements[key]; if(!select)continue;
            for(const item of catalog[key]||[]) select.add(new Option(item.name+(item.branch_id?' · '+item.branch_id:''),item.id));
            for(const opt of select.options) names.set(dim+':'+opt.value,opt.textContent);
        }
        range('month');
        try {
            const saved=JSON.parse(localStorage.getItem(storageKey) || localStorage.getItem('gatebot-statistics-filters'));
            if(clockSwitch && saved?.time_mode) clockSwitch.checked=saved.time_mode==='local';
            for(const [k,v] of Object.entries(saved||{})) {
                const field=form.elements[k]; if(!field)continue;
                if(field.multiple&&Array.isArray(v))setValues(k,v);
                else if(field.type==='checkbox')field.checked=v===true;
                else if(['from','to'].includes(k) && typeof v==='string' && saved.time_mode) {field.value=v;activePreset=null;}
                else if(field.tagName==='SELECT')field.value=v;
            }
            if(saved?.time_mode) clockWindows=saved.time_mode==='local' && saved.clock_windows || null;
            if(timeUnits.includes(saved?.trend))activeTrend=saved.trend;
        } catch {range('month');}
        form.elements.from.dataset.date=form.elements.from.value.slice(0,10);
        for(const field of form.querySelectorAll('select[multiple]')) enhance(field);
        await report();
    })();
})();
