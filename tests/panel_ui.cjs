// Optional browser smoke test. Run from repository root with Playwright and Chrome.
const {chromium} = require("playwright");
const assert = require("node:assert/strict");

async function check(browser, width, language) {
  const context = await browser.newContext({viewport:{width,height:width>600?1190:1940},offline:true});
  const page = await context.newPage();
  page.setDefaultTimeout(2200);
  const errors = [];
  page.on("pageerror",error=>errors.push(error.message));
  await page.setContent('<style>body{margin:0;height:100vh}</style><switcher-cloud-overview></switcher-cloud-overview>');
  await page.addScriptTag({path:"custom_components/switcher_cloud/panel.js"});
  await page.evaluate(language => {
    window.actions = [];
    window.reads = [];
    const demo = {
      key:"1", name:"דוד המים", model:"Touch", family:"plug", boiler:true, online:true,
      on:false, owner:false, source:"cloud", power:0, firmware:"1.16",
    };
    const cover = {
      key:"2", name:'<script>Example</script>', model:"Runner", family:"cover", online:true,
      on:true, position:70, owner:true, source:"lan", target:{entity:"cover.demo",binding:"two"},
    };
    document.querySelector("switcher-cloud-overview").hass = {
      language,config:{time_zone:"Asia/Jerusalem"},themes:{darkMode:language==="en"},
      states:{"weather.home":{state:"sunny",attributes:{temperature:21,temperature_unit:"°C"}}},
      async callWS(query) {
        window.reads.push(query);
        if (query.type==="switcher_cloud/overview") return [{
          devices:[{...demo,target:{entity:"switch.demo",binding:window.stale?"changed":"one",timer:90}},cover],
          entry:"synthetic",tariff:0.65,watching:false,saved:0,
        }];
        if (query.type!=="switcher_cloud/activity") throw Error("Unexpected request");
        const {days,months}=query;
        return {
          usage:{
            estimated_kwh:9.18,estimated_cost_ils:5.967,drawing_seconds:13219,
            observed_seconds:518400,missing_seconds:86400,
            days:Array.from({length:months||days||2},(_,i)=>({
              date:(months?"2024-":"2024-03-")+String(i+1).padStart(2,"0"),
              kwh:[null,1.1,2.6,2.3,0.1,0.38,2.7][i%7],missing_seconds:!i?86400:0,drawing_seconds:[null,1584,3744,3312,144,547,3888][i%7],
            })),
          },
          activity:{on_seconds:18000,missing_seconds:86400,count:6,
            runs:[75,30,15,60,90,30].map((minutes,i)=>({
              start:"2024-03-0"+(7-i)+"T18:00:00+02:00",
              end:"2024-03-0"+(7-i)+"T"+(18+Math.floor(minutes/60))+":"+String(minutes%60).padStart(2,"0")+":00+02:00",
              seconds:minutes*60,
            }))},
          records:[{state:"on",changed_at:"2024-03-01T10:00:00+02:00",actor:"ha_user"}],
        };
      },
      async callService(...args) {
        window.actions.push(args);
        if (window.failAction) throw Error("Synthetic timeout");
      },
    };
  },language);
  assert.deepEqual(errors,[]);
  assert.equal(await page.locator(".bar").count(),7);
  assert.equal(await page.locator(".run").count(),6);
  assert.equal(await page.locator(".weather").count(),1);
  if (process.env.PANEL_SHOTS && language==="he") {
    const name = width>600?"overview-he":"overview-mobile-he";
    const height = await page.locator("main").evaluate(main=>Math.ceil(main.getBoundingClientRect().bottom));
    await page.setViewportSize({width,height});
    await page.screenshot({path:"docs/screenshots/"+name+".png",fullPage:true});
  }
  const overflow=await page.locator("main").evaluate(main=>main.scrollWidth-main.clientWidth);
  assert.equal(overflow,0,"overflow at width "+width);
  await page.click("#changes");
  await page.click("#m3");
  assert.equal(await page.locator(".bar").count(),3);
  await page.click("#custom");
  await page.fill("#from","2024-03-01");
  await page.fill("#until","2024-03-02");
  await page.click("#apply");
  assert.equal(await page.evaluate(()=>reads.at(-1).start_date),"2024-03-01");
  await page.fill("#minutes","91");
  await page.click('[data-action="timer"]');
  assert.equal(await page.locator("dialog[open]").count(),0);
  await page.click('[data-action="on"]');
  await page.click("#cancel");
  await page.click('[data-action="timer30"]');
  await page.evaluate(()=>window.stale=true);
  await page.click("#send");
  assert.deepEqual(await page.evaluate(()=>actions),[]);
  await page.click('[data-action="timer30"]');
  await page.click("#send");
  assert.deepEqual(await page.evaluate(()=>actions),[
    ["switcher_cloud","turn_on_with_timer",{entity_id:"switch.demo",timer_minutes:30}],
  ]);
  await page.selectOption("#devices","1");
  assert.equal(await page.locator("h1").innerText(),"<script>Example</script>");
  await page.fill("#position","44");
  await page.click('[data-action="position"]');
  await page.click("#send");
  assert.deepEqual(await page.evaluate(()=>actions[1]),["cover","set_cover_position",{entity_id:"cover.demo",position:44}]);
  assert.deepEqual(errors,[]);
  await page.evaluate(()=>window.failAction=true);
  await page.click('[data-action="open"]');
  await page.click("#send");
  assert.equal(await page.evaluate(()=>actions.length),3);
  assert.match(await page.locator(".hint").innerText(),/unconfirmed|לא אומתה/);
  assert.ok(await page.evaluate(()=>reads.every(m=>["switcher_cloud/overview","switcher_cloud/activity"].includes(m.type))));
  await context.close();
}

(async()=>{
  const browser=await chromium.launch({channel:"chrome",headless:true,args:["--disable-background-networking","--disable-component-update","--disable-sync"]});
  try {
    for (const [width,language] of [[1160,"he"],[382,"he"],[320,"en"]]) await check(browser,width,language);
  } finally { await browser.close(); }
})();
