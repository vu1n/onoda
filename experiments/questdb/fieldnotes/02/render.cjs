const {chromium}=require('playwright'),assert=require('node:assert/strict'),fs=require('fs');
(async()=>{
const browser=await chromium.launch({channel:'chromium'})
try{
const p=await browser.newPage({viewport:{width:1200,height:630}}),errors=[]
await p.context().setOffline(true)
p.on('pageerror',e=>errors.push(e.message))
p.on('request',r=>{if(/^http/.test(r.url()))errors.push(r.url())})
async function open(file){await p.goto('file://'+process.cwd()+'/'+file+'.html');await p.evaluate(()=>document.fonts.ready)}
await open('card')
await p.screenshot({path:'share.png'})
await open('onoda-note')
for(const width of [1280,390,320]){
await p.setViewportSize({width,height:840})
await p.locator('#energy').focus()
await p.keyboard.press('Home')
assert.equal(await p.innerText('#point'),'0 / 1')
await p.click('#reset')
await p.locator('#energy').focus()
for(let i=0;i<10;i++) await p.keyboard.press('ArrowRight')
assert.equal(await p.innerText('#point'),'1 / 1')
await p.keyboard.press('ArrowRight')
assert.equal(await p.innerText('#point'),'0 / 1')
for(const id of ['state','printed']){
 await p.click('#reset')
 await p.uncheck('#'+id)
 assert.equal(await p.innerText('#point'),'0 / 1')
}
await p.click('#reset')
const changes=()=>p.locator('.charts h3').allTextContents()
assert.deepEqual(await changes(),['+8','+13','+2,045'])
await p.check('#omit')
assert.deepEqual(await changes(),['+7','-1','-1,168'])
await p.click('[data-scope=Ketene]')
assert.deepEqual(await changes(),['+6','-5','-634'])
assert(await p.isDisabled('#omit'))
await p.click('[data-scope=Thioacetone]')
assert.deepEqual(await changes(),['+2','+18','+2,679'])
await p.check('#omit')
assert.deepEqual(await changes(),['+1','+4','-534'])
await p.uncheck('#omit')
await p.click('[data-scope=Both]')
for(const k of ['jobs_total','solver_wall_seconds','accurate_states']){
await p.click('[data-k='+k+']')
assert.equal(await p.locator('.tile').count(),16)
if(k==='accurate_states')assert.equal(await p.locator('.up.tile').count(),7)
assert.equal(await p.evaluate(()=>document.documentElement.scrollWidth),width)
await p.locator('.tile').nth(11).click()
assert.match(await p.innerText('.inspect'),/Ketene/i)
}
}
await p.click('summary')
const pending=p.waitForEvent('download')
await p.click('#csv')
const file=await (await pending).path()
const csv=f=>fs.readFileSync(f,'utf8').replaceAll('\r','')
assert.equal(csv(file),csv('cells.csv'))
await p.click('[data-k=jobs_total]')
await p.pdf({path:'onoda-note.pdf',preferCSSPageSize:true,printBackground:true,tagged:true})
assert.deepEqual(errors,[])
console.log('Card, 3 widths, controls, pair inspection, CSV and print OK')
}finally{await browser.close()}
})()
