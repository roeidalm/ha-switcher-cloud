// Self-contained HA panel. Both websocket commands read only local HA data.
const esc = (v) => String(v ?? "").replace(/[&<>"']/g, c =>
  ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"})[c]);
const num = (v, places = 2) => Number.isFinite(v)
  ? v.toLocaleString("en-US", {maximumFractionDigits: places}) : "—";
const day = (s) => String(s).slice(5,10).split("-").reverse().join("/");
const settings = "/config/integrations/integration/switcher_cloud";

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
    this.days = 7;
    this.generation = 0;
    this.root.addEventListener("click", e => {
      const b = e.target.closest("button");
      if (!b) return;
      if (b.id === "menu") this.dispatchEvent(new CustomEvent("hass-toggle-menu", {bubbles:true, composed:true}));
      if (b.id === "reload") this.refresh();
      if (b.dataset.period) { this.days = Number(b.dataset.period); this.activeDay = null; this.load(); }
      if (b.dataset.index) { this.activeDay = Number(b.dataset.index); this.highlight(); }
    });
    this.root.addEventListener("change", e => {
      if (e.target.id !== "devices") return;
      this.selected = this.items[Number(e.target.value)]?.id;
      this.activeDay = null;
      this.load();
    });
  }
  set hass(h) {
    const first = !this.h || h.language !== this.h.language || h.connection !== this.h.connection;
    this.h = h;
    this.toggleAttribute("dark", !!h.themes?.darkMode);
    if (first && this.isConnected) this.refresh();
  }
  connectedCallback() {
    if (this.h) this.refresh();
    this.timer = setInterval(() => {
      if (!document.hidden && !this.busy && this.root.activeElement?.id !== "devices") this.refresh(true);
    }, 60000);
  }
  disconnectedCallback() { clearInterval(this.timer); this.generation++; }
  t(he,en) { return this.he ? he : en; }
  async refresh(quiet = false) {
    const seq = ++this.generation;
    this.he = /^(he|iw)(-|$)/i.test(this.h.language);
    this.busy = true;
    if (!quiet && !this.items) this.render();
    try {
      const accounts = await this.h.callWS({type:"switcher_cloud/overview"});
      if (seq !== this.generation) return;
      this.accounts = accounts;
      this.items = accounts.flatMap((a,n) => a.devices.map(d => ({d,a,n,id:JSON.stringify([a.entry,d.key])})));
      if (!this.current()) { this.selected = this.items[0]?.id; this.activeDay = null; }
      this.failed = false;
      await this.load(quiet);
    } catch {
      if (seq !== this.generation) return;
      this.failed = true; this.busy = false; this.items = []; this.accounts = []; this.render();
    }
  }
  current() { return this.items?.find(item => item.id === this.selected); }
  async load(quiet = false) {
    const item = this.current(), seq = ++this.generation;
    this.busy = !!item;
    if (!quiet || !item) { this.report = null; this.render(); }
    if (!item) return;
    try {
      const data = await this.h.callWS({type:"switcher_cloud/activity", entry:item.a.entry, key:item.d.key, days:this.days});
      if (seq === this.generation) this.report = data;
    } catch {
      if (seq === this.generation) this.report = null;
    } finally {
      if (seq === this.generation) { this.busy = false; this.render(); }
    }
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
      return `<li class="${row.state === "on" ? "on" : "off"}"><b>${esc(text+info)}</b><time dir="ltr">${esc(day(row.changed_at))} &nbsp; ${esc(row.changed_at.slice(11,16))}</time></li>`;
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
    return day(r.date)+" · "+String.fromCharCode(0x2066)+value+String.fromCharCode(0x2069)+missing;
  }
  usage() {
    const t = this.t.bind(this), u = this.report?.usage, rate = this.current().a.tariff;
    if (!u) return `<p class="empty">${this.busy ? t("טוען נתונים…","Loading…") :
      t("לא נמצאו מדידות הספק זמינות במקליט של Home Assistant למכשיר זה.","No Recorder power readings are available for this device.")}</p>`;
    const max = Math.max(0.000001,...u.days.map(r => r.kwh ?? 0));
    const cost = u.estimated_cost_ils != null ? "₪"+num(u.estimated_cost_ils,3) : "—";
    const pct = u.observed_seconds+u.missing_seconds > 0 ? Math.round(100*u.observed_seconds/(u.observed_seconds+u.missing_seconds)) : 0;
    return `<div class="total"><div><b class="kwh" dir="ltr">${num(u.estimated_kwh,3)} kWh</b><small>${t("צריכה משוערת","Estimated usage")}</small></div>
      <div><b dir="ltr">${cost}</b><small>${t("עלות משוערת","Estimated cost")}</small></div>
      <div><b dir="ltr">${u.drawing_seconds == null ? "—" : num(u.drawing_seconds/3600,2)+" h"}</b><small>${t("זמן צריכת חשמל","Drawing power")}</small></div></div>
      <div class="chart" dir="ltr">${u.days.map((r,i) => {
        const missing = r.kwh == null, height = missing ? 100 : r.kwh*100/max;
        const label = u.days.length <= 7 || i%6===0 || i===u.days.length-1;
        return `<button class="bar" data-index="${i}" aria-label="${esc(this.describe(r))}" title="${esc(this.describe(r))}">
          <i class="${missing ? 'none':''}" style="height:${height}%"></i>${label ? '<span>'+esc(day(r.date))+'</span>' : ''}</button>`;
      }).join("")}</div>
      <div class="legend">${t("כיסוי מדידות","Coverage")} ${pct}% ${u.days.some(r=>r.kwh==null) ? '<i class="swatch"></i>'+t("ללא נתונים","No data") : ''}</div>
      <div class="day" id="day" aria-live="polite"></div>
      <p class="note">${rate == null ? t("להצגת עלות, אפשר לשמור תעריף בהגדרות השילוב.","Save an electricity tariff in integration settings to see cost.") :
      t("תעריף בש״ח לקוט״ש","Tariff in ₪ per kWh")+" "+num(rate,6)}</p>`;
  }
  render() {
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
        <div class="nav"><select id="devices" aria-label="${t("בחירת מכשיר","Select device")}">${this.items.map(({d:dev,id,n},i) =>
          `<option value="${i}" ${id===this.selected?'selected':''}>${this.accounts.length>1?'#'+(n+1)+' · ':''}${esc(dev.name)}${dev.line?' / '+esc(dev.line):''}</option>`).join("")}</select>
          <small>${t("צפייה בלבד", "View only")} · ${t("נתוני Home Assistant","Home Assistant data")}</small></div>
        <section class="meter">${illustration(d)}<div class="name"><h1><bdi>${esc(d.name)}</bdi></h1>
          <small><bdi>${esc(d.model)}</bdi> · ${d.owner?t("בבעלותי","Owner"):t("גישה משותפת","Shared access")}</small>
          <div class="status ${!d.online?'stale':d.on?'on':'off'}">${status}</div></div>
          <div class="facts">${[live,[t("מקור המצב","Source"),source],[t("קושחה","Firmware"),d.firmware??"—"]].map(([name,v])=>
            `<div><small>${name}</small><b dir="auto">${esc(v)}</b></div>`).join("")}</div>
        </section>
        <section class="details"><div class="usage"><div class="row"><h2>${t("צריכת חשמל","Electricity")}</h2>
          <div class="controls">${[1,7,30].map(p=>`<button id="p${p}" class="period" aria-pressed="${p===this.days}" data-period="${p}">${p===1?t("היום","Today"):p+t(" ימים"," days")}</button>`).join("")}</div></div>${this.usage()}</div>
          <div class="events"><h2>${t("פעילות אחרונה","Recent activity")}</h2>${this.events()}</div></section>`}
        ${a?`<footer><span>${t("מעקב הזמנות","Invitation watch")} <strong>${a.watching?t("פעיל","Active"):t("מושהה","Paused")}</strong></span>
        <span>${t("הזמנות שמורות","Saved invitations")} <strong>${num(a.saved)}</strong></span>
        <span>${t("השעות לפי שעון המערכת","Times use the HA time zone")}</span></footer>`:""}
      </main></div>`;
    this.highlight();
    if (focus) this.root.getElementById(focus)?.focus({preventScroll:true});
  }
}
if (!customElements.get("switcher-cloud-overview")) customElements.define("switcher-cloud-overview", SwitcherOverview);
