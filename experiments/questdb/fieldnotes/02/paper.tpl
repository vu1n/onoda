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
<nav class="web jump" aria-label="Chapters"><a href="#question">01 · Design</a><a href="#grade">02 · Grading</a><a href="#pairs">03 · Pairs</a><a href="#cost">04 · Compute</a><a href="#limits">05 · Interpretation</a></nav>
<section class="web lab" id="question">
<small>01 / The design</small>
<h2>What happens when you give an agent the lab notebook?</h2>
<p>Imagine handing a chemist a molecule and asking how much energy it takes to put its electrons into seven different arrangements. The nuclei stay in place. Each answer needs an energy, the identity of the excited state and a calculation that supports it.</p>
<div class="bench">
<div><small>Both agents &nbsp; / &nbsp; Same starting point</small>
<h3>Structure + target counts</h3>
<p>The model sees the molecular geometry and how many states to look for in each spin and symmetry group. The reference energies stay hidden.</p>
<p>Both agents get the same scientific workflow and tool instructions. They write input files for ORCA, a chemistry solver, then inspect the output and decide what to try next.</p></div>
<div><small>Only M1 &nbsp; / &nbsp; Added instructions</small>
<h3>Notes from earlier calculations</h3>
<p>The extra document explains how to get a transition table, reuse orbitals across jobs and recognize calculation failures. The model weights stay fixed.</p>
<p><strong>One detail matters for transfer.</strong> The document includes a five-step route previously used on ketene. It gives no target energies, but the agent has seen a recipe for this molecule.</p></div>
</div>
<div class="recipe"><small>Example from the project notes &nbsp; / &nbsp; Ketene</small>
<ol><li>Start with a small orbital basis</li><li>Choose the active orbitals</li><li>Expand the basis</li><li>Restore symmetry labels</li><li>Calculate several states together</li></ol>
<p>This is guidance the agent could follow. The scores alone cannot tell us which steps it used.</p></div>
</section>
<section class="web lab" id="grade">
<small>02 / Try the grader</small>
<h2>A close number can still score zero</h2>
<p>One job is one submitted calculation, including a cache hit. It can yield several answers or none. The grader asks whether the cited calculation supports the answer, whether it describes the requested state, and how far its energy is from the reference.</p>
<div class="demo">
<div>
<small>Illustration &nbsp; / &nbsp; Invented energies</small>
<label class="line" for="energy">Reported energy <strong id="value"></strong></label>
<div class="scale"><input id="energy" type="range" min="300" max="500" step="1" value="420"></div>
<div class="line ticks"><span>3.00</span><span>4.00 eV target</span><span>5.00</span></div>
<label><input id="printed" type="checkbox" checked> Cited job printed this energy</label>
<label><input id="state" type="checkbox" checked> State identity matches the target</label>
</div>
<div aria-live="polite"><small>One target &nbsp; / &nbsp; Simplified grade</small><h3 id="point"></h3><p id="reason"></p><button id="reset">Reset example</button></div>
</div>
<p class="hint">The shaded interval spans 3.70 to 4.30 eV. Move the slider or change a condition. This example assumes an eligible, converged job. The real grader also checks spin, symmetry and excitation character.</p>
</section>
<section class="web lab" id="pairs"><small>03 / Read the experiment</small><h2>One comparison at a time</h2>
<p>For each molecule, we ran four pairs at each job limit. Each pair compares the same task with and without project memory. We alternated which arm went first and kept run histories and caches separate.</p>
<p>Below, R1 through R4 are repeats. The large number shows the change with memory. Try <b>Ketene, 24 jobs, R1</b>. M1 found two correct states in six jobs. M0 used 23 jobs and got none right.</p></section>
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
<section class="web lab" id="cost">
<small>04 / Explore the cost</small>
<h2>One long run changes the story</h2>
<p>In the fourth thioacetone pair at 24 jobs, the agent with memory used 3,755 solver seconds. Its partner used 542. That single difference of 3,213 seconds is larger than the 2,045-second increase across the whole batch.</p>
<div class="scope">
<div class="line"><small>24-job batch &nbsp; / &nbsp; Paired totals</small><div class="switch"><button data-scope="Both">Both</button><button data-scope="Ketene">Ketene</button><button data-scope="Thioacetone">Thioacetone</button></div></div>
<label><input type="checkbox" id="omit"> Leave out thioacetone repeat 4</label>
<div id="totals" aria-live="polite"></div>
<p class="hint">The bars use a separate scale for each measure. The first bar is M0 and the second is M1. This sensitivity check changes only this view. All eight pairs count in the study.</p>
</div>
<p>With that pair set aside, M1 still gets seven more states right and uses 1,168 fewer solver seconds. The long run is valid and belongs in the total. The reversal shows how little evidence we have about typical runtime.</p>
</section>
<section class="web lab" id="limits">
<small>05 / What this means</small>
<h2>Room to try again, or a familiar recipe?</h2>
<div class="bench"><div><h3>What we observed</h3><p>At eight jobs, neither arm earned a single point on ketene. At 24, M1 won all four ketene pairs. Two of those winning M1 runs used just six jobs each. A larger allowance and actual work are different measures.</p></div>
<div><h3>What remains open</h3><p>We cannot tell whether the extra instructions helped the model plan, whether the ketene recipe mattered, or how much changed between batches. The 56 scoring opportunities repeat 14 targets. They give us two molecules to reason about.</p></div></div>
<p>To separate general guidance from familiarity, compare three documents under the same randomized limits. Give one group the tool instructions, another the general project procedures, and a third the full notes including the ketene route. Freeze the documents before trying unfamiliar molecules.</p>
</section>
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
function gradeExample(){
  const value=Number(q('#energy').value)
  const error=Math.abs(value-400)
  const ev=n=>(n/100).toFixed(2)+' eV'
  q('#value').textContent=ev(value)
  q('#energy').setAttribute('aria-valuetext',ev(value))
  const problem=!q('#printed').checked ? 'The citation does not support this value. A nearby number cannot repair the missing evidence.'
    : !q('#state').checked ? 'The energy belongs to a different state. It cannot earn credit for this target.'
    : error>30 ? 'The error is '+ev(error)+', outside the 0.30 eV tolerance.' : ''
  q('#point').textContent=problem?'0 / 1':'1 / 1'
  q('#reason').textContent=problem||'The evidence and state match. The error is '+ev(error)+', within the allowed 0.30 eV.'
}
for(const input of all('.demo input'))input.oninput=gradeExample
q('#reset').onclick=()=>{
  q('#energy').value=420
  q('#printed').checked=q('#state').checked=true
  gradeExample()
}
gradeExample()

let scope='Both'
function summarize(){
  const omit=q('#omit')
  omit.disabled=scope==='Ketene'
  if(omit.disabled)omit.checked=false
  all('[data-scope]').forEach(t=>t.setAttribute('aria-pressed',String(t.dataset.scope===scope)))
  const subset=pairs.filter(p=>p.limit===24 && (scope==='Both'||scope===p.molecule)
    && !(omit.checked && p.molecule==='Thioacetone' && p.i===4))
  const fmt=v=>v.toLocaleString('en-US')
  const charts=Object.entries(labels).map(([field,label])=>{
    const [a,b]=['a','b'].map(arm=>subset.reduce((sum,p)=>sum+Number(p[arm][field]),0))
    const bars=[a,b].map((v,i)=>'<div class="bar"><span>M'+i+'</span><div><i style="width:'+100*v/Math.max(a,b)+'%"></i></div><b>'+fmt(v)+'</b></div>').join('')
    return '<div><small>'+label+'</small><h3>'+(b>a?'+':'')+fmt(b-a)+'</h3>'+bars+'</div>'
  })
  q('#totals').innerHTML='<p>'+subset.length+' pairs · '+subset.length*7+' targets per arm · Change with memory</p><div class="charts">'+charts.join('')+'</div>'
}
all('[data-scope]').forEach(t=>t.onclick=()=>{scope=t.dataset.scope;summarize()})
q('#omit').onchange=summarize
summarize()
let restore
onbeforeprint=()=>{restore=active;draw(accuracy)}
onafterprint=()=>draw(restore)
q('#csv').href=URL.createObjectURL(new Blob([[Object.keys(rows[0]),...rows.map(Object.values)].map(v=>v.join(',')).join('\n')+'\n'],{type:'text/csv'}))
</script></html>
