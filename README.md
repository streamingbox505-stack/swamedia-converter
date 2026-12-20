# SwaMedia → MP4 → Hugging Face PRIVATE

Converter tofauti na ya Absalom/Ngwele (haigusi app ya sasa). **Haipo** payment/app mpya hapa — angalia sehemu 7.

## 1. Kuweka GitHub
1. Weka folda hii kwenye repo mpya (private inapendekezwa), mfano `swamedia-converter`.
2. Settings → Secrets and variables → Actions:
   - **Secrets**: `HF_TOKEN` (write, dataset husika tu), `GDRIVE_SERVICE_ACCOUNT_JSON` (service account; shiriki folders na barua pepe yake kama Viewer).
   - **Variables**: `HF_REPO` (dataset **PRIVATE**, hakuna default), `ENABLE_CONVERSION` = `false` (anza hivyo).
3. Tengeneza dataset private HF mwenyewe. Kama ni public, kazi **inasimama** na haibadilishi chochote.

## 2. Hatua (usiruke)
1. **discover** (Actions → swamedia-converter → mode=discover). Inasoma API ya orodha tu; haidownload. Pata artifact `review_manifest.json` + `discovery_report.json`. Linganisha `reported_total` na `collected`; pengo likiwepo ni warning, usiseme "zote zimepatikana".
2. Mmiliki anahakiki items, kisha anaunda `approved_items.json` kwenye root ya repo (angalia `schemas/approved_items.example.json`; nakili `source_version` kutoka review manifest). Metadata ikibadilika, idhini inakuwa batili na item inarudi review.
3. **dry-run** (inahitaji Drive credentials): inatembelea folders na kutoa idadi ya tasks (`approved`/`needs_review`/`excluded`), conflicts, permission_denied. Hakuna download.
4. Weka `ENABLE_CONVERSION=true`, kisha **convert** na `only_item_id=<id>` `max_files=1`. Hakiki read-back ya faili kwenye HF + playback ya byte-range. Ndipo ufanye `max_files=5`.

## 3. Sheria za maudhui (fail closed)
`/adult`, `/wakubwa` hazifunguliwi. Kila rekodi inakaguliwa kwa metadata yake (type, category/genre, age_rating, flags, title, URL); navigation haihesabiwi. 18+/adult → `excluded` (hakuna force include; inashinda approval yoyote). Rating tupu/inayokinzana/isiyotambulika → `needs_review`. Salama = `source_regular`, **si** `content_verified`. Majina ya faili/folder zenye adult marker huzuiwa. Item ikiwa excluded baadaye: inaondolewa kwenye `manifest/serving.json` mara moja na `reports/purge_report.json` inaorodhesha MP4 zilizopo; **hakuna kufuta bila idhini yako tofauti**.

## 4. Muundo wa data kwenye dataset ya private
`videos/swamedia/{item_id}/{drive_file_id}.mp4`, `state/tasks.json`, `manifest/serving.json` (media_id ya opaque, bila Drive/HF URLs), `reports/purge_report.json`. Resume key = item + Drive file + checksum/modifiedTime + toleo la settings. Faili 5 zikishindwa: cooldown ya exponential (juu 24h), si kufungwa milele; 401/403 → `blocked` mpaka `--manual-retry`/ruhusa mpya.

## 5. Amri za ndani
```bash
pip install -r requirements-dev.txt   # na ffmpeg
python -m pytest -q tests
python -m swamedia.cli --mode discover --out out
```

## 6. Mapungufu yanayojulikana
- Endpoint ya episodes za SwaMedia haijathibitishwa; tunategemea Drive folders. Episodes za details-page (`.episode-card`) hazijaunganishwa bado.
- Google Drive inaendelea kutumika. Pia zinatambuliwa links za HTTPS zinazoishia `.mp4` na `https://swamedia.co.tz/api/swahilicinema.php?slug=<slug>&action=download`; jina la faili hutokana na `slug` ikiwa njia haina `.mp4`.
- Host ya msingi ni `swamedia.co.tz`; hosts nyingine huongezwa kwa `SWAMEDIA_MP4_HOSTS` (majina yaliyotenganishwa kwa koma). Msimbo pia unaruhusu hosts zinazoishia `.wasabisys.com`, hata zikitolewa moja kwa moja; si kwa redirect pekee.
- Links zisizo Drive wala MP4 inayotambuliwa → `unsupported_source`. Upakuaji wa MP4 unakagua HTTPS, anwani za IP za umma, kila redirect, Content-Type na alama ya `ftyp`; hakuna cookies wala njia ya kupita ruhusa za chanzo.
- Kikomo cha MP4 ni GiB 4 kwa default (`SWAMEDIA_MAX_MP4_BYTES`, kwa bytes), pamoja na ukaguzi wa nafasi ya diski. Settings hizi lazima ziwe kwenye mazingira ya runner; kuunda GitHub variable pekee hakutoshi ikiwa workflow haiipitishi.
- Kazi za MP4 huhifadhi `source_kind="mp4"` na `source_url` ndani ya state; usichapishe state hiyo kama orodha ya umma. Upakuaji halisi na redirect za chanzo zinahitaji kuhakikiwa live na mmiliki.
- `age_rating=16+` kwa rekodi zote inaweza kuwa default; ndiyo maana review ya mmiliki ni lazima.
- Faili za video kubwa sana: runner ya GitHub ina diski ndogo; disk guard itakataa faili isiyotosha.

## 7. App ya malipo (hatua inayofuata, haijajengwa)
Server ithibitishe session + entitlement ya **item sahihi** kabla ya bytes; HF_TOKEN/Drive/HF URLs zisimfikie mtazamaji. Playback ya private HF inahitaji proxy yenye `Range`→`206`, `Content-Range`, `Accept-Ranges`, `Content-Length`, streaming bila kupakia faili kwenye memory. Hakiki limits za host (Lovable/TanStack Start: server routes/functions zinazoungwa mkono), masharti ya HF, egress. Bei/gateway zithibitishwe na mmiliki.

## 8. Cloudflare D1
Schema: `d1/schema.sql` (tables `items`, `source_folders`, `media` + views `public_items`/`public_media`). Endesha mode `sync-d1` (inahitaji `CF_ACCOUNT_ID`, `D1_DATABASE_ID` kama variables na `CF_API_TOKEN` kama secret). `items` ina title, dj, poster/image url, watch/source url, status na approved; `source_folders` ina Drive folder; `media` ina `hf_repo`, `hf_folder`, `hf_path`, ready. Excluded zinaingia bila links/poster. Worker ya viewers isome `public_*` views tu; Drive na HF paths ni server-side.

## 9. Parallel kiotomatiki na commits za HF
- `swamedia-parallel` hukagua ratiba kila saa, dakika ya 17 UTC; huchakata kila saa ya tano kwa hesabu ya saa tangu Unix epoch. Hii inaweka pengo la saa tano hata siku ikibadilika, tofauti na cron ya `*/5` inayorudia kila siku.
- GitHub inaweza kuchelewesha au kukosa scheduled run; ratiba si dhamana ya muda sahihi. Run ya mkono huendelea bila kusubiri saa ya ratiba.
- Default za ratiba: shards 10, `kind=all`, faili hadi 30 kwa shard na budget ya dakika 300. Run ya mkono bado inaweza kubadilisha idadi ya shards, files na budget.
- Kila shard hutuma hadi video 30 kwa HF commit (`--batch-size 30`); kundi la mwisho linaweza kuwa dogo ikiwa faili au muda hautoshi. Shard state huingia kwenye commit hiyo hiyo; merge/checkpoint ni commits za metadata, si makundi ya video 30.
- `ENABLE_CONVERSION`, idhini za items, blocklist, secrets na settings za HF zilizopo bado zinatumika. Kazi haiwashi conversion wala kubadilisha ruhusa za dataset yenyewe.
- Video 30 husubiri pamoja kwenye diski kabla ya upload; faili kubwa zinaweza kuzidi nafasi ya runner. Hakiki ripoti ya shard kwenye Actions.
