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
`/adult`, `/wakubwa` hazifunguliwi. Kila rekodi inakaguliwa kwa metadata yake (type, category/genre, age_rating, flags, title, URL); navigation haihesabiwi. Kwa vyanzo visivyo Exom, 18+/adult → `excluded` (hakuna force include; inashinda approval yoyote). Kwa vyanzo visivyo Exom, rating tupu/inayokinzana/isiyotambulika → `needs_review`. Kwa Exom (`source_provider=exom_catalog`), age_rating/age_ratings hazizuii rekodi: 18+, PG, PG-13, R, rating tupu au zinazokinzana zinakubalika. Flags na adult markers kwenye title/genre/URL bado hukaguliwa. Salama = `source_regular`, **si** `content_verified`. Majina ya faili/folder zenye adult marker huzuiwa. Item ikiwa excluded baadaye: inaondolewa kwenye `manifest/serving.json` mara moja na `reports/purge_report.json` inaorodhesha MP4 zilizopo; **hakuna kufuta bila idhini yako tofauti**.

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
- Google Drive inaendelea kutumika. Pia zinatambuliwa links za HTTPS zinazoishia `.avi`, `.mp4`, `.m3u8` (HLS) na `https://swamedia.co.tz/api/swahilicinema.php?slug=<slug>&action=download`; jina la faili hutokana na `slug` ikiwa njia haina `.mp4`.
- Host ya msingi ni `swamedia.co.tz`; hosts nyingine huongezwa kwa `SWAMEDIA_MP4_HOSTS` (majina yaliyotenganishwa kwa koma). Msimbo pia unaruhusu hosts zinazoishia `.wasabisys.com`, hata zikitolewa moja kwa moja; si kwa redirect pekee.
- Links zisizo Drive, AVI, MP4 au HLS inayotambuliwa → `unsupported_source`. Upakuaji wa MP4 unakagua HTTPS, anwani za IP za umma, kila redirect, Content-Type na alama ya `ftyp`; hakuna cookies wala njia ya kupita ruhusa za chanzo.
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

## 8. Catalog ya Exom na AVI / MP4 / HLS

Workflows zote mbili hutumia catalog ya Exom pekee kwa discovery; API ya orodha ya SwaMedia haitumiki:
`https://exom-cdn.b-cdn.net/app_catalog.json?v=%00%00%00%00%00%002`.
CLI ya ndani: `--catalog-url <URL>` au mazingira `SWAMEDIA_CATALOG_URL`.
IDs za rekodi za catalog huanza `exom-`.
`is_series`, `genres`, `dj`, `age_rating` na `updated_at` hutafsiriwa bila kubuni rating au episode number.
Rekodi ambazo `is_published` si true hazikusanywi. Chanzo kikishindwa, run inasimama; haitumii catalog pungufu kubadilisha serving manifest.

- AVI na MP4: HTTPS yenye host iliyoruhusiwa, kila redirect hukaguliwa; ukaguzi wa signature (`RIFF/AVI` au `ftyp`) kabla ya ffprobe/ffmpeg. Output bado ni MP4 H.264/AAC +faststart.
- HLS: VOD yenye `#EXT-X-ENDLIST`, master variant ya kwanza, segments na init map hupakuliwa kwenye faili za muda za ndani; ffmpeg/ffprobe zinaruhusiwa kutumia protocol ya `file` pekee. Kila URI na redirect hukaguliwa. Live, encryption/DRM na audio/subtitles za URI tofauti hukataliwa bila bypass.
- Hosts zilizoongezwa: `exom-cdn.b-cdn.net` na `vz-396d4e2a-816.b-cdn.net`; hosts nyingine ziwekwe katika GitHub variable `SWAMEDIA_MP4_HOSTS` (koma). `SWAMEDIA_MAX_MP4_BYTES` inapitishwa na workflows zote (default 4 GiB), ikijumuisha jumla ya resources za HLS.
- Kizuizi cha umri kimeondolewa kwa Exom pekee; age rating hubaki kama metadata. Review/approval, adult flags/markers zisizo kwenye age rating, `ENABLE_CONVERSION` na private-HF guard havijaondolewa. Series isiyo na namba halisi za episodes inabaki `needs_review`; playlist moja haimaanishi series nzima imepatikana.
- Anza Actions → swamedia-converter → `discover`. Mabadiliko haya hayaendeshi convert wala kupakia video moja kwa moja. Upakuaji wa video za catalog na upload ya HF vinahitaji ukaguzi halisi wa mmiliki.

Majaribio mapya: `python -m pytest -q tests/test_catalog_media.py`. Yanajumuisha HLS fixture inayobadilishwa kuwa MP4 halisi, AVI signature, metadata/IDs, host/redirect guards na rejection ya live/encrypted playlists.

## 9. Kurejesha tasks zilizotayari kwenye manifest

Actions → **restore-manifest** → Run workflow hurejesha `state/tasks.json` na shards zilizobaki (10/20 au makundi mengine) katika `manifest/serving.json` ya **jaynes-studio/movie2**. Haitabadilisha tasks, haitapakua video, haitafanya conversion, haitakusanya SwaMedia, wala kuandika D1. Inahitaji `HF_TOKEN` au token sahihi kutoka `HF_REPOS`/`HF_TOKENS` yenye ruhusa ya dataset hiyo; dataset iliyo public bado inahitaji sharti lililopo `HF_ALLOW_PUBLIC=true`. Haibadilishi visibility.

Video za zamani zenye IDs za namba, `status=uploaded`, `ready=true`, njia sahihi na zisizo blocked hurejeshwa hata kama catalog mpya ni Exom pekee. Metadata ya manifest iliyopo hubaki; ikikosekana, title hutokana na jina halisi la faili, DJ hubaki unknown na type hukadiriwa kwa uwepo wa episode number. `repo` ya video hubaki ili isielekezwe kwenye dataset isiyo na video. Video mpya za Exom bado zinahitaji idhini; explicit exclusions na blocked tasks hazina bypass.

Njia za sync-d1, merge-shards na conversion checkpoints zinatumia generator hii pia. Majaribio: `python -m pytest -q tests`.


## 10. JAMBO MOVIES

Chanzo kipya ni `https://dl3.rizio1.com/api/`; kila request hutumia `X-Jambo-Version-Code: 26`.
`--sources jambo` hukusanya movies + series za JAMBO pekee; `--sources all` huunganisha Exom na JAMBO.
Default `--sources exom` inalinda workflows za zamani na kuzuia shards 20 kupiga JAMBO kwa wakati mmoja.
Movies/series hupaginate kwa limit=50 na offset+=50 hadi total_count. Movies hutumia external_video_url bila playback call.
Episodes hutumia series_id halisi, kisha video_id kwa playback.php, ikisoma Location ya redirect bila kuifuata.
Published si true => haiingii; makosa ya item/page yanaripotiwa bila kusimamisha vyanzo vingine.
Delay ni sekunde 0.3 kati ya API calls; mafanikio yanacache saa 4 ndani ya work/jambo (si ripoti za umma).
IDs zina prefix jambo-; media IDs na paths hutumia schema ile ile ya swamedia. Source ni JAMBO MOVIES; DJ haibuniwi.
Namba halisi za season/episode zinahitajika; missing/conflicting numbers husubiri review.
Kwa idhini ya mmiliki JAMBO isiyo na age_rating inaruhusiwa; explicit adult ratings, flags/markers na blocklist bado hushinda approval.
MP4 inapakuliwa moja kwa moja; HLS VOD inapakuliwa kwa guards zilizopo na ffmpeg huifanya MP4/remux inapowezekana.
Hosts uploadzote.online na storage.djmalogo.com zimeruhusiwa; unknown hosts, IP binafsi, DRM na live HLS havipitwi.
Manifest iliyopo huhifadhiwa; video mpya inaingia baada ya upload na ready verification tu.

Actions → **jambo-converter** → Run workflow: default convert, auto-approve kwa idhini ya mmiliki, max-files=100000,
batch-size=1 (diski haitunzi kundi kubwa), budget dakika 300. ENABLE_CONVERSION na secrets/settings za HF zilizopo lazima ziwe sahihi.
Workflow haina ratiba mpya; run inayofikia budget inaweza kuanzishwa tena na resume haitapakua uploaded/ready tena.
`python -m swamedia.cli --sources jambo --mode discover` haipakui wala kupakia video.
Majaribio: `python -m pytest -q tests`.
