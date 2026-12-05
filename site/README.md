# shirasu.yabu.me

しらすの紹介・最近の通報・稼働状況・出典と利用条件を1ページで案内する静的サイトです。
投稿本文には出典リンクを付けないので、このページの「出典と利用条件」が正式な案内です。
置き方は[配布・デプロイ](../docs/deployment.md#サイトshirasuyabume)にあります。

## 手元で見る

```sh
python3 site/build.py                        # licenses/README.md と assets/brand のアイコンを site/data/ へ写す（唯一のビルド）
python3 -m http.server 8787 --bind 127.0.0.1 -d site
# http://127.0.0.1:8787/   ?theme=light / ?theme=dark でテーマ固定、?status=sample で稼働状況の見本、
#                          ?map=sample で通報マップの見本（tests/fixtures/map-sample.json。手元専用でイメージには入らない）
```

外部CDN・Webフォント・ビルドツールはありません（素の HTML / CSS / ES modules）。
同梱の外部コードは署名検証の `vendor/noble-secp256k1-3.2.0/` だけです（下記）。
ブラウザから `wss://yabu.me` に直接つなぐので、手元でも本物の投稿が表示されます。
SHA-256 に WebCrypto を使うので、https か `localhost` / `127.0.0.1` で開いてください。

テスト（固定データ、ネットワーク不要）: `node --test site/tests/`
`data/licenses.md` は生成物です（git には入れません）。原本は `licenses/README.md` だけです。
`data/icon-512.png`・`data/icon-1024.png` も生成物で、原本は `assets/brand/` です。イメージでは `/icon-512.png`・`/icon-1024.png` で配信し、
ボットの Nostr プロフィール画像（kind 0 の `picture`）が使います。名前を変えないので、キャッシュは1日（ほかは5分）です
（アイコンのパスへの応答は、ファイルが無い 404 を除いて1日。Range 付きの 206・304・範囲外の Range の 416 も含みます。
404 は5分なので、出し忘れが1日残ることはありません）。

ヘッダーのロゴとファビコンも `assets/brand/` から `build.py` が `data/` に写し、イメージでは同じ名前で配信します
（キャッシュは5分。サイトに独自のロゴは置きません）。ロゴを直すときは `assets/brand/` を作り直すだけです。

| 配信するパス | 原本（`assets/brand/`） | 使うところ |
| --- | --- | --- |
| `/icon.svg` | `icon.svg` | ヘッダーのロゴ（44px）。Nostr のプロフィール画像と同じ絵を CSS で円く切り抜き、投稿画像の隅の透かし（`watermark.svg`）と同じ形（濃紺の円に吹き出し・しらす・衛星の電波）にする。濃紺の地を持つので明暗どちらのテーマでも読める（円の縁に `--line` の細い線を引き、暗いテーマでも輪郭が見える）。38px では衛星が小さいので 44px。`watermark.svg` は全体が半透明なのでヘッダーには使わない |
| `/favicon.ico` | `favicon.ico` | ファビコン（16・32・48px）。`<link rel="icon">` の無いクライアントも `/favicon.ico` を取りに来る |
| `/favicon.svg`・`/favicon-32.png`・`/favicon-16.png` | 同じ名前 | ファビコン（`<link rel="icon">`） |
| `/apple-touch-icon.png` | `apple-touch-icon.png` | iOS のホーム画面（180px、`<link rel="apple-touch-icon">`） |

- 同じ URL のまま絵を差し替えても、ブラウザ・CDN の HTTP キャッシュで最大1日、さらに Nostr クライアントが独自に持つ
  画像のキャッシュでそれ以上、古い絵が見え得ます。すぐ替えたいときは Cloudflare でその URL を purge します
  （クライアント側のキャッシュは消せません）。
- プロフィールの `picture` を新しい URL に変える前に、その URL が 200 の PNG を返すことを確かめます
  （新しいイメージを出した後で `curl -sS -o /dev/null -w '%{http_code} %{content_type}\n' https://shirasu.yabu.me/icon-1024.png`
  が `200 image/png`）。404 の URL を出すと、クライアントがその失敗を覚えて当分アイコンを出さないことがあります。

| ファイル | 役割 |
| --- | --- |
| `index.html` / `style.css` | 1ページ。明暗テーマ（自動・ライト・ダーク）、スマホ幅対応 |
| `theme-init.js` | 描画前にテーマを当てる（CSP のためインラインにしない） |
| `app.js` | 画面: 取得・表示、絞り込み、詳細、稼働状況、出典の描画 |
| `js/model.js` | 画面に依存しない処理: 投稿の解析、画像 URL の制限、稼働状況の判定、72時間の集計 |
| `js/verify.js` / `js/verifier.js` / `js/verify-worker.js` | イベントの形・ID・署名の検証（Web Worker で並列。Worker ごとに見張り、5秒答えない・壊れた Worker の分は本体で） |
| `js/feed.js` | 検証に通った投稿だけを ID ごとに集める処理と、過去のページの続き方 |
| `js/relay.js` | 読み取り専用の Nostr クライアント（NIP-01、再接続・ジッター・CLOSED の扱い）と NIP-19 |
| `js/map.js` / `js/map-model.js` / `js/topo.js` | 通報マップ: SVG の描画と操作 / タグ（書式 v1）の読み取りと区域の対応 / TopoJSON の展開と投影 |
| `map/` | 地図の区域データ（生成物。`tools/assets/prepare_site_map.py` で作る。下記） |
| `js/markdown.js` | licenses/README.md 専用の小さな Markdown 描画（表・リンク・リスト）。範囲はテストで固定 |
| `vendor/noble-secp256k1-3.2.0/` | BIP-340 署名検証（同梱、下記） |
| `tests/` | `node --test` のテストと固定データ（実際の投稿）。イメージには入れない |
| `Dockerfile` / `nginx.conf` | 非 root・読み取り専用で動く nginx のイメージ。CSP とキャッシュの指定もここ |

## 最近の通報

- ボット `npub1qzqsm64qe0ju82kdlxk6ual5f57rcdfxt9kg9e6x0t8kjzgtlz6s3ufm9a`（NIP-05 `shirasu@yabu.me`）の
  kind 1 を、1つの購読で直近72時間分から読み始め、そのまま新着も受け取ります。
  yabu.me（strfry）は REQ の `limit` を500までに切るので、どの要求も500以下にします。最初の答えが500件に達したら、
  72時間が埋まるまで500件ずつさかのぼります（最大4ページ）。
  履歴の読み込み中に出た投稿も落としません。EOSE の後と再接続のたびに、購読の開始時刻を
  最新の投稿の2分前へ進め、重複は ID で除きます。新着はカードの点滅と通知で示します。
- それでも72時間の一部しか読めなかったときは、グラフのその部分を斜線（未取得）にします。
  リレーが応答しない・購読を断った（CLOSED）ときは、「通報なし」と区別して画面に出します。
  「さらに読み込む」は `until` を最古の投稿と同じ秒から取り直し（同じ秒の投稿を落とさない）、
  失敗したら再試行できます。上限より少ない EOSE だけを終わりとみなします。
  次のページの位置は検証に通った投稿の時刻だけで決めます（リレーが返した未検証の時刻では進めません。
  満杯のページに検証に通った投稿が1件もなければ再試行にします）。1つの秒だけで上限が埋まったときは、
  その秒の残りを読めないので1秒さかのぼって続け、その秒を「一部未取得」（点線の棒と注記）として示します。
- 種別は投稿の `t` タグ（`shirasu/reports/publication.py` の固定の語彙）から取り、色分けします。訓練は `#訓練`。
  サムネイルは `imeta` の URL ですが、`https://shirasu-images.yabu.me` と旧 `https://shirasu-images.vercel.app` の
  URL だけを使い、それ以外（`javascript:`・`data:`・ほかのホスト）は描画前に捨てます。
- 絞り込み: 種別（複数選択）、訓練の除外/限定、本文検索、72時間の棒グラフで時間帯を選ぶ。
  種別・訓練・検索は URL の query に残るので共有できます。
- 詳細: 画像・本文・NMEA（コピー可）。「Nostr で開く」は `https://yabu.me/nevent1…`
  （リレーと投稿者のヒント付き）、「アプリで開く」は `nostr:nevent1…`。詳細は `#note1…` で直接開けます。

## 通報マップ

「最近の通報」の中の地図に、受信機が投稿に付ける機械が読めるタグ（[仕様](../docs/specification.md#機械が読めるタグ)、書式 v1）から
区域・震源・台風の進路・火山・自治体情報の楕円を描きます。外部の地図タイル・ライブラリは使わず、同梱の区域データを SVG で描くので、
CSP は今のまま（同じオリジンだけ）です。

- 対象: 上の絞り込み（種別・訓練・検索）に合う投稿のうち、地図の期間（6・24・72時間）とスライダーの時刻までのもの。
  タグのない以前の投稿は下の一覧にだけ出し、地図には出しません（件数を地図の下に出します）。
- 色: 通報の種類ごと（一覧のカードと同じ色）。同じ区域を複数の投稿が名指ししたら新しい方の色。取消・解除は薄い点線、
  区域ラベルを省略した投稿（`["truncated","1"]`）は残った `area` などで描き、府県しか残っていなければ破線にします。
- 区域や印を押すと、その区域を名指しした通報の一覧（強さのコード・広域から広げたものか）が出て、押すと詳細を開きます。
  区域は Tab 順に入れず（数百になりうる）、地図の横の「描いた区域と印」の一覧から同じものをキーボードで選べます。
  ライブ更新で描き直しても、選択と一覧のフォーカスは保ちます。読めなかった地図のデータは、地図の上に出して再試行できます。
- 描いた件数は、実際に形や位置を描けた投稿で数えます（形のない区域・地図の範囲外は一覧だけ）。
  数値は書式 v1 の形と範囲で確かめ、外れるもの（半長軸 1,000 km を超える楕円など）は描きません。
- 洪水予報河川の流路は、元データの再配布の許諾が未確認のまま、運用者の判断で配布しています（`vendor/jma/preview/FLOOD_NOTICE.txt`）。
- 広域コード（緊急地震速報の地方・気象の府県単位・海上・津波の広域）は `map/groups.json` で中の区域に広げ、同じ境界で描きます。
- 拡大: ＋／－ボタン、Ctrl（⌘）＋ホイール、2本指。拡大中はドラッグで移動。拡大していないときは縦のスクロールを妨げません。
- 地図のデータは地図が画面に入ったときに読みます（府県・緊急地震速報・気象・海上・津波・陸地・広域・火山、gzip で約 93 KB）。
  市町村（府県ごと、gzip で中央値 約 8 KB・最大 約 48 KB）と洪水予報河川（gzip で約 29 KB）は、それを名指しした投稿があるときだけ読みます。

### 地図のデータ（`map/`）

```sh
npm ci --prefix tools/assets/site-map           # 開発時だけ: mapshaper 0.6.121 と依存を package-lock.json のとおりに
python3 tools/assets/prepare_site_map.py         # vendor/jma/ と vendor/natural-earth/ から site/map/ を作り直す
python3 tools/assets/prepare_site_map.py --check # 作り直して、入っているものと1バイトずつ比べる（CI でも実行）
```

区域コードは先に受信機のタグと同じ書式 v1 に揃えます（市町村・政令市の区は7桁、気象の区域は6桁、洪水は12桁、ほかは0を補わない10進）。
揃えた後に同じコードになる区域や、簡略化で消える区域があれば止まります。すべて一時ディレクトリで作って確かめてから、
前の生成物（前の `manifest.json` が並べるファイル）だけを置き換えます。洪水の河川は別の層で、`--without-flood` で外せます。
元データの SHA-256・設定・各ファイルの SHA-256 は `map/manifest.json` にあり、テスト（`tests/map.test.mjs`、
`tests/assets/test_site_map_assets.py`）が照合します。出典は「出典と利用条件」（`licenses/README.md`）と地図の下に出します。

| ファイル | 内容 |
| --- | --- |
| `base.json` | 府県・緊急地震速報の区域・府県予報区と一次細分（境界を共有する1つの TopoJSON） |
| `marine.json` / `tsunami.json` / `flood.json` / `land.json` | 地方海上予報区 / 津波予報区（線、簡略化なし）/ 洪水予報河川（線、許諾未確認のまま運用者の判断で配布）/ 周りの陸地 |
| `city/01.json`〜`47.json` | 府県ごとの市町村と政令市の区（DCX のコード） |
| `groups.json` / `volcano.json` | 広域コードとその中の区域 / 火山の位置（経度・緯度・名前） |

## 稼働状況

受信機は5分ごとに、ボットの鍵で置き換え可能なイベントを `wss://yabu.me` に出します（受信機側は別に実装）。
ページは投稿と同じ接続でこれを読みます。

- kind `30078`、タグ `["d", "shirasu/status"]`、`created_at` が状態の時刻
- content は次の JSON だけ:

```json
{"state": "ok", "last_received_at": 1796330100, "pending": 0, "version": "r8"}
```

| 項目 | 内容 |
| --- | --- |
| `state` | `ok` / `degraded` / `down` のどれか。ほかの値のイベントは無視する |
| `last_received_at` | QZQSM を最後に受信した時刻（Unix 秒、分に切り捨て） |
| `pending` | 署名済みで未送信の投稿の件数 |
| `version` | 受信機の版（例 `r8`） |

内部のエラー文・ホスト名・アドレス・鍵の情報は入れません。
最新のイベントが15分より古い、またはまだ無いときは「不明」と表示します。判定はこの端末の時計によります。
端末の時計より5分を超えて先の時刻のイベント（と `last_received_at`）は使いません（時計のずれの許容幅）。
画像サービスは同じオリジンの `/healthz/images`（Traefik が画像サービスの `/healthz` につなぐ）を見ます。
200 なら正常、503 なら停止中、それ以外（経路がない等）は不明です。1分ごとに確かめ、確認した時刻を出します。
「最終投稿」はリレーから読んだ最新の kind 1 の時刻です。

## 署名の検証

リレーが返したものをそのまま信じず、通報（kind 1）と稼働状況（kind 30078）の両方で、表示の前に確かめます。

1. 形: `id`・`pubkey`・`sig` が小文字 hex の決まった長さ、`created_at`・`kind` が整数、`tags` が文字列の配列、大きさの上限
2. 公開鍵がボットのもの、kind（と稼働状況は `d` タグ）が期待どおり
3. `id` を NIP-01 の直列化から再計算（WebCrypto の SHA-256）
4. BIP-340 の Schnorr 署名

どれかに通らないイベントは捨て、件数を画面に出します（「署名を確認できず除外」）。形の悪いイベントで描画や購読は止まりません。
ID を占めるのは検証に通ったイベントだけです。同じ ID の候補は、署名対象（tags を含む）と署名がすべて同じものを除いて
それぞれ検証するので、先に届いた偽のコピーが本物を隠すことはありません。

検証には [@noble/secp256k1](https://github.com/paulmillr/noble-secp256k1) 3.2.0 を同梱しています（依存なしの1ファイル、MIT）。
npm の `@noble/secp256k1@3.2.0` の tarball（integrity `sha512-Z3ZAWOTxJ0EuTuZTi7Y69iK7GgrLHh8sgm45lVDhg/b3Nk1TpAiKhick2KkZisHuupeepSkyIydN/J459SdX1w==`）から、
`package/index.js` と `package/LICENSE` を変更せずに写しました。

| ファイル | SHA-256 |
| --- | --- |
| `vendor/noble-secp256k1-3.2.0/index.js` | `ba5aadb469e9208f2da1c9878ab6bb93d2c894f84e6c7ebf9dbf9462741b9fb7` |
| `vendor/noble-secp256k1-3.2.0/LICENSE` | `394c2e6e5552e5dba202bee6390b9d6aa2754d657f5b9869e83b3d265a315501` |

テストがこのハッシュと README の記載を照合します。更新するときは、新しい版のディレクトリに写し、
`js/verify.js` の import・テストのハッシュ・この表を一緒に変えます。

## 今後の課題

