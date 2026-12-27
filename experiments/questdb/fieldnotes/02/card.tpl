<!doctype html><meta charset=utf-8><style>@@STYLE@@
body{background:#103533;color:var(--paper);padding:32px 56px}header{border-color:#ffffff60;padding:0 0 22px}.cap{font-size:16px;color:var(--mint)}
section{display:grid;grid-template-columns:1.25fr 1fr;gap:42px;align-items:center;height:454px}
h1{font-size:73px;line-height:1.04;margin:19px 0 24px}p{font-size:24px;color:#dfebe5;line-height:1.36}
.row{display:flex;justify-content:space-between;align-items:center;font-size:24px;margin:24px 0 10px}
.track{height:18px;border-radius:3px;background:#ffffff18;margin:6px 0}.track div{height:100%;border-radius:3px;background:#8caaa3}.memory div{background:var(--mint)}
footer{border-top:1px solid #ffffff60;padding-top:22px;display:flex;justify-content:space-between;font-size:20px}</style>
<header><div class="brand"><span class="logo"></span>Onoda</div><span class="cap">Field notes / 02 &nbsp; · &nbsp; Scientific agents</span></header>
<section><div><div class="cap">DeepSeek V4 Flash &nbsp; / &nbsp; Project memory</div><h1>Memory trailed<br>at 8 jobs.<br>It led at 24.</h1>
<p>At the higher limit, memory won six pairs and tied two. It also used 43% more solver time.</p></div>
<div><div class="cap">Correct states out of 56</div><div id="plot"></div><p style="font-size:18px;margin-top:22px">Basic instructions &nbsp; → &nbsp; <span style="color:var(--mint)">With project memory</span></p></div></section>
<footer><span>32 runs &nbsp; / &nbsp; Two development molecules</span><span>Only the 24-job batch passed the screen</span></footer>
<script>
const rows=@@DATA@@
for(const n of [8,24]){
 const totals=['M0','M1'].map(arm=>rows.filter(r=>r.arm===arm&&+r.limit===n).reduce((s,r)=>s+Number(r.accurate_states),0))
 document.querySelector('#plot').insertAdjacentHTML('beforeend','<div class="row"><span>'+n+' jobs</span><strong>'+totals.join(' → ')+'</strong></div>'+totals.map((v,i)=>'<div class="track '+(i?'memory':'')+'"><div style="width:'+100*v/56+'%"></div></div>').join(''))
}
</script>
