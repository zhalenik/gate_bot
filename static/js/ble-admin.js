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
    const response=await fetch(url,options);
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
          row.append(node('td',entry.name),node('td',entry.id),node('td',entry.phone||'—'));
          const actions=node('td');
          actions.append(button('Переименовать',()=>{
            const name=prompt('Имя метки',entry.name);
            if(name?.trim())refresh({action:'rename',id:entry.id,name});
          }));
          if(entry.phone)actions.append(button('Отвязать ворота',()=>{
            if(confirm('Отвязать метку «'+entry.name+'» от ворот во всех филиалах?'))refresh({action:'release',id:entry.id});
          }));
          actions.append(button('Удалить',()=>{
            if(confirm('Удалить метку «'+entry.name+'» из каталога и всех филиалов?'))refresh({action:'delete',id:entry.id});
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
      refresh({action:'create',id:create.elements.id.value,name:create.elements.name.value});
    });
    refresh();
    return;
  }

  const panel=document.getElementById('branchBlePanel'),toggle=document.getElementById('branchBleEnabled');
  let branch='',state=null,sequence=0,busy=false;
  function removeControls(){
    for(const control of document.querySelectorAll('[data-ble-control]'))control.remove();
  }
  function render(openGate){
    removeControls();
    toggle.checked=state.enabled;
    const rows=new Map(Array.from(document.querySelectorAll('#settingsButtons tr'),row=>[row.dataset.stableId,row]));
    for(const gate of state.gates){
      const row=rows.get(gate.stable_id);
      if(!row||row.querySelector('[data-field=type]').value!=='gate')continue;
      if(row.dataset.bleChanged)continue;
      const details=node('details');
      details.dataset.bleControl='';details.open=gate.stable_id===openGate;
      details.append(node('summary','BLE-метки · '+gate.beacons.length));
      for(const tag of gate.beacons){
        const item=node('div','','action-buttons'),label=node('label','','checkbox-label'),checkbox=node('input');
        checkbox.type='checkbox';checkbox.checked=tag.enabled;
        checkbox.onchange=()=>refresh({action:'toggle',id:tag.id,stable_id:gate.stable_id,gate_id:gate.gate_id,enabled:checkbox.checked});
        label.append(checkbox,document.createTextNode(tag.name+' · '+tag.id));
        item.append(label,button('Отвязать',()=>{
          if(confirm('Отвязать метку «'+tag.name+'» в этом филиале?'))refresh({action:'detach',id:tag.id,stable_id:gate.stable_id,gate_id:gate.gate_id});
        }));
        details.append(item);
      }
      const controls=node('div','','action-buttons'),input=node('input');
      input.type='text';input.placeholder='Beacon ID';input.maxLength=80;input.autocomplete='off';
      input.setAttribute('aria-label','Beacon ID для ворот «'+gate.label+'»');
      const bind=()=>{if(input.value.trim())refresh({action:'bind',id:input.value.trim(),stable_id:gate.stable_id,gate_id:gate.gate_id});else input.focus();};
      input.onkeydown=event=>{if(event.key==='Enter'){event.preventDefault();bind();}};
      controls.append(input,button('Привязать',bind));details.append(controls);
      row.lastElementChild.append(details);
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
      state=result;render(action?.stable_id);
      tell(action?'Настройки меток сохранены.':'');
    }catch(error){
      if(sequence!==current)return;
      if(state)render(action?.stable_id);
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
