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

async function labels(browser,language) {
  const context=await browser.newContext({offline:true,viewport:{width:320,height:900}});
  const page=await context.newPage();
  page.setDefaultTimeout(2300);
  const errors=[], requests=[];
  page.on("pageerror",e=>errors.push(e.message));
  page.on("request",r=>requests.push(r.url()));
  await page.clock.install();
  await page.setContent('<style>body{margin:0;height:100vh}</style><switcher-cloud-overview></switcher-cloud-overview>');
  await page.addScriptTag({path:"custom_components/switcher_cloud/panel.js"});
  await page.evaluate(language=>{
    window.panel=document.querySelector("switcher-cloud-overview");
    window.reads=[];
    window.statusData={status:"waiting"};
    window.actions=[];
    window.photosClosed=0;
    window.photoResults=[];
    // Native QR recognition is optional. Simulate only the recognizer, no camera or network.
    Object.defineProperty(window,"BarcodeDetector",{value:language==="he"?class {
      constructor(opts){if (opts.formats[0]!=="qr_code") throw Error("Unexpected detector");}
      async detect(){return window.photoResults;}
    }:undefined, configurable:true});
    if (language==="he") window.createImageBitmap=async()=>({
      width:500,height:400,close(){window.photosClosed++;},
    });
    panel.hass={
      language,config:{time_zone:"Asia/Jerusalem"},themes:{},states:{},
      connection:new EventTarget(),user:{id:"first"},
      async callService(...args){window.actions.push(args);},
      async callWS(query){
        reads.push(query);
        if (query.type==="switcher_cloud/overview") return [
          {entry:"empty-A",devices:[]},{entry:"empty-B",devices:[]},
        ];
        if (query.type!=="switcher_cloud/label_status") throw Error("Unexpected lookup");
        if (window.deferReply) return new Promise(resolve=>{window.finishReply=resolve;});
        return window.statusData;
      },
    };
  },language);
  const account=page.locator("#label-account"), field=page.locator("#label-input");
  const result=page.locator("#label-result"), box=page.locator("#label-box summary");
  const checks=()=>page.evaluate(()=>reads.filter(r=>r.type==="switcher_cloud/label_status"));
  const lookup=async value=>{
    await field.fill(value);
    await page.click("#label-check");
    await page.waitForFunction(()=>!panel.shadowRoot.querySelector("#label-check").disabled ||
        !!panel.labelCheck?.next || !!window.finishReply);
  };
  const open=async()=>{
    await box.click();
    await account.selectOption("1");
  };
  const secret="https://invalid.example/label?access=never-send-this&dMaC=02%3A11%3A22%3A33%3A44%3A55#private";
  const address="021122334455";
  await box.click();
  assert.equal(await field.getAttribute("type"),"password");
  assert.equal(await page.locator("#label-photo").count(),Number(language==="he"));
  await lookup(address);
  assert.equal((await checks()).length,0,"No implicit account when multiple are present");
  await account.selectOption("1");
  for (const invalid of [
    "000000000000","031122334455","02:11-22:33:44:55","ftp://example.invalid/?dmac="+address,
    "https://person@example.invalid/?dmac="+address,"https://:pass@example.invalid/?dmac="+address,
    "https://example.invalid/?dmac="+address+"&DMac="+address,"https://example.invalid/?other="+address,
    "https://example.invalid/?dmac="+address+"z".repeat(1050),"https://example.invalid/?dmac=",
  ]) {
    await lookup(invalid);
    assert.equal(await field.inputValue(),"");
  }
  assert.equal((await checks()).length,0);
  await lookup(secret);
  const query={type:"switcher_cloud/label_status",entry:"empty-B",mac:address};
  assert.deepEqual(await checks(),[query]);
  assert.equal(await field.inputValue(),"");
  assert.match(await result.innerText(),/15/);
  assert.equal(await page.locator("main").evaluate(main=>main.scrollWidth-main.clientWidth),0);
  await page.clock.fastForward(15100);
  assert.deepEqual(await checks(),[query,query]);
  await page.evaluate(()=>window.statusData={status:"matched",model:"<b>SL04</b>",owner:false,keys:["42_L1","42_L4"]});
  await page.clock.fastForward(15100);
  assert.match(await result.innerText(),/<b>SL04<\/b>.*(Shared access|גישה משותפת).*1, 4/);
  assert.equal(await result.locator("b").count(),0);
  await page.clock.fastForward(35000);
  assert.equal((await checks()).length,3);
  await page.click("#label-refresh");
  assert.equal(await page.evaluate(()=>reads.at(-1).type),"switcher_cloud/overview");
  await open();
  for (const input of ["02-11-22-33-44-55","0211.2233.4455","02:11:22:33:44:55",address]) {
    await lookup(input);
    assert.deepEqual((await checks()).at(-1),query);
  }
  if (language==="he") {
    const photo=page.locator("#label-photo");
    const payload={name:"secret-name.png",mimeType:"image/png",buffer:Buffer.from("local-only")};
    for (const count of [0,2,1]) {
      const previous=(await checks()).length;
      await page.evaluate(({secret,count})=>window.photoResults=Array.from(
        {length:count},()=>({format:"qr_code",rawValue:secret})),{secret,count});
      await photo.setInputFiles(payload);
      await page.click("#label-check");
      await page.waitForFunction(()=>!panel.shadowRoot.querySelector("#label-check").disabled);
      assert.equal((await checks()).length,previous+Number(count===1));
      assert.equal(await photo.inputValue(),"");
    }
    assert.equal(await page.evaluate(()=>photosClosed),3);
  }
  await page.evaluate(()=>window.statusData={status:"waiting"});
  for (const cancel of ["stop","account","close","expiry","session","user","disconnect"]) {
    await account.selectOption("1");
    await lookup(secret);
    const count=(await checks()).length;
    if (cancel==="stop") await page.click("#label-stop");
    if (cancel==="account") await account.selectOption("0");
    if (cancel==="close") await box.click();
    if (cancel==="expiry") await page.clock.fastForward(601000);
    if (cancel==="session") await page.evaluate(()=>panel.h.connection.dispatchEvent(new Event("disconnected")));
    if (cancel==="user") await page.evaluate(()=>panel.hass={...panel.h,user:{id:"second"}});
    if (cancel==="disconnect") await page.evaluate(()=>panel.remove());
    await page.clock.fastForward(16000);
    assert.equal((await checks()).length,count,cancel);
    assert.equal(await page.evaluate(()=>!!panel.labelCheck),false);
    if (["close","user"].includes(cancel)) await open();
  }
  await page.evaluate(()=>document.body.append(panel));
  await open();
  await page.evaluate(()=>window.deferReply=true);
  await lookup(address);
  await account.selectOption("0");
  await page.evaluate(()=>window.finishReply({status:"matched",owner:true,model:"STALE"}));
  assert.equal(await result.innerText(),"");
  assert.deepEqual(await page.evaluate(()=>window.actions),[]);
  assert.ok((await checks()).every(r=>JSON.stringify(r)===JSON.stringify(query)));
  assert.deepEqual(requests,[]);
  assert.deepEqual(errors,[]);
  await context.close();
}

(async()=>{
  const browser=await chromium.launch({channel:"chrome",headless:true,args:["--disable-background-networking","--disable-component-update","--disable-sync"]});
  try {
    for (const [width,language] of [[1160,"he"],[382,"he"],[320,"en"]]) await check(browser,width,language);
    for (const language of ["he","en"]) await labels(browser,language);
  } finally { await browser.close(); }
})();
