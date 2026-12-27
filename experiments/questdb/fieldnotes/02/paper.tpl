<!doctype html>
<html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Onoda 02 · Does project memory help under equal job limits?</title>
<style>@@STYLE@@</style>
<main>
<header><div class="brand"><span class="logo"></span>Onoda</div><span class="cap mastdate">Field notes / 02 &nbsp; · &nbsp; 27 Dec 2026</span><button onclick="print()">Print / PDF</button></header>
<section class="lead">
<div class="cap green">Scientific agents &nbsp; / &nbsp; DeepSeek V4 Flash &nbsp; · &nbsp; Development study</div>
<h1>Memory trailed at 8 jobs.<br>It led at 24.</h1>
<p>We gave the same model two versions of a chemistry task. Both agents had basic instructions. One also had project procedures. With an eight-job limit it got two fewer states right. With 24 jobs it got eight more right, winning six pairs and tying two.</p>
</section>
<div class="controls"><span id="metric" class="cap"></span><div><button data-k="accurate_states">Accuracy</button><button data-k="jobs_total">Jobs</button><button data-k="solver_wall_seconds">Solver seconds</button></div></div>
<div class="chartgrid">
<div class="chart"><div class="line"><h3>8 jobs per run</h3><small class="pill">Hold</small></div><p>13 → 11 accurate states out of 56</p><div class="matrix"></div></div>
<div class="chart"><div class="line"><h3>24 jobs per run</h3><small class="green">Screen passed</small></div><p>16 → 24 accurate states out of 56</p><div class="matrix"></div></div>
</div>
<div class="key"><span><i class="up"></i>More</span><span><i class="flat"></i>Same</span><span><i class="down"></i>Fewer</span><span>M0 basic instructions → M1 adds project procedures</span></div>
<p class="hint">Each tile compares one repeat. A correct prediction identifies the electronic state and places its excitation energy within 0.3 eV of the reference. <span class="web">Select any tile to inspect both runs.</span></p>
<div class="inspect" aria-live="polite"></div>
<section class="block"><h2>Ketene accounts for six of the eight gains</h2>
<p>At the higher limit, the agent with memory won all four ketene pairs while using five fewer jobs and 634 fewer solver seconds in total. On thioacetone, it gained two states and used nearly twice the solver time.</p>
<div class="scroll"><table><thead><tr><th>Limit</th><th>Molecule</th><th>Correct / 28</th><th>Jobs used</th><th>Solver seconds</th></tr></thead><tbody></tbody></table></div>
<p class="hint">Totals across four repeats per row, M0 → M1. Jobs include cache hits. At 24 jobs, total solver time rose 43% with memory, from 4,730 to 6,775 seconds.</p></section>
<section class="block"><h2>What the screen tells us</h2>
<p>All 32 runs finished. The grader found no false successes and the audit found no false accepts. Only the 24-job batch met the accuracy and reliability rules. Estimated model spend across both batches was $1.86.</p>
<p>We ran the eight-job batch first. Timing and job limit changed together, so we cannot attribute the reversal to the limit alone. Four repeats on each of two molecules leave transfer to other molecules open.</p></section>
<section class="next"><small class="green">Proposed replication</small><h2>Can the ketene result repeat?</h2><p>Interleave both job limits in randomized order. Track solver seconds alongside accuracy, and check whether memory still helps on ketene without using more computation.</p></section>
<details><summary>Protocol and data download</summary><p>Two molecules × four repeats × two arms × two limits. Each run targeted seven states. The development screen requires complete pairs, more accurate states overall, no regression on either molecule, no increase in runs without claims, and zero false successes or audit false accepts. The 56 slots per arm at each limit repeat the same tasks.</p><a id="csv" download="cells.csv">Download all 32 runs · CSV</a></details>
<footer class="foot"><span>Onoda &nbsp; / &nbsp; Job limits 02 &nbsp; · &nbsp; QUESTDB</span><span>Development only &nbsp; · &nbsp; Independent domain review pending</span></footer>
</main>
<script>
const rows=@@DATA@@
const q=s=>document.querySelector(s), all=s=>document.querySelectorAll(s)
const labels={accurate_states:'accurate states',jobs_total:'jobs',solver_wall_seconds:'solver seconds'}
const accuracy='accurate_states'
let selected=8, active=accuracy
const pairs=[]
for(const limit of [8,24]) for(const molecule of ['Ketene','Thioacetone']){
  const group=rows.filter(r=>+r.limit===limit && r.case_id==='questdb-'+molecule.toLowerCase())
  const totals=Object.keys(labels).map(k=>['M0','M1'].map(arm=>group.filter(r=>r.arm===arm).reduce((n,r)=>n+Number(r[k]),0)).join(' → '))
  q('tbody').insertAdjacentHTML('beforeend','<tr>'+[limit,molecule,...totals].map(v=>'<td>'+v+'</td>').join('')+'</tr>')
  for(let i=1;i<=4;i++){
    const [a,b]=['M0','M1'].map(arm=>group.find(r=>r.arm===arm && +r.repeat===i))
    pairs.push({limit,molecule,i,a,b})
  }
}
function inspect(index){
  selected=index
  const {limit,molecule,i,a,b}=pairs[index]
  all('.tile').forEach((t,j)=>t.setAttribute('aria-current',String(j===index)))
  q('.inspect').innerHTML='<div><small>'+limit+' jobs / Repeat '+i+'</small><strong>'+molecule+'</strong></div>'+[a,b].map(r=>'<div><small>'+r.arm+'</small><strong>'+r.accurate_states+' of 7 correct</strong><p>'+r.jobs_total+' jobs · '+r.solver_wall_seconds+' solver seconds</p></div>').join('')
}
function draw(k){
  active=k
  q('#metric').textContent='Change in '+labels[k]+' · M1 − M0'
  all('[data-k]').forEach(t=>t.setAttribute('aria-pressed',String(t.dataset.k===k)))
  all('.matrix').forEach(grid=>grid.innerHTML='<small></small>'+[1,2,3,4].map(i=>'<small>R'+i+'</small>').join(''))
  pairs.forEach(({limit,molecule,i,a,b},index)=>{
    const grid=all('.matrix')[Math.floor(index/8)]
    if(i===1)grid.insertAdjacentHTML('beforeend','<span class="rowname">'+molecule+'</span>')
    const d=b[k]-a[k], tile=document.createElement('button')
    tile.className='tile '+(d>0?'up':d<0?'down':'flat')
    const values=a[k]+' → '+b[k]
    tile.innerHTML=(d>0?'+':'')+d+'<em>'+values+'</em>'
    tile.setAttribute('aria-label',[limit+' jobs',molecule,'repeat '+i,labels[k],values].join(', '))
    tile.onclick=()=>inspect(index)
    grid.append(tile)
  })
  inspect(selected)
}
all('[data-k]').forEach(t=>t.onclick=()=>draw(t.dataset.k))
draw(accuracy)
let restore
onbeforeprint=()=>{restore=active;draw(accuracy)}
onafterprint=()=>draw(restore)
q('#csv').href=URL.createObjectURL(new Blob([[Object.keys(rows[0]),...rows.map(Object.values)].map(v=>v.join(',')).join('\n')+'\n'],{type:'text/csv'}))
</script></html>
