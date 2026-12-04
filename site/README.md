# shirasu.yabu.me

しらすの紹介・最近の通報・稼働状況・出典と利用条件を1ページで案内する静的サイトです。
投稿本文には出典リンクを付けないので、このページの「出典と利用条件」が正式な案内です。
置き方は[配布・デプロイ](../docs/deployment.md#サイトshirasuyabume)にあります。

## 手元で見る

```sh
python3 site/build.py                        # licenses/README.md を site/data/licenses.md へ写す（唯一のビルド）
python3 -m http.server 8787 --bind 127.0.0.1 -d site
# http://127.0.0.1:8787/   ?theme=light / ?theme=dark でテーマ固定、?status=sample で稼働状況の見本
```

外部CDN・Webフォント・ビルドツールはありません（素の HTML / CSS / ES modules）。
同梱の外部コードは署名検証の `vendor/noble-secp256k1-3.2.0/` だけです（下記）。
ブラウザから `wss://yabu.me` に直接つなぐので、手元でも本物の投稿が表示されます。
SHA-256 に WebCrypto を使うので、https か `localhost` / `127.0.0.1` で開いてください。

テスト（固定データ、ネットワーク不要）: `node --test site/tests/`
`data/licenses.md` は生成物です（git には入れません）。原本は `licenses/README.md` だけです。

| ファイル | 役割 |
| --- | --- |
| `index.html` / `style.css` | 1ページ。明暗テーマ（自動・ライト・ダーク）、スマホ幅対応 |
| `theme-init.js` | 描画前にテーマを当てる（CSP のためインラインにしない） |
| `logo.svg` | 仮のロゴ。ヘッダーとファビコンが使う。正式ロゴはこのファイルだけを差し替える |
| `app.js` | 画面: 取得・表示、絞り込み、詳細、稼働状況、出典の描画 |
| `js/model.js` | 画面に依存しない処理: 投稿の解析、画像 URL の制限、稼働状況の判定、72時間の集計 |
| `js/verify.js` / `js/verifier.js` / `js/verify-worker.js` | イベントの形・ID・署名の検証（Web Worker で並列。Worker が5秒進まない・使えないときは本体で） |
| `js/feed.js` | 検証に通った投稿だけを ID ごとに集める処理と、過去のページの続き方 |
| `js/relay.js` | 読み取り専用の Nostr クライアント（NIP-01、再接続・ジッター・CLOSED の扱い）と NIP-19 |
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
  失敗したら再試行できます。上限より少ない EOSE だけを終わりとみなし、表示済みの同じ秒の投稿だけで
  上限が埋まったときは1秒さかのぼって続けます。
- 種別は投稿の `t` タグ（`shirasu/reports/publication.py` の固定の語彙）から取り、色分けします。訓練は `#訓練`。
  サムネイルは `imeta` の URL ですが、`https://shirasu-images.yabu.me` と旧 `https://shirasu-images.vercel.app` の
  URL だけを使い、それ以外（`javascript:`・`data:`・ほかのホスト）は描画前に捨てます。
- 絞り込み: 種別（複数選択）、訓練の除外/限定、本文検索、72時間の棒グラフで時間帯を選ぶ。
  種別・訓練・検索は URL の query に残るので共有できます。
- 詳細: 画像・本文・NMEA（コピー可）。「Nostr で開く」は `https://yabu.me/nevent1…`
  （リレーと投稿者のヒント付き）、「アプリで開く」は `nostr:nevent1…`。詳細は `#note1…` で直接開けます。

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

- 正式ロゴへの差し替え（`logo.svg`）。
