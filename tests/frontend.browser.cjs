const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { chromium } = require(process.env.PLAYWRIGHT_MODULE || 'playwright');
const root = path.resolve(__dirname, '../custom_components/renfe_cercanias/frontend');
(async () => {
 const browser = await chromium.launch({executablePath:process.env.CHROME_PATH || undefined,headless:true});
 try {
  for(const width of [1280,390]){
   const page=await browser.newPage({viewport:{width,height:900}});await page.route('**/*',route=>route.abort());await page.goto('about:blank');
   for(const file of ['renfe-cercanias-card.js','renfe-cercanias-config-card.js','renfe-cercanias-map-card.js'])await page.addScriptTag({type:'module',content:fs.readFileSync(path.join(root,file),'utf8')});
   await page.waitForFunction(()=>customElements.get('renfe-cercanias-map-card'));
   const result=await page.evaluate(()=>{
    const sample='Prueba <img src=x onerror="window.__xss=1"> & "texto"';
    const train={minutes:5,has_realtime:false,line:'C1',headsign:sample,departure:'12:00',scheduled:'12:00'};
    const entity='sensor.renfe_cercanias_synthetic';
    const attrs={journey_name:sample,stop_name:sample,destination_name:sample,trains:[train,train],nucleus:'10',stop_id:'synthetic',positions:[null,{lat:'invalid',lon:0},{lat:40,lon:-3.5,label:`C1-${sample}`,trip_id:`10${sample}`,speed_kmh:sample}]};
    const hass={states:{[entity]:{entity_id:entity,state:'5',attributes:attrs},'sensor.renfe_cercanias_explorador':{entity_id:'sensor.renfe_cercanias_explorador',state:'5',attributes:{...attrs,mode:'explorer'}}},callService:()=>{throw new Error('HA call forbidden')}};
    const card=document.createElement('renfe-cercanias-card');card.setConfig({entity,name:sample});card.hass=hass;document.body.append(card);
    const config=document.createElement('renfe-cercanias-config-card');config.setConfig({title:sample});config.hass=hass;document.body.append(config);
    let icon,popup;window.L={map:()=>({setView(){return this},invalidateSize(){}}),tileLayer:()=>({addTo(){return this}}),layerGroup:()=>({addTo(){return this},clearLayers(){},addLayer(){}}),divIcon:opts=>{icon=opts.html;return opts},marker:()=>({bindPopup(html){popup=html},bindTooltip(){}})};
    const map=document.createElement('renfe-cercanias-map-card');map.setConfig({entity,title:sample,height:'<img src=x>',show_stations:false});map.hass=hass;document.body.append(map);
    const temp=document.createElement('template');temp.innerHTML=`${icon||''}${popup||''}`;
    const editor=document.createElement('renfe-cercanias-card-editor');editor.hass=hass;editor.setConfig({entity,name:sample});document.body.append(editor);
    const scheduleOnly=card.shadowRoot.textContent.includes('Solo horario');
    const stale={...hass,states:{...hass.states,[entity]:{...hass.states[entity],state:'unavailable'},'sensor.renfe_cercanias_explorador':{...hass.states['sensor.renfe_cercanias_explorador'],state:'unavailable'}}};
    const display={cards:[card,config,map].map(el=>({hasText:el.shadowRoot.textContent.includes(sample),imgs:el.shadowRoot.querySelectorAll('img').length})),popup:temp.content.textContent,popupImages:temp.content.querySelectorAll('img').length,name:editor.shadowRoot.getElementById('name').value,sample,mapHeight:map.shadowRoot.querySelector('style').textContent.includes('height: 440px'),version:config.shadowRoot.textContent.includes('26.12.027'),xss:window.__xss,scheduleOnly};
    card.hass=stale;map.hass=stale;
    display.noStale=card.shadowRoot.textContent.includes('Datos no disponibles') && !card.shadowRoot.textContent.includes('En hora') && map._getPositions().length===0;
    return display;
   });
   assert.deepEqual(result.cards,[{hasText:true,imgs:0},{hasText:true,imgs:0},{hasText:true,imgs:0}]);assert.equal(result.popupImages,0);assert.ok(result.popup.includes(result.sample));assert.equal(result.name,result.sample);assert.equal(result.mapHeight,true);assert.equal(result.version,true);assert.equal(result.xss,undefined);assert.equal(result.scheduleOnly,true);assert.equal(result.noStale,true);await page.close();console.log(`PASS Edge ${width}px: 3 cards, editor, popup, version; offline synthetic data`);
  }
 } finally {await browser.close()}
})().catch(err=>{console.error(err);process.exitCode=1});
