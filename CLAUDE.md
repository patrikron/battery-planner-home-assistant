# Batteriplanerare – kontext för nya sessioner

Läs hela filen innan du ändrar något. Repot är publikt: skriv bara teknisk information om koden här, aldrig personliga uppgifter, entitets-id från en verklig installation eller länkar till privata dokument.

## Komponenten

En egen custom integration, `battery_planner` ("Batteriplanerare"). Version i koden: **0.13.1**.

- **Skuggläge:** planerar och simulerar ett virtuellt batteri, men styr ingenting. Skuggläget får aldrig ändra något i Home Assistant.
- **Styrläge** (`control.py`, 0.10.0): eget val `control_mode` = `av` (standard), `natladdning` eller `hela_dygnet`. Bara då skrivs något till växelriktaren. Undantag: med `state["control"]["owned"]` stänger skuggläget en gång av planerarens egen slot och nätladdningen.

### Filer (`custom_components/battery_planner/`)

| Fil | Innehåll |
|---|---|
| `optimizer.py` | Dynamisk programmering över diskretiserad laddnivå (steg 0,25 kWh), i ren Python utan scipy.<br>`BatteryParams` innehåller `wear_cost`, `max_soc`, `high_soc`, `hold_cost`, `sell_margin` (straff per såld kWh, bara i planeringen), `idle_kw` (egenförbrukning), `export_limit_kwh` (säkringen begränsar export) och `sell_buffer`. Med buffert körs optimeringen först med lasten × (1 + buffert), och den planens försäljning per timme blir ett tak (plus ett laddsteg) för den riktiga planen.<br>`optimize()` tar fram planen. Slutvärdet är undre kvartilens pris × verkningsgrad × 0,9.<br>`apply_hour()` simulerar en verklig timme. En timme där planen inte väntade sig något inköp (`HourPlan.load_first`, solen täcker) körs som Load first: om solen inte räcker täcker batteriet resten ner till reserven. Timmar med planerat inköp som står still (batteriet sparas till senare) rörs inte.<br>`stock_step()` följer vad energin över reserven kostade (snittpris). Bokföringen lägger förändringen till timmens besparing, så laddning kostar 0 kr och urladdning ger bara marginalen mot inköpet.<br>`spare_energy()` räknar batteriöverskottet: laddnivå över reserven fram till nästa laddning, minus planerad urladdning × (1 + buffert).<br>`expected_saving()` kör planens timmar genom `apply_hour()` och `stock_step()` och ger den besparing planen väntas bokföra. Bokförd besparing idag plus resten av dagen blir "beräknat" under "Sparat idag" i kortet (attributet `beraknad_besparing_idag`). Morgondagen (`beraknad_besparing_imorgon`) är de första n + m timmarna minus resten av idag, och räknas bara när hela morgondagen finns i horisonten.<br>`idle_cost()` är egenförbrukningen (fältet "Egenförbrukning", W, standard 0) × timmens köppris. Sedan 0.12.0 räknas den bara när batteriet är vaket (`awake()`/`hour_idle()`): timmen laddar, laddar ur eller börjar över reserven. Tom på reserven i Load first somnar växelriktaren (Growatt efter cirka 45 min) och drar inget. Den läggs på i planen (`_transition()`), i `sell_hour()`, i `expected_saving()` och i bokföringen (efter `stock_step()`, så den går inte in i lagrets värde). Därför laddar planen ur i block och låter batteriet somna, laddar från nätet så sent som möjligt och bara när prisskillnaden också betalar vaktimmarna. Att hålla batteriet över reserven räknas som vaket även med viloläget i styrläget (inte testat mot hårdvara).<br>`without_battery()` räknar om en timmes import och export till huset utan det riktiga batteriet: laddning tas från solöverskottet efter huset och resten från nätet, urladdning dras först från exporten (såld) och resten läggs på importen. Nettot ändras exakt med ut − in.<br>`sell_hour()` är en timme med "Sälj nu": batteriet täcker huset och säljer resten (andel av timmen kvar × max effekt) ner till reserven, inom säkringen. |
| `forecast.py` | Profil per veckodag och timme (4 veckor) med inlärd korrigering per timme.<br>Uppvärmningsmodell och eldfaktorer: kamin över tröskeln (standard 40 °C) räknas som eld.<br>Eldfaktorer för 0–8 h efter eld lärs in ur historiken. |
| `loads.py` | `vvb_schedule()` läser varmvattenplanerarens `periods` (`s`/`e` i ms, `kwh`).<br>`car_need_kwh()`.<br>`schedule_car()` väljer de billigaste timmarna före klar-tiden inom säkringen.<br>`spans()`. |
| `coordinator.py` | Uppdateras var 15:e minut och vid minut 1 varje timme. Använder Store för tillståndet.<br>`_history()` läser timstatistik via recorder.<br>`_solar_forecast()` hämtar solprognos via Energipanelens plattformar.<br>Med fälten för riktigt batteri (`battery_energy_in_entity`/`_out_entity`) går historiken genom `without_battery()`; mätarvärdena sparas som `imp_raw`/`exp_raw`, och bokföringen lägger skillnaden i `days[dag]["real"]` (riktig besparing). `soc_entity` (riktig laddnivå) visas bara.<br>`_pv_ratio()` justerar solprognosen med en faktor 0,4–1,6.<br>`_book_finished_hours()` bokför scenarier, cykler och prognos mot utfall. Energin i batteriet räknas till sitt inköpspris (`state["stock"]`); `_migrate_stock()` bokför om sparade timmar vid uppgradering från ≤ 0.7.1.<br>`_health()` och `_summary()`. |
| `sensor.py` | `PlanSensor` har attributen `plan`, `riktig_laddniva`, `riktig_energi_kwh`, `riktig_besparing_idag`, `riktig_besparing_manad`, `uppvarmning`, `elbil`, `varmvatten`, `sol`, `scenarier`, `dagar` och `halsa`.<br>Övriga sensorer: laddnivå, kWh, besparing (idag, månad, totalt), prognosfel, elbil, solprognos, laddcykler och batteriöverskott. |
| `phase_guard.py` | Säkringsskydd per fas. `headroom_kw()` ger laddeffekt som ryms under säkringen minus marginal, utifrån den tyngsta fasen (med en riktig batteriladdning dras dess egen ström av).<br>`imbalance_factors()` lär tyngsta fas / medelfas per timme ur timstatistik. `room_kwh()` används i planeringen och i bokföringen via `coordinator.grid_room()`.<br>`PhaseGuard` är en tillståndsmaskin: sänker gränsen (10 %-steg) efter 45 s över målet och höjer efter 180 s med utrymme. Den räknar sänkningar, begränsade minuter och förlorade kWh per dag. |
| `control.py` | `hour_mode()` översätter en planrad: nätladdning ≥ 0,3 kWh = Battery first (laddtakt % av "Laddeffekt vid 100 %", stoppnivå = planens laddnivå vid timmens slut), och bara i `hela_dygnet` även sälja = Grid first > 0 % och spara = Grid first 0 %. Annars Load first (planerarens slot av).<br>Viloläge (`sleep_hold`, av som standard, bara `hela_dygnet`): koordinatorns `_sleep_hold()` gör ett spara-block på minst 2 h till Load first med `hold_stop_pct` = riktig laddnivå − 1, fast för blocket (nyckel = blockets sluttid i `state["sleep_hold"]`). `InverterControl` stänger då av nätladdningen före den höjer `grid_first_stop_discharge_on_grid`; alla andra kommandon sänker den till reserven först.<br>`plan_command()` sätter sloten från nuvarande timme till slutet av blocket med samma läge, aldrig över midnatt (`23:59`), så att sloten slutar av sig själv.<br>`InverterControl` skriver i ordning och bara det som skiljer sig: sänker Grid first-stoppnivåerna till reserven (höjer aldrig), stänger av andra slottar i `hela_dygnet`, sätter globala värden före sloten och slår på sloten sist. Saknad entitet = inga skrivningar, felet i attributet `styrning`.<br>Koordinatorn planerar från riktig laddnivå i styrläget, kör `_async_control()` efter varje plan, faller tillbaka till Load first när planen är äldre än 3 h och skriver säkringsskyddets laddtakt när gränsen ändras. `async_start_watching_sources()` (0.13.1) planerar om direkt när laddnivån eller en växelriktarentitet kommer tillbaka från unavailable/unknown (MQTT startar efter Home Assistant), annars stod felet och det virtuella batteriet kvar i kortet upp till 15 min. |
| `switch.py` | "Tillåt export" skriver `allow_export` i optionerna (laddar om posten). "Sälj nu" säljer från det virtuella batteriet resten av timmen (`state["sell_now"]`), stängs av vid nästa timme och kan säljas även när export är av. Raden i planen får `sell_now: true` så att bokföringen tillåter exporten. Skuggläget rör inte växelriktaren. "Stoppa batteriet"/"Använd batteriet" (0.13.0, bara styrläget, annars otillgängliga): `state["control"]["manual"]` = `stop`/`use`, `coordinator._manual()` ersätter kommandot med Load first och urladdning 0 resp. 100 %, nästa Battery first nollställer. I planeringen blir nuvarande timme `optimizer.manual_hour()` och resten optimeras från dess slutnivå; planen görs först utan knappen, och om timmen då nätladdar nollställs knappen. `InverterControl` minns `paused` och sätter tillbaka 100 % när stoppet slutar eller styrläget släpps. Kortet visar bara den knapp som ändrar något (`_manualButtons()`). |
| `binary_sensor.py` | "Elbil ska ladda nu", "Batteri laddar från nätet nu", "Element får köra på batteriet" (på vid överskott ≥ effekt × 1 h, av under 0,5 h) och "Säkringsskyddet begränsar laddningen". |
| `config_flow.py` | Ett enda formulär med alla fält, plus ett options flow med samma formulär. |
| `www/battery-planner-card.js` | Fyra kort, som serveras automatiskt via `add_extra_js_url`:<br>`custom:battery-planner-card` visar plan, laddnivå och besparing (i grafen staplas sol till huset (ljusgul), sol till batteriet (gul), nätladdning, till huset och sålt (grön) under baslinjen, och en timme visar detaljer vid hovring eller tryck: `_tipHtml()`/`_showTip()`), beräknad besparing under "Imorgon", i styrläget det riktiga batteriets laddnivå, kWh och besparing (idag och månad) med det virtuella som undertext, raden om växelriktaren (`_inverter()` läser attributet `styrning`: läge, slot, fel, andra aktiva slottar och senaste skrivning, `show_inverter: false` döljer den) och snabbknapparna "Export på/av" och "Sälj nu", där "Sälj nu" måste bekräftas med ett andra tryck inom 8 s (`show_controls: false` döljer dem). Allt under raden "Laddar …, används …" fälls ihop bakom "Visa mer" (`collapsed: false` stänger av).<br>`custom:battery-planner-insights-card` visar scenarier, besparing per dag och prognos mot utfall (`show_fuse`/`show_health` tar tillbaka de utflyttade delarna).<br>`custom:battery-planner-fuse-card` (säkringsskydd) och `custom:battery-planner-health-card` (solkälla och slitage) ärver insiktskortet och visar bara sin del. |

### Viktiga beslut och lärdomar

- **Laster som planeras själv:** varmvatten och bil tas bort ur historiken och planeras separat. I backtest sjönk prognosfelet då från 64 % till cirka 25 %.
- **Inomhustemperatur används inte:** den testades men försämrade prognosen, eftersom den är en effekt av uppvärmningen och inte en orsak.
- **Uppvärmning:** prognosen bygger på en ren timprofil × temperaturkvot (bara när det är mer än 3 °C från snittet) × eldfaktorer. En linjär temperaturregression gav sämre resultat.
- **Med solprognos:** lasten blir husets totala förbrukning, och solen dras av timme för timme. Utan solprognos används förra veckans export som solöverskott.
- **Priser** kan komma per kvart (96 per dygn). `hourly_prices()` gör om dem till timmedel.
- **Rekommenderad slitagekostnad:** 0,15–0,20 kr/kWh. Standardvärdet 0,05 är för lågt. Garantin på Growatt APX är 15,3 MWh per modul, 10 år och 60 % restkapacitet.
- **Säkring:** 16 A × 3 faser ger 11,04 kWh per timme totalt.

### Growatt-reglage i Home Assistant (för styrning)

Den lokala Growatt Modbus-integrationen för MID-XH ger entiteter med prefixet `growatt_tl_x_xh_tl3_xh_`:

- `select.*_work_mode_slot_{1..4}_priority`: Load first, Battery first eller Grid first.
- `select.*_work_mode_slot_{1..4}_start` och `_end` (15-minutersteg).
- `switch.*_work_mode_slot_{1..4}_enabled`.
- `select.*_battery_first_grid_charge`: Disabled eller Enabled.
- `number.*_battery_first_charge_rate` (%) och `number.*_battery_first_stop_charge` (%).
- `number.*_grid_first_discharge_rate` (%), `number.*_grid_first_stop_discharge` och `number.*_grid_first_stop_discharge_on_grid`.
- Sensorerna `sensor.*_battery_voltage`, `_current` och `_power` är "unknown" tills ett batteri sitter i.

MID-XH laddar och levererar med största sannolikhet lika mycket på alla tre faser. Ingen styrning är testad mot riktig hårdvara.

## Att göra

1. **Styrläget** finns sedan 0.10.0 men är inte testat mot hårdvara över tid. Testa "bara nätladdningen" några nätter innan "hela dygnet". Lärdomar från Growatt via Solar Assistant: lägesbyte slår igenom på cirka 10 s, nätladdning och stoppnivåer är globala, en Grid first-stoppnivå över laddnivån ger nätladdning, en slot med start > slut går över midnatt, Grid first 0 % drar cirka 170 W ur batteriet, och `grid_first_discharge_rate` begränsar urladdningen även i Load first (0 % = batteriet täcker inte huset, verifierat 17 dec). Styrläget "hela dygnet" sätter därför tillbaka 100 % vid Load first; "bara nätladdningen" rör den inte, kortet varnar när den är 0 %.
2. **Säkringsskydd per fas:** ska flytta till fasbalanseraren. Tills dess skriver styrläget `PhaseGuard` gräns till laddtakten.
3. **Batteritemperatur och kvartsupplösning** (bess-manager planerar per 15 minuter).
4. **Små nätladdningar mitt på dagen:** planen lägger ibland in 0,05–0,2 kWh nätladdning kl. 11–14. Det beror på avrundning till 0,25 kWh-steg och bör städas bort.
5. **Solprognosen via Energipanelen** är bara testad med en simulerad prognos. Om kortet visar "export senaste veckan" som källa fungerar kopplingen inte.

Referens: [johanzander/bess-manager](https://github.com/johanzander/bess-manager) är ett tillägg (add-on) med färdig Growatt-styrning (MID via Modbus eller moln), säkringsskydd och solprognos.

## Utveckling och test

```bash
pip install pytest-homeassistant-custom-component   # testat med 0.13.316 / HA 2026.2.3
python3 -m pytest -q tests    # körs från repots rot, 55 tester; `test_switches_and_tomorrow_saving` beror på klockslaget och kan fallera även på main
```

- `tests/conftest.py` begär `recorder_mock` före `enable_custom_integrations`, och `pytest.ini` sätter `asyncio_mode = auto`.
- Binärsensorer och switchar ärver `sensor._Entity`, inte `_Base`: `SensorEntity.state` döljer annars deras tillstånd (de visade "unknown" före 0.8.0).
- `http` och `frontend` är `after_dependencies`, och kortet registreras bara om de finns. Annars går testerna sönder.
- Koden ligger i GitHub-repot `patrikron/battery-planner-home-assistant` (gren `main`). Höj versionen på tre ställen vid varje release: `const.py`, `manifest.json` och `CARD_VERSION` i kortet.
- `.github/workflows/release.yml` skapar en GitHub-release `vX.Y.Z` när versionen i `manifest.json` ändras på `main` (och kontrollerar att de tre ställena stämmer). HACS visar annars bara commit-hashen. Releasen kan också startas för hand under Actions → Release → Run workflow.
- Installation för hand: kopiera `custom_components/battery_planner` till `/config/custom_components/`, starta om Home Assistant, fyll i nya fält under Batteriplanerare → Konfigurera och ladda om webbläsaren med Ctrl+F5.
