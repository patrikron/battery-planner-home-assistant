/* Batteriplanerare – Lovelace-kort
 * Följer med komponenten och laddas automatiskt.
 * type: custom:battery-planner-card            plan, laddnivå, planerad laddning, besparing
 *   show_charging: true   (senaste laddningen och lista med planerade laddtillfällen)
 *   charging_rows: 6
 *   Flikar "Närmaste dygnet", "Imorgon" och "Historik" (vad batteriet gjorde, dag för dag, ca 8 dygn bakåt).
 *   collapsed: true       (allt under raden "Laddar …, används …" fälls ihop bakom "Visa mer")
 *   show_controls: true   ("Stoppa batteriet" och "Använd batteriet"; under "Visa mer" även "Ladda billigt", "Spara billig el", "Export" och "Sälj nu")
 *   show_inverter: true   (under "Visa mer": vad växelriktaren ska göra nu; fel och varningar syns alltid)
 *   export_entity: switch.batteriplanerare_tillat_export
 *   save_cheap_entity: switch.batteriplanerare_spara_billig_el
 *   sell_now_entity: switch.batteriplanerare_salj_nu
 *   stop_entity: switch.batteriplanerare_stoppa_batteriet   (styrläget: "Stoppa batteriet")
 *   use_entity: switch.batteriplanerare_anvand_batteriet    (styrläget: "Använd batteriet")
 *   charge_entity: switch.batteriplanerare_ladda_billigt    (styrläget: "Ladda billigt")
 * type: custom:battery-planner-insights-card   scenarier, besparing per dag, prognos mot utfall
 * type: custom:battery-planner-fuse-card       säkringsskydd per fas
 * type: custom:battery-planner-health-card     solprognosens källa och batteriets slitage
 * entity: sensor.batteriplanerare_plan   (valfri, standard)
 */
const CARD_VERSION = "0.33.0";

const C = {
  bg: "var(--ha-card-background, var(--card-background-color, #14161b))",
  text: "var(--primary-text-color, #e8e8ea)",
  muted: "var(--secondary-text-color, #9aa0a6)",
  grid: "rgba(127,127,127,0.18)",
  amber: "#f5a524",
  cyan: "#22c3e6",
  price: "rgba(160,160,170,0.35)",
  pricePast: "rgba(160,160,170,0.15)",
  now: "#ff5f6d",
  sell: "#7bd88f",
  sun: "#ffc61a",
  sunHouse: "#fff1a8",
};

const CONTROL_TXT = { natladdning: "Styr nätladdning", hela_dygnet: "Styr hela dygnet" };
const ACTION_TXT = { charge: "Laddar", discharge: "Levererar", idle: "Väntar" };
const ACTION_ICON = { charge: "mdi:battery-arrow-up", discharge: "mdi:battery-arrow-down", idle: "mdi:battery-clock" };

function fmtKr(v) {
  if (v === null || v === undefined || isNaN(v)) return "–";
  return `${Number(v).toLocaleString("sv-SE", { maximumFractionDigits: 0 })} kr`;
}

/** A number with a fixed number of decimals. */
function num(v, d) {
  return v.toLocaleString("sv-SE", { minimumFractionDigits: d, maximumFractionDigits: d });
}

/** The cost of a charge: one decimal below the limit. */
function krTxt(v, limit = 100) {
  return `${num(v, v < limit ? 1 : 0)} kr`;
}

function hh(d) {
  return String(d.getHours()).padStart(2, "0");
}

function c_rows(v) {
  const n = parseInt(v, 10);
  return isNaN(n) || n < 1 ? 6 : n;
}

/** Group consecutive hours with the same action into spans: [{action, from, to}] */
function spans(plan) {
  const out = [];
  for (const r of plan) {
    const t = new Date(r.start);
    const last = out[out.length - 1];
    if (last && last.action === r.action && t - last.to === 0) {
      last.to = new Date(t.getTime() + 3600e3);
    } else {
      out.push({ action: r.action, from: t, to: new Date(t.getTime() + 3600e3) });
    }
  }
  return out;
}

function dayLabel(d, now) {
  const a = new Date(now.getFullYear(), now.getMonth(), now.getDate());
  const b = new Date(d.getFullYear(), d.getMonth(), d.getDate());
  const diff = Math.round((b - a) / 864e5);
  if (diff === 0) return "Idag";
  if (diff === 1) return "Imorgon";
  return d.toLocaleDateString("sv-SE", { weekday: "short", day: "numeric", month: "numeric" });
}

/** Planned charging sessions: consecutive hours with charge > 0.05 kWh. */
function chargeSessions(plan) {
  const out = [];
  for (const r of plan) {
    const grid = r.grid_charge || 0, sol = r.solar_charge || 0;
    const t = new Date(r.start);
    const last = out[out.length - 1];
    if (grid + sol <= 0.05) continue;
    if (last && t - last.to === 0) {
      last.to = new Date(t.getTime() + 3600e3);
    } else {
      out.push({ from: t, to: new Date(t.getTime() + 3600e3), grid: 0, sol: 0, cost: 0, soc: 0 });
    }
    const s = out[out.length - 1];
    s.grid += grid;
    s.sol += sol;
    s.cost += grid * (r.price || 0);
    s.soc = r.soc_end;
  }
  return out;
}

function isoDay(d) {
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
}

function sameDay(a, b) {
  return a.getFullYear() === b.getFullYear() && a.getMonth() === b.getMonth() && a.getDate() === b.getDate();
}

/** Rows of the plan that belong to tomorrow (local time). */
function tomorrowRows(plan, now) {
  const t = new Date(now.getFullYear(), now.getMonth(), now.getDate() + 1);
  return plan.filter((r) => sameDay(new Date(r.start), t));
}

/** What the battery mainly does in one hour, finer than r.action: grid/sun charge, sell, to house or idle. */
function hourKind(r) {
  if ((r.grid_charge || 0) > 0.05) return "grid";
  if ((r.solar_charge || 0) > 0.05) return "sun";
  const house = r.to_load || 0, sold = r.to_grid || 0;
  if (house + sold > 0.05) return sold > house ? "sell" : "house";
  return "idle";
}

const KIND_TXT = { grid: "Laddar från nätet", sun: "Laddar med sol", sell: "Säljer till nätet", house: "Driver huset", idle: "Väntar" };
const KIND_CLS = { grid: "ch", sun: "sun", sell: "sell", house: "dis", idle: "idle" };

/** Consecutive hours with the same kind: [{kind, from, to, kwh, house, sold, cost, soc}] */
function kindSpans(plan) {
  const out = [];
  for (const r of plan) {
    const k = hourKind(r);
    const t = new Date(r.start);
    let last = out[out.length - 1];
    if (!(last && last.kind === k && t - last.to === 0)) {
      last = { kind: k, from: t, to: t, kwh: 0, house: 0, sold: 0, cost: 0, soc: 0 };
      out.push(last);
    }
    last.to = new Date(t.getTime() + 3600e3);
    const g = r.grid_charge || 0, s = r.solar_charge || 0, h = r.to_load || 0, x = r.to_grid || 0;
    last.kwh += k === "grid" || k === "sun" ? g + s : k === "sell" ? x : h;
    last.house += h;
    last.sold += x;
    last.cost += g * (r.price || 0);
    last.soc = r.soc_end;
  }
  return out;
}

function nextEventText(plan) {
  const sp = spans(plan).filter((s) => s.action !== "idle");
  if (!sp.length) return "Inget planerat de närmaste timmarna";
  const ch = sp.filter((s) => s.action === "charge").slice(0, 2).map((s) => `${hh(s.from)}–${hh(s.to)}`);
  const dis = sp.filter((s) => s.action === "discharge").slice(0, 3).map((s) => `${hh(s.from)}–${hh(s.to)}`);
  const parts = [];
  if (ch.length) parts.push(`Laddar ${ch.join(", ")}`);
  if (dis.length) parts.push(`används ${dis.join(", ")}`);
  const txt = parts.join(", ");
  return txt.charAt(0).toUpperCase() + txt.slice(1);
}

class BatteryPlannerCard extends HTMLElement {
  setConfig(config) {
    this._config = {
      entity: "sensor.batteriplanerare_plan",
      soc_entity: "sensor.batteriplanerare_virtuell_laddniva",
      soc_kwh_entity: "sensor.batteriplanerare_virtuell_energi_i_batteriet",
      today_entity: "sensor.batteriplanerare_besparing_idag",
      month_entity: "sensor.batteriplanerare_besparing_denna_manad",
      error_entity: "sensor.batteriplanerare_prognosfel_senaste_veckan",
      title: "Batteriplanerare",
      hours: 24,
      show_charging: true,
      charging_rows: 6,
      collapsed: true,
      show_controls: true,
      show_inverter: true,
      export_entity: "switch.batteriplanerare_tillat_export",
      save_cheap_entity: "switch.batteriplanerare_spara_billig_el",
      sell_now_entity: "switch.batteriplanerare_salj_nu",
      stop_entity: "switch.batteriplanerare_stoppa_batteriet",
      use_entity: "switch.batteriplanerare_anvand_batteriet",
      charge_entity: "switch.batteriplanerare_ladda_billigt",
      ...config,
    };
    if (!this.shadowRoot) {
      this.attachShadow({ mode: "open" });
      this.shadowRoot.addEventListener("pointermove", (e) => {
        if (e.pointerType !== "mouse") return;
        const hit = e.target.closest && e.target.closest("[data-hour]");
        if (hit) {
          if (Number(hit.dataset.hour) !== this._tipI) this._showTip(Number(hit.dataset.hour));
        } else if (this._tipI !== null && this._tipI !== undefined) {
          this._showTip(null);
        }
      });
      this.addEventListener("pointerleave", (e) => {
        if (e.pointerType === "mouse") this._showTip(null);
      });
      this.shadowRoot.addEventListener("click", (e) => {
        const nav = e.target.closest && e.target.closest("[data-day]");
        if (nav) {
          this._histDay = nav.dataset.day;
          this._tipI = null;
          this._render();
          return;
        }
        const hit = e.target.closest && e.target.closest("[data-hour]");
        if (hit) {
          const i = Number(hit.dataset.hour);
          // A second tap on the same hour closes the box (touch has no "leave")
          this._showTip(this._tipI === i && e.pointerType !== "mouse" ? null : i);
          return;
        }
        if (this._tipI !== null && this._tipI !== undefined && !(e.target.closest && e.target.closest(".tip"))) this._showTip(null);
        // The estimated saving opens a box with what it is made of; a second tap closes it
        const sv = e.target.closest && e.target.closest("[data-saving]");
        if (sv) {
          this._saving = this._saving === sv.dataset.saving ? null : sv.dataset.saving;
          this._render();
          return;
        }
        if (e.target.closest && e.target.closest("[data-close-saving]")) {
          this._saving = null;
          this._render();
          return;
        }
        // "Sälj nu" asks once more before it starts; stopping needs no confirmation
        const ask = e.target.closest && e.target.closest("[data-ask-sell]");
        if (ask) {
          this._askSell(true);
          return;
        }
        if (e.target.closest && e.target.closest("[data-cancel-sell]")) {
          this._askSell(false);
          return;
        }
        const tg = e.target.closest && e.target.closest("[data-toggle]");
        if (tg) {
          if (tg.dataset.confirm !== undefined) this._askSell(false);
          if (this._hass) this._hass.callService("switch", "toggle", { entity_id: tg.dataset.toggle });
          return;
        }
        const info = e.target.closest && e.target.closest("[data-info]");
        if (info) {
          // Open the sensor's own dialog, as a tile card does
          this.dispatchEvent(new CustomEvent("hass-more-info", { detail: { entityId: info.dataset.info }, bubbles: true, composed: true }));
          return;
        }
        const more = e.target.closest && e.target.closest("[data-more]");
        if (more) {
          this._open = !this._open;
          this._render();
          return;
        }
        const b = e.target.closest && e.target.closest("[data-view]");
        if (!b) return;
        this._view = b.dataset.view;
        this._tipI = null;
        this._render();
      });
    }
    if (!this._view) this._view = "next";
    this._sig = null; // render again with the new config
  }

  set hass(hass) {
    // Home Assistant sets hass on every state change in the whole system. Re-rendering each
    // time replaced the tab buttons between press and release, so clicks were lost.
    // Only render when one of the card's own entities has changed.
    this._hass = hass;
    const c = this._config || {};
    const sig = [c.entity, c.soc_entity, c.soc_kwh_entity, c.today_entity, c.month_entity, c.error_entity,
      c.export_entity, c.save_cheap_entity, c.sell_now_entity, c.stop_entity, c.use_entity, c.charge_entity]
      .map((id) => (hass.states[id] ? hass.states[id].last_updated : "")).join("|") + "|" + this._sleepHtml() + "|" + this._headChip(hass.states[c.entity], "") + "|" + this._liveRate((hass.states[c.entity] || { attributes: {} }).attributes.styrning);
    if (sig === this._sig) return;
    this._sig = sig;
    this._render();
  }

  connectedCallback() {
    // Move the "Nu" marker along even when no entity changes
    this._tick = setInterval(() => this._render(), 60e3);
  }

  disconnectedCallback() {
    clearInterval(this._tick);
  }

  getCardSize() {
    return 6;
  }

  static getStubConfig() {
    return { entity: "sensor.batteriplanerare_plan" };
  }

  _num(id) {
    const s = this._hass && this._hass.states[id];
    if (!s) return null;
    const v = parseFloat(s.state);
    return isNaN(v) ? null : v;
  }

  _render() {
    if (!this._hass || !this._config) return;
    const c = this._config;
    const st = this._hass.states[c.entity];
    if (!st) {
      this.shadowRoot.innerHTML = `<ha-card><div style="padding:16px">Hittar inte ${c.entity}</div></ha-card>`;
      return;
    }
    const full = st.attributes.plan || [];
    const now = new Date();
    const plan = full.slice(0, c.hours);
    const cur = plan[0] ? plan[0].action : "idle";
    const tom = tomorrowRows(full, now);
    const view = ["tomorrow", "history"].includes(this._view) ? this._view : "next";
    const shown = view === "tomorrow" ? tom : plan;
    const hist = st.attributes.historik || [];
    const soc = this._num(c.soc_entity);
    const socKwh = this._num(c.soc_kwh_entity);
    const today = this._num(c.today_entity);
    const month = this._num(c.month_entity);
    const err = this._num(c.error_entity);
    const planned = st.attributes.planerad_besparing;
    const todayFc = st.attributes.beraknad_besparing_idag;
    const tomFc = st.attributes.beraknad_besparing_imorgon;
    const shadow = st.attributes.lage === "skugga";
    const realSoc = st.attributes.riktig_laddniva;
    const realSaving = st.attributes.riktig_besparing_idag;
    // In control mode the real battery is the one that matters: show it first, the virtual one below
    const ctrl = st.attributes.lage === "styr" && realSoc !== undefined && realSoc !== null;
    const realKwh = st.attributes.riktig_energi_kwh;
    const realMonth = st.attributes.riktig_besparing_manad;
    const ringSoc = ctrl ? realSoc : soc;
    const shownKwh = ctrl && realKwh !== undefined && realKwh !== null ? realKwh : socKwh;
    const todayShown = ctrl && realSaving !== undefined && realSaving !== null ? realSaving : today;
    const monthShown = ctrl && realMonth !== undefined && realMonth !== null ? realMonth : month;
    const subSoc = ctrl
      ? (st.attributes.riktig_laddniva_senast
        ? `<div class="fc" title="Batteriet sover och rapporterar ingen laddnivå. Planen räknar med den senast kända, eftersom den inte ändras i viloläget.">sover · senast känd kl. ${new Date(st.attributes.riktig_laddniva_senast).toLocaleTimeString("sv-SE", { hour: "2-digit", minute: "2-digit" })}</div>` : "")

      : (realSoc !== undefined && realSoc !== null ? `<div class="fc" title="Laddnivån i det riktiga batteriet. Planen räknar på det virtuella i skuggläget.">riktigt ${Math.round(realSoc)} %${realSaving !== undefined && realSaving !== null ? ` · sparat ${fmtKr(realSaving)}` : ""}</div>` : "");
    const heat = st.attributes.uppvarmning || {};
    const car = st.attributes.elbil || {};
    const vvb = st.attributes.varmvatten || {};
    const spanTxt = (ps) => (ps || []).slice(0, 3).map((p) => `${hh(new Date(p.start))}–${hh(new Date(p.end))}`).join(", ");
    // The car's times from another app (e.g. Tibber) are exact, so show the minutes
    const clock = (t) => new Date(t).toLocaleTimeString("sv-SE", { hour: "2-digit", minute: "2-digit" });
    const carTimes = () => car.schema && car.schema.length ? car.schema.slice(0, 3).map((p) => `${clock(p.start)}–${clock(p.end)}`).join(", ") : spanTxt(car.perioder);

    this.shadowRoot.innerHTML = `
      <style>${this._css()}</style>
      <ha-card>
        <div class="head">
          <div class="title">${c.title}${shadow ? '<span class="badge">Skuggläge</span>' : st.attributes.lage === "styr" ? `<span class="badge on">${CONTROL_TXT[(st.attributes.styrning || {}).lage] || "Styrläge"}</span>` : ""}</div>
          ${this._headChip(st, cur)}
        </div>
        <div class="stats">
          ${this._ring(ringSoc)}
          <div class="kv"><div class="k">I batteriet</div><div class="v">${shownKwh !== null ? shownKwh.toLocaleString("sv-SE", { maximumFractionDigits: 1 }) + " kWh" : "–"}</div>${subSoc}${this._sleepHtml()}</div>
          <div class="kv"><div class="k">Sparat idag</div><div class="v accent" title="${ctrl ? "Vad det riktiga batteriet sparade: elmätaren mot huset utan batteri" : "Det virtuella batteriets besparing"}">${fmtKr(todayShown)}</div>${todayFc !== undefined && todayFc !== null ? `<div class="fc link" data-saving="idag" role="button" tabindex="0" title="Tryck för detaljer: sparat hittills plus det planen räknar med under resten av dagen">beräknat ${fmtKr(todayFc)}</div>` : ""}</div>
          <div class="kv"><div class="k">Denna månad</div><div class="v">${fmtKr(monthShown)}</div></div>
        </div>
        ${this._savingBox(st.attributes.berakning, todayFc, tomFc)}
        <div class="tabs" role="tablist">
          <button role="tab" data-view="next" class="${view === "next" ? "on" : ""}" aria-selected="${view === "next"}">Närmaste dygnet</button>
          <button role="tab" data-view="tomorrow" class="${view === "tomorrow" ? "on" : ""}" aria-selected="${view === "tomorrow"}">Imorgon${tom.length ? "" : " (inga priser än)"}</button>
          <button role="tab" data-view="history" class="${view === "history" ? "on" : ""}" aria-selected="${view === "history"}">Historik</button>
        </div>
        ${view === "history" ? this._history(hist, now) : view === "tomorrow" && !tom.length
          ? `<div class="empty">Morgondagens elpriser har inte kommit än. De brukar publiceras runt kl. 13, sedan planeras morgondagen.</div>`
          : this._chart(shown, view === "next" ? now : null)}
        ${view === "history" ? "" : `<div class="legend">
          <span><i class="sw price"></i>Elpris</span>
          <span><i class="sw sunh"></i>Sol till huset</span>
          <span><i class="sw sun"></i>Sol till batteriet</span>
          <span><i class="sw ch"></i>Laddning från nätet</span>
          <span><i class="sw dis"></i>Till huset</span>
          <span><i class="sw sell"></i>Såld till nätet</span>
          <span><i class="sw soc"></i>Laddnivå</span>
          ${view === "next" ? `<span><i class="sw now"></i>Nu</span>` : ""}
        </div>`}
        ${view === "history" ? "" : view === "tomorrow"
          ? (tom.length && tomFc !== undefined && tomFc !== null
            ? `<div class="next link" data-saving="imorgon" role="button" tabindex="0" title="Tryck för detaljer: det planen räknar med att spara imorgon, bokfört som en vanlig dag"><ha-icon icon="mdi:piggy-bank-outline"></ha-icon>Beräknad besparing imorgon: <b>${fmtKr(tomFc)}</b><ha-icon class="chev" icon="mdi:information-outline"></ha-icon></div>`
            : "") + this._gridGain(st.attributes.natladdning_vinst) + this._daySchedule(tom)
          : `<div class="next"><ha-icon icon="mdi:clock-outline"></ha-icon>${nextEventText(plan)}</div>${this._gridGain(st.attributes.natladdning_vinst)}`}
        ${c.show_inverter && view === "next" ? this._inverterAlerts(st.attributes.styrning) : ""}
        ${c.show_controls ? this._manualButtons() : ""}
        ${this._more(view, `
        ${c.show_inverter && view === "next" ? this._inverter(st.attributes.styrning) : ""}
        ${c.show_controls ? this._controls() : ""}
        ${c.show_charging && view !== "history" ? this._lastCharge(st.attributes.senaste_laddning) + this._charging(st.attributes.plan || []) : ""}
        ${(car.perioder && car.perioder.length) || (vvb.perioder && vvb.perioder.length) || car.inkopplad === false ? `<div class="loads">
          ${vvb.perioder ? `<div><ha-icon icon="mdi:water-boiler"></ha-icon><span>Varmvatten</span><b>${vvb.perioder.length ? `${spanTxt(vvb.perioder)} · ${vvb.planerat_kwh} kWh` : "inget planerat"}</b></div>` : ""}
          ${car.laddniva !== undefined ? `<div><ha-icon icon="mdi:car-electric"></ha-icon><span>Elbil</span><b>${car.inkopplad === false ? "inte inkopplad" : car.perioder && car.perioder.length ? `${carTimes()} · ${car.planerat_kwh} kWh` : car.kalla === "schema" ? "inget planerat" : "fulladdad"}</b></div>` : ""}
        </div>` : ""}
        ${heat.eldar ? `<div class="fire"><ha-icon icon="mdi:fireplace"></ha-icon>Det eldas – prognosen räknar med att värmepumpen vilar${heat.typisk_eldning_h ? ` (brukar brinna ~${Math.round(heat.typisk_eldning_h)} h)` : ""}</div>` : ""}
        <div class="foot">
          <span>Planerad besparing framåt: <b>${fmtKr(planned)}</b></span>
          <span>Prognosfel: <b>${err !== null ? err.toLocaleString("sv-SE") + " %" : "–"}</b></span>
        </div>
        `)}
      </ha-card>`;
    // Keep an open details box across re-renders (every minute and on state changes)
    if (this._tipI !== null && this._tipI !== undefined) this._showTip(this._tipI);
  }

  /** Show or hide the confirmation step for "Sälj nu". It goes away by itself after 8 seconds. */
  _askSell(on) {
    clearTimeout(this._confirmTimer);
    this._confirmSell = on;
    if (on) this._confirmTimer = setTimeout(() => this._askSell(false), 8000);
    this._render();
  }

  /** Quick settings behind "Visa mer": "Ladda billigt", "Spara billig el", allow export and "Sälj nu". */
  _controls() {
    const c = this._config;
    const exp = this._hass.states[c.export_entity];
    const save = this._hass.states[c.save_cheap_entity];
    const sell = this._hass.states[c.sell_now_entity];
    const charge = this._chargeButton();
    if (!exp && !save && !sell && !charge) return "";
    const expOn = exp && exp.state === "on";
    const saveOn = save && save.state === "on";
    const sellOn = sell && sell.state === "on";
    return `<div class="ctrls">
      ${charge}
      ${save ? `<button class="ctrl ${saveOn ? "on" : ""}" data-toggle="${c.save_cheap_entity}" aria-pressed="${saveOn}"
        title="Spara billig el till dyrare dagar och låt batteriet stå still under tiden. Samma val som under Konfigurera.">
        <ha-icon icon="mdi:piggy-bank-outline"></ha-icon>Spara billig el ${saveOn ? "på" : "av"}</button>` : ""}
      ${exp ? `<button class="ctrl ${expOn ? "on" : ""}" data-toggle="${c.export_entity}" aria-pressed="${expOn}"
        title="Får planen sälja från batteriet när det lönar sig">
        <ha-icon icon="mdi:transmission-tower-export"></ha-icon>Export ${expOn ? "på" : "av"}</button>` : ""}
      ${!sell ? "" : sellOn
        ? `<button class="ctrl on sell" data-toggle="${c.sell_now_entity}" aria-pressed="true" title="Säljer resten av timmen. Tryck för att sluta.">
            <ha-icon icon="mdi:cash-fast"></ha-icon>Säljer nu · stoppa</button>`
        : this._confirmSell
          ? `<button class="ctrl confirm" data-toggle="${c.sell_now_entity}" data-confirm title="Startar försäljningen">
              <ha-icon icon="mdi:cash-fast"></ha-icon>Bekräfta: sälj resten av timmen</button>
            <button class="ctrl" data-cancel-sell>Avbryt</button>`
          : `<button class="ctrl" data-ask-sell aria-pressed="false" title="Sälj från batteriet resten av timmen, ner till reserven. Du får bekräfta först.">
              <ha-icon icon="mdi:cash-fast"></ha-icon>Sälj nu</button>`}
    </div>`;
  }

  /** "Ladda billigt": fill the battery in the cheapest known hours and keep the energy. */
  _chargeButton() {
    const c = this._config;
    const ch = this._hass.states[c.charge_entity];
    if (!ch || ch.state === "unavailable") return "";
    return ch.state === "on"
      ? `<button class="ctrl on" data-toggle="${c.charge_entity}" aria-pressed="true" title="Batteriet fylls de billigaste timmarna och elen sparas. Slutar av sig själv när batteriet är fullt. Tryck för att avbryta.">
          <ha-icon icon="mdi:battery-charging-high"></ha-icon>Laddar billigt · avbryt</button>`
      : `<button class="ctrl" data-toggle="${c.charge_entity}" title="Fyll batteriet de billigaste kända timmarna, även om planen inte tycker att det lönar sig, och spara elen">
          <ha-icon icon="mdi:battery-charging-high"></ha-icon>Ladda billigt</button>`;
  }

  /** The discharge rate, live from the inverter when the attribute names it. */
  _liveRate(s) {
    const live = s && s.sensorer ? this._num(s.sensorer.urladdning) : null;
    return live !== null ? live : (s ? s.urladdning_pct ?? null : null);
  }

  /** Control mode only: stop the real battery (it stands still and the inverter can sleep) or use
   * it whatever the plan says. Both always show, so the battery can be used also before the plan
   * holds it; an active one is highlighted, and a tap on it hands control back to the plan.
   * During a grid charge they are hidden, since the charge ends the override at once. */
  _manualButtons() {
    const c = this._config;
    const stop = this._hass.states[c.stop_entity];
    const use = this._hass.states[c.use_entity];
    if (!stop || !use || stop.state === "unavailable" || use.state === "unavailable") return "";
    const st = this._hass.states[c.entity];
    const n = ((st && st.attributes.styrning) || {}).nu || {};
    const stopOn = stop.state === "on", useOn = use.state === "on";
    if (!stopOn && !useOn && n.priority === "Battery first") return "";
    const button = (id, on, icon, txt, title) =>
      `<button class="ctrl ${on ? "on" : ""}" data-toggle="${id}" aria-pressed="${on}" title="${title}">
        <ha-icon icon="${icon}"></ha-icon>${txt}</button>`;
    return `<div class="ctrls">
      ${button(c.stop_entity, stopOn, "mdi:battery-off-outline", stopOn ? "Batteriet stoppat · följ planen" : "Stoppa batteriet",
        stopOn ? "Batteriet står still tills du trycker igen eller nästa nätladdning. Tryck för att följa planen."
          : "Batteriet står still och växelriktaren kan gå i viloläge, tills du trycker igen eller nästa nätladdning")}
      ${button(c.use_entity, useOn, "mdi:battery-arrow-down-outline", useOn ? "Batteriet används · följ planen" : "Använd batteriet",
        useOn ? "Batteriet täcker huset tills du trycker igen eller nästa nätladdning. Tryck för att följa planen."
          : "Batteriet täcker huset ner till reserven även när planen vill spara det, tills du trycker igen eller nästa nätladdning")}
    </div>`;
  }

  // Whether the inverter sleeps (standby, 0 W) or stays awake and draws power while the battery waits.
  // Read live from the inverter's sensors, rounded so the card only re-renders when the text changes.
  /** Live battery power in kW (+ charging, − discharging) when the inverter's sensors are known. */
  _liveBatteryKw(st) {
    const ids = st && (st.attributes.styrning || {}).sensorer;
    const bs = ids && this._hass.states[ids.batteri];
    if (!bs || bs.state === "unknown" || bs.state === "unavailable") return null;
    const w = parseFloat(bs.state);
    return isNaN(w) ? null : w / 1000;
  }

  /** The chip at the top: what the real battery does now (with kW) when its power is known,
   * otherwise what the plan says for this hour. */
  _headChip(st, planned) {
    // Only in control mode: in shadow mode the card is about the virtual battery
    const kw = st && st.attributes.lage === "styr" ? this._liveBatteryKw(st) : null;
    let act = planned, txt = ACTION_TXT[planned] || "–", title = "Vad planen säger för den här timmen";
    if (kw !== null) {
      act = kw > 0.05 ? "charge" : kw < -0.05 ? "discharge" : "idle";
      const k = Math.abs(kw).toLocaleString("sv-SE", { maximumFractionDigits: 1, minimumFractionDigits: 1 });
      txt = act === "idle" ? "Står still" : `${ACTION_TXT[act]} ${k} kW`;
      title = `Vad batteriet gör just nu. Planen säger: ${(ACTION_TXT[planned] || "–").toLowerCase()}.`;
    }
    return `<div class="chip ${act}" title="${title}"><ha-icon icon="${ACTION_ICON[act] || ACTION_ICON.idle}"></ha-icon>${txt}</div>`;
  }

  _sleepHtml() {
    const st = this._hass && this._config && this._hass.states[this._config.entity];
    const ids = st && (st.attributes.styrning || {}).sensorer;
    if (!ids || !this._hass.states[ids.ac]) return "";
    const bs = this._hass.states[ids.batteri];
    const chip = (cls, icon, txt, title, id) =>
      `<span class="schip ${cls}" data-info="${id}" title="${title}"><ha-icon icon="${icon}"></ha-icon>${txt}</span>`;
    if (!bs || bs.state === "unknown" || bs.state === "unavailable") {
      return chip("off", "mdi:sleep", "Djupvila",
        "Batteriet rapporterar ingen effekt: BMS:en sover och drar inget. Tryck för att öppna batteriets effekt.", ids.batteri);
    }
    const bw = this._num(ids.batteri) || 0;
    const aw = this._num(ids.ac) || 0;
    const pw = this._num(ids.sol) || 0;
    if (Math.abs(bw) >= 50) {
      return chip("active", "mdi:flash", "Vaken",
        `Batteriet ${bw > 0 ? "laddar" : "laddar ur"} ${(Math.abs(bw) / 1000).toFixed(1).replace(".", ",")} kW. Växelriktarens AC ${Math.round(aw / 10) * 10} W. Tryck för att öppna batteriets effekt.`, ids.batteri);
    }
    const w = Math.round(Math.abs(aw) / 10) * 10;
    if (pw >= 50) {
      return chip("sun", "mdi:white-balance-sunny", "Vaken på solen",
        `Växelriktaren går på solen (${Math.round(pw)} W); batteriet står still. Tryck för att öppna växelriktarens AC-effekt.`, ids.ac);
    }
    if (Math.abs(aw) < 30) {
      return chip("off", "mdi:power-sleep", "Standby",
        `Växelriktaren sover och drar inget från nätet (${Math.round(aw)} W). Tryck för att öppna växelriktarens AC-effekt.`, ids.ac);
    }
    return chip("awake", "mdi:flash-outline", "Vaken",
      `Batteriet står still men växelriktaren är vaken och drar ${w} W från nätet. Den somnar ungefär 45 min efter att batteriet nått reserven eller stoppnivån. Tryck för att öppna växelriktarens AC-effekt.`, ids.ac);
  }

  /** What the control mode wants from the inverter now and the last write (behind "Visa mer"). */
  _inverter(s) {
    if (!s || !s.nu) return "";
    const n = s.nu;
    const parts = [n.priority];
    if (n.start && n.end) parts.push(`${n.start}–${n.end}`);
    if (n.priority === "Battery first") parts.push(`${n.charge_pct} % · stopp ${n.stop_pct} %`);
    if (n.priority === "Load first" && n.hold_stop_pct != null) parts.push(`viloläge, stopp ${n.hold_stop_pct} %`);
    if (n.priority === "Grid first") parts.push(n.discharge_pct ? `säljer ${n.discharge_pct} %` : "håller batteriet");
    const writes = s.skriver;
    const log = (s.logg || []).filter((l) => (l.skrev || []).length);
    const last = log.length ? new Date(log[log.length - 1].tid) : null;
    const lastTxt = last ? ` · skrev senast ${last.toLocaleDateString("sv-SE") === new Date().toLocaleDateString("sv-SE") ? "" : last.toLocaleDateString("sv-SE", { day: "numeric", month: "short" }) + " "}${last.toLocaleTimeString("sv-SE", { hour: "2-digit", minute: "2-digit" })}` : "";
    const head = writes ? `Växelriktaren (slot ${s.slot})` : "Styrningen skulle sätta";
    return `<div class="inv ${writes ? "on" : ""}" title="${writes ? "Planeraren styr växelriktaren" : "Skuggläge: inget skrivs till växelriktaren"}">
      <ha-icon icon="mdi:solar-power-variant"></ha-icon>
      <div><div>${head}: <b>${parts.join(" · ")}</b></div>
      <div class="why">${n.reason || ""}${writes ? lastTxt : ""}</div></div>
    </div>`;
  }

  /** Errors and warnings about the inverter. Always visible, not folded away. */
  _inverterAlerts(s) {
    if (!s || !s.nu) return "";
    const n = s.nu;
    const others = s.andra_aktiva_slottar || [];
    return `${s.fel ? `<div class="inv err"><ha-icon icon="mdi:alert-circle-outline"></ha-icon><div>Kunde inte skriva till växelriktaren: ${s.fel}</div></div>` : ""}
    ${s.takt_ej_bekraftad ? `<div class="inv err"><ha-icon icon="mdi:alert-circle-outline"></ha-icon><div>Växelriktaren har inte sänkt laddtakten till ${s.takt_ej_bekraftad.begard_pct} %${s.takt_ej_bekraftad.visar_pct != null ? ` (visar ${s.takt_ej_bekraftad.visar_pct} %)` : ""}. Planeraren försöker igen.</div></div>` : ""}
    ${n.priority === "Load first" && n.hold_stop_pct == null && n.discharge_pct !== 0 && this._liveRate(s) === 0 && s.for_hand !== "stop" ? `<div class="inv warn"><ha-icon icon="mdi:alert-outline"></ha-icon><div>Urladdningstakten är 0 %. Då täcker batteriet inte huset i Load first heller.</div></div>` : ""}
    ${s.skriver && others.length ? `<div class="inv warn"><ha-icon icon="mdi:alert-outline"></ha-icon><div>Slot ${others.join(", ")} är också på. Nätladdning och stoppnivåer gäller för alla slottar.</div></div>` : ""}`;
  }

  /** Everything below the summary line, folded away behind "Visa mer" unless collapsed: false. */
  _more(view, html) {
    if (!this._config.collapsed) return html;
    const open = !!this._open;
    return `<button class="more" data-more aria-expanded="${open}">
        <span>${open ? "Visa mindre" : "Visa mer"}</span><ha-icon icon="mdi:chevron-${open ? "up" : "down"}"></ha-icon>
      </button>
      ${open ? `<div class="morebody">${html}</div>` : ""}`;
  }

  /** The latest charging session and what it cost, above the planned ones. */
  _lastCharge(s) {
    if (!s) return "";
    const kwh = (v) => v.toLocaleString("sv-SE", { maximumFractionDigits: 1 });
    const now = new Date(), from = new Date(s.fran), to = new Date(s.till);
    const day = sameDay(from, new Date(now.getFullYear(), now.getMonth(), now.getDate() - 1)) ? "Igår" : dayLabel(from, now);
    const both = s.nat_kwh > 0.05 && s.sol_kwh > 0.05;
    const src = (s.nat_kwh > 0.05 ? `<span class="src grid" title="Från nätet">nät${both ? " " + kwh(s.nat_kwh) : ""}</span>` : "")
      + (s.sol_kwh > 0.05 ? `<span class="src sun" title="Från solöverskott">sol${both ? " " + kwh(s.sol_kwh) : ""}</span>` : "");
    const loss = s.forlust_kwh > 0.05 ? ` · ${kwh(s.forlust_kwh)} kWh förlust ingår` : "";
    return `<div class="charging cost-rows last" title="Köpt el gånger timmens elpris. El från solen räknas som 0 kr.">
      <div class="sub">Senaste laddningen${s.pagar ? " (pågår, hittills)" : ""}</div>
      <div class="crow">
        <span class="when"><span class="day">${day}</span>${hh(from)}–${hh(to)}</span>
        <span class="amt"><b>${kwh(s.kwh)} kWh</b>${src}</span>
        <span class="cost">${krTxt(s.kostnad_kr)}</span>
      </div>
      <div class="ctot">${num(s.kr_per_kwh, 2)} kr per kWh i batteriet${loss}</div>
    </div>`;
  }

  _charging(plan) {
    const all = chargeSessions(plan);
    const kwh = (v) => v.toLocaleString("sv-SE", { maximumFractionDigits: 1 });
    if (!all.length) return `<div class="charging"><div class="sub">Planerad laddning</div><div class="none">Ingen laddning planerad i ${plan.length} timmar framåt</div></div>`;
    const now = new Date();
    const rows = all.slice(0, c_rows(this._config.charging_rows)).map((s) => {
      const tot = s.grid + s.sol;
      const src = [];
      const both = s.grid > 0.05 && s.sol > 0.05;
      if (s.grid > 0.05) src.push(`<span class="src grid" title="Från nätet">nät${both ? " " + kwh(s.grid) : ""}</span>`);
      if (s.sol > 0.05) src.push(`<span class="src sun" title="Från solöverskott">sol${both ? " " + kwh(s.sol) : ""}</span>`);
      const avg = s.grid > 0.05 ? `${num(s.cost / s.grid, 2)} kr per köpt kWh · ` : "";
      return `<div class="crow">
        <span class="when"><span class="day">${dayLabel(s.from, now)}</span>${hh(s.from)}–${hh(s.to)}</span>
        <span class="amt"><b>${kwh(tot)} kWh</b>${src.join("")}</span>
        <span class="cost" title="Köpt el gånger timmarnas elpris. El från solen räknas som 0 kr.">ca ${krTxt(s.grid > 0.05 ? s.cost : 0, 10)}</span>
      </div>
      <div class="ctot">${avg}<span title="Energi i batteriet när laddningen slutar">${kwh(s.soc)} kWh i batteriet efteråt</span></div>`;
    }).join("");
    const g = all.reduce((a, s) => a + s.grid, 0), sol = all.reduce((a, s) => a + s.sol, 0), cost = all.reduce((a, s) => a + s.cost, 0);
    const more = all.length > c_rows(this._config.charging_rows) ? ` · ${all.length - c_rows(this._config.charging_rows)} till` : "";
    return `<div class="charging cost-rows">
      <div class="sub">Planerad laddning</div>
      ${rows}
      ${all.length < 2 ? "" : `<div class="ctot sum">Totalt ${kwh(g + sol)} kWh${g > 0.05 ? ` · ${kwh(g)} kWh från nätet för ca ${fmtKr(cost)}` : ""}${sol > 0.05 ? ` · ${kwh(sol)} kWh sol` : ""}${more}</div>`}
    </div>`;
  }

  _history(hist, now) {
    const days = [...new Set(hist.map((r) => isoDay(new Date(r.start))))].sort();
    if (!days.length) return `<div class="empty">Ingen historik ännu. Varje avslutad timme sparas från och med version 0.6.5, så imorgon finns gårdagen här.</div>`;
    const yest = isoDay(new Date(now.getFullYear(), now.getMonth(), now.getDate() - 1));
    let day = this._histDay && days.includes(this._histDay) ? this._histDay : days.includes(yest) ? yest : days[days.length - 1];
    const i = days.indexOf(day);
    const rows = hist.filter((r) => isoDay(new Date(r.start)) === day);
    const d = new Date(rows[0].start);
    const sav = rows.reduce((a, r) => a + (r.saving || 0), 0);
    const btn = (k, arrow, label) => `<button ${k ? `data-day="${k}"` : "disabled"} aria-label="${label}">${arrow}</button>`;
    return `<div class="daynav">
        ${btn(days[i - 1], "‹", "Föregående dag")}
        <span><b>${dayLabel(d, now) === "Idag" ? "Idag hittills" : dayLabel(d, now) === "Imorgon" ? "Imorgon" : d.toLocaleDateString("sv-SE", { weekday: "long", day: "numeric", month: "long" })}</b>${sameDay(d, new Date(now.getFullYear(), now.getMonth(), now.getDate() - 1)) ? " · igår" : ""}</span>
        <span class="sav">Sparade <b>${fmtKr(sav)}</b></span>
        ${btn(days[i + 1], "›", "Nästa dag")}
      </div>
      ${this._chart(rows, null)}
      <div class="legend">
        <span><i class="sw price"></i>Elpris</span>
        <span><i class="sw sunh"></i>Sol till huset</span>
          <span><i class="sw sun"></i>Sol till batteriet</span>
          <span><i class="sw ch"></i>Laddning från nätet</span>
        <span><i class="sw dis"></i>Till huset</span>
        <span><i class="sw sell"></i>Såld till nätet</span>
        <span><i class="sw soc"></i>Laddnivå</span>
      </div>
      ${this._daySchedule(rows, "Det här gjorde batteriet", "Batteriet stod still hela dagen")}`;
  }

  // Grid charging left out because it would gain less than "Minsta vinst" (or kept, with its gain)
  _gridGain(g) {
    if (!g || !g.grans) return "";
    const grid = g.vinst == null ? ""
      : g.hoppad
      ? `<div class="fc gain" title="Nätladdningen hade gett mindre än gränsen under Konfigurera, så batteriet laddar bara från solen">Ingen nätladdning: den hade gett ${fmtKr(g.vinst)}, gränsen är ${fmtKr(g.grans)}</div>`
      : g.laddar_klart && g.vinst < g.grans
      ? `<div class="fc gain" title="Gränsen avgör bara om en laddning börjar. En påbörjad laddning går klart så länge priset är lågt">Laddningen går klart: resten väntas ge ${fmtKr(g.vinst)}</div>`
      : `<div class="fc gain" title="Vad nätladdningen i planen väntas ge efter förluster, tomgång och slitage">Nätladdningen väntas ge ${fmtKr(g.vinst)} (gräns ${fmtKr(g.grans)})</div>`;
    const kept = (g.sparade_dagar || []).map((d) => {
      const day = new Date(`${d.dag}T12:00:00`).toLocaleDateString("sv-SE", { weekday: "long" });
      return `<div class="fc gain" title="Att använda batteriet den dagen hade gett mindre än gränsen under Konfigurera, så elen sparas">Batteriet sparas ${day}: det hade gett ${fmtKr(d.vinst)}, gränsen är ${fmtKr(g.grans)}</div>`;
    }).join("");
    const day = (t) => t.toLocaleDateString("sv-SE", { weekday: "short" });
    const left = (g.hoppade_laddningar || []).map((l) => {
      const [a, z] = [new Date(l.start), new Date(l.end)];
      return `<div class="fc gain" title="Varje laddning måste ge minst gränsen under Konfigurera. Den här hade gett mindre än så utöver de andra laddningarna">Laddning ${day(a)} ${hh(a)}–${hh(z)} hoppas över: den hade gett ${fmtKr(l.vinst)}, gränsen är ${fmtKr(g.grans)}</div>`;
    }).join("");
    return grid + left + kept;
  }

  _daySchedule(rows, title, idleTxt) {
    if (!rows.length) return "";
    const kwh = (v) => v.toLocaleString("sv-SE", { maximumFractionDigits: 1 });
    const sp = kindSpans(rows).filter((s) => s.kind !== "idle");
    const d = new Date(rows[0].start);
    const head = title || `Schema ${d.toLocaleDateString("sv-SE", { weekday: "long", day: "numeric", month: "long" })}`;
    if (!sp.length) return `<div class="charging"><div class="sub">${head}</div><div class="none">${idleTxt || "Batteriet står still hela dagen"}</div></div>`;
    const list = sp.map((s) => `<div class="crow day">
        <span class="when">${hh(s.from)}–${hh(s.to)}</span>
        <span class="amt"><i class="dot ${KIND_CLS[s.kind]}"></i>${KIND_TXT[s.kind]}</span>
        <span class="price">${kwh(s.kwh)} kWh${s.kind === "grid" ? ` · ca ${fmtKr(s.cost)}` : ""}${s.kind === "house" && s.sold > 0.05 ? ` · ${kwh(s.sold)} kWh sålt` : ""}${s.kind === "sell" && s.house > 0.05 ? ` · ${kwh(s.house)} kWh till huset` : ""}</span>
        <span class="after" title="Energi i batteriet när blocket slutar">kvar ${kwh(s.soc)} kWh</span>
      </div>`).join("");
    // Counted per kWh and not per block: an hour can both cover the house and sell a little
    const sum = (key) => rows.reduce((a, r) => a + (r[key] || 0), 0);
    const parts = [];
    if (sum("grid_charge") > 0.05) parts.push(`${kwh(sum("grid_charge"))} kWh från nätet`);
    if (sum("solar_charge") > 0.05) parts.push(`${kwh(sum("solar_charge"))} kWh sol`);
    if (sum("to_load") > 0.05) parts.push(`${kwh(sum("to_load"))} kWh till huset`);
    if (sum("to_grid") > 0.05) parts.push(`${kwh(sum("to_grid"))} kWh sålt`);
    return `<div class="charging">
      <div class="sub">${head}</div>
      ${list}
      <div class="ctot">${parts.join(" · ")}</div>
    </div>`;
  }

  _ring(soc) {
    const r = 26, circ = 2 * Math.PI * r;
    const p = soc === null ? 0 : Math.max(0, Math.min(100, soc));
    return `<svg class="ring" viewBox="0 0 64 64" aria-label="Laddnivå ${p} %">
      <circle cx="32" cy="32" r="${r}" fill="none" stroke="${C.grid}" stroke-width="6"/>
      <circle cx="32" cy="32" r="${r}" fill="none" stroke="${C.cyan}" stroke-width="6" stroke-linecap="round"
        stroke-dasharray="${(circ * p) / 100} ${circ}" transform="rotate(-90 32 32)"/>
      <text x="32" y="37" text-anchor="middle" font-size="15" font-weight="600" fill="currentColor">${soc === null ? "–" : Math.round(p) + "%"}</text>
    </svg>`;
  }

  _chart(plan, now) {
    if (!plan.length) return `<div class="empty">Ingen plan ännu</div>`;
    const W = 600, H = 226, L = 40, R = 40, T = 28, B = 26;
    const n = plan.length, bw = (W - L - R) / n;
    const maxP = Math.max(...plan.map((r) => r.price), 1);
    const sunHouse = (r) => (r.pv !== undefined && r.pv !== null && r.cons !== undefined ? Math.min(r.pv, r.cons) : 0);
    const maxE = Math.max(...plan.map((r) => Math.max(r.grid_charge + r.solar_charge, sunHouse(r) + (r.to_load || 0) + (r.to_grid || 0))), 1);
    const socMax = Math.max(...plan.map((r) => r.soc_end), 1);
    const midY = T + (H - T - B) * 0.62; // price above, energy bars around baseline
    const py = (v) => midY - (v / maxP) * (midY - T);
    const eh = (v) => (v / maxE) * (H - B - midY - 4);
    const sy = (v) => T + (1 - v / (socMax * 1.05)) * (H - T - B);
    let bars = "", energy = "", labels = "", line = "", hits = "";
    this._rows = plan;
    plan.forEach((r, i) => {
      const x = L + i * bw;
      const t = new Date(r.start);
      bars += `<rect x="${x + bw * 0.12}" y="${py(r.price)}" width="${bw * 0.76}" height="${midY - py(r.price)}" rx="2" fill="${C.price}"/>`;
      const house = r.to_load || 0, sold = r.to_grid || 0, sun = sunHouse(r);
      // Energy bars hang below the baseline, stacked: the sun's share of the house (pale yellow),
      // then what the battery takes in (solar yellow, grid cyan) or gives out (house amber, sold green)
      let y = midY + 2;
      const seg = (v, fill) => {
        if (v <= 0.05) return;
        energy += `<rect x="${x + bw * 0.2}" y="${y}" width="${bw * 0.6}" height="${eh(v)}" rx="2" fill="${fill}"/>`;
        y += eh(v);
      };
      seg(sun, C.sunHouse);
      seg(r.solar_charge, C.sun);
      seg(r.grid_charge, C.cyan);
      seg(house, C.amber);
      seg(sold, C.sell);
      hits += `<rect class="hit" data-hour="${i}" x="${x}" y="${T - 6}" width="${bw}" height="${H - B - T + 6}"/>`;
      if (i % 3 === 0) labels += `<text x="${x + bw / 2}" y="${H - 8}" text-anchor="middle" class="ax">${hh(t)}</text>`;
      if (i > 0 && t.getHours() === 0) {
        labels += `<line x1="${x}" x2="${x}" y1="${T - 6}" y2="${H - B}" stroke="${C.grid}" stroke-dasharray="2 3"/>
          <text x="${x + 4}" y="${T - 8}" class="ax">${dayLabel(t, now || new Date())}</text>`;
      }
      line += `${i ? "L" : "M"}${x + bw / 2} ${sy(r.soc_end)}`;
    });
    const pTicks = [0, maxP / 2, maxP].map((v) => `<text x="${L - 6}" y="${py(v) + 4}" text-anchor="end" class="ax">${v.toLocaleString("sv-SE", { minimumFractionDigits: 1, maximumFractionDigits: 1 })}</text>`).join("");
    let nowMark = "";
    if (now) {
      const t0 = new Date(plan[0].start).getTime();
      const f = (now.getTime() - t0) / 3600e3;
      if (f >= 0 && f <= n) {
        const x = L + f * bw;
        nowMark = `<line x1="${x}" x2="${x}" y1="${T - 4}" y2="${H - B}" stroke="${C.now}" stroke-width="1.5"/>
          <rect x="${x - 14}" y="${T - 20}" width="28" height="15" rx="7" fill="${C.now}"/>
          <text x="${x}" y="${T - 9}" text-anchor="middle" class="nowtxt">Nu</text>`;
      }
    }
    const sTicks = [0, socMax].map((v) => `<text x="${W - R + 6}" y="${sy(v) + 4}" class="ax">${Math.round(v)}</text>`).join("");
    this._geo = { W, L, bw, n };
    return `<div class="chartwrap">
      <svg class="chart" viewBox="0 0 ${W} ${H}" role="img" aria-label="Elpris och planerad laddning per timme. Peka på en timme för detaljer.">
      <line x1="${L}" x2="${W - R}" y1="${midY}" y2="${midY}" stroke="${C.grid}"/>
      <rect class="hl" x="0" y="${T - 6}" width="${bw}" height="${H - B - T + 6}" rx="3" visibility="hidden"/>
      ${bars}${energy}
      <path d="${line}" fill="none" stroke="#ffffff" stroke-opacity="0.85" stroke-width="2"/>
      ${pTicks}${sTicks}${labels}${nowMark}
      <text x="2" y="12" class="ax">kr/kWh</text>
      <text x="${W - 2}" y="12" text-anchor="end" class="ax">kWh</text>
      ${hits}
      </svg>
      <div class="tip" hidden></div>
    </div>`;
  }

  /** Details for one hour of the chart, shown on hover (mouse) or tap (touch). */
  _tipHtml(r) {
    const t = new Date(r.start);
    const k = (v) => `${Number(v).toLocaleString("sv-SE", { maximumFractionDigits: 2 })} kWh`;
    const kr = (v) => `${Number(v).toLocaleString("sv-SE", { minimumFractionDigits: 2, maximumFractionDigits: 2 })} kr/kWh`;
    const row = (label, val, cls) => `<div class="tr"><span>${cls ? `<i class="sw ${cls}"></i>` : ""}${label}</span><b>${val}</b></div>`;
    const out = [];
    out.push(`<div class="th">${t.toLocaleDateString("sv-SE", { weekday: "short", day: "numeric", month: "short" })} ${hh(t)}–${hh(new Date(t.getTime() + 3600e3))}${r.sell_now ? " · Sälj nu" : ""}</div>`);
    out.push(row("Köppris", kr(r.price), "price"));
    if (r.sell !== undefined && r.sell !== null) out.push(row("Säljpris", kr(r.sell)));
    if (r.cons !== undefined) out.push(row("Förbrukning", k(r.cons)));
    if (r.pv !== undefined && r.pv !== null) {
      out.push(row("Sol", k(r.pv)));
      if (r.cons !== undefined && Math.min(r.pv, r.cons) > 0.05) out.push(row("Sol till huset", k(Math.min(r.pv, r.cons)), "sunh"));
    }
    if (r.grid_charge > 0.05) out.push(row("Laddar från nätet", k(r.grid_charge), "ch"));
    if (r.solar_charge > 0.05) out.push(row("Laddar från sol", k(r.solar_charge), "sun"));
    if ((r.to_load || 0) > 0.05) out.push(row("Till huset", k(r.to_load), "dis"));
    if ((r.to_grid || 0) > 0.05) out.push(row("Såld till nätet", k(r.to_grid) + (r.sell ? ` · ${fmtKr(r.to_grid * r.sell)}` : ""), "sell"));
    if (r.grid_charge + r.solar_charge <= 0.05 && (r.to_load || 0) + (r.to_grid || 0) <= 0.05) out.push(row("Batteriet", "står still"));
    out.push(row("I batteriet efteråt", k(r.soc_end), "soc"));
    if (r.saving !== undefined) out.push(row("Sparat", `${Number(r.saving).toLocaleString("sv-SE", { minimumFractionDigits: 2, maximumFractionDigits: 2 })} kr`));
    return out.join("");
  }

  // What the estimated saving is made of (attribute "berakning"), today or tomorrow
  _savingBox(b, todayFc, tomFc) {
    const which = this._saving;
    if (!which || !b) return "";
    const p = b[which];
    const kr = (v) => (v || 0).toLocaleString("sv-SE", { minimumFractionDigits: 2, maximumFractionDigits: 2 }) + " kr";
    const signed = (v) => (v > 0.004 ? "+" : v < -0.004 ? "−" : "") + kr(Math.abs(v || 0));
    const kwh = (v) => (v || 0).toLocaleString("sv-SE", { maximumFractionDigits: 1 }) + " kWh";
    const head = which === "idag" ? "Beräknad besparing idag" : "Beräknad besparing imorgon";
    if (!p) {
      return `<div class="savebox"><div class="sbh"><b>${head}</b><span class="x" data-close-saving role="button" aria-label="Stäng">✕</span></div>
        <div class="sbn">Ingen uppdelning än. Den räknas vid nästa planering.</div></div>`;
    }
    const row = (label, note, value, cls = "") =>
      `<div class="sbr ${cls}"><span>${label}${note ? `<small>${note}</small>` : ""}</span><b>${value}</b></div>`;
    const items = (p) => {
      const rows = [];
      if (p.till_huset_kwh > 0.01) rows.push(row("Batteriet till huset", `${kwh(p.till_huset_kwh)} som annars köpts`, signed(p.till_huset_kr)));
      if (p.salt_kwh > 0.01) rows.push(row("Sålt till nätet", kwh(p.salt_kwh), signed(p.salt_kr)));
      if (p.natladdning_kwh > 0.01) rows.push(row("Laddning från nätet", kwh(p.natladdning_kwh), signed(-p.natladdning_kr)));
      if (p.sol_kwh > 0.01) rows.push(row("Sol till batteriet", `${kwh(p.sol_kwh)} som annars sålts`, signed(-p.sol_kr)));
      if (p.slitage_kr > 0.004) rows.push(row("Slitage", `${(b.slitage_kr_kwh || 0).toLocaleString("sv-SE")} kr per urladdad kWh`, signed(-p.slitage_kr)));
      const sunH = Math.round(p.vaken_sol_h || 0);
      if (p.egenforbrukning_kr > 0.004) rows.push(row("Batteriets egen förbrukning", `vaket ${Math.round(p.vaken_h || 0)} h${sunH ? " utan sol" : ""} à ${b.egenforbrukning_w} W${sunH ? `, ${sunH} h med sol räknas inte` : ""}`, signed(-p.egenforbrukning_kr)));
      if (Math.abs(p.lager_kr || 0) > 0.004) rows.push(row(
        (p.lager_kr || 0) > 0 ? "El som sparas i batteriet" : "Laddkostnad för elen som används",
        (p.lager_kr || 0) > 0 ? "räknas till vad den kostade att ladda" : "betald när batteriet laddades", signed(p.lager_kr)));
      return rows;
    };
    const rows = items(p);
    if (!rows.length) rows.push(`<div class="sbn">Planen använder inte batteriet ${which === "idag" ? "resten av dagen" : "imorgon"}.</div>`);
    const loss = p.forlust_kwh > 0.01
      ? `<div class="sbn">Förluster i laddning och urladdning: ${kwh(p.forlust_kwh)} (verkningsgrad ${b.verkningsgrad_pct} % tur och retur). De finns redan med ovan.</div>` : "";
    const sum = which === "idag"
      ? row("Resten av dagen", "", signed(p.besparing_kr), "sum") + row("Bokfört hittills idag", "", signed(p.bokfort_kr)) + row("Beräknat idag", "", signed(todayFc), "sum total")
      : row("Beräknat imorgon", "", signed(tomFc), "sum total");
    // A day the battery is kept ("Minsta vinst"): what using it would have given
    const alt = which === "imorgon" ? b.imorgon_om_anvant : null;
    const altHtml = alt ? `<div class="sbsub">Om batteriet hade använts imorgon</div>${items(alt).join("")}`
      + row("Hade gett", "bokfört som en vanlig dag", signed(alt.besparing_kr), "sum")
      + (alt.vinst_mot_att_spara !== null && alt.vinst_mot_att_spara !== undefined
        ? row("Vinst mot att spara elen", `gränsen (Minsta vinst) är ${kr(alt.grans)}, så batteriet sparas`, signed(alt.vinst_mot_att_spara)) : "")
      + `<div class="sbn">Att spara elen räknas mot vad den väntas vara värd senare (Spara billig el), därför kan vinsten vara mindre än "Hade gett".</div>`
      : "";
    return `<div class="savebox"><div class="sbh"><b>${head}</b><span class="x" data-close-saving role="button" aria-label="Stäng">✕</span></div>
      ${rows.join("")}${sum}${loss}${altHtml}${this._chargeAlt(b.om_natladdat, { row, items, kr, signed })}</div>`;
  }

  // The plan does not charge from the grid: what the best charge would have given, and why it is left out
  _chargeAlt(c, { row, items, kr, signed }) {
    if (!c) return "";
    const day = (iso) => new Date(iso).toLocaleDateString("sv-SE", { weekday: "short" });
    const span = (a, z) => `${day(a)} ${hh(new Date(a))}–${hh(new Date(z))}`;
    const list = (l) => (l || []).map((s) => span(s.start, s.end)).join(", ");
    const at = (iso) => span(iso, new Date(new Date(iso).getTime() + 3600e3));
    const pris = c.pris ? `<div class="sbn">Störst prisskillnad: el köpt ${at(c.pris.kop)} för ${kr(c.pris.kop_kr)}/kWh kostar ${kr(c.pris.kostar_kr)}/kWh efter förluster och slitage. Den hade ersatt el för ${kr(c.pris.anvand_kr)}/kWh ${at(c.pris.anvand)}.</div>` : "";
    const head = `<div class="sbsub">Om batteriet hade laddats från nätet</div>`;
    if (c.vinst === undefined) return `${head}${pris}<div class="sbn">Prisskillnaden räcker inte till en laddning som lönar sig.</div>`;
    // The plan counts in steps of 0.25 kWh, so its gain can be a few öre off the rows: then the rows' own sum is shown
    const rowsGain = c.besparing_kr - (c.utan_kr || 0);
    const near = Math.abs(rowsGain - c.vinst) <= 0.5;
    const gain = near ? rowsGain : c.vinst;
    const why = gain <= 0 ? "laddningen hade kostat mer än den gav"
      : c.grans && c.vinst < c.grans ? `gränsen (Minsta vinst) är ${kr(c.grans)}, så batteriet laddas inte`
      : c.vacka ? `för lite för att väcka batteriet (gränsen är ${kr(c.vacka)} per gång)` : "för lite för att ladda";
    const without = Math.abs(c.utan_kr || 0) > 0.004;
    const gave = !near || without ? row("Hade gett", "alla timmar med kända priser", signed(c.besparing_kr), "sum") : "";
    const utan = without ? row("Planen utan nätladdning", "samma timmar", signed(c.utan_kr)) : "";
    const differs = near ? ""
      : `<div class="sbn">Vinsten räknar el som är kvar i batteriet till vad den väntas vara värd senare, därför skiljer den sig från raderna ovan.</div>`;
    return `${head}<div class="sbn">Den bästa laddningen med kända priser: laddar ${list(c.laddar)}, används ${list(c.anvands) || "senare"}.</div>
      ${items(c).join("")}${gave}${utan}
      ${row("Vinst av att ladda", why, signed(gain), gave ? "total" : "sum total")}${differs}${pris}`;
  }

  _showTip(i) {
    const wrap = this.shadowRoot.querySelector(".chartwrap");
    const rows = this._rows || [];
    if (!wrap || i === null || i === undefined || !rows[i]) {
      this._tipI = null;
      if (wrap) {
        wrap.querySelector(".tip").hidden = true;
        wrap.querySelector(".hl").setAttribute("visibility", "hidden");
      }
      return;
    }
    this._tipI = i;
    const { W, L, bw } = this._geo;
    const hl = wrap.querySelector(".hl");
    hl.setAttribute("x", L + i * bw);
    hl.setAttribute("visibility", "visible");
    const tip = wrap.querySelector(".tip");
    tip.innerHTML = this._tipHtml(rows[i]);
    tip.hidden = false;
    // Place the box beside the hour, on the side with more room
    const frac = (L + (i + 0.5) * bw) / W;
    tip.style.left = frac < 0.5 ? `calc(${frac * 100}% + 12px)` : "";
    tip.style.right = frac < 0.5 ? "" : `calc(${(1 - frac) * 100}% + 12px)`;
  }

  _css() {
    return `
      ha-card { display:block; padding: 16px; color: ${C.text}; }
      .link { cursor:pointer; }
      .fc.link { text-decoration: underline dotted; text-underline-offset: 2px; }
      .next.link .chev { --mdc-icon-size: 16px; opacity:.6; margin-left:4px; }
      .savebox { margin: 4px 0 12px; padding: 10px 12px; border-radius: 10px; background: var(--secondary-background-color, rgba(127,127,127,.12)); font-size: 13px; }
      .savebox .sbh { display:flex; justify-content:space-between; align-items:center; margin-bottom:6px; }
      .savebox .x { cursor:pointer; opacity:.7; padding: 0 4px; }
      .savebox .sbr { display:flex; justify-content:space-between; gap:12px; padding:3px 0; }
      .savebox .sbr small { display:block; opacity:.65; font-size:11px; }
      .savebox .sbr b { white-space:nowrap; font-weight:500; }
      .savebox .sbr.sum { border-top: 1px solid rgba(127,127,127,.3); margin-top:4px; padding-top:6px; }
      .savebox .sbr.total b { font-weight:700; }
      .savebox .sbn { opacity:.7; font-size:12px; padding-top:6px; }
      .savebox .sbsub { margin-top:10px; padding-top:8px; border-top: 1px dashed rgba(127,127,127,.4); font-weight:600; }
      .head { display:flex; justify-content:space-between; align-items:center; gap:8px; margin-bottom:12px; }
      .title { flex:1; min-width:0; font-size:1.15em; font-weight:600; display:flex; flex-wrap:wrap; align-items:center; gap:4px 8px; }
      .badge { white-space:nowrap; font-size:0.65em; font-weight:500; padding:2px 8px; border-radius:10px; border:1px solid ${C.muted}; color:${C.muted}; }
      .chip { flex:none; white-space:nowrap; display:flex; align-items:center; gap:6px; padding:4px 12px; border-radius:16px; font-size:0.9em; background:rgba(127,127,127,0.15); }
      .chip.charge { color:${C.cyan}; background:rgba(34,195,230,0.15); }
      .chip.discharge { color:${C.amber}; background:rgba(245,165,36,0.15); }
      .chip ha-icon { --mdc-icon-size:18px; }
      .stats { display:grid; grid-template-columns:64px 1fr 1fr 1fr; gap:12px; align-items:center; margin-bottom:8px; }
      .ring { width:64px; height:64px; color:${C.text}; }
      .kv .k { font-size:0.75em; color:${C.muted}; }
      .kv .v { font-size:1.15em; font-weight:600; }
      .kv .v.accent { color:${C.amber}; }
      .kv .fc { font-size:0.75em; color:${C.muted}; font-variant-numeric:tabular-nums; }
      .schip { display:inline-flex; align-items:center; gap:4px; margin-top:4px; padding:1px 8px 1px 6px; border-radius:999px;
        font-size:0.72em; cursor:pointer; background:rgba(127,127,127,0.14); color:${C.muted}; }
      .schip ha-icon { --mdc-icon-size:14px; }
      .schip.awake { background:rgba(245,165,36,0.14); color:${C.amber}; }
      .schip.off { background:rgba(123,216,143,0.14); color:${C.sell}; }
      .schip.active { background:rgba(34,195,230,0.14); color:${C.cyan}; }
      .schip.sun { background:rgba(255,198,26,0.14); color:${C.sun}; }
      .chart { width:100%; height:auto; display:block; margin-top:4px; }
      .chartwrap { position:relative; }
      .chart .hit { fill:transparent; cursor:pointer; }
      .chart .hl { fill:rgba(127,127,127,0.14); }
      .tip { position:absolute; top:4px; z-index:2; min-width:180px; max-width:70%; padding:8px 10px; border-radius:10px;
        background:var(--ha-card-background, var(--card-background-color, #1c1f26)); color:${C.text};
        border:1px solid rgba(127,127,127,0.3); box-shadow:0 4px 14px rgba(0,0,0,0.35); font-size:0.8em; pointer-events:auto; }
      .tip .th { font-weight:600; margin-bottom:4px; }
      .tip .tr { display:flex; justify-content:space-between; gap:12px; line-height:1.55; font-variant-numeric:tabular-nums; }
      .tip .tr span { color:${C.muted}; }
      .chart .ax { font-size:11px; fill:${C.muted}; }
      .legend { display:flex; flex-wrap:wrap; gap:14px; font-size:0.75em; color:${C.muted}; margin:4px 0 10px; }
      .sw { display:inline-block; width:10px; height:10px; border-radius:2px; margin-right:5px; vertical-align:-1px; }
      .sw.price { background:${C.price}; } .sw.ch { background:${C.cyan}; } .sw.dis { background:${C.amber}; } .sw.sell { background:${C.sell}; } .sw.sun { background:${C.sun}; } .sw.sunh { background:${C.sunHouse}; }
      .sw.soc { background:#fff; height:2px; vertical-align:3px; }
      .sw.now { background:${C.now}; width:2px; }
      .chart .nowtxt { font-size:10px; font-weight:600; fill:#fff; }
      .tabs { display:flex; gap:6px; margin:6px 0 2px; }
      .tabs button { font:inherit; font-size:0.8em; padding:4px 12px; border-radius:14px; border:1px solid ${C.grid}; background:transparent; color:${C.muted}; cursor:pointer; }
      .tabs button.on { background:rgba(34,195,230,0.15); border-color:transparent; color:${C.cyan}; }
      .crow.day { grid-template-columns:70px 1fr auto auto; }
      .daynav { display:flex; align-items:center; gap:8px; margin:8px 0 2px; font-size:0.9em; }
      .daynav span:first-of-type { flex:1; }
      .daynav .sav { color:${C.muted}; } .daynav .sav b { color:${C.amber}; }
      .daynav button { background:transparent; border:1px solid ${C.grid}; border-radius:50%; width:30px; height:30px; display:flex; align-items:center; justify-content:center; color:${C.text}; cursor:pointer; padding:0; font-size:1.3em; line-height:1; }
      .daynav button[disabled] { opacity:0.3; cursor:default; }
      .dot { display:inline-block; width:9px; height:9px; border-radius:50%; margin-right:2px; }
      .dot.ch { background:${C.cyan}; } .dot.sun { background:#ffd54a; } .dot.dis { background:${C.amber}; } .dot.sell { background:${C.sell}; }
      .badge.on { color:${C.cyan}; border-color:${C.cyan}; }
      .inv { display:flex; align-items:center; gap:8px; margin-top:6px; padding:8px 12px; border-radius:10px; background:rgba(127,127,127,0.06); font-size:0.9em; color:${C.muted}; }
      .inv b { color:${C.text}; font-weight:600; }
      .inv.on { background:rgba(34,195,230,0.10); color:${C.text}; }
      .inv .why { font-size:0.85em; color:${C.muted}; }
      .inv.err { background:rgba(255,95,109,0.14); color:${C.now}; }
      .inv.warn { background:rgba(245,165,36,0.12); color:${C.amber}; }
      .inv ha-icon { --mdc-icon-size:18px; flex:none; }
      .next { display:flex; align-items:center; gap:8px; padding:10px 12px; border-radius:10px; background:rgba(127,127,127,0.1); font-size:0.95em; }
      .next ha-icon { --mdc-icon-size:18px; color:${C.cyan}; }
      .ctrls { display:flex; flex-wrap:wrap; gap:8px; margin-top:8px; }
      .ctrl { display:inline-flex; align-items:center; gap:6px; padding:6px 12px; font:inherit; font-size:0.85em; color:${C.text};
        background:rgba(127,127,127,0.1); border:1px solid transparent; border-radius:999px; cursor:pointer; }
      .ctrl ha-icon { --mdc-icon-size:18px; color:${C.muted}; }
      .ctrl.on { border-color:${C.cyan}; }
      .ctrl.on ha-icon { color:${C.cyan}; }
      .ctrl.sell { border-color:${C.sell}; }
      .ctrl.sell ha-icon { color:${C.sell}; }
      .ctrl.confirm { color:#000; background:${C.sell}; font-weight:600; }
      .ctrl.confirm ha-icon { color:#000; }
      .more { display:flex; align-items:center; justify-content:center; gap:4px; width:100%; margin-top:8px; padding:6px; font:inherit; font-size:0.85em; color:${C.muted}; background:transparent; border:0; border-radius:8px; cursor:pointer; }
      .more:hover { background:rgba(127,127,127,0.1); color:${C.text}; }
      .more ha-icon { --mdc-icon-size:18px; }
      .charging { margin-top:10px; }
      .charging .sub { font-size:0.8em; color:${C.muted}; margin-bottom:4px; }
      .charging .none { font-size:0.9em; color:${C.muted}; }
      .crow { display:grid; grid-template-columns:minmax(110px,auto) 1fr auto auto; gap:10px; align-items:center; padding:6px 0; border-top:1px solid ${C.grid}; font-size:0.9em; font-variant-numeric:tabular-nums; }
      .sub + .crow { border-top:0; }
      .crow .when { font-weight:600; }
      .crow .day { color:${C.muted}; font-weight:400; margin-right:6px; }
      .crow .amt { display:flex; flex-wrap:wrap; align-items:center; gap:6px; }
      .crow .amt b { color:${C.cyan}; font-weight:600; }
      .src { font-size:0.8em; padding:1px 7px; border-radius:9px; background:rgba(127,127,127,0.15); color:${C.muted}; }
      .src.sun { background:rgba(245,165,36,0.15); color:${C.amber}; }
      .crow .price, .crow .after { color:${C.muted}; font-size:0.9em; text-align:right; }
      .crow .cost { font-weight:600; text-align:right; }
      .ctot { font-size:0.8em; color:${C.muted}; margin-top:4px; }
      .loads { display:flex; flex-direction:column; gap:6px; margin-top:8px; font-size:0.9em; }
      .loads div { display:flex; align-items:center; gap:8px; }
      .loads span { color:${C.muted}; min-width:90px; }
      .loads ha-icon { --mdc-icon-size:18px; color:${C.muted}; }
      .fire { display:flex; align-items:center; gap:8px; padding:8px 12px; margin-top:8px; border-radius:10px; background:rgba(245,120,36,0.14); color:#ff9a4d; font-size:0.9em; }
      .fire ha-icon { --mdc-icon-size:18px; }
      .foot { display:flex; justify-content:space-between; flex-wrap:wrap; gap:8px; margin-top:10px; font-size:0.8em; color:${C.muted}; }
      .foot b { color:${C.text}; font-weight:600; }
      .empty { padding:24px; text-align:center; color:${C.muted}; }
      @media (max-width: 420px) { .stats { grid-template-columns:56px 1fr 1fr; } .stats .kv:last-child { display:none; } .crow { grid-template-columns:1fr auto; } .crow .price { display:none; } }
      .cost-rows .crow { grid-template-columns:auto 1fr auto; }
      .cost-rows .ctot { margin-top:0; }
      .cost-rows .ctot.sum { margin-top:8px; }
      .cost-rows .ctot + .crow { margin-top:6px; }
      .last { margin-bottom:14px; }
    `;
  }
}

if (!customElements.get("battery-planner-card")) {
  customElements.define("battery-planner-card", BatteryPlannerCard);
  window.customCards = window.customCards || [];
  window.customCards.push({
    type: "battery-planner-card",
    name: "Batteriplanerare",
    description: "Visar batteriplanen, laddnivå och besparing",
    preview: true,
  });
  console.info(`%c BATTERY-PLANNER-CARD %c ${CARD_VERSION} `, "background:#f5a524;color:#000", "background:#22c3e6;color:#000");
}


/* ---------- Insikter: scenarier, besparing per dag, prognos mot utfall ---------- */
const PERIODS = { idag: "Idag", manad: "Månaden", totalt: "Totalt" };

class BatteryPlannerInsightsCard extends HTMLElement {
  setConfig(config) {
    this._config = { entity: "sensor.batteriplanerare_plan", title: "Batteriets nytta", days: 14, show_health: false, show_fuse: false, ...config };
    this._period = this._config.period || "manad";
    if (!this.shadowRoot) this.attachShadow({ mode: "open" });
  }

  set hass(hass) {
    const st = hass.states[this._config.entity];
    const stamp = st ? st.last_updated : null;
    this._hass = hass;
    if (stamp !== this._stamp) {
      this._stamp = stamp;
      this._render();
    }
  }

  getCardSize() {
    return 7;
  }

  static getStubConfig() {
    return { entity: "sensor.batteriplanerare_plan" };
  }

  _render() {
    const c = this._config;
    const st = this._hass && this._hass.states[c.entity];
    if (!st) {
      this.shadowRoot.innerHTML = `<ha-card><div style="padding:16px">Hittar inte ${c.entity}</div></ha-card>`;
      return;
    }
    const scen = (st.attributes.scenarier || {})[this._period] || {};
    const all = st.attributes.dagar || {};
    const keys = Object.keys(all).sort().slice(-c.days);
    const days = keys.map((k) => ({ day: k, ...all[k] })).filter((d) => d.solar !== undefined);
    const sol = st.attributes.sol || {};
    const hl = st.attributes.halsa || {};
    const fg = st.attributes.sakring || {};

    this.shadowRoot.innerHTML = `
      <style>${this._css()}</style>
      <ha-card>
        <div class="head">
          <div class="title">${c.title}</div>
          <div class="tabs">${Object.entries(PERIODS).map(([k, v]) => `<button data-p="${k}" class="${k === this._period ? "on" : ""}">${v}</button>`).join("")}</div>
        </div>
        ${this._scenarios(scen)}
        <div class="sub">Besparing per dag (kr)</div>
        ${days.length ? this._savingChart(days) : '<div class="empty">Fylls på när första dygnet är bokfört.</div>'}
        <div class="sub">Förbrukning: prognos mot utfall (kWh)</div>
        ${this._pairChart(days, "load_fc", "load_act", "kWh")}
        ${days.some((d) => d.pv_act !== undefined) ? `<div class="sub">Sol: prognos mot utfall (kWh)</div>${this._pairChart(days, "pv_fc", "pv_act", "kWh")}` : ""}
        <div class="legend"><span><i class="o"></i>Prognos vid midnatt</span><span><i class="f"></i>Utfall</span></div>
        ${c.show_health ? this._health(sol, hl) : ""}
        ${c.show_fuse ? this._fuse(fg) : ""}
      </ha-card>`;
    this.shadowRoot.querySelectorAll(".tabs button").forEach((b) =>
      b.addEventListener("click", () => {
        this._period = b.dataset.p;
        this._render();
      })
    );
  }

  _scenarios(s) {
    if (s.sol === undefined) return '<div class="empty">Inga bokförda timmar för perioden än.</div>';
    const rows = [
      { k: "Bara nät", v: s.bara_nat, cls: "grid" },
      { k: "Med sol", v: s.sol, cls: "sun" },
      { k: "Sol + batteri", v: s.sol_batteri, cls: "bat" },
    ].filter((r) => r.v !== null && r.v !== undefined);
    const max = Math.max(1, ...rows.map((r) => Math.abs(r.v)));
    const bars = rows
      .map((r) => `<div class="row"><span class="k">${r.k}</span><div class="track"><div class="bar ${r.cls}" style="width:${Math.max(1.5, (100 * Math.abs(r.v)) / max)}%"></div></div><span class="v">${fmtKr(r.v)}</span></div>`)
      .join("");
    if (s.batteri_kr !== undefined) return `<div class="scen">${bars}</div>${this._realNote(s)}`;
    const parts = [];
    if (s.bara_nat !== null && s.bara_nat !== undefined) parts.push(`Solen sparar <b>${fmtKr(s.bara_nat - s.sol)}</b>`);
    parts.push(`batteriet ${parts.length ? "ytterligare " : "sparar "}<b>${fmtKr(s.sol - s.sol_batteri)}</b>`);
    const txt = parts.join(", ");
    return `<div class="scen">${bars}</div><div class="note">${txt.charAt(0).toUpperCase() + txt.slice(1)} på ${s.dagar} ${s.dagar === 1 ? "dag" : "dagar"}. Elkostnad efter såld el.</div>`;
  }

  /** With a real battery: what it saved, and the time in shadow mode before it by itself. */
  _realNote(s) {
    const dm = (iso) => `${Number(iso.slice(8))}/${Number(iso.slice(5, 7))}`;
    const n = (d) => `${d} ${d === 1 ? "dag" : "dagar"}`;
    const mixed = s.skugga_dagar > 0;
    const sun = s.bara_nat !== null && s.bara_nat !== undefined
      ? `Solen sparar <b>${fmtKr(s.bara_nat - s.sol)}</b>${mixed ? ` på ${n(s.dagar)}` : ""}` : "";
    const saved = `<b>${fmtKr(s.batteri_kr)}</b>`;
    const bat = mixed ? `atteriet sparar ${saved} sedan ${dm(s.batteri_fran)} (${n(s.batteri_dagar)})`
      : `atteriet ${sun ? "ytterligare" : "sparar"} ${saved} på ${n(s.batteri_dagar)}`;
    const txt = !sun ? `B${bat}` : mixed ? `${sun}. B${bat}` : `${sun}, b${bat}`;
    return `<div class="note">${txt}. Elkostnad efter såld el.</div>${mixed
      ? `<div class="note shadow">Skuggläget före ${dm(s.batteri_fran)}: <b>${fmtKr(s.skugga_kr)}</b> på ${n(s.skugga_dagar)}, beräknat med ett virtuellt batteri och inte medräknat ovan.</div>` : ""}`;
  }

  _axis(days, W, x0, bw, y) {
    const step = Math.max(1, Math.ceil(days.length / 7));
    return days.map((d, i) => (i % step === 0 || i === days.length - 1 ? `<text class="ax" x="${x0 + i * bw + bw / 2}" y="${y}" text-anchor="middle">${Number(d.day.slice(8))}/${Number(d.day.slice(5, 7))}</text>` : "")).join("");
  }

  _savingChart(days) {
    const W = 600, H = 120, x0 = 34, top = 8, bot = 22;
    // The real battery's days are filled, the virtual battery's days before it are outlined
    const real = days.some((d) => d.real_net !== undefined);
    const shadow = (d) => real && d.real_net === undefined;
    const vals = days.map((d) => (d.real_net !== undefined ? d.real_net : (d.solar || 0) - (d.batt || 0)));
    const hi = Math.max(1, ...vals), lo = Math.min(0, ...vals);
    const bw = (W - x0 - 4) / days.length;
    const y = (v) => top + ((hi - v) / (hi - lo)) * (H - top - bot);
    const bars = vals.map((v, i) => `<rect x="${x0 + i * bw + bw * 0.15}" width="${bw * 0.7}" y="${Math.min(y(v), y(0))}" height="${Math.max(1, Math.abs(y(v) - y(0)))}" rx="2" ${shadow(days[i]) ? `fill="none" stroke-width="1.2" stroke` : "fill"}="${v >= 0 ? C.cyan : C.amber}"><title>${days[i].day}: ${v.toFixed(1)} kr${shadow(days[i]) ? " (skuggläge, beräknat)" : ""}</title></rect>`).join("");
    return `<svg class="chart" viewBox="0 0 ${W} ${H}" preserveAspectRatio="none">
      <line x1="${x0}" x2="${W}" y1="${y(0)}" y2="${y(0)}" stroke="${C.grid}"/>
      <text class="ax" x="${x0 - 6}" y="${y(hi) + 4}" text-anchor="end">${Math.round(hi)}</text>
      <text class="ax" x="${x0 - 6}" y="${y(0) + 4}" text-anchor="end">0</text>
      ${bars}${this._axis(days, W, x0, bw, H - 6)}</svg>${days.some(shadow)
        ? '<div class="legend"><span><i class="o cy"></i>Skuggläge, beräknat</span><span><i class="f cy"></i>Riktiga batteriet</span></div>' : ""}`;
  }

  _pairChart(days, fk, ak, unit) {
    const ok = days.filter((d) => d[ak] !== undefined);
    if (!ok.length) return '<div class="empty">Fylls på när första dygnet är bokfört.</div>';
    const W = 600, H = 110, x0 = 34, top = 8, bot = 22;
    const hi = Math.max(1, ...ok.map((d) => Math.max(d[fk] || 0, d[ak] || 0)));
    const bw = (W - x0 - 4) / ok.length;
    const y = (v) => top + ((hi - v) / hi) * (H - top - bot);
    const bars = ok.map((d, i) => {
      const x = x0 + i * bw;
      const f = d[fk] === undefined ? "" : `<rect x="${x + bw * 0.12}" width="${bw * 0.36}" y="${y(d[fk])}" height="${Math.max(1, y(0) - y(d[fk]))}" rx="2" fill="none" stroke="${C.muted}" stroke-width="1.2"><title>${d.day}: prognos ${d[fk]} ${unit}</title></rect>`;
      return `${f}<rect x="${x + bw * 0.52}" width="${bw * 0.36}" y="${y(d[ak])}" height="${Math.max(1, y(0) - y(d[ak]))}" rx="2" fill="${C.muted}"><title>${d.day}: utfall ${Number(d[ak]).toFixed(1)} ${unit}</title></rect>`;
    }).join("");
    return `<svg class="chart" viewBox="0 0 ${W} ${H}" preserveAspectRatio="none">
      <line x1="${x0}" x2="${W}" y1="${y(0)}" y2="${y(0)}" stroke="${C.grid}"/>
      <text class="ax" x="${x0 - 6}" y="${y(hi) + 4}" text-anchor="end">${Math.round(hi)}</text>
      ${bars}${this._axis(ok, W, x0, bw, H - 6)}</svg>`;
  }

  /** Where the solar forecast comes from, and how much of the battery's life has been used. */
  _health(sol, hl) {
    return `<div class="sub">Solprognos</div><div class="foot" style="margin-top:2px">
          <span>Solkälla <b>${sol.kalla || "–"}</b></span>
          ${sol.prognos_24h !== null && sol.prognos_24h !== undefined ? `<span>Sol kommande dygn <b>${sol.prognos_24h} kWh</b></span>` : ""}
          ${sol.korrigering ? `<span>Prognosen justeras <b>× ${sol.korrigering}</b></span>` : ""}
        </div>
        ${hl.cykler !== undefined ? `<div class="sub">Batteriets slitage</div><div class="foot" style="margin-top:2px">
          <span>Laddcykler <b>${hl.cykler}</b></span>
          ${hl.cykler_per_ar !== null && hl.cykler_per_ar !== undefined ? `<span>Takt <b>${hl.cykler_per_ar} per år</b></span>` : ""}
          <span>Slitagekostnad <b>${hl.slitagekostnad} kr/kWh</b></span>
          ${hl.egenforbrukning_w ? `<span>Egenförbrukning <b>${hl.egenforbrukning_w} W</b>, hittills <b>${hl.egenforbrukning_kr} kr</b></span>` : ""}
          ${hl.garanti_forbrukad_pct !== undefined ? `<span>Garanti förbrukad <b>${hl.garanti_forbrukad_pct} %</b></span>` : ""}
          ${hl.garanti_racker_ar !== undefined ? `<span>Garantin räcker <b>${hl.garanti_racker_ar} år</b> i den takten</span>` : ""}
        </div>` : ""}`;
  }

  _fuseSource(g) {
    const kw = g.skydd_grans_kw != null ? `${String(g.skydd_grans_kw).replace(".", ",")} kW` : "";
    if (g.skydd === "fasbalanserare") return `<div class="sub">Fasbalanseraren sätter laddgränsen: <b>${kw}</b>${g.begransar ? " · begränsar" : ""}</div>`;
    if (g.skydd === "eget_reserv") return `<div class="sub warn">Fasbalanseraren svarar inte. Det egna skyddet sätter laddgränsen tills den är tillbaka.</div>`;
    if (g.skydd === "ingen") return `<div class="sub warn">Fasbalanseraren svarar inte och det finns inget eget skydd. Laddningen begränsas inte.</div>`;
    if (g.skydd === "av") return `<div class="sub">Säkringsskyddet är avstängt. Laddtakten begränsas inte för säkringen.</div>`;
    return "";
  }

  _fuse(g) {
    if (!g) return "";
    if (!g.faser_a || !g.faser_a.length) return this._fuseSource(g);
    const top = Math.max((g.mal_a || 15) + 3, ...g.faser_a);
    const bars = g.faser_a
      .map((a, i) => {
        const cls = a > g.mal_a ? "hot" : i + 1 === g.tyngsta_fas ? "warm" : "";
        return `<div class="ph"><span class="k">L${i + 1}</span><div class="track"><div class="bar ${cls}" style="width:${(100 * a) / top}%"></div><i class="lim" style="left:${(100 * g.mal_a) / top}%"></i></div><span class="v">${a.toFixed(1)} A</span></div>`;
      })
      .join("");
    const d = g.idag || {};
    const hist = Object.values(g.dagar || {});
    const sum = (k) => hist.reduce((s, x) => s + (x[k] || 0), 0);
    const lage = g.lage === "skugga" ? " (skuggläge, inget skrivs)" : "";
    const src = g.matning === "nat"
      ? `<div class="sub warn">Fasmätningen har stannat. Skyddet räknar på växelriktarens näteffekt i stället.</div>`
      : g.matning === "ingen"
        ? `<div class="sub warn">Ingen mätning: fasmätningen och växelriktaren har stannat, så laddningen trappas ner.</div>`
        : "";
    return `${this._fuseSource(g)}${src}<div class="sub">Ström per fas${lage} · streck = ${g.mal_a} A</div>
      <div class="scen">${bars}</div>
      <div class="foot" style="margin-top:8px">
        <span>Utrymme nu <b>${g.utrymme_kw ?? "–"} kW</b></span>
        ${g.skydd === "eget" || g.skydd === "eget_reserv" || !g.skydd ? `<span>Laddgräns <b>${g.laddgrans_pct} %</b>${g.begransar ? " · begränsar" : ""}</span>` : `<span>Eget skydd hade satt <b>${g.laddgrans_pct} %</b></span>`}
        <span>Idag <b>${d.sankningar || 0} sänkningar</b>, ${Math.round(d.begransad_min || 0)} min, ${(d.forlorad_kwh || 0).toFixed(1)} kWh</span>
        ${hist.length > 1 ? `<span>${hist.length} dagar <b>${sum("sankningar")} sänkningar</b>, ${sum("forlorad_kwh").toFixed(1)} kWh</span>` : ""}
      </div>`;
  }

  _css() {
    return `
      :host { display:block; }
      ha-card { display:block; padding:16px; color:${C.text}; }
      .head { display:flex; justify-content:space-between; align-items:center; gap:8px; margin-bottom:12px; flex-wrap:wrap; }
      .title { font-size:1.15em; font-weight:600; }
      .tabs { display:flex; gap:4px; background:rgba(127,127,127,0.12); border-radius:16px; padding:3px; }
      .tabs button { border:0; background:none; color:${C.muted}; font:inherit; font-size:0.85em; padding:4px 12px; border-radius:13px; cursor:pointer; }
      .tabs button.on { background:rgba(127,127,127,0.28); color:${C.text}; }
      .scen { display:flex; flex-direction:column; gap:8px; }
      .row { display:grid; grid-template-columns:96px 1fr 84px; gap:10px; align-items:center; font-size:0.9em; }
      .row .k { color:${C.muted}; }
      .row .v { text-align:right; font-weight:600; font-variant-numeric:tabular-nums; }
      .track { height:14px; border-radius:7px; background:rgba(127,127,127,0.1); overflow:hidden; }
      .bar { height:100%; border-radius:7px; }
      .ph { display:grid; grid-template-columns:28px 1fr 56px; gap:10px; align-items:center; font-size:0.85em; }
      .ph .k { color:${C.muted}; } .ph .v { text-align:right; font-variant-numeric:tabular-nums; }
      .ph .track { position:relative; height:10px; overflow:visible; }
      .ph .bar { background:${C.muted}; } .ph .bar.warm { background:${C.amber}; } .ph .bar.hot { background:#e5484d; }
      .ph .lim { position:absolute; top:-3px; bottom:-3px; width:2px; background:${C.text}; opacity:.6; }
      .bar.grid { background:${C.muted}; } .bar.sun { background:${C.amber}; } .bar.bat { background:${C.cyan}; }
      .note { margin-top:10px; font-size:0.85em; color:${C.muted}; }
      .note b { color:${C.text}; }
      .sub { margin:16px 0 4px; font-size:0.8em; color:${C.muted}; text-transform:none; }
      .sub.warn { color:${C.amber}; }
      .chart { width:100%; height:auto; display:block; }
      .chart .ax { font-size:11px; fill:${C.muted}; }
      .legend { display:flex; gap:14px; font-size:0.75em; color:${C.muted}; margin-top:4px; }
      .legend i { display:inline-block; width:10px; height:10px; border-radius:2px; margin-right:5px; vertical-align:-1px; }
      .legend i.o { border:1.2px solid ${C.muted}; box-sizing:border-box; } .legend i.f { background:${C.muted}; }
      .legend i.o.cy { border-color:${C.cyan}; } .legend i.f.cy { background:${C.cyan}; }
      .note.shadow { margin-top:6px; }
      .foot { display:flex; flex-wrap:wrap; gap:14px; margin-top:12px; font-size:0.8em; color:${C.muted}; }
      .foot b { color:${C.text}; font-weight:600; }
      .empty { padding:14px; text-align:center; color:${C.muted}; font-size:0.9em; }
    `;
  }
}

if (!customElements.get("battery-planner-insights-card")) {
  customElements.define("battery-planner-insights-card", BatteryPlannerInsightsCard);
  window.customCards = window.customCards || [];
  window.customCards.push({
    type: "battery-planner-insights-card",
    name: "Batteriplanerare – insikter",
    description: "Scenarier, besparing per dag och prognos mot utfall",
    preview: true,
  });
}


/* ---------- Säkringsskydd och slitage som egna kort ---------- */
/** Shares look and helpers with the insights card, but shows only one section. */
class BatteryPlannerSectionCard extends BatteryPlannerInsightsCard {
  setConfig(config) {
    this._config = { entity: "sensor.batteriplanerare_plan", title: this.constructor.TITLE, ...config };
    if (!this.shadowRoot) this.attachShadow({ mode: "open" });
  }

  getCardSize() {
    return 3;
  }

  _render() {
    const c = this._config;
    const st = this._hass && this._hass.states[c.entity];
    if (!st) {
      this.shadowRoot.innerHTML = `<ha-card><div style="padding:16px">Hittar inte ${c.entity}</div></ha-card>`;
      return;
    }
    const body = this._body(st.attributes) || `<div class="empty">${this.constructor.EMPTY}</div>`;
    this.shadowRoot.innerHTML = `
      <style>${this._css()} .first > .sub:first-child, .first > .foot:first-child { margin-top:0; }</style>
      <ha-card>
        <div class="head"><div class="title">${c.title}</div></div>
        <div class="first">${body}</div>
      </ha-card>`;
  }
}

class BatteryPlannerFuseCard extends BatteryPlannerSectionCard {
  static TITLE = "Säkringsskydd";
  static EMPTY = "Ingen fasström än. Ange sensorer för strömmen per fas under Batteriplanerare → Konfigurera.";
  _body(a) {
    return this._fuse(a.sakring || {});
  }
}

class BatteryPlannerHealthCard extends BatteryPlannerSectionCard {
  static TITLE = "Slitage och solprognos";
  static EMPTY = "Inget att visa än.";
  _body(a) {
    return this._health(a.sol || {}, a.halsa || {});
  }
}

for (const [type, cls, name, description] of [
  ["battery-planner-fuse-card", BatteryPlannerFuseCard, "Batteriplanerare – säkringsskydd", "Strömmen per fas och hur ofta laddningen begränsas"],
  ["battery-planner-health-card", BatteryPlannerHealthCard, "Batteriplanerare – slitage", "Solprognosens källa, laddcykler och garanti"],
]) {
  if (!customElements.get(type)) {
    customElements.define(type, cls);
    window.customCards = window.customCards || [];
    window.customCards.push({ type, name, description, preview: true });
  }
}
