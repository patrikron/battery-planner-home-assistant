# Batteriplanerare för Home Assistant

Planerar när ett hembatteri ska laddas och användas, timme för timme, utifrån spotpris och en förbrukningsprognos som byggs från din egen historik.

**Version 0.7 – skuggläge med två Lovelace-kort, säkringsskydd per fas, batterihälsa, solprognos, scenariojämförelse, eldningsmedveten prognos och planering av varmvatten och elbil.** Planeraren styr ingenting. Den räknar fram en plan varje kvart och simulerar sedan, timme för timme, vad ett batteri hade gjort med din *verkliga* förbrukning och dina *verkliga* priser. Så kan du se vad batteriet skulle ha sparat, och hur bra prognosen är, innan batteriet är installerat.

## Så fungerar den

1. **Prognos:** snittförbrukning per timme för samma veckodag de senaste fyra veckorna (köpt el) och senaste veckan (såld el/solöverskott). En korrigeringsfaktor per timme lär sig av hur väl prognosen stämde.
2. **Optimering:** dynamisk programmering över batteriets laddnivå för alla timmar med kända priser (upp till 36 h). Hänsyn tas till kapacitet, reserv, laddeffekt, verkningsgrad, slitage och huvudsäkringen.
3. **Skuggsimulering:** varje ny timme bokförs den föregående: planen följs så långt verkligheten tillåter, och skillnaden mot att inte ha batteri sparas som besparing.

Testat mot verklig data för 1 okt – 7 nov 2026 (23,04 kWh, 5 kW, 16 A): planeraren med prognos nådde 452 kr, mot 541 kr för en teoretiskt perfekt plan (84 %).

## Installation

1. Kopiera mappen `custom_components/battery_planner` till `/config/custom_components/` i Home Assistant.
2. Starta om Home Assistant.
3. Inställningar → Enheter och tjänster → Lägg till integration → **Batteriplanerare**.
4. Välj:
   - **Prissensor:** köppris i kr/kWh, till exempel en Nord Pool-sensor med påslag och skatter
   - **Försäljningspris:** försäljningspris i kr/kWh, till exempel rent spotpris
   - **Köpt från nätet:** energisensor (kWh) för köpt el, till exempel från växelriktaren eller elmätaren
   - **Såld till nätet:** energisensor (kWh) för såld el
   - Batteri: kapacitet, reserv, laddeffekt, verkningsgrad och huvudsäkring

Alla värden kan ändras efteråt under Konfigurera.

## Entiteter

| Entitet | Innehåll |
| --- | --- |
| `sensor.batteriplanerare_plan` | Vad batteriet gör nu (Laddar/Levererar/Väntar). Attributet `plan` har hela planen per timme. |
| `sensor.batteriplanerare_virtuell_laddniva` | Simulerad laddnivå i % |
| `sensor.batteriplanerare_virtuell_energi_i_batteriet` | Simulerad energi i kWh |
| `sensor.batteriplanerare_besparing_idag` | Simulerad besparing idag |
| `sensor.batteriplanerare_besparing_denna_manad` | Simulerad besparing denna månad |
| `sensor.batteriplanerare_besparing_totalt` | Total simulerad besparing, attribut `per_dag` |
| `sensor.batteriplanerare_prognosfel_senaste_veckan` | Prognosens avvikelse i % av faktisk förbrukning |
| `sensor.batteriplanerare_elbil_planerad_laddning` | kWh som planeras in i bilen före klar-tiden, attribut med perioder och behov |
| `binary_sensor.batteriplanerare_elbil_ska_ladda_nu` | `on` när planen säger att bilen ska ladda den här timmen |
| `binary_sensor.batteriplanerare_batteri_laddar_fran_natet_nu` | `on` när planen laddar batteriet från nätet den här timmen |
| `sensor.batteriplanerare_batterioverskott` | kWh som batteriet har över reserven innan det laddas nästa gång, med buffert för prognosfel |
| `binary_sensor.batteriplanerare_element_far_kora_pa_batteriet` | `on` när överskottet räcker till den inställda effekten i minst en timme |
| `switch.batteriplanerare_tillat_export` | Snabbinställning för "Tillåt försäljning från batteriet" (samma som under Konfigurera) |
| `switch.batteriplanerare_spara_billig_el` | Snabbinställning för "Spara billig el till senare" (samma som under Konfigurera), till exempel för automationer |
| `switch.batteriplanerare_salj_nu` | Säljer från det virtuella batteriet resten av timmen, ner till reserven. Stängs av själv vid nästa timme. Styr ingenting i skuggläget |
| `switch.batteriplanerare_stoppa_batteriet` | Bara i styrläget: batteriet står still (Load first, stoppnivån On-grid 1 % under laddnivån) så att växelriktaren kan somna, tills du stänger av den, trycker "Använd batteriet" eller nästa planerade nätladdning börjar |
| `switch.batteriplanerare_anvand_batteriet` | Bara i styrläget: batteriet täcker huset (Load first, 100 %) i stället för planen, tills du stänger av den eller nästa planerade nätladdning börjar |

## Element på batteriöverskott (valfritt)

Prisstyrda element brukar stängas av när elen är dyr. Med batteri finns det ofta energi kvar när kvällens dyra timmar är slut, och då kan elementen lika gärna få köra på den.

- `sensor.batteriplanerare_batterioverskott` tittar på planen fram till nästa gång batteriet laddas (från nätet eller solen). Fram till dess sjunker laddnivån hela tiden, så det som finns kvar över reserven då är överskott. Planerad urladdning räknas med en buffert (standard 20 %) för att förbrukningen kan bli högre än prognosen.
- Ange elementens effekt i kW under Konfigurera ("Effekt som får köras på batteriöverskott"). Då slås `binary_sensor.batteriplanerare_element_far_kora_pa_batteriet` på när överskottet räcker en hel timme med den effekten, och av när det räcker mindre än en halvtimme. 0 kW stänger av funktionen.
- Överskottet räknas om var 15:e minut. Drar elementen ström sjunker laddnivån, och binärsensorn slås av innan batteriet behövs till de dyra timmarna.
- Medan batteriet laddar är överskottet 0.

Behåll din vanliga prisstyrning och lägg till villkoret: element på om priset är lågt **eller** binärsensorn är på.

## Uppvärmning och kamin (valfritt)

Anger du energisensorer för uppvärmning (luftvärmepump, element), utetemperatur, väderprognos och en temperatursensor vid kaminen delar planeraren upp prognosen i grundförbrukning och uppvärmning:

- Uppvärmningen per timme räknas fram från timmar utan eld, och skalas upp eller ner när väderprognosen avviker mer än 3 °C från det vanliga.
- När kaminsensorn är över tröskeln (standard 40 °C) räknas det som att det eldas. Planeraren lär sig ur historiken hur mycket uppvärmningen minskar medan det brinner och timmarna efteråt, och hur länge en eldning brukar hålla.
- Attributet `uppvarmning` på plansensorn visar om det eldas, eldfaktorerna och uppvärmningsprognosen för kommande dygn. Kortet visar en rad när det eldas.

Exempel: energisensorer för värmepump och element, en utetemperatursensor, en `weather`-entitet med timprognos och en temperatursensor monterad vid kaminen.

## Solprognos och scenarier (valfritt)

Anger du en energisensor för solproduktionen använder planeraren solprognosen som redan är kopplad till Energipanelen (till exempel Forecast.Solar eller Solcast):

- Prognosen räknas då på husets hela förbrukning, och solen dras av timme för timme. Utan solsensor används förra veckans export som tidigare.
- Planeraren jämför solprognosen mot verklig produktion de senaste dygnen och justerar den med en faktor mellan 0,4 och 1,6.
- Varje bokförd timme räknas i tre scenarier: bara nät, med sol, och med sol och batteri. Attributet `scenarier` på plansensorn har summorna för idag, månaden och totalt.
- Attributet `dagar` har per dag kostnaderna, prognosen som gjordes vid midnatt och utfallet.
- `sensor.batteriplanerare_solprognos_kommande_dygn` visar solprognosen för de närmaste 24 timmarna.

Exempel: växelriktarens sensor för total solproduktion (kWh).

## Batteriets hälsa

Planeraren väger varje laddcykel mot vad den sliter på batteriet:

- **Slitagekostnad (kr/kWh).** Varje kWh som tas ur batteriet kostar så mycket i kalkylen. Planeraren laddar bara från nätet när prisskillnaden täcker både förlusterna och slitaget. Den bokförda besparingen är redan minskad med slitaget.
- **Spara billig el till senare.** Av som standard. Normalt räknas el som blir kvar när de kända priserna tar slut till ett lågt pris, så planen sparar aldrig el på chans. Med valet på värderas den i stället efter mittenpriset dagtid (06–22) de senaste två veckorna, minus slitage och urladdningsförlust. Då laddar planen när priset är klart under det vanliga och håller elen tills ett dyrare pris finns bland de kända priserna. I styrläget hålls elen med Load first och stoppnivån On-grid strax under laddnivån, i block på minst 2 timmar, så att växelriktaren kan gå i standby (0 W). Stoppnivån ligger kvar när planen räknas om och sparandet fortsätter (sedan 0.28.4). Den ligger också kvar under timmar med väntat solöverskott, om sparandet fortsätter efter dem (sedan 0.28.5). Solen får fortfarande ladda batteriet, och stoppnivån följer då med upp. Efter ett sådant stopp kan Growatt låta batteriet vila upp till cirka 3 timmar innan det börjar leverera igen.
- **Ladda billigt (knapp, styrläget).** Fyller batteriet de billigaste kända timmarna även om planen inte tycker att det lönar sig, och håller elen i standby tills batteriet är fullt. Sedan stängs knappen av och planen bestämmer. Med "Spara billig el" på sparas elen till ett dyrare pris, annars används den ganska snart.
- **Standby i kortet.** Under "I batteriet" visar ett litet chip när batteriet står still om växelriktaren sover (Standby) eller är vaken och drar ström från nätet (Vaken). Hovra för watt och förklaring, tryck för att öppna sensorn. Det läses från växelriktarens AC-effekt, batteriets effekt och soleffekten med prefixet under Konfigurera.
- **Minsta vinst för att ladda från nätet (kr).** Standard 0. Planeraren jämför planen med den bästa planen som bara laddar från solen. Ger nätladdningen mindre än så här mycket efter förluster, egenförbrukning och slitage, laddar batteriet bara från solen och får sova. Kortet visar vad nätladdningen väntas ge, eller att den hoppades över. Energin som finns kvar när priserna tar slut räknas till ett försiktigt pris (undre kvartilen), så en laddning som bara lönar sig mot okända priser senare räknas inte. Med "Spara billig el" gäller gränsen också användningen per dygn (sedan 0.17.0; från 0.18.0 bara då, eftersom batteriet annars inte kan hållas stilla): ger det mindre än gränsen att ladda ur batteriet ett dygn (jämfört med att spara elen), står batteriet still det dygnet och elen sparas. Tillsammans med "Spara billig el" laddar batteriet alltså de billiga timmarna men levererar bara när det lönar sig. Kortet visar vilka dagar batteriet sparas och vad det hade gett. Ett dygn som har nått gränsen och börjat använda batteriet får köras klart (sedan 0.20.0): vinsten som är kvar krymper under kvällen, och innan dess kunde batteriet stanna mitt i fast dygnet som helhet lönade sig. Höjer du gränsen under dagen gäller den nya direkt.
- **Gränsen gäller varje laddning för sig (sedan 0.33.0).** Två laddningar räknas som olika när batteriet används mellan dem. Varje laddning måste ge minst gränsen utöver de andra, annars hoppas den över. Den som ger minst prövas först, och de andra räknas sedan om utan den. En paus mitt i en laddning, till exempel när bilen tar utrymmet, delar den inte. Kan batteriet hållas stilla ("Spara billig el" eller styrläget "hela dygnet") prövar planeraren också att låta bli att använda batteriet mellan två små laddningar, så att de blir en som klarar gränsen. Kortet visar vilka laddningar som hoppades över och vad de hade gett.
- **Påbörjad laddning går klart (sedan 0.28.0).** Minsta vinst avgör bara om en nätladdning ska börja. När den väl är igång fortsätter den tills batteriet är så fullt som planen vill, även om resten ger mindre än gränsen. Det gäller i högst 12 timmar, så länge laddningen lönar sig och timmen är högst så mycket dyrare än planen räknade med som du satt under "Ladda i förväg när faserna har plats". En ny laddning, efter att batteriet har använts, måste klara gränsen igen. "Ladda billigt" går alltid före gränsen (sedan 0.28.1).
- **Minsta vinst för att väcka batteriet (kr).** Standard 1 (sedan 0.22.0), 0 stänger av. Varje gång planen väcker ett sovande batteri måste det ge minst så här mycket. En liten laddning på natten som bara är några ören billigare än på kvällen flyttas alltså till kvällen, när batteriet ändå är vaket, och batteriet får sova. Det väger in att batteriet inte alltid somnar direkt efter en laddning. Räknas bara in i planeringen, inte i den beräknade eller bokförda besparingen. Laddning från solöverskott räknas inte, eftersom solen redan har väckt växelriktaren.
- **Varför laddas inte batteriet? (sedan 0.31.0)** När planen inte har någon nätladdning visar kortet ändå uträkningen: tryck på "beräknat" under Sparat idag eller på "Beräknad besparing imorgon". Rutan visar när den bästa laddningen hade skett, vad den hade gett efter förluster, slitage och batteriets egen förbrukning, och varför den inte görs.
- **Ladda i förväg när faserna har plats (kr/kWh).** Standard 0,20 (sedan 0.24.0), 0 stänger av. När planen laddar från nätet tar batteriet hela utrymmet under säkringen i stället för timmens planerade effekt, och laddar det som annars skulle köpas i senare timmar som är högst så här mycket billigare. Samma gräns gäller före och efter: laddningen kan börja upp till 3 timmar tidigare, och den fortsätter efter planens timmar om batteriet inte blev så fullt som planerat och elen kan användas en dyrare timme senare. Gäller bara i styrläget med planerarens eget säkringsskydd. Håller fasbalanseraren tillbaka en annan enhet laddar batteriet bara med planens effekt.
- **Marginal innan batteriet säljer (kr/kWh).** Gäller bara när försäljning från batteriet är tillåten. En försäljning måste ge så här mycket mer per kWh än alternativet (spara energin eller låta bli att ladda) innan den planeras. Standard är 0,10. Marginalen räknas bara in i planeringen, inte i den bokförda besparingen. Vid pristoppar, till exempel 10 kr/kWh en timme, är marginalen liten i jämförelse: planeraren laddar i förväg och säljer med full urladdningseffekt under toppen, men aldrig mer än huvudsäkringen klarar och aldrig under reserven.
- **Buffert för förbrukningen innan batteriet säljer (%).** Standard 20 %. Planeraren gör först en plan som om huset drog så mycket mer än prognosen, och säljer aldrig mer än den försiktiga planen skulle göra. Så räcker batteriet till de dyra timmarna även om förbrukningsprognosen slår fel. 0 % stänger av bufferten.
- **Egenförbrukning (W).** Vad växelriktare och batteri drar själva när de är vakna, till exempel cirka 160 W för en Growatt MID-XH med APX. Den räknas bara de timmar batteriet laddar, laddar ur eller ligger över reserven. Tom på reserven i Load first somnar växelriktaren och drar inget. Timmar med sol räknas inte (sedan 0.32.0 även i planen), eftersom solen håller växelriktaren vaken ändå. Därför laddar planeraren hellre ur i ett block och låter batteriet somna, och laddar från nätet bara när prisskillnaden också täcker timmarna batteriet står och väntar. Den bokförda besparingen är minskad med egenförbrukningen.
- **Högsta laddnivå.** Sätt till exempel 90 % om du vill att batteriet aldrig laddas fullt.
- **Sen laddning.** När två planer kostar lika mycket väljs den där batteriet står kortast tid över 80 %.
- **Laddcykler och garanti.** `sensor.batteriplanerare_laddcykler` räknar ekvivalenta fulla cykler. Anger du garanterad genomströmning (till exempel 61,2 MWh för fyra Growatt APX-moduler) visas hur stor del av garantin som är förbrukad och hur många år den räcker i nuvarande takt.

## Säkringsskydd per fas (valfritt)

En hybridväxelriktare som Growatt MID-XH laddar lika mycket på alla tre faser. Därför är det den mest belastade fasen som avgör hur mycket batteriet kan ladda från nätet, inte den totala förbrukningen. Ange tre strömsensorer, en per fas (till exempel från en Tibber Pulse eller en energimätare), så gör planeraren två saker:

- **Planeringen räknar med den tyngsta fasen.** Ur historiken lärs hur mycket tyngre den värsta fasen är än medelfasen, timme för timme. Laddningen per timme planeras så att den fasen håller sig under säkringen minus marginalen.
- **Ett skydd följer strömmarna i realtid** och räknar ut vilken laddgräns batteriet borde ha just nu, i steg om 10 %:
  - Korta toppar, som ett element som slår till, ignoreras. Gränsen sänks först när en fas har legat över målet i 45 sekunder.
  - Gränsen höjs igen när det har funnits utrymme i 1 minut (före 0.24.0: 3 minuter), och bara om höjningen är minst 6 %. Det håller nere antalet skrivningar till växelriktaren.
  - En vanlig smältsäkring tål korta överlaster, men marginalen (standard 1 A) ger ändå lite luft.

I skuggläge skrivs ingenting till växelriktaren. Skyddet räknar bara ut gränsen och bokför hur ofta den hade behövt sänkas, hur länge och hur många kWh laddning det kostade.

Nya entiteter:

| Entitet | Innehåll |
|---|---|
| `sensor.batteriplanerare_sakringsutrymme_for_laddning` | kW som ryms under säkringen just nu, med strömmen per fas som attribut |
| `sensor.batteriplanerare_laddgrans_sakringsskydd` | Laddgränsen skyddet skulle sätta (%), med statistik per dag |
| `binary_sensor.batteriplanerare_sakringsskyddet_begransar_laddningen` | `on` när gränsen är lägre än den planerade laddningen |

Kortet `custom:battery-planner-fuse-card` visar strömmen per fas och dagens sänkningar.

- **Om fasmätningen stannar** (en Tibber Pulse som tappar anslutningen) i mer än 90 sekunder räknar skyddet i stället på växelriktarens totala näteffekt, delad på tre faser och gånger hur ojämnt faserna brukar vara belastade (minst 1,3). Finns inte heller den, antas faserna vara fulla och laddningen trappas ner. Säkringskortet visar när reservmätningen används.

### Med fasbalanseraren

Kör du också [Fasbalanseraren](https://github.com/patrikron/phase-balancer-home-assistant) ska bara en av dem begränsa laddningen, annars kan de motarbeta varandra. Välj då **Säkringsskydd för laddtakten: Fasbalanseraren** och ange balanserarens sensor "Tilldelad" för batteriet. Ange i sin tur `sensor.batteriplanerare_laddbegaran` som batteriets begäran-sensor i fasbalanseraren. Då gäller:

- Fasbalanseraren delar ut strömmen mellan batteriet och de andra lasterna efter klass och prioritet, och planeraren skriver laddtakten efter batteriets tilldelning.
- Laddbegäran är den planerade laddeffekten medan styrläget laddar från nätet (0 i skuggläget och när batteriet nått stoppnivån).
- Svarar fasbalanseraren inte (failsafe, eller ingen uppdatering på 60 sekunder) tar planerarens eget skydd över om strömsensorerna per fas är ifyllda. Annars begränsas laddningen inte.

Vill du köra planeraren utan något säkringsskydd väljer du **Av**.

## Varmvatten och elbil (valfritt)

I stället för att gissa när varmvattenberedaren och bilen går planerar planeraren in dem:

- **Varmvatten:** läser perioderna från din befintliga varmvattenplanerare (attributet `periods` med `s`, `e`, `kwh`). Varmvattenplaneraren bestämmer fortfarande, batteriplaneraren bara räknar med lasten.
- **Grid Rewards (styrläget):** anger du en binärsensor i fältet "Grid Rewards aktivt" vilar batteriet medan en nättjänst (t.ex. Tibbers Grid Rewards) laddar bilen, så att bilen laddas från nätet och batteriet räcker längre till huset. Planeraren sätter urladdningstakten till 0 % i Load first, vilket stannar batteriet direkt, och sätter tillbaka den när passet är slut. Med fältet "Laddboxens energisensor" ifyllt vilar batteriet bara när bilen verkligen laddar (cirka en minuts fördröjning): pausar tjänsten bilen för att det är brist på el i nätet används batteriet som planerat. Vilan gäller också när "Använd batteriet" är på, och knappen fortsätter efteråt. Sedan 0.30.0 väntar också batteriets nätladdning, så att bilen får gå först och faserna inte överlastas. Väntan börjar direkt när passet startar, innan bilen har hunnit dra igång, och batteriet laddar vidare när passet är slut. Den kan missa några billiga minuter. Anger du sensorn med orsaken i fältet "Grid Rewards orsak" (`excess` = bilen ska laddas, `shortage` = bilen pausas) väntar batteriet inte när bilen pausas, och ger bilen upp till 10 minuter att starta i stället för 3. Står bilen still längre än så laddar batteriet ändå.
- **Elbil:** räknar behovet från laddnivå, målnivå och batteristorlek, och lägger laddningen i de billigaste timmarna före klar-tiden (standard 07:00) utan att gå över huvudsäkringen tillsammans med resten av huset. Är bilen inte inkopplad planeras ingen laddning. Laddar en annan app bilen (t.ex. Tibbers smartladdning), sätt fältet "Elbilens mål (%)" till samma mål som där; 0 betyder att målentiteten används. Börjar laddboxen ladda en timme som planen inte gav bilen (annan timme än planerat, eller Grid Rewards), planerar planeraren om direkt med bilen som last, så att batteriets nätladdning flyttas och ryms under säkringen. Omvänt, i styrläget: pausar laddboxen en timme som planen gav bilen (Tibber stoppar laddningen för Grid Rewards, eller valde andra timmar), och batteriet är vaket, laddar planeraren batteriet i utrymmet som blir kvar under säkringen (minst 1 kW, med 0,5 kW marginal). Det laddar bara så mycket som planen ändå skulle ha köpt senare till samma eller högre pris, och slutar så fort bilen laddar igen. Tänk på att Tibbers Grid Rewards bygger på att förbrukningen minskar; batteriet tar då upp den effekten i stället.
- **Elbilens laddschema (sedan 0.25.0):** låter du en annan app styra bilen (t.ex. Tibbers smartladdning) kan du ange en sensor med appens planerade tider i fältet "Elbilens laddschema". Sensorn ska ha attributet `perioder`, en lista med `start`, `end` (ISO-tid) och `kwh`. Planeraren räknar då med de tiderna i stället för att välja de billigaste timmarna, och planerar om direkt när de flyttas. Klar-tiden och målnivån används inte då. Är sensorn otillgänglig väljer planeraren timmarna själv igen. Laddar bilen utanför schemat (Grid Rewards) gäller laddboxens mätare som tidigare.
- Historiken för de två rensas bort ur grundprognosen, så de inte räknas dubbelt.

I backtest mot verklig data sjönk prognosfelet från 64 % till cirka 25 % när varmvatten och bil planerades i stället för att ingå i den vanliga förbrukningsprofilen.

Exempel: varmvattenplanerarens statussensor, en energisensor på beredaren, bilens laddnivå och målnivå, en binärsensor för om bilen är inkopplad och laddboxens energisensor.

## När ett riktigt batteri finns (valfritt)

Ett riktigt batteri gör att elmätaren visar mindre köpt el än huset använde. Fyll i batteriets laddade och urladdade energi (kWh, ackumulerande) under Konfigurera, så räknar planeraren tillbaka dem timme för timme. Prognos och skuggsimulering bygger då på huset utan batteri, precis som före installationen. Laddning tas från solöverskottet först och resten från nätet, och urladdning räknas som försäljning så långt timmen hade export, resten gick till huset.

Med fälten ifyllda bokförs också vad det riktiga batteriet sparade varje timme (köpt el mot huset utan batteri), och kortet visar riktig laddnivå och "sparat" under "I batteriet". Sedan 0.20.0 räknas elen i batteriet till vad den kostade att ladda: en laddningsdag blir ungefär 0 kr och urladdningen ger bara mellanskillnaden mot inköpet. Sedan 0.20.1 dras också växelriktarens egenförbrukning av, men bara de timmar den är vaken utan solproduktion, eftersom solen ändå hade hållit den vaken. Den mäts som sol minus batteri minus växelriktarens uteffekt, så förlusten vid laddning och urladdning ingår. Saknas mätvärden används fältet "Egenförbrukning". Slitaget (slitagekostnaden × urladdade kWh) dras av om "Dra av slitaget i Sparat idag" är på (standard); valet gäller direkt även för dagar som redan är bokförda. Planen räknar alltid med slitage. Tidigare hamnade hela laddkostnaden på laddningsdagen, så att dagen då elen användes såg för bra ut. De senaste dagarna (upp till åtta) räknas om vid uppgraderingen. Skuggläget styr fortfarande ingenting.

## Styrläge för Growatt (valfritt, av som standard)

Från 0.10 kan planeraren styra en Growatt-växelriktare (MID/MOD med batteri) genom tidsslottarnas entiteter, till exempel från Solar Assistant eller en Modbus-integration. Välj under Konfigurera:

| Fält | Betydelse |
|---|---|
| Styrläge | **Av** (standard): skuggläge, skriver ingenting. **Styr bara nätladdningen**: bara timmar där planen laddar från nätet. **Styr hela dygnet**: laddar, sparar och säljer. |
| Växelriktarens entitetsprefix | Det som står mellan domänen och `work_mode_slot_1_start`, t.ex. `growatt_tl_x_xh_tl3_xh`. |
| Tidsslot som planeraren äger | Den slot (1–4) som planeraren skriver i. Dina andra slottar lämnas i fred i läget "bara nätladdningen" och stängs av i läget "hela dygnet". |
| Laddeffekt vid 100 % | Vilken effekt 100 % laddtakt motsvarar (0 = max laddeffekt). Används för att räkna om planens kW till procent. |
| Riktiga batteriets effekt | Valfri. Säkringsskyddet drar då av batteriets egen laddning från fasströmmen. |

Varje timme översätts planen till ett läge:

| Planen | Växelriktaren |
|---|---|
| Laddar från nätet (minst 0,3 kWh) | Battery first, nätladdning Enabled, laddtakt och stoppnivå = planens laddnivå vid timmens slut |
| Sparar batteriet (hus köper el, batteriet står still) | Grid first med urladdning 0 % (bara "hela dygnet") |
| Säljer | Grid first med urladdning > 0 % (bara "hela dygnet") |
| Allt annat | Planerarens slot av = Load first, nätladdning Disabled |

- Sloten sätts från nuvarande timme till slutet av blocket med samma läge, aldrig över midnatt (sluttid `23:59`). Om Home Assistant eller planeraren stannar slutar sloten av sig själv och växelriktaren går tillbaka till Load first.
- Bara värden som skiljer sig från växelriktarens nuvarande läge skrivs. Planen räknas om var 15:e minut och strax efter varje heltimme.
- Nätladdning, laddtakt och stoppnivåer är gemensamma för alla slottar i Growatt. Planeraren äger dem när styrläget är på.
- En stoppnivå för Grid first som ligger över batteriets laddnivå får växelriktaren att ladda från nätet. Planeraren höjer därför aldrig de nivåerna, den sänker dem bara till reserven.
- Saknas planen i mer än 3 timmar går den till Load first. Saknas en entitet skrivs ingenting, och felet visas.
- I styrläget planeras från den riktiga laddnivån (om fältet är ifyllt). Bokföringen följer fortfarande det virtuella batteriet.
- Säkringsskyddet sänker laddtakten när en fas går över målet.
- **Viloläge** (valfritt, bara "hela dygnet"): när planen sparar batteriet minst 2 timmar kan det göras med Load first och stoppnivån "On-grid" satt 1 % under laddnivån, i stället för Grid first 0 %. Batteriet täcker då huset ner till den nivån, och växelriktaren somnar efter en stund i stället för att dra cirka 170 W i tomgång. Nätladdningen stängs av före stoppnivån höjs, och nivån sänks till reserven igen innan nästa laddning. Inte långtidstestat: prova först för hand om din växelriktare somnar vid en stoppnivå över reserven och vaknar när den sänks.
- Urladdningstakten för Grid first begränsar urladdningen även i Load first. Står den på 0 % täcker batteriet inte huset. "Hela dygnet" sätter tillbaka den till 100 % när en sparad eller såld period slutar. "Bara nätladdningen" rör den inte, men kortet varnar när den står på 0 %.
- När du stänger av styrläget stänger planeraren av sin egen slot och nätladdningen en gång, om den själv har slagit på dem.
- **Stoppa batteriet / Använd batteriet** (knappar i kortet, bara i styrläget): går före planen tills du trycker igen eller nästa planerade nätladdning börjar. Stoppa sätter stoppnivån "On-grid" 1 % under laddnivån i Load first (nätladdningen stängs av först), så att batteriet stannar där och växelriktaren kan somna, som vid reserven. Utan riktig laddnivå sätts urladdningstakten till 0 % i stället; då står batteriet still men växelriktaren förblir vaken. När stoppet slutar sänks stoppnivån till reserven och takten sätts tillbaka till 100 %. Obs: när batteriet har stannat vid stoppnivån lägger Growatt det i standby, och det börjar inte ladda ur direkt när nivån sänks. Varken lägesbyte eller lägre stoppnivå väcker det (av sig självt vaknade det i test först efter cirka 2 h 45 min), men en kort Battery first med nätladdning gör det på under en minut. Därför väcker "Använd batteriet" (sedan 0.15.3) ett sovande batteri så, och sedan 0.15.4 görs samma sak när ett håll slutar (stoppknappen släpps, eller ett block med "Spara billig el" eller viloläget tar slut) och planen vill att batteriet täcker huset eller säljer den timmen: om batterispänningen är under 50 V eller batteriets effekt inte har rapporterats på 3 min, och laddnivån är över reserven + 1 %, slås planerarens slot på som Battery first med nätladdning 1 % och stopp 1 % över laddnivån, i högst 2 min. Planeraren tittar var 20:e s och går tillbaka till Load first så fort batteriet svarar. Det hinner inte ladda något. Sedan 0.22.1 höjs laddeffekten efteråt till minst 10 %, liksom varje gång batteriet går till Load first: med 1 % kvar har växelriktaren tagit sin egen drift ur batteriet och inte somnat. Nätladdningen är då avstängd, så det laddar inget. Obs: en stoppnivå On-grid på eller över laddnivån får Growatt att nätladda även i Load first, därför stoppar knappen alltid 1 % under. Sedan 0.26.0 visar kortet alltid båda knapparna, utom medan batteriet nätladdas, så att "Använd batteriet" också kan tryckas innan planen börjar spara. Batteriet används aldrig under reserven. En aktiv knapp lyser, och ett tryck på den lämnar tillbaka styrningen till planen. Planen räknar nuvarande timme som knappen säger (stopp: batteriet ger inget, solöverskott får ladda; använd: batteriet täcker huset) och planerar resten från det.

Kortet visar under "Visa mer" en rad med vad växelriktaren ska göra nu. Fel och varningar om andra slottar som är på syns alltid (`show_inverter: false` döljer allt detta). Knapparna "Ladda billigt", "Spara billig el" (0.28.6), "Export" och "Sälj nu" ligger också under "Visa mer" sedan 0.26.0.

`sensor.batteriplanerare_vaxelriktarlage` visar vad planeraren vill att växelriktaren gör just nu, även i skuggläget, så att du kan jämföra innan du slår på styrningen. Attributen visar sloten, fel, andra aktiva slottar och de senaste skrivningarna.

## Kända begränsningar

- Utan solsensor prognostiseras solöverskottet från senaste veckans export.
- Bilplanen styr inte go-e-laddaren. Vill du följa den kan du låta en egen automation använda `binary_sensor.batteriplanerare_elbil_ska_ladda_nu`.
- Säkringen räknas som totalt 16 A × 3 faser (fasbalansering antas, som i Solinteg).
- Styrläget är bara skrivet för Growatts tidsslottar och är inte långtidstestat.

## Lovelace-kort

Kortet följer med komponenten och laddas automatiskt – ingen resurs behöver läggas till. Lägg till det på en instrumentpanel:

```yaml
type: custom:battery-planner-card
```

Valfria inställningar: `title`, `hours` (antal timmar i diagrammet, standard 24), `collapsed` (standard `true`: allt under raden "Laddar …, används …" fälls ihop bakom "Visa mer"; sätt `false` för att alltid visa allt) och egna entiteter (`entity`, `soc_entity`, `soc_kwh_entity`, `today_entity`, `month_entity`, `error_entity`).

Kortet visar laddnivå, vad batteriet gör nu, besparing idag och denna månad, ett diagram med elpris, planerad laddning (cyan), urladdning (amber) och laddnivå (vit linje), samt nästa planerade händelser. Under "Visa mer" visas senaste laddningen (sedan 0.23.0) med tid, kWh, vad den kostade och kr per kWh, ovanför den planerade laddningen. Varje planerat laddpass visar också vad det väntas kosta och kr per köpt kWh. Med ett riktigt batteri är det uppmätta värden, och i timmar utan sol ingår växelriktarens uppmätta förlust i kostnaden. El från solen räknas som 0 kr. Tryck på "beräknat" under "Sparat idag" (eller "Beräknad besparing imorgon" under fliken Imorgon) för att se vad den beräknade besparingen består av: el till huset och såld, kostnad för laddning, slitage, egenförbrukning, värdet av el som sparas i batteriet och förlusterna. "Planerad besparing framåt" gäller timmarna med kända priser. El som är kvar i batteriet efter dem räknas till vad den kostade (sedan 0.20.2), så att ladda till senare ger ungefär 0 kr och inte minus.

### Insiktskortet

```yaml
type: custom:battery-planner-insights-card
```

Visar scenariojämförelsen (bara nät, med sol, sol + batteri) för idag, månaden eller totalt, besparing per dag och prognos mot utfall för förbrukning och sol. Kortet fylls på när första dygnet är bokfört.

Med ett riktigt batteri (fälten för batteriets laddade och urladdade energi) visar kortet sedan 0.28.8 vad det riktiga batteriet sparade, samma tal som "Sparat idag", från den första dagen det användes. Dagarna i skuggläge före det räknas inte in, utan står på en egen rad och som ofyllda staplar. Med bara det virtuella batteriet är allt som förut.

### Säkringsskydd och slitage

Sedan 0.7.3 är de två delarna egna kort i stället för en del av insiktskortet:

```yaml
type: custom:battery-planner-fuse-card     # strömmen per fas, laddgräns och sänkningar
```

```yaml
type: custom:battery-planner-health-card   # solprognosens källa, laddcykler och garanti
```

Vill du hellre ha dem kvar i insiktskortet sätter du `show_fuse: true` och `show_health: true` där.
