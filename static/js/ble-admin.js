(() => {
  'use strict';
  const notice=document.getElementById('bleNotice');
  if(!notice)return;
  const node=(tag,text='',className='')=>{
    const element=document.createElement(tag);
    element.textContent=text;
    if(className)element.className=className;
    return element;
  };
  const button=(label,callback)=>{
    const element=node('button',label,'btn-action');
    element.type='button';element.addEventListener('click',callback);
    return element;
  };
  function tell(message,error=false){
    notice.textContent=message;
    notice.className=error?'alert alert-error':'form-hint';
  }
  async function request(url,body){
    const options={cache:'no-store',credentials:'same-origin'};
    if(body){
      options.method='POST';
      options.headers={'Content-Type':'application/json','X-CSRF-Token':document.querySelector('meta[name=csrf-token]').content};
      options.body=JSON.stringify(body);
    }
    const response=await GateBotForms.fetch(url,options);
    if(!response.headers.get('Content-Type')?.includes('application/json'))throw Error('Обновите страницу и войдите в кабинет.');
    const result=await response.json();
    if(!response.ok)throw Error(result.message||'Не удалось сохранить настройки меток.');
    return result;
  }

  const create=document.getElementById('bleInventoryForm');
  if(create){
    const table=document.getElementById('bleInventory');
    let busy=false;
    async function refresh(action){
      if(busy)return;
      busy=true;
      create.querySelector('[type=submit]').disabled=true;
      table.querySelectorAll('button').forEach(el=>{el.disabled=true;});
      try{
        const {beacons}=await request('/admin/api/ble-beacons',action);
        if(action?.action==='create')create.reset();
        table.replaceChildren();
        for(const entry of beacons){
          const row=node('tr');
          row.append(node('td',entry.bind_code),node('td',entry.id),node('td',entry.phone||(entry.branch_id?'Метка сброса · филиал '+entry.branch_id:'—')));
          const actions=node('td');
          actions.append(button('Изменить код',()=>{
            const code=prompt('Код привязки (оставьте пустым для автоматического выбора)',entry.bind_code);
            if(code!==null)refresh({action:'change_code',id:entry.id,bind_code:code.trim()});
          }));
          if(entry.phone||entry.branch_id)actions.append(button('Освободить метку',()=>{
            if(confirm('Снять все привязки метки '+entry.bind_code+'?'))refresh({action:'release',id:entry.id});
          }));
          actions.append(button('Удалить',()=>{
            if(confirm('Удалить метку '+entry.bind_code+' из каталога и всех филиалов?'))refresh({action:'delete',id:entry.id});
          }));
          row.append(actions);table.append(row);
        }
        tell(beacons.length?(action?'Каталог обновлён.':''):'В каталоге пока нет меток.');
      }catch(error){tell(error.message,true);}finally{
        busy=false;
        create.querySelector('[type=submit]').disabled=false;
        table.querySelectorAll('button').forEach(el=>{el.disabled=false;});
      }
    }
    create.addEventListener('submit',event=>{
      event.preventDefault();
      refresh({action:'create',id:create.elements.id.value,bind_code:create.elements.bind_code.value.trim()});
    });
    const form=document.getElementById('bleLocationForm'),locations=document.getElementById('bleLocations');
    const cancel=document.getElementById('bleLocationCancel'),locationNotice=document.getElementById('bleLocationNotice');
    let savingLocation=false;
    function editLocation(entry){
      for(const key of ['id','name','param1','param2','param3'])form.elements[key].value=entry?.[key]||'';
      form.elements.name.readOnly=entry?.id==='office';
      cancel.hidden=!entry;
      document.getElementById('bleLocationHeading').textContent=entry?'Изменить расположение':'Добавить расположение';
    }
    async function refreshLocations(action){
      if(savingLocation)return;
      savingLocation=true;
      try{
        const result=await request('/admin/api/ble-locations',action);
        locations.replaceChildren();
        for(const entry of result.locations){
          const row=node('tr'),actions=node('td');
          for(const key of ['name','param1','param2','param3'])row.append(node('td',entry[key]||'—'));
          actions.append(button('Изменить',()=>{editLocation(entry);form.elements[entry.id==='office'?'param1':'name'].focus();}));
          if(entry.id!=='office')actions.append(button('Удалить',()=>{
            if(confirm('Удалить расположение «'+entry.name+'»?'))refreshLocations({action:'delete',id:entry.id});
          }));
          row.append(actions);locations.append(row);
        }
        if(action)editLocation(null);
        locationNotice.textContent=action?'Расположения сохранены.':'';
      }catch(error){locationNotice.textContent=error.message;}finally{savingLocation=false;}
    }
    cancel.onclick=()=>editLocation(null);
    form.onsubmit=event=>{
      event.preventDefault();
      const data=Object.fromEntries(new FormData(form));
      data.action=data.id?'edit':'create';
      if(!data.id)delete data.id;
      refreshLocations(data);
    };
    refreshLocations();
    refresh();
    return;
  }

  const panel=document.getElementById('branchBlePanel'),toggle=document.getElementById('branchBleEnabled');
  let branch='',state=null,sequence=0,busy=false;
  function removeControls(){
    for(const control of document.querySelectorAll('[data-ble-control]'))control.remove();
  }
  function renderPlacements(host,gate,openGate){
    const reset=!gate, scope=reset?{}:{stable_id:gate.stable_id,gate_id:gate.gate_id};
    const tags=reset?state.reset_beacons:gate.beacons;
    const action=(type,values)=>refresh({action:reset?type+'_reset':type,...scope,...values});
    const details=node('details');
    details.dataset.bleControl='';
    details.open=(reset?'reset':gate.stable_id)===openGate;
    details.append(node('summary',(reset?'Метки сброса':'BLE-метки')+' · '+tags.length));
    function editor(tag){
      const fields=node('div','','form-group'), name=node('input'), code=node('input'), position=node('select');
      code.placeholder='Код привязки';code.maxLength=12;code.autocomplete='off';
      code.setAttribute('aria-label','Код привязки');
      name.placeholder='Имя метки';name.maxLength=100;name.value=tag?.name||'';
      name.setAttribute('aria-label','Имя метки');
      position.setAttribute('aria-label','Расположение метки');
      for(const place of state.locations.filter(p=>reset?p.id==='office':p.id!=='office')){
        const option=node('option',place.name);option.value=place.id;position.append(option);
      }
      if(tag)position.value=tag.location_id;
      position.disabled=reset;
      function submit(){
        if(!tag&&!code.value.trim()){code.focus();return;}
        if(!name.value.trim()){name.focus();return;}
        action(tag?'edit':'bind',{bind_code:tag?.bind_code||code.value.trim(),name:name.value.trim(),
          ...(reset?{}:{location_id:position.value})});
      }
      if(!tag)fields.append(code);
      fields.append(name,position,button(tag?'Сохранить':'Привязать',submit));
      fields.onkeydown=event=>{if(event.key==='Enter'&&event.target.tagName==='INPUT'){event.preventDefault();submit();}};
      return fields;
    }
    for(const tag of tags){
      const item=node('div','','action-buttons'),label=node('label','','checkbox-label'),checkbox=node('input');
      checkbox.type='checkbox';checkbox.checked=tag.enabled;
      checkbox.onchange=()=>action('toggle',{bind_code:tag.bind_code,enabled:checkbox.checked});
      const location=state.locations.find(p=>p.id===tag.location_id);
      label.append(checkbox,document.createTextNode(tag.name+' · '+(location?.name||'')+' · '+tag.bind_code));
      const edit=node('details');edit.append(node('summary','Изменить'),editor(tag));
      item.append(label,edit,button('Отвязать',()=>{
        if(confirm('Отвязать метку «'+tag.name+'» в этом филиале?'))action('detach',{bind_code:tag.bind_code});
      }));
      details.append(item);
    }
    details.append(editor(null));host.append(details);
  }
  function render(openGate){
    removeControls();
    toggle.checked=state.enabled;
    if(!state.entitled || !state.enabled)return;
    renderPlacements(panel,null,openGate);
    const rows=new Map(Array.from(document.querySelectorAll('#settingsButtons tr'),row=>[row.dataset.stableId,row]));
    for(const gate of state.gates){
      const row=rows.get(gate.stable_id);
      if(!row||row.querySelector('[data-field=type]').value!=='gate')continue;
      if(row.dataset.bleChanged)continue;
      renderPlacements(row.lastElementChild,gate,openGate);
    }
  }
  document.getElementById('settingsButtons').addEventListener('input',event=>{
    if(!event.target.matches('[data-field=type],[data-field=phone]'))return;
    const row=event.target.closest('tr');row.dataset.bleChanged='1';
    row.querySelector('[data-ble-control]')?.remove();
  });
  async function refresh(action){
    if(busy)return;
    busy=true;
    const current=++sequence;
    toggle.disabled=true;
    document.querySelectorAll('[data-ble-control] input,[data-ble-control] button').forEach(el=>{el.disabled=true;});
    try{
      const result=await request('/admin/api/branches/'+encodeURIComponent(branch)+'/ble',action);
      if(sequence!==current)return;
      state=result;render(action?.stable_id||(action?.action.endsWith('_reset')?'reset':null));
      tell(action?'Настройки меток сохранены.':'');
    }catch(error){
      if(sequence!==current)return;
      if(state)render(action?.stable_id||(action?.action.endsWith('_reset')?'reset':null));
      tell(error.message,true);
    }finally{if(sequence===current){toggle.disabled=false;busy=false;}}
  }
  toggle.onchange=()=>refresh({action:'configure',enabled:toggle.checked});
  function select(id){
    ++sequence;branch=id?String(id):'';state=null;busy=false;removeControls();tell('');
    panel.hidden=!branch;toggle.checked=false;
    if(branch)refresh();
  }
  document.addEventListener('gatebot:branch-settings-loaded',event=>select(event.detail.branchId));
  select(document.getElementById('settingsBranchId')?.value);
})();
