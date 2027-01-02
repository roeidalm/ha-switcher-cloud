// Self-contained HA panel. WebSocket queries read only local HA data.
const esc = (v) => String(v ?? "").replace(/[&<>"']/g, c =>
  ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"})[c]);
const num = (v, places = 2) => Number.isFinite(v)
  ? v.toLocaleString("en-US", {maximumFractionDigits: places}) : "—";
const day = s => String(s).length === 7 ? s.slice(5)+"/"+s.slice(2,4)
  : String(s).slice(5,10).split("-").reverse().join("/");
const duration = seconds => {
  if (!Number.isFinite(seconds)) return "—";
  const n = Math.max(0,Math.round(seconds));
  return [Math.floor(n/3600), Math.floor(n/60)%60, n%60].map(v=>String(v).padStart(2,"0")).join(":");
};
const settings = "/config/integrations/integration/switcher_cloud";

// Treat the entire label, including any other query fields, as private input.
// Parse the URL only. Never navigate, fetch it or display the original string.
function labelMac(value) {
  if (typeof value !== "string" || value.length>1024 || /\p{C}/u.test(value)) return null;
  let text=value.trim();
  if (/^https?:\/\/[^/?#\\\s@]+(?:[/?#]|$)/i.test(text)) {
    try {
      const url=new URL(text);
      if (!url.hostname || url.username || url.password || text.includes("\\") ||
          url.search.split("&").length>16) return null;
      const fields=[...url.searchParams].filter(([key])=>key.toLowerCase()==="dmac");
      if (fields.length!==1) return null;
      text=fields[0][1];
    } catch { return null; }
  }
  if (!/^(?:[\da-f]{12}|[\da-f]{2}([:-])(?:[\da-f]{2}\1){4}[\da-f]{2}|[\da-f]{4}(?:\.[\da-f]{4}){2})$/i.test(text)) return null;
  const mac=text.toLowerCase().replace(/[:.-]/g,"");
  return mac!=="000000000000" && !(parseInt(mac.slice(0,2),16)&1) ? mac : null;
}
const canReadPhoto=()=>typeof globalThis.BarcodeDetector==="function" && typeof globalThis.createImageBitmap==="function";
async function photoMac(file) {
  if (!canReadPhoto() || !file || !/^image\/(png|jpeg|webp)$/.test(file.type) ||
      file.size>10*1024*1024) return null;
  const detector=new BarcodeDetector({formats:["qr_code"]});
  const bitmap=await createImageBitmap(file);
  try {
    if (bitmap.width*bitmap.height>25000000) return null;
    const found=await detector.detect(bitmap);
    return found.length===1 && found[0].format==="qr_code" ? labelMac(found[0].rawValue) : null;
  } finally { bitmap.close(); }
}

const css = `
:host{display:block;height:100%;overflow:auto;--paper:#fff;--bg:#f0f5f7;--ink:#153656;--muted:#50677b;
--line:#dbe5ec;--sea:#08788a;--foam:#d9eff0;--ok:#08745c;--warm:#ab4c17;
font:15px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI",Arial,sans-serif;background:var(--bg);color:var(--ink);
font-variant-numeric:tabular-nums}
:host([dark]){--paper:#162939;--bg:#0e1d29;--ink:#e7f4fd;--muted:#b2c7d7;--line:#314b5c;
--sea:#71d6d7;--foam:#21464f;--ok:#60d3a4;--warm:#ffb27d}
*{box-sizing:border-box}button,select,a{color:inherit;font:inherit}
button,select{cursor:pointer;background:transparent;border:1px solid var(--line);border-radius:9px;min-height:40px;padding:6px 12px}
select{max-width:100%;min-width:0;background:var(--paper);text-overflow:ellipsis}
button:hover,a:hover{color:var(--sea);background:var(--foam)}
:focus-visible{outline:3px solid var(--sea);outline-offset:2px}
a{color:var(--sea);font-weight:600;text-underline-offset:4px}
header,.row,.nav,.meter,.facts,.controls,.legend,footer{display:flex;align-items:center;gap:14px}
header{min-height:64px;padding:9px 24px;background:var(--paper);border-bottom:1px solid var(--line)}
header strong{font-size:21px;letter-spacing:-.6px}
header .controls{margin-inline-start:auto}header button{border:0;min-width:40px;padding:8px}
svg{display:block}header svg{width:22px;height:22px}
main{max-width:1150px;margin:auto;padding:24px clamp(15px,3.4vw,40px) 48px}
.nav,footer,.row{justify-content:space-between;flex-wrap:wrap}
.nav{margin-block-end:18px}.nav select{min-width:min(275px,100%);max-width:100%;font-weight:600}
small,.muted,footer,.note{font-size:14px;color:var(--muted)}h1,h2,p{margin:0}
h1{font-size:clamp(22px,2.2vw,29px);line-height:1.25;overflow-wrap:anywhere}
h2{font-size:19px;font-weight:650}section{background:var(--paper);border:1px solid var(--line);
border-radius:18px;overflow:hidden}.meter{min-height:178px;gap:20px;padding:24px 26px;
background:linear-gradient(120deg,var(--foam),var(--paper) 53%)}[dir=rtl] .meter{background:linear-gradient(-120deg,var(--foam),var(--paper) 53%)}
.equipment{width:123px;height:135px;flex:none;color:var(--sea)}.name{flex:1;min-width:130px}
.name small{display:block;margin:6px 0 12px;overflow-wrap:anywhere}.status{display:flex;gap:8px;align-items:center;font-weight:600}
.status:before{content:"";width:10px;height:10px;border-radius:50%;background:currentColor}
.off{color:var(--muted)}.on{color:var(--ok)}.stale{color:var(--warm)}
.facts{width:51%;justify-content:space-around;border-inline-start:1px solid var(--line);gap:10px}
.facts div{display:grid;gap:3px;text-align:center}.facts b{font-size:20px;font-weight:600}
.details{display:grid;grid-template-columns:minmax(0,1.8fr) minmax(275px,1fr);margin:18px 0;align-items:stretch}
.usage,.events{padding:24px;min-width:0}.events{border-inline-start:1px solid var(--line)}
.controls{gap:5px;flex-wrap:wrap}.period{font-size:14px;min-height:34px;padding:5px 11px;border-color:transparent;color:var(--muted)}
.period[aria-pressed=true]{background:var(--foam);color:var(--sea);font-weight:bold}
.total{margin-top:24px;display:flex;flex-wrap:wrap;gap:14px 30px;align-items:baseline}
.total div{display:grid;gap:3px}.total b{font-size:25px;font-weight:600}.total .kwh{font-size:35px;color:var(--sea)}
.chart{height:180px;display:flex;align-items:stretch;gap:clamp(2px,.6vw,8px);position:relative;
background:repeating-linear-gradient(to top,var(--line) 0 1px,transparent 1px 33.333%);margin:24px 0 38px}
.bar{position:relative;flex:1;min-width:0;border:0;padding:0;border-radius:0;display:flex;justify-content:center;
align-items:flex-end;background:none}.bar i{width:80%;max-width:48px;border-radius:5px 5px 0 0;
background:var(--sea);display:block;min-height:3px}.bar[aria-pressed=true]{background:var(--foam)}
.bar[aria-pressed=true] i{background:var(--ink)}
.bar i.none,.swatch{background:repeating-linear-gradient(135deg,var(--line) 0 3px,transparent 3px 6px);
border:1px solid var(--line)}.bar span{position:absolute;bottom:-25px;color:var(--muted);font-size:12px}
.legend{font-size:13px;color:var(--muted);gap:7px;flex-wrap:wrap}.swatch{width:14px;height:14px}
.day{margin-block:12px;padding:10px 12px;background:var(--bg);border-radius:8px;min-height:42px}
.note{margin-block-start:12px}.eventlist{list-style:none;padding:0;margin:16px 0 0;max-height:365px;overflow:auto}
.eventlist li{display:flex;align-items:center;gap:10px;border-block-end:1px solid var(--line);padding:13px 2px}
.eventlist time{font-size:13px;color:var(--muted);white-space:nowrap}
.eventlist li:before{content:"";border:2px solid currentColor;width:7px;height:7px;border-radius:50%;flex:none}
.eventlist .on:before{background:currentColor}.eventlist b{margin-inline-end:auto;font-size:14px;font-weight:600;overflow-wrap:anywhere}
.empty{padding:35px 0;color:var(--muted)}.error{padding:25px 0;color:var(--warm)}footer{gap:10px}
footer span{display:inline-flex;gap:8px;align-items:center;flex-wrap:wrap}
@media(max-width:880px){.details{grid-template-columns:1fr}.events{border-inline-start:none;border-block-start:1px solid var(--line)}
.meter{flex-wrap:wrap;gap:14px}.facts{width:100%;padding-top:16px;border-inline-start:none;border-top:1px solid var(--line)}
.equipment{width:95px;height:110px}.facts b{font-size:17px}}
@media(max-width:520px){header{padding:8px 12px;gap:5px}header a{font-size:14px}.meter,.usage,.events{padding:17px}
.nav{gap:9px}.nav select{width:100%}.facts small{font-size:12px}.facts b{font-size:15px}.equipment{width:76px}
.total{gap:9px 18px}.total .kwh{font-size:27px}.total b{font-size:20px}.bar span{font-size:11px}
.chart{height:143px}.row{gap:9px}.eventlist{max-height:none}h2{font-size:18px}.name{min-width:110px}}

button:disabled,input:disabled{opacity:.53;cursor:default}
input{font:inherit;color:inherit;border:1px solid var(--line);border-radius:8px;background:var(--paper);
min-height:40px;padding:5px 8px;min-width:0}
:host([dark]) input{color-scheme:dark}
input[type=number]{width:82px;font-weight:600}input[type=date]{max-width:100%;font-size:14px}
.primary{background:var(--sea);color:var(--paper);font-weight:650;border-color:var(--sea)}
.actions,.settings,.group,.weather,.durationrow,.switcher{display:flex;align-items:center;gap:9px;flex-wrap:wrap}
.hub{border-radius:18px;background:var(--paper);border:1px solid var(--line);overflow:hidden}
.hub .meter{border:0;border-radius:0;min-height:165px;padding-block:16px}
.actions{border-block-start:1px solid var(--line);padding:14px 22px;justify-content:space-between}
.actions label,.group small{color:var(--muted);font-size:14px}
.group button{padding-inline:12px}.group span{font-size:14px;color:var(--muted)}
.hint{padding:12px 20px;color:var(--sea);background:var(--foam);overflow-wrap:anywhere}
.weather{font-size:14px;color:var(--muted);gap:6px}.weather strong{font-weight:600}
.weather select{font-size:13px;min-height:30px;padding:3px 6px;max-width:180px}
.weather svg{height:21px;width:21px;color:var(--sea)}
dialog{width:min(410px,90vw);border:1px solid var(--line);border-radius:18px;box-shadow:0 12px 60px #0003;
background:var(--paper);color:var(--ink);padding:24px;overflow-wrap:anywhere}
dialog::backdrop{background:#10253299}dialog p{margin-block:12px}dialog .group{margin-top:24px;justify-content:end}
.settings{margin-top:14px;padding:14px;background:var(--bg);border-radius:12px;align-items:flex-end}
.settings label{display:grid;gap:4px;font-size:14px;min-width:0}.settings button{font-size:14px}
.settings small{flex-basis:100%}.period{white-space:nowrap}
.track{background:var(--bg);border-radius:5px;height:5px;margin-top:7px}
.track i{display:block;height:100%;border-radius:inherit;background:var(--sea)}
.runs{max-height:410px;overflow:auto}.runs h3{margin:17px 0 2px;color:var(--muted);font-weight:600;font-size:14px}
.run{border-bottom:1px solid var(--line);padding-block:10px;font-size:14px}
.run b{color:var(--sea)}.switcher{margin-top:10px;gap:2px}
.chart .bar span{white-space:nowrap}.note{font-size:13px}
details{border-top:1px solid var(--line);margin-block-start:20px;padding-block:14px;color:var(--muted);font-size:14px}
summary{cursor:pointer;color:var(--sea);font-size:15px;font-weight:600}
details p{margin-block:10px;max-width:76ch}
#label-box .settings{padding:0;background:none}
#label-box label{flex:1 1 185px;max-width:100%}
#label-box input{width:100%;max-width:100%}
#label-box input[type=file]{font-size:13px;padding:7px}
#label-result{overflow-wrap:anywhere;color:var(--ink)}
#label-box button[hidden]{display:none}
.total{gap:13px 20px}.total b{font-size:21px}.total .kwh{font-size:29px}
.day{font-size:14px}.events,.usage{overflow-wrap:anywhere}
@media(max-width:860px){.actions{justify-content:flex-start}.runs{max-height:340px}}
@media(max-width:520px){.actions{padding:14px}.group{gap:6px}.group button{padding-inline:9px}
.settings label{width:100%}.weather{overflow-wrap:anywhere}.weather select{max-width:126px}
.durationrow{gap:4px}.durationrow button{padding-inline:9px}
.hub .meter{padding-inline:16px}.eventlist{max-height:365px}
.total{display:grid;grid-template-columns:1fr 1fr;align-items:end;gap:12px 4px}
.total .kwh{font-size:20px}.total b{font-size:18px}.total small{font-size:13px}
.period{padding-inline:8px}.timer-controls{gap:9px}.bar span{font-size:10px}}
`;

function icon(path) {
  return `<svg aria-hidden="true" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"
    stroke-linecap="round" stroke-linejoin="round"><path d="${path}"/></svg>`;
}

function illustration(d) {
  const tank = `<path d="M46 111v18H24m52-18v18h20" stroke-width="6" stroke="#84bdc6"/>
    <rect x="25" y="8" width="72" height="106" rx="25" fill="var(--paper)"/>
    <path d="M26 33c14 6 57 6 70 0M26 88c15 6 56 6 70 0" stroke="#8bbcc3"/>
    <path d="M45 100h32" stroke-width="5"/><circle cx="61" cy="62" r="16" fill="var(--foam)"/>
    <path d="M61 51c-1 5-8 10-8 15a8 8 0 0 0 16 0c0-5-6-10-8-15z" fill="currentColor" stroke="none"/>
    <path d="M36 42v32" stroke="#b1d5dc" stroke-width="4"/>`;
  const other = d.position != null ? '<rect x="13" y="20" width="98" height="98" rx="8"/><path d="M15 37h94M15 52h94M15 67h94M15 82h94M61 82v11"/>'
    : d.family === "aircon" ? '<rect x="4" y="26" width="114" height="54" rx="10"/><path d="M15 60h92M15 69h92M31 89l-9 19M60 89v22M89 89l9 19"/>'
    : '<rect x="18" y="21" width="86" height="94" rx="19" fill="var(--paper)"/><path d="M61 47v21M49 54a21 21 0 1 0 24 0" stroke-width="5"/>';
  return `<svg class="equipment" viewBox="0 0 122 140" aria-hidden="true" fill="none"
    stroke="currentColor" stroke-linecap="round" stroke-linejoin="round" stroke-width="2.4">${d.boiler ? tank : other}</svg>`;
}

class SwitcherOverview extends HTMLElement {
  constructor() {
    super();
    this.root = this.attachShadow({mode:"open"});
    this.period = {days:7};
    this.generation = 0;
    this.root.addEventListener("click", e => {
      const b = e.target.closest("button");
      if (!b || b.disabled || this.sending) return;
      if (b.dataset.action) return this.confirmAction(b.dataset.action);
      if (b.id === "custom") { this.editDates = !this.editDates; this.render(); return; }
      if (b.id === "apply") {
        const start = this.root.getElementById("from").value;
        const end = this.root.getElementById("until").value;
        const diff = (Date.parse(end) - Date.parse(start))/86400000;
        if (!(diff >= 0 && diff < 366 && end <= this.today())) {
          this.root.getElementById("range-status").textContent = this.t("בחרו טווח של עד 366 ימים המסתיים היום או קודם.", "Select up to 366 days ending today or earlier.");
          return;
        }
        this.period = {start_date:start, end_date:end};
        this.editDates = false;
        this.activeDay = null;
        return this.load();
      }
      if (b.dataset.tab) { this.tab = b.dataset.tab; this.render(); return; }
      if (b.id === "menu") this.dispatchEvent(new CustomEvent("hass-toggle-menu", {bubbles:true, composed:true}));
      if (b.id === "reload") this.refresh();
      if (b.dataset.period || b.dataset.months) {
        this.period = b.dataset.months ? {months:Number(b.dataset.months)} : {days:Number(b.dataset.period)};
        this.activeDay = null;
        this.editDates = false;
        this.load();
      }
      if (b.dataset.index) { this.activeDay = Number(b.dataset.index); this.highlight(); }
    });
    this.root.addEventListener("change", e => {
      if (e.target.id === "weather") { this.weatherID = e.target.value; this.render(); return; }
      if (e.target.id !== "devices") return;
      this.tab = null;
      this.notice = null;
      this.selected = this.items[Number(e.target.value)]?.id;
      this.activeDay = null;
      this.load();
    });
  }
  set hass(h) {
    const first = !this.h || h.language !== this.h.language || h.connection !== this.h.connection || this.h.user?.id !== h.user?.id;
    if (first || h.connected===false || h.connection?.connected===false) this.stopLabel();
    this.h = h;
    this.toggleAttribute("dark", !!h.themes?.darkMode);
    if (first && this.isConnected) {
      this.items = this.accounts = this.report = this.notice = null;
      this.refresh();
    }
  }
  connectedCallback() {
    if (this.h) this.refresh();
    this.timer = setInterval(() => {
      if (!document.hidden && !this.busy && !this.sending && !this.editDates &&
          !this.root.activeElement?.matches("input,select") && !this.root.querySelector("dialog[open], details[open]")) this.refresh(true);
    }, 60000);
  }
  disconnectedCallback() { clearInterval(this.timer); this.generation++; this.stopLabel(); }
  t(he,en) { return this.he ? he : en; }
  async refresh(quiet = false) {
    const seq = ++this.generation;
    this.he = /^(he|iw)(-|$)/i.test(this.h.language);
    this.busy = true;
    if (!this.items || this.sending) this.render();
    try {
      const accounts = await this.h.callWS({type:"switcher_cloud/overview"});
      if (seq !== this.generation) return;
      this.accounts = accounts;
      this.items = accounts.flatMap((a,n) => a.devices.map(d => ({d,a,n,id:JSON.stringify([a.entry,d.key])})));
      if (!this.current()) { this.selected = this.items[0]?.id; this.activeDay = this.notice = null; }
      this.failed = false;
      await this.load(quiet);
    } catch {
      if (seq !== this.generation) return;
      this.failed = true; this.busy = false; this.items = []; this.accounts = []; this.render();
    }
  }
  current() { return this.items?.find(item => item.id === this.selected); }
  labelBox() {
    if (!this.accounts?.length) return "";
    const t=this.t.bind(this);
    return `<details id="label-box">
      <summary>${t("איתור מכשיר בחשבון לפי מדבקה","Find a device by its label")}</summary>
      <p>${t("בחרו חשבון והזינו את הכתובת או את תוכן קוד ה־QR מהמדבקה. התמונה והקישור נשארים בדפדפן. רק כתובת ה־MAC נשלחת ל־Home Assistant לבדיקה מול הרשימה השמורה. הבדיקה אינה מצרפת מכשיר לרשת או לחשבון.",
        "Select an account and enter the MAC address or QR text on the label. The photo and link stay in your browser. Only the MAC address goes to Home Assistant to check the cached list. This does not pair a device or grant access.")}</p>
      <div class="settings">
        <label>${t("חשבון","Account")}<select id="label-account">
          ${this.accounts.length>1?`<option value="">${t("בחרו חשבון","Choose an account")}</option>`:""}
          ${this.accounts.map((account,n)=>`<option value="${n}">#${n+1} · ${esc(account.devices[0]?.name||t("אין מכשירים","No devices"))}</option>`).join("")}
        </select></label>
        <label>${t("כתובת MAC או תוכן QR","MAC address or QR text")}<input id="label-input" type="password" dir="ltr" autocomplete="off" spellcheck="false" autocapitalize="none" data-1p-ignore data-lpignore="true"></label>
        ${canReadPhoto()?`<label>${t("או תמונה של קוד QR יחיד","Or a photo of one QR code")}<input id="label-photo" type="file" accept="image/png,image/jpeg,image/webp"></label>`:""}
        <button class="primary" id="label-check">${t("בדיקה בחשבון","Check account")}</button>
        <button id="label-stop" hidden>${t("עצירה","Stop")}</button>
        <button id="label-refresh" hidden>${t("רענון הלוח","Refresh overview")}</button>
      </div>
      <p id="label-result" role="status"></p>
    </details>`;
  }
  stopLabel(clear=true) {
    const check=this.labelCheck;
    if (check) {
      clearTimeout(check.next); clearTimeout(check.expiry);
      check.connection?.removeEventListener?.("disconnected",check.disconnect);
      this.labelCheck=null;
    }
    const box=this.root.getElementById("label-box");
    if (!box) return;
    box.querySelector("#label-check").disabled=false;
    box.querySelector("#label-stop").hidden=true;
    if (clear) {
      for (const input of box.querySelectorAll("input")) input.value="";
      box.querySelector("#label-result").textContent="";
      box.querySelector("#label-refresh").hidden=true;
    }
  }
  bindLabel() {
    const box=this.root.getElementById("label-box");
    if (!box) return;
    const field=box.querySelector("#label-input"), file=box.querySelector("#label-photo");
    const account=box.querySelector("#label-account"), result=box.querySelector("#label-result");
    const refresh=box.querySelector("#label-refresh"), t=this.t.bind(this);
    const edit=()=>{
      this.stopLabel(false);
      result.textContent="";
      refresh.hidden=true;
    };
    box.ontoggle=()=>{if (!box.open) this.stopLabel();};
    account.onchange=()=>this.stopLabel();
    field.oninput=()=>{edit(); if (file) file.value="";};
    if (file) file.onchange=()=>{edit(); field.value="";};
    box.querySelector("#label-stop").onclick=()=>this.stopLabel();
    refresh.onclick=()=>{this.stopLabel(); this.refresh();};
    box.querySelector("#label-check").onclick=async()=>{
      if (!box.open || this.labelCheck || !this.isConnected || !this.h) return;
      const index=account.value, entry=index!=="" && this.accounts[Number(index)]?.entry;
      if (!entry) {
        result.textContent=t("יש לבחור חשבון.","Select an account.");
        return;
      }
      const check=this.labelCheck={
        entry,index,connection:this.h.connection,user:this.h.user?.id,until:Date.now()+600000,
      };
      const finish=message=>{
        if (check!==this.labelCheck) return;
        this.stopLabel(false);
        result.textContent=message;
      };
      const expire=()=>finish(t("חלפו עשר דקות. הבדיקה הסתיימה.","The ten-minute check has ended."));
      const active=()=>{
        if (check!==this.labelCheck) return false;
        if (!box.open || !box.isConnected || this.h.connection!==check.connection ||
            this.h.connected===false || check.connection?.connected===false ||
            this.h.user?.id!==check.user || account.value!==index ||
            this.accounts?.[Number(index)]?.entry!==entry) {
          this.stopLabel(); return false;
        }
        if (Date.now()>=check.until) {expire(); return false;}
        return true;
      };
      check.disconnect=()=>{if (check===this.labelCheck) this.stopLabel();};
      check.connection?.addEventListener?.("disconnected",check.disconnect);
      check.expiry=setTimeout(expire,600000);
      box.querySelector("#label-check").disabled=true;
      box.querySelector("#label-stop").hidden=false;
      refresh.hidden=true;
      result.textContent=t("בודק את המדבקה…","Checking label…");
      const photo=file?.files?.[0];
      let mac=photo ? null : labelMac(field.value);
      field.value="";
      if (file) file.value="";
      if (photo) {
        try { mac=await photoMac(photo); } catch { mac=null; }
      }
      if (!active()) return;
      if (!mac) return finish(t("לא זוהתה מדבקה תקינה. אפשר להזין את כתובת ה־MAC ישירות.",
        "Label not recognized. Enter the MAC address directly."));
      const query=async()=>{
        if (!active()) return;
        let data;
        try {
          data=await this.h.callWS({type:"switcher_cloud/label_status",entry,mac});
        } catch { data=null; }
        if (!active()) return;
        if (data?.status==="waiting") {
          result.textContent=t("טרם נמצא ברשימה. בדיקה חוזרת כל 15 שניות למשך עד עשר דקות. סגירת האזור תעצור את הבדיקה.",
            "Waiting for this device in the list. Checking every 15 seconds for up to ten minutes. Close this section to stop.");
          check.next=setTimeout(query,15000);
          return;
        }
        if (data?.status==="ambiguous") return finish(t("לא נמצאה התאמה יחידה בחשבון.","No unique match in this account."));
        if (data?.status!=="matched") return finish(t("רשימת המכשירים אינה זמינה כרגע.","The device list is unavailable."));
        const role=data.owner===true?t("בבעלותי","Owner"):data.owner===false?t("גישה משותפת","Shared access"):"";
        const lines=Array.isArray(data.keys)?data.keys.map(k=>String(k).match(/^\d+_L([1-4])$/)?.[1]).filter(Boolean):[];
        finish([t("נמצא בחשבון","Found in account")+" #"+(Number(index)+1), data.model, role,
          lines.length?t("ערוצים ","Circuits ")+lines.join(", "):""].filter(Boolean).join(" · "));
        refresh.hidden=false;
      };
      await query();
    };
  }
  async load(quiet = false) {
    const item = this.current(), seq = ++this.generation;
    this.busy = !!item;
    if (!quiet || !item) { this.report = null; this.render(); }
    if (!item) return;
    try {
      const data = await this.h.callWS({type:"switcher_cloud/activity", entry:item.a.entry, key:item.d.key, ...this.period});
      if (seq === this.generation) this.report = data;
    } catch {
      if (seq === this.generation) this.report = null;
    } finally {
      if (seq === this.generation) { this.busy = false; this.render(); }
    }
  }
  today() {
    return new Intl.DateTimeFormat("sv-SE",{timeZone:this.h.config?.time_zone}).format(new Date());
  }
  weather() {
    const t=this.t.bind(this), all=Object.entries(this.h.states ?? {}).filter(([key,s]) =>
      key.startsWith("weather.") && !["unavailable","unknown"].includes(s.state));
    if (!all.length) return "";
    const [,w]=all.find(([key])=>key===this.weatherID) ?? all[0];
    const labels = {"clear-night":"לילה בהיר",cloudy:"מעונן",fog:"ערפל",hail:"ברד",lightning:"סופות רעמים",
      "lightning-rainy":"גשם וסופות רעמים",partlycloudy:"מעונן חלקית",pouring:"גשם חזק",rainy:"גשום",
      snowy:"שלג","snowy-rainy":"שלג וגשם",sunny:"בהיר",windy:"רוח חזקה","windy-variant":"רוח ועננים",exceptional:"מזג אוויר חריג"};
    const condition=this.he && Object.hasOwn(labels,w.state) ? labels[w.state] : w.state.replaceAll("-"," ");
    const a=w.attributes ?? {};
    const name=t("מזג האוויר","Weather");
    const options=all.map(([id,item])=>`<option value="${esc(id)}" ${item===w?"selected":""}>${esc(item.attributes?.friendly_name ?? id)}</option>`).join("");
    return `<div class="weather">${icon("M6 18a4 4 0 1 1 1-8 6 6 0 0 1 11 1 3.5 3.5 0 0 1 0 7H6")}
      ${all.length>1?`<select id="weather" aria-label="${name}">${options}</select>`:esc(a.friendly_name ?? name)}
      · ${esc(condition)} ${Number.isFinite(a.temperature)?`<strong dir="ltr">${num(a.temperature,1)} ${esc(a.temperature_unit ?? "°")}</strong>`:""}</div>`;
  }
  actions(d) {
    const t=this.t.bind(this), target=d.target;
    if (!d.online || !target?.binding) return "";
    const button=(id,label,primary=false)=>`<button data-action="${id}" class="${primary?"primary":""}" ${this.sending || this.busy?"disabled":""}>${label}</button>`;
    const shutter=target.entity.startsWith("cover.");
    const presets=d.family==="bath_heater"?[10,20,30,60]:[15,30,45,60];
    const remaining=Number.isFinite(target.time_remaining);
    return `<div class="actions">
      <div class="group">${shutter?
        button("open",t("פתיחה","Open"))+button("stop",t("עצירה","Stop"),true)+button("close",t("סגירה","Close")):
        button(d.on?"off":"on",d.on?t("כיבוי","Turn off"):t("הפעלה","Turn on"),true)}
        ${remaining?`<small>${t("נותרו","Remaining")} <bdi>${duration(target.time_remaining)}</bdi></small>`:""}
        ${Number.isFinite(target.time_on)?`<small>${t("פועל כבר","On for")} <bdi>${duration(target.time_on)}</bdi></small>`:""}
      </div>
      ${target.timer > 0 ? `<div class="group timer-controls">
        <div class="durationrow"><span>${t("הפעלה בדקות","Timed run · min")}</span>
        ${presets.filter(m=>m<=target.timer).map(m=>button("timer"+m,String(m))).join("")}</div>
        <div class="durationrow"><input type="number" required min="1" max="${Number(target.timer)}" step="1" dir="ltr" id="minutes"
          placeholder="1–${Number(target.timer)}" aria-label="${t('משך הפעלה בדקות','Run time in minutes')}">
          ${button("timer",t("הפעלה לזמן קצוב","Run timer"))}</div></div>` : ""}
      ${shutter?`<div class="group"><label for="position">${t("אחוז פתיחה","Open %")}</label>
        <input type="number" required min="0" max="100" value="${Number(d.position)}" step="1" id="position">
        ${button("position",t("קביעת מיקום","Set position"))}</div>`:""}
      </div>`;
  }
  confirmAction(action) {
    const item=this.current(), d=item?.d, t=this.t.bind(this);
    if (!d?.online || !d.target?.binding || this.sending || this.busy) return;
    const entity=d.target.entity, domain=entity.split(".")[0];
    const data={entity_id:entity};
    let service, area=domain, label;
    if (/^timer\d*$/.test(action) && domain==="switch" && d.target.timer>0) {
      const input=this.root.getElementById("minutes");
      if (action==="timer" && !input.reportValidity()) return;
      const minutes=action==="timer"?input.valueAsNumber:Number(action.slice(5));
      if (!Number.isInteger(minutes)||minutes<1||minutes>d.target.timer) return;
      area="switcher_cloud"; service="turn_on_with_timer"; data.timer_minutes=minutes;
      label=t("הפעלה למשך "+minutes+" דקות","Run for "+minutes+" minutes");
    } else if (["switch","climate","light"].includes(domain) && action===(d.on?"off":"on")) {
      service="turn_"+action; label=d.on?t("כיבוי","Turn off"):t("הפעלה","Turn on");
    } else if (domain==="cover" && ["open","stop","close","position"].includes(action)) {
      if (action==="position") {
        const input=this.root.getElementById("position");
        if (!input.reportValidity()) return;
        data.position=input.valueAsNumber; service="set_cover_position";
        label=t("פתיחה ל־"+data.position+"%","Set cover to "+data.position+"% open");
      } else {
        label=({open:t("פתיחה","Open"),stop:t("עצירה","Stop"),close:t("סגירה","Close")})[action];
        service=action+"_cover";
      }
    } else return;
    const dialog=this.root.getElementById("confirm");
    dialog.querySelector("strong").textContent=label;
    dialog.querySelector("p").textContent=d.name+" · "+d.model+(d.line?" / "+d.line:"")+" · "+entity;
    dialog.querySelector("#cancel").onclick=()=>dialog.close();
    dialog.querySelector("#send").onclick=async()=>{
      if (!dialog.open||this.sending||this.current()!==item) return;
      dialog.close();
      this.sending=true;
      this.notice=t("המערכת בודקת את היעד…","Checking the target…");
      this.render();
      const session=this.h.connection;
      let attempted=false;
      try {
        // Check the local registry again after the user confirms. The user's HA
        // session performs exactly one ordinary entity service call, never a retry.
        const accounts=await this.h.callWS({type:"switcher_cloud/overview"});
        const fresh=accounts.find(a=>a.entry===item.a.entry)?.devices.find(r=>r.key===d.key);
        if (this.current()!==item || !this.isConnected || session!==this.h.connection ||
            !fresh?.online || fresh.target?.entity!==entity || fresh.target.binding!==d.target.binding ||
            fresh.target.timer!==d.target.timer || fresh.owner!==d.owner || fresh.name!==d.name ||
            fresh.control_mode!==d.control_mode || fresh.position!==d.position || fresh.line!==d.line || fresh.model!==d.model || fresh.on!==d.on) {
          this.notice=t("היעד או מצבו השתנו. לא נשלחה פקודה.","Device or state changed. No command sent.");
          return;
        }
        this.notice=t("ממתינים לאישור מהמכשיר…","Waiting for device confirmation…");
        this.render();
        attempted=true;
        await this.h.callService(area,service,data);
        this.notice=t("הפעולה הסתיימה. המצב המוצג התקבל מהמערכת.","Action completed. The displayed state is reported by HA.");
      } catch {
        this.notice=attempted?t("הפעולה לא אומתה. יש לבדוק את המצב לפני ניסיון נוסף.","Action unconfirmed. Check the state before trying again."):
          t("לא ניתן לאמת את היעד. לא נשלחה פקודה.","Target unavailable. No command sent.");
      } finally {
        this.sending=false;
        if (this.isConnected) await this.refresh();
      }
    };
    dialog.showModal();
  }
  periods() {
    const t=this.t.bind(this), p=this.period;
    return `<div class="controls">
      ${[1,7,30].map(n=>`<button id="p${n}" class="period" aria-pressed="${n===p.days}" data-period="${n}">${n===1?t("היום","Today"):n+t(" ימים"," days")}</button>`).join("")}
      ${[3,12].map(n=>`<button id="m${n}" class="period" aria-pressed="${n===p.months}" data-months="${n}">${n+t(" חודשים"," months")}</button>`).join("")}
      <button id="custom" class="period" aria-pressed="${!!p.start_date}" aria-expanded="${!!this.editDates}">${t("טווח תאריכים","Custom dates")}</button>
      </div>`;
  }
  dateInputs() {
    const t=this.t.bind(this), p=this.period, today=this.today();
    if (!this.editDates) return p.start_date?`<p dir="ltr" class="note">${esc(p.start_date)} → ${esc(p.end_date)}</p>`:"";
    return `<div class="settings">
      <label>${t("מתאריך","From")}<input id="from" type="date" min="1970-01-01" max="${today}" value="${esc(p.start_date||today)}"></label>
      <label>${t("עד תאריך","Through")}<input id="until" type="date" min="1970-01-01" max="${today}" value="${esc(p.end_date||today)}"></label>
      <button id="apply" class="primary">${t("הצגה","Apply")}</button>
      <small id="range-status" role="status">${t("עד 366 ימים, לפי שעון המערכת","Up to 366 days in the HA time zone")}</small></div>`;
  }
  activity() {
    const t=this.t.bind(this), a=this.report?.activity;
    if (!a) return `<h2>${t("פעילות אחרונה","Recent activity")}</h2>${this.events()}`;
    const runs=this.tab==="runs" || (!this.tab && a.runs.length>0);
    const groups=new Map();
    for (const run of a.runs) {
      const date=run.start.slice(0,10);
      if (!groups.has(date)) groups.set(date,[]);
      groups.get(date).push(run);
    }
    const max=Math.max(1,...a.runs.map(r=>r.seconds));
    return `<h2>${t("פעילות","Activity")}</h2><div class="switcher">
      <button id="runs" data-tab="runs" class="period" aria-pressed="${runs}">${t("הפעלות שהסתיימו","Completed runs")} (${num(a.count)})</button>
      <button id="changes" data-tab="changes" class="period" aria-pressed="${!runs}">${t("שינויים","Changes")}</button></div>
      ${!runs ? this.events() : !a.runs.length ? `<p class="empty">${t("לא נמצאו הפעלות עם התחלה וסיום מתועדים.","No runs with both a recorded start and end.")}</p>` :
      `<div class="runs">${Array.from(groups,([date,list])=>`<h3 class="row"><bdi>${esc(date)}</bdi><bdi>${duration(list.reduce((sum,r)=>sum+r.seconds,0))}</bdi></h3>
        ${list.map(r=>`<div class="run"><div class="row"><time dir="ltr">${esc(r.start.slice(11,16))} → ${r.end.slice(0,10)===date?"":esc(day(r.end))+" "}${esc(r.end.slice(11,16))}</time>
          <b dir="ltr">${duration(r.seconds)}</b></div><div class="track"><i style="width:${Number(r.seconds)*100/max}%"></i></div></div>`).join("")}`).join("")}</div>
      <p class="note">${a.count>a.runs.length?t("מוצגות 90 ההפעלות האחרונות. ","Showing the last 90 runs. "):""}${t("סיכום לפי יום ההתחלה. הפעלות עם נתונים חסרים אינן נספרות.","Grouped by start date. Runs with missing state changes are excluded.")}</p>`}`;
  }
  events() {
    const t = this.t.bind(this), rows = this.report?.records;
    if (!rows?.length) return `<p class="empty">${this.busy ? t("טוען…","Loading…") :
      rows ? t("אין שינויים בתקופה שבחרת","No changes in this period") : t("היסטוריית המכשיר אינה זמינה","Activity unavailable")}</p>`;
    const labels = this.he ? {on:"פועל",off:"כבוי",unavailable:"לא זמין",unknown:"לא ידוע",open:"פתוח",closed:"סגור",opening:"נפתח",closing:"נסגר",heat:"חימום",cool:"קירור",dry:"ייבוש",auto:"אוטומטי",fan_only:"אוורור"} : {};
    return `<ol class="eventlist">${rows.map(row => {
      const text = Object.hasOwn(labels,row.state) ? labels[row.state] : row.state;
      const info = Number.isFinite(row.current_position) ? " "+row.current_position+"%" :
        Number.isFinite(row.temperature) ? " "+row.temperature+"°" : "";
      return `<li class="${row.state === "on" ? "on" : "off"}"><b>${esc(text+info)}${row.actor==="ha_user"?" · "+t("משתמש במערכת","HA user"):""}</b><time dir="ltr">${esc(day(row.changed_at))} &nbsp; ${esc(row.changed_at.slice(11,16))}</time></li>`;
    }).join("")}</ol>`;
  }
  highlight() {
    const rows = this.report?.usage?.days;
    if (!rows?.length) return;
    const i = Math.min(this.activeDay ?? rows.length-1, rows.length-1);
    this.root.querySelectorAll(".bar").forEach((b,j) => b.setAttribute("aria-pressed", String(i===j)));
    this.root.getElementById("day").textContent = this.describe(rows[i]);
  }
  describe(r) {
    const value = r.kwh == null ? this.t("אין מדידות","No readings") : num(r.kwh,3)+" kWh";
    const missing = r.missing_seconds > 0 && r.kwh != null ? this.t(" · נתונים חלקיים"," · Partial data") : "";
    const rate=this.current().a.tariff;
    const price=r.kwh!=null && Number.isFinite(rate)?" · ₪"+num(r.kwh*rate,3):"";
    const time=Number.isFinite(r.drawing_seconds)?" · "+this.t("צריכה ","Draw ")+duration(r.drawing_seconds):"";
    return [day(r.date)," · ",String.fromCharCode(0x2066),value,price,String.fromCharCode(0x2069),time,missing].join("");
  }
  usage() {
    const t = this.t.bind(this), u = this.report?.usage, rate = this.current().a.tariff;
    const activity=this.report?.activity;
    const onTime=activity ? `<div><b dir="ltr">${duration(activity.on_seconds)}</b><small>${t("זמן הפעלה","Switched on")}</small></div>`:"";
    if (!u) return `${onTime?'<div class="total">'+onTime+'</div>':""}<p class="empty">${this.busy ? t("טוען נתונים…","Loading…") :
      t("לא נמצאו מדידות הספק זמינות במקליט של Home Assistant למכשיר זה.","No Recorder power readings are available for this device.")}</p>`;
    const max = Math.max(0.000001,...u.days.map(r => r.kwh ?? 0));
    const cost = u.estimated_cost_ils != null ? "₪"+num(u.estimated_cost_ils,3) : "—";
    const pct = u.observed_seconds+u.missing_seconds > 0 ? Math.round(100*u.observed_seconds/(u.observed_seconds+u.missing_seconds)) : 0;
    return `<div class="total"><div><b class="kwh" dir="ltr">${num(u.estimated_kwh,3)} kWh</b><small>${t("צריכה משוערת","Estimated usage")}</small></div>
      <div><b dir="ltr">${cost}</b><small>${t("עלות משוערת","Estimated cost")}</small></div>
      ${onTime}<div><b dir="ltr">${duration(u.drawing_seconds)}</b><small>${t("זמן צריכת חשמל","Drawing power")}</small></div></div>
      ${activity?.missing_seconds>0||u.missing_seconds>0?`<p class="note">${t("נתונים חסרים","Missing readings")} ·
        ${activity?t("מצב המתג ","Switch ")+duration(activity.missing_seconds)+" · ":""}${t("הספק ","Power ")}${duration(u.missing_seconds)}</p>`:""}
      <div class="chart" dir="ltr">${u.days.map((r,i) => {
        const missing = r.kwh == null, height = missing ? 100 : r.kwh*100/max;
        const n=u.days.length, skip=Math.ceil((n-1)/5);
        const label = n<=7 || i===n-1 || (i%skip===0 && n-1-i>=skip);
        return `<button class="bar" data-index="${i}" aria-label="${esc(this.describe(r))}" title="${esc(this.describe(r))}">
          <i class="${missing ? 'none':''}" style="height:${height}%"></i>${label ? '<span>'+esc(day(r.date))+'</span>' : ''}</button>`;
      }).join("")}</div>
      <div class="legend">${t("כיסוי מדידות","Coverage")} ${pct}% ${u.days.some(r=>r.kwh==null) ? '<i class="swatch"></i>'+t("ללא נתונים","No data") : ''}</div>
      <div class="day" id="day" aria-live="polite"></div>
      <p class="note">${rate == null ? t("להצגת עלות, אפשר לשמור תעריף בהגדרות השילוב.","Save an electricity tariff in integration settings to see cost.") :
      t("תעריף בש״ח לקוט״ש","Tariff in ₪ per kWh")+" "+num(rate,6)}</p>`;
  }
  render() {
    this.stopLabel();
    const t=this.t.bind(this), item=this.current(), d=item?.d, a=item?.a ?? this.accounts?.[0];
    const focus = this.root.activeElement?.id;
    const status = !d?.online ? t("לא מחובר","Offline") : d.position != null ? num(d.position)+"%" :
      d.on == null ? t("מצב לא ידוע","Unknown") : d.on ? t("פועל","On") : t("כבוי","Off");
    const live = d?.power != null ? [t("הספק","Power"), num(d.power)+" W"] :
      d?.temperature != null ? [t("טמפרטורה","Temperature"),num(d.temperature)+" °C"] :
      [t("גרסת קטלוג","Catalog"), d?.catalog ?? "—"];
    const source = d?.source === "lan" ? t("מקומי","LAN") : d?.source === "cloud" ? t("ענן","Cloud") : "—";
    const message = this.busy ? t("טוען…","Loading…") : this.failed ? t("לא ניתן לטעון את הלוח. נסו לרענן.","Panel unavailable. Try refreshing.") :
      t("אין מכשירים זמינים כרגע. אפשר לבדוק את הרשאות השיתוף בהגדרות.","No devices available. Review shared access in settings.");
    this.root.innerHTML=`<style>${css}</style><div dir="${this.he?'rtl':'ltr'}" lang="${this.he?'he':'en'}">
      <header><button id="menu" aria-label="${t('תפריט','Menu')}">${icon("M3 6h18M3 12h18M3 18h18")}</button><strong dir="ltr">Switcher</strong>
      <div class="controls"><a href="${settings}">${t("הגדרות","Settings")}</a>
      <button id="reload" aria-label="${t('רענון נתוני המערכת','Refresh HA data')}">${icon("M21 12a9 9 0 1 1-3-6.7L21 8M21 2v6h-6")}</button></div></header>
      <main>${!d ? '<p class="empty">'+message+'</p>' : `
        <div class="nav"><select id="devices" ${this.sending?"disabled":""} aria-label="${t("בחירת מכשיר","Select device")}">${this.items.map(({d:dev,id,n},i) =>
          `<option value="${i}" ${id===this.selected?'selected':''}>${this.accounts.length>1?'#'+(n+1)+' · ':''}${esc(dev.name)}${dev.line?' / '+esc(dev.line):''}</option>`).join("")}</select>
          ${this.weather()}</div>
        <div class="hub"><section class="meter">${illustration(d)}<div class="name"><h1><bdi>${esc(d.name)}</bdi></h1>
          <small><bdi>${esc(d.model)}</bdi> · ${d.owner?t("בבעלותי","Owner"):t("גישה משותפת","Shared access")}</small>
          <div class="status ${!d.online?'stale':d.on?'on':'off'}">${status}</div></div>
          <div class="facts">${[live,[t("מקור המצב","Source"),source],[t("קושחה","Firmware"),d.firmware??"—"]].map(([name,v])=>
            `<div><small>${name}</small><b dir="auto">${esc(v)}</b></div>`).join("")}</div>
        </section>${this.actions(d)}${this.notice?`<div class="hint" role="status">${esc(this.notice)}</div>`:""}</div>
        <section class="details"><div class="usage"><div class="row"><h2>${t("צריכת חשמל","Electricity")}</h2>
          ${this.periods()}</div>${this.dateInputs()}${this.usage()}</div>
          <div class="events">${this.activity()}</div></section>
        <dialog id="confirm" aria-labelledby="confirm-title"><h2 id="confirm-title">${t("אישור פעולה במכשיר","Confirm device action")}</h2>
          <p dir="auto"></p><strong></strong>
          <div class="group"><button id="cancel" autofocus>${t("ביטול","Cancel")}</button>
          <button id="send" class="primary">${t("אישור ושליחה","Confirm and send")}</button></div></dialog>`}
        ${a?`<footer><span>${t("מעקב הזמנות","Invitation watch")} <strong>${a.watching?t("פעיל","Active"):t("מושהה","Paused")}</strong></span>
        <span>${t("הזמנות שמורות","Saved invitations")} <strong>${num(a.saved)}</strong></span>
        <span>${t("השעות לפי שעון המערכת","Times use the HA time zone")}</span></footer>`:""}
      ${this.labelBox()}
      <details><summary>${t("איך לקרוא את הנתונים","Guide to this dashboard")}</summary>
        <p>${t("הנתונים נלקחים ממערכת הבית וממקליט ההיסטוריה שלה. מזג האוויר מוצג לפי חיישן מזג אוויר שמוגדר במערכת. בחירת עמודה בגרף מציגה את הצריכה באותו יום או חודש.",
        "Readings come from Home Assistant and Recorder. Weather uses an existing HA weather entity. Choose a bar to inspect a day or calendar month.")}</p>
        <p>${t("זמן הפעלה כולל את הזמן שבו המתג היה דלוק. זמן הצריכה כולל רק מדידות הספק חיוביות. התרמוסטט יכול לעצור את החימום גם כשהמתג דלוק. מדידות חסרות אינן נחשבות לאפס.",
        "On time follows the switch. Drawing time counts positive power readings. A thermostat can pause heating while the switch remains on. Missing readings are excluded.")}</p>
        <p>${t("העלות היא אומדן לפי תעריף אחיד. תקופת השמירה של המקליט משפיעה על הכיסוי. אפשר להגדיר תעריף, לוחות זמנים והרשאות שיתוף בהגדרות הרכיב.",
        "Cost uses one flat tariff. Recorder retention limits coverage. Manage tariffs, schedules and sharing in the integration settings.")}</p>
        <a href="https://github.com/roeidalm/ha-switcher-cloud/blob/main/docs/panel.md" target="_blank" rel="noopener noreferrer">${t("מדריך ללוח, לשליטה קולית ולשימוש ברכב ↗","Dashboard, voice and CarPlay guide ↗")}</a>
        · <a href="https://switcher.co.il/elecost/" target="_blank" rel="noopener noreferrer">${t("הסבר היצרן על עלויות ↗","Switcher’s electricity guide ↗")}</a>
      </details></main></div>`;
    this.bindLabel();
    this.highlight();
    if (focus) this.root.getElementById(focus)?.focus({preventScroll:true});
  }
}
if (!customElements.get("switcher-cloud-overview")) customElements.define("switcher-cloud-overview", SwitcherOverview);
