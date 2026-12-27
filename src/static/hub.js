(() => {
  const el = id => document.getElementById(id);
  const modal = el('hubModal');
  const autoAccept = el('hubAutoAccept');
  let acceptBusy = false;
  async function loadAutoAccept() {
    if (acceptBusy) return;
    acceptBusy = true;
    autoAccept.disabled = true;
    try {
      const data = await api('/api/hub/status');
      autoAccept.checked = data.auto_accept;
      autoAccept.disabled = false;
      autoAccept.closest('label').title = '领取新的调度中心任务';
    } catch (e) {
      autoAccept.closest('label').title = e.message;
    } finally {
      acceptBusy = false;
      autoAccept.disabled = false;
    }
  }
  autoAccept.addEventListener('change', async () => {
    const enabled = autoAccept.checked;
    acceptBusy = true;
    autoAccept.disabled = true;
    try {
      const data = await api('/api/hub/auto-accept', {
        method:'PUT', body:JSON.stringify({auto_accept:enabled})
      });
      autoAccept.checked = data.auto_accept;
    } catch (e) {
      autoAccept.checked = !enabled;
      toast(e.message, true);
    } finally {
      acceptBusy = false;
      autoAccept.disabled = false;
    }
  });
  const labels = {connected:'已连接', connecting:'正在连接', reconnecting:'正在重连',
    disconnected:'已断开', disconnecting:'正在断开', offline:'节点离线',
    removed:'接入已停用', pending_approval:'等待审批'};
  let timer, session = 0, busy = false, ready = false, lastState = '';
  let removedAddress = '';
  function controls() {
    el('hubConnect').textContent = removedAddress && removedAddress === el('hubAddress').value.trim() ? '重新申请接入' : '连接';
    for (const id of ['hubTest','hubConnect','hubSave']) el(id).disabled = busy || !ready;
    el('hubDisconnect').disabled = busy || !ready || ['disconnected','disconnecting'].includes(lastState);
  }
  function render(data, fill) {
    lastState = data.state;
    if (lastState === 'removed') removedAddress = data.hub_url;
    if (lastState === 'connected' || lastState === 'pending_approval') removedAddress = '';
    el('hubState').textContent = (labels[lastState] || '状态未知') +
      (data.error ? ' · '+data.error : data.center_paused ? ' · 中心已暂停接单' : '');
    el('hubState').classList.toggle('online', lastState === 'connected');
    el('hubHeartbeat').textContent = data.last_heartbeat ? new Date(data.last_heartbeat*1000).toLocaleString('zh-CN',{hour12:false}) : '暂无';
    if (fill) {
      el('hubAddress').value = data.hub_url;
      el('hubName').value = data.name;
      el('hubAutoConnect').checked = data.auto_connect;
      el('hubAutoReturn').checked = data.auto_return;
    }
    controls();
  }
  function payload() {
    return {hub_url:el('hubAddress').value.trim(),name:el('hubName').value.trim(),
      auto_connect:el('hubAutoConnect').checked,
      auto_return:el('hubAutoReturn').checked};
  }
  async function refresh(version) {
    if (version !== session || !modal.classList.contains('show')) return;
    if (!busy) {
      try {
        const data = await api('/api/hub/status');
        if (version === session && !busy) {
          const fill = !ready;
          ready = true;
          render(data,fill);
        }
      } catch (e) {
        if (version === session) { el('hubState').textContent = '状态读取失败'; el('hubFeedback').textContent=e.message; }
      }
    }
    if (version === session) timer=setTimeout(()=>refresh(version),2000);
  }
  async function action(type) {
    if (busy || !ready) return;
    if (type !== 'disconnect' && !el('hubForm').reportValidity()) return;
    busy=true; controls();
    const version=session;
    el('hubFeedback').textContent = type === 'test' ? '正在测试节点连接…' : '处理中…';
    try {
      const data = await api('/api/hub/'+type, {method:type==='settings'?'PUT':'POST',
        body:type==='disconnect'?undefined:JSON.stringify(payload())});
      if (version !== session) return;
      if (type === 'reapply' || (type === 'test' && data.node_verified)) removedAddress = '';
      if (type !== 'test') render(data,type!=='disconnect');
      el('hubFeedback').textContent = {test:data.node_verified?'调度中心可达，本机节点身份已通过校验。':'调度中心可达。请点击“连接”发送注册心跳，首次接入需管理员审批。',settings:'设置已保存。',
        connect:'连接请求已发送。',disconnect:'已请求断开。',
        reapply:data.application_state==='approved'?'接入已获批准，正在连接。':'重新接入申请已提交。请在调度中心「电脑节点」批准接入，批准后本机会自动连接。'}[type];
    } catch (e) {
      if (version === session) {
        if (e.status === 410) removedAddress = el('hubAddress').value.trim();
        el('hubFeedback').textContent=e.message;
      }
    } finally {
      if (version === session) { busy=false; controls(); }
    }
  }
  el('hubOpen').addEventListener('click',()=>{
    clearTimeout(timer); ready=false; busy=false; controls();
    el('hubFeedback').textContent=''; el('hubState').textContent='读取中…'; el('hubHeartbeat').textContent='—';
    openModal('hubModal'); refresh(++session);
  });
  loadAutoAccept();
  window.addEventListener('focus', loadAutoAccept);
  new MutationObserver(()=>{
    if (!modal.classList.contains('show')) { clearTimeout(timer); session++; }
  }).observe(modal,{attributes:true,attributeFilter:['class']});
  el('hubForm').addEventListener('submit',e=>{e.preventDefault(); action('settings');});
  el('hubAddress').addEventListener('input', controls);
  el('hubConnect').addEventListener('click',()=>action(removedAddress && removedAddress===el('hubAddress').value.trim()?'reapply':'connect'));
  for (const [id,type] of [['hubTest','test'],['hubDisconnect','disconnect']]) {
    el(id).addEventListener('click',()=>action(type));
  }
})();
