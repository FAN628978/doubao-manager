(() => {
  const el = id => document.getElementById(id);
  const modal = el('hubModal');
  const labels = {connected:'已连接', connecting:'正在连接', reconnecting:'正在重连',
    disconnected:'已断开', disconnecting:'正在断开', offline:'节点离线'};
  let timer, session = 0, busy = false, ready = false, lastState = '';
  function controls() {
    for (const id of ['hubTest','hubConnect','hubSave']) el(id).disabled = busy || !ready;
    el('hubDisconnect').disabled = busy || !ready || ['disconnected','disconnecting'].includes(lastState);
  }
  function render(data, fill) {
    lastState = data.state;
    el('hubState').textContent = (labels[lastState] || '状态未知') +
      (data.error ? ' · '+data.error : data.center_paused ? ' · 中心已暂停接单' : '');
    el('hubState').classList.toggle('online', lastState === 'connected');
    el('hubHeartbeat').textContent = data.last_heartbeat ? new Date(data.last_heartbeat*1000).toLocaleString('zh-CN',{hour12:false}) : '暂无';
    if (fill) {
      el('hubAddress').value = data.hub_url;
      el('hubName').value = data.name;
      el('hubKey').value = '';
      el('hubKey').placeholder = data.has_key ? '已保存 · 留空继续使用' : '请输入节点密钥';
      el('hubAutoConnect').checked = data.auto_connect;
      el('hubAutoAccept').checked = data.auto_accept;
      el('hubAutoReturn').checked = data.auto_return;
    }
    controls();
  }
  function payload() {
    return {hub_url:el('hubAddress').value.trim(),name:el('hubName').value.trim(),
      key:el('hubKey').value || null, auto_connect:el('hubAutoConnect').checked,
      auto_accept:el('hubAutoAccept').checked, auto_return:el('hubAutoReturn').checked};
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
    el('hubFeedback').textContent = type === 'test' ? '正在验证地址和节点密钥…' : '处理中…';
    try {
      const data = await api('/api/hub/'+type, {method:type==='settings'?'PUT':'POST',
        body:type==='disconnect'?undefined:JSON.stringify(payload())});
      if (version !== session) return;
      if (type !== 'test') render(data,type!=='disconnect');
      el('hubFeedback').textContent = {test:'测试通过，调度中心可达，节点密钥有效。',settings:'设置已保存。',
        connect:'连接请求已发送。',disconnect:'已请求断开。'}[type];
    } catch (e) {
      if (version === session) el('hubFeedback').textContent=e.message;
    } finally {
      if (version === session) { busy=false; controls(); }
    }
  }
  el('hubOpen').addEventListener('click',()=>{
    clearTimeout(timer); ready=false; busy=false; controls();
    el('hubFeedback').textContent=''; el('hubState').textContent='读取中…'; el('hubHeartbeat').textContent='—';
    openModal('hubModal'); refresh(++session);
  });
  new MutationObserver(()=>{
    if (!modal.classList.contains('show')) { clearTimeout(timer); session++; el('hubKey').value=''; }
  }).observe(modal,{attributes:true,attributeFilter:['class']});
  el('hubForm').addEventListener('submit',e=>{e.preventDefault(); action('settings');});
  for (const [id,type] of [['hubTest','test'],['hubConnect','connect'],['hubDisconnect','disconnect']]) {
    el(id).addEventListener('click',()=>action(type));
  }
})();
