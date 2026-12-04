(function () {
  'use strict';
  function esc(value) {
    const span = document.createElement('span');
    span.textContent = String(value ?? '');
    return span.innerHTML;
  }
  function extraHistoryHTML(rows,errors){
    var labels={receipt:'普通收货',unplanned:'无采购单收货',express:'快递单登记',joint:'联合收货'},states={active:'收货中',paused:'已挂起',closed:'已结束'};
    var html=(rows||[]).map(function(r){
      var tks=(r.trackings||[]).map(function(t){return '<span>物流单号 <strong>'+esc(t.tracking_no)+'</strong>'+(t.first_scan_at?' · 首次扫描 '+esc(t.first_scan_at):'')+' · '+esc(t.total)+' 件</span>';}).join('');
      return '<div class="q-block"><div class="q-title">'+esc(r.label)+'<span class="chip">'+esc(labels[r.source]||'')+'</span>'+(r.state?'<span class="chip'+(r.state==='closed'?' bad':'')+'">'+esc(states[r.state]||r.state)+'</span>':'')+'</div>'
        +'<p>'+esc(r.description)+(r.started_at?' · 开始 '+esc(r.started_at):'')+'</p>'
        +(tks?'<div class="q-kv">'+tks+'</div>':'')
        +'<a class="btn btn-primary" href="'+(r.source==='receipt'?'/?view=query&receipt_sid=':'/'+(r.source==='joint'?'joint':r.source==='express'?'express':'unplanned')+'.html?sid=')+Number(r.id)+'">查看明细 / 继续收货'+(r.source==='joint'?' / 汇总对单':'')+'</a></div>';
    }).join('');
    return html+(errors||[]).map(function(e){return '<p class="error">其他收货来源查询失败：'+esc(e)+'</p>';}).join('');
  }
  window.RegistrationHistory = {html: extraHistoryHTML};
})();
