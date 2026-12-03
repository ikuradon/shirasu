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

依存パッケージ・外部CDN・Webフォントはありません（素の HTML / CSS / ES modules）。
ブラウザから `wss://yabu.me` に直接つなぐので、手元でも本物の投稿が表示されます。
`data/licenses.md` は生成物です（git には入れません）。原本は `licenses/README.md` だけです。

| ファイル | 役割 |
| --- | --- |
| `index.html` / `style.css` | 1ページ。明暗テーマ（自動・ライト・ダーク）、スマホ幅対応 |
| `theme-init.js` | 描画前にテーマを当てる（CSP のためインラインにしない） |
| `logo.svg` | 仮のロゴ。ヘッダーとファビコンが使う。正式ロゴはこのファイルだけを差し替える |
| `app.js` | 通報の取得・解析・表示、絞り込み、詳細、稼働状況、出典の描画 |
| `js/relay.js` | 読み取り専用の Nostr クライアント（NIP-01、再接続つき）と NIP-19 の npub / note / nevent |
| `js/markdown.js` | licenses/README.md 用の小さな Markdown 描画（表・リンク・リスト） |
| `Dockerfile` / `nginx.conf` | 非 root・読み取り専用で動く nginx のイメージ。CSP とキャッシュの指定もここ |

## 最近の通報

- ボット `npub1qzqsm64qe0ju82kdlxk6ual5f57rcdfxt9kg9e6x0t8kjzgtlz6s3ufm9a`（NIP-05 `shirasu@yabu.me`）の
  kind 1 を直近72時間分取得し、`since=now` で購読し続けます。新着はカードの点滅と通知で示します。
- 種別は投稿の `t` タグ（`shirasu/reports/publication.py` の固定の語彙）から取り、色分けします。訓練は `#訓練`。
  サムネイルは `imeta` の URL（shirasu-images.yabu.me）です。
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
最新のイベントが15分より古い、またはまだ無いときは「不明」と表示します。
画像サービスは同じオリジンの `/healthz/images`（Traefik が画像サービスの `/healthz` につなぐ）を見ます。
200 なら正常、503 なら停止中、それ以外（経路がない等）は不明です。
「最終投稿」はリレーから読んだ最新の kind 1 の時刻です。

## 今後の課題

- 署名の検証: 今はリレーと公開鍵の一致を信頼し、イベントの署名（BIP-340）をブラウザで確かめていません。
  検証するなら `@noble/curves` などを同梱し（CDN は使わない）、検証できないイベントを捨てます。
- 正式ロゴへの差し替え（`logo.svg`）。
