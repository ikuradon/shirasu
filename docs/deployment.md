# 配布・デプロイ

画像サービスを先に公開し、その版を確認してから受信機を切り替えます。
通常ソースの画像パッケージはv1〜v4、v5〜v7は正式候補パッケージで提供します。
環境変数だけを変更して通常ビルドにv5〜v7を指定することはできません。

## GitHub Actions

| 起動条件 | 結果 |
| --- | --- |
| PR・mainへのpush | 回帰テスト。画像イメージをコンテナで起動し、`/healthz`と署名URLの描画を確認。[サイト](#サイトshirasuyabume)をビルドし、イメージを読み取り専用で起動してヘッダーと出典ファイルを確認 |
| `images-v*`タグ、または正式公開workflowの手動実行 | 受信機はARM64、画像はAMD64のrunnerで検証したイメージをGHCRへ保存し、別runnerで復元を確認 |

正式イメージは、受信機`shirasu-receiver`が`linux/arm64`、画像`shirasu-images`が`linux/amd64`です。
`release.json`の`platform`は受信機の値で、イメージごとの値は`platforms`にあります。`platforms`のない`images-v5-r3`以前は、両方とも`linux/arm64`です。`latest`は復元確認を通った最新の正式版を指し、mainのHEADではありません。
本番の取得にはReleaseの`release.json`に記録されたdigestを使います。
GitHub Releaseにはmanifest・検証結果（ARM64は`public-verification.tar.gz`、画像のAMD64は`public-verification-amd64.tar.gz`）・復元結果を保存します。期限付きActions artifactは正式保管の代用にしません。

### 初回設定

GHCR packageを対象repositoryへリンクし、公開設定を確認します。workflowは既存packageの可視性を自動変更しません。

本番のNostr鍵・画像署名鍵をGitHub Actionsへ登録する必要はありません。CIは使い捨ての検証用画像鍵を使います。

### 公開

1. mainをpushし、`Tests`の成功を確認する。
2. `Publish verified image release`をmainで手動実行し、未使用の配布タグ（例:`images-v5-r4`）を指定する。
3. 受信検証・AMD64の画像検証・保管・復元の各jobの成功を確認する。
4. Release assetsとGHCRの固定digestを確認してから、[画像サービス](#画像サービスの自前ホストdocker-compose)と受信機を更新する。

検証済みcommitへ新しいタグを付けてpushしても同じworkflowが動きます。
既存タグ・Releaseは上書きしません。`-rN`は配布改訂であり、描画URLの版とは別です。
同じ描画版を使うには既存URLの出力と署名の互換性を維持する必要があります。

公開の途中で失敗した配布タグはdraft Releaseとして予約されたまま残るため、次の実行には新しいタグを指定します。公開ステップの`docker push`と`docker pull`、復元jobの匿名pullの確認と`latest`の付与は、失敗すると合計3回まで試し（全体の時間に上限あり）、失敗の理由を認証情報を伏せてjobのログに表示します。

## 受信機へ取得

操作は対象Releaseの`source_commit`に対応するcheckoutで行います。
2026-12-06のリポジトリの作り直しより前のReleaseでは、`source_commit`が作り直し前のSHAです（[作り直し前のSHAとの対応](#作り直し前のshaとの対応)）。
過去の配布物には、その当時のヘルパーとコマンドを使用してください。
復元先は掃除対象の`dist/`ではなく、保持する新規ディレクトリにします。

```sh
release_tag=images-v5-r3
release_dir="$PWD/state/releases/$release_tag"
mkdir -p "$release_dir/metadata"
gh release download "$release_tag" --repo OWNER/REPO \
  --pattern release.json --pattern candidate-manifest.json \
  --dir "$release_dir/metadata"
python3 -m tools.release.restore_release_candidate \
  --release "$release_dir/metadata/release.json" \
  --manifest "$release_dir/metadata/candidate-manifest.json" \
  --output "$release_dir/candidate"
```

復元はdigest・image ID・全ファイルを照合します。アプリの起動は行いません。
`release.json`の`images.receiver.image_id`を使ってCompose設定を生成します。

```sh
python3 -m tools.release.prepare_release_compose \
  --bundle "$release_dir/candidate" --image '<receiverの完全image ID>' \
  --output "$release_dir/compose.release.yaml"
```

`.env`の`COMPOSE_FILE`へ **base → 既存host override → 公開用設定** の順で登録します。
追加のComposeファイルがある場合も保持し、project名・DB volumeを変えないでください。
リポジトリのファイル（`compose.yaml`など）は相対パスでも絶対パス（`/opt/shirasu/compose.yaml`など）でも構いません。

```dotenv
COMPOSE_FILE=compose.yaml:compose.override.yaml:/absolute/path/to/compose.release.yaml
```

固定設定は受信・監視・バックアップを同じimage IDへ揃え、通常ビルドやpullへの代替を禁止します。
`docker compose config --quiet`で合成を確認します。設定全体には鍵が入るため画面へ出さないでください。

### 非rootのイメージへの更新

この変更を含む版から、受信機のイメージは非root（UID/GID 10001）で動きます。rootで動いていた版からの更新では、
新しい版を起動する前に既存のvolumeと`backups/auto/`の所有者を変えます（[非rootへの移行](operations.md#非rootへの移行)）。
下の設定の移行が済んでいなければ、同じ作業で続けて行えます。

### config.pyからの移行

この変更を含む版からは、受信機の設定を`.env`と`secrets/`のファイルで渡します（[運用の「設定」](operations.md#設定)）。
`config.py`は移行期間だけ読まれ、起動時に非推奨の警告が出ます。版の更新と設定の移行は別に行います。

1. まず`config.py`のまま、上の手順で新しい版へ更新し、今までどおり動くことを確かめる。
2. 次に、[移行手順](operations.md#configpyから環境変数への移行)で秘密鍵を`secrets/`へ、そのほかを`.env`へ移す。
   `compose.secrets.yaml`は`COMPOSE_FILE`の`compose.yaml`の直後に置く。

```dotenv
COMPOSE_FILE=compose.yaml:compose.secrets.yaml:compose.override.yaml:/absolute/path/to/compose.release.yaml
```

切り戻すときは（同じ版でも旧版でも）、控えの`config.py`と`.env`（`COMPOSE_FILE`・画像の署名鍵を含む）の両方を戻します（[切り戻し](operations.md#configpyから環境変数への移行)）。

## 画像の設定と切替

画像専用の32 bytes以上の秘密鍵を用意し、Nostr秘密鍵とは分けます。
画像サービスの環境変数はkey-idとhex鍵のJSONです。

```dotenv
SHIRASU_IMAGE_KEYS={"k1":"<64桁以上のhex鍵>"}
```

受信側の`.env`へ同じ画像鍵を設定します。ファイルの権限は600にします。
署名鍵は`.env`の代わりに`secrets/shirasu_image_signing_key`（[`secrets/`](../secrets/README.md)）でも渡せます。

```dotenv
SHIRASU_IMAGE_BASE_URL=https://<画像サービスのドメイン>
SHIRASU_IMAGE_KEY_ID=k1
SHIRASU_IMAGE_SIGNING_KEY=<同じhex鍵>
SHIRASU_IMAGE_VERSION=v5
SHIRASU_IMAGE_ENCODING=w1
```

先頭3項目がすべて空なら画像は無効、一部だけの設定はエラーです。
`SHIRASU_IMAGE_VERSION`は新しく作る画像URLの版です（未設定時は`v1`）。`v6`はv5の画像の右下にロゴを入れた版で、
`w1`（WebP）も使えます。`v7`はv6の海上警報を種類で色分けし、前回の発表との差を示す版で（ほかの画像はv6と同じ）、
`w1`も使えます。v6・v7へ切り替える前に、その版を含むリリースの画像サービスが公開されていることを確かめます。
originはHTTPSでパス・queryを含めません。鍵を変更する場合、旧URLに必要な検証鍵も画像サービスへ残します。

1. 公開画像の`/healthz`と正規署名URL、旧版URLの取得を確認する。
2. [バックアップ](operations.md#バックアップ)を作成・検証する。
3. 固定Compose設定を適用し、再起動する。
4. 状態・受信・配送・新規画像URLを確認する。

```sh
docker compose config --quiet
docker compose up -d --no-build --pull never shirasu metrics backup
docker compose exec -T shirasu python -m shirasu --status --format text
```

## 画像サービスの自前ホスト（docker compose）

画像サービスはamd64のホストでコンテナとして動かします。
描画は閲覧時に毎回行い、画像は保存しません。鍵が同じなら、既存URLのパスはそのまま使えます。
イメージはReleaseの`release.json`にある`images.renderer.reference`（固定digest）を使います。

amd64で描いた画像は、以前のarm64版と一部の地図でピクセルがわずかに違います（線や文字の縁）。
URLと内容は同じですが、以前に配信したものとバイト・ETagは一致しません。

`--serve`は既定で`127.0.0.1`だけで待ち受けます。コンテナでは`--host 0.0.0.0`を指定し、
公開はホストのループバックに限ってリバースプロキシ（またはトンネル）から届けます。

```yaml
services:
  images:
    image: ghcr.io/ikuradon/shirasu-images@sha256:<digest>
    command: [python, -m, image_service, --serve, --host, 0.0.0.0, --port, '8080']
    environment:
      SHIRASU_IMAGE_KEYS: ${SHIRASU_IMAGE_KEYS}
    ports: ['127.0.0.1:8080:8080']
    cpus: 1.5
    mem_limit: 1g
    restart: unless-stopped
    # Since the non-root images: UID/GID 10001, caches only in /tmp.
    user: '10001:10001'
    read_only: true
    cap_drop: [ALL]
    security_opt: [no-new-privileges:true]
    tmpfs: [/tmp]
```

- イメージは非rootのUID/GID 10001で動き、書き込むのは`/tmp`のキャッシュ（matplotlib・fontconfig）だけです。
  上の例のように読み取り専用・権限なしで動かせます（CIでこの条件で起動・`/healthz`・署名URLの描画を確認しています）。
  状態を持たないので、以前のrootのイメージからの更新は再作成だけです。Traefikの経路・ポートは変わりません。

- `SHIRASU_IMAGE_KEYS`は[上記](#画像の設定と切替)と同じJSONです。旧URLに必要な鍵も残します。
- 描画は1枚数秒のCPUを使います。受信機と同じホストでは、`cpus`・`mem_limit`で受信側の余裕を残します。
- `--serve`は待ち受けを始めるとすぐ、裏で全版の地図データを読み込みます（amd64で約15〜25秒）。
  終わるまで`/healthz`は`503`（`renderer is loading map data`、`Retry-After: 10`、no-store）を返します。
  画像のURLにはその間も答え、読み込み中と読み込み後で同じバイトとETagを返します（リリース検証で確認）。
  読み込みの区切りを待ってから描くので、以前の起動直後と同じくらいかかります。
  読み込みに失敗したときはログに理由を出し、`/healthz`が503のままになります。起動から1分ほどの503は異常ではありません。
- メモリ（コンテナのcgroup、amd64）は、本番（images-v5-r8、`mem_limit: 1g`）で読み込み直後 約780MiB（778MiB）、
  いろいろな版の画像が混ざる負荷でピーク 約815MiB（814MiB）、定常 約690〜700MiBで、強制終了（OOM）は0回でした。
  リリース前の測定（`--memory=1g`、v1〜v4の5件とv5の19件のURLを順に3周、続けて8並列で2周）では、
  読み込み後 約650MiB、順の描画で約675MiB（ピーク約755MiB）、8並列で約710MiB（ピーク約800MiB）でした。
  描画のたびに図の循環参照を回収してglibcのヒープを返し（`/healthz`や4xxでは行いません）、
  glibcのアリーナを1つにし、v5の区域の形のキャッシュを8MiBにしています。アリーナを分けたままだと、
  8並列の待ちで描画の一時メモリが重なり、1GiBのコンテナが強制終了しました（変更前のコードでも同じ）。
  数値は上の条件での測定です。違う種類の画像が続けて来る場合や、将来の版の追加で増えることがあります。
  描画は1プロセスで行い、プロセスを増やすとその数だけメモリが要ります。
- 上の例のようにコンテナのhealthcheckを置かなければ、Traefikは起動直後から振り分けます。
  `/healthz`のhealthcheckを置く場合は`start_period`を60秒以上にしてください。Traefikはhealthcheckのある
  コンテナを`healthy`になるまで経路から外すので、バックエンドが1つだと再作成のたびに読み込みの間（約20秒）
  Traefikが404を返します。Cloudflareは既定で、ヘッダのない404を3分キャッシュします
  （画像URLの拡張子`.png`・`.webp`はキャッシュ対象）。Cloudflareでは`/healthz`をキャッシュの対象外にし、
  画像URLは404と5xxをエッジに保存しない設定（Cache RulesのステータスコードごとのTTLで`no-store`）にしてください。
- 全8枠が描画で埋まると、`/healthz`も空きを待ちます（8並列の測定で中央値約1秒、最大約15秒）。
  healthcheckの`timeout`はこれより長くします。
- 描画は1枚ずつ順に行います。`--serve`は同時8接続まで受け付け（待ち行列16、読み書きの待ち30秒）、
  空き枠があれば描画中も`/healthz`に答えます。条件付きGETも描画してから304を返すので、
  多数の同時取得はプロキシ側でも制限します。
- リバースプロキシでHTTPSを終端し、手前にCDNのキャッシュを置きます。画像の応答は
  `Cache-Control: public, max-age=31536000, immutable`なので、そのまま従えば1つのURLの描画はほぼ1回です。
  `/healthz`とエラー応答は`no-store`です。
- URLには通報の内容が入ります。アプリはアクセスログを出しません。プロキシのログにも注意します。

切り替える前に、公開ドメイン（リバースプロキシ経由）で次を確認します。

1. `/healthz`が200を返す。
2. 保存済みの投稿から、現在の版（v5のWebP）と旧版（v1〜v4のPNG）の画像URLをそれぞれ取得でき、
   `Content-Type`と`Cache-Control: public, max-age=31536000, immutable`が付く。
3. CDNを置く場合、同じURLの2回目の取得がキャッシュのHITになる（例：Cloudflareは`cf-cache-status: HIT`）。

```sh
curl -sS -o /dev/null -D - https://<新しいドメイン>/healthz
curl -sS -o /dev/null -D - https://<新しいドメイン>/<保存済みの画像URLのパス>
```

確認できたら、受信側の`.env`の`SHIRASU_IMAGE_BASE_URL`を新しいドメインに変え、受信サービスを再作成します。

旧Vercelドメインは関数を持たないリダイレクト専用のデプロイにし、同じパスで新しいドメインへ転送します。

```json
{"redirects": [{"source": "/(.*)", "destination": "https://<新しいドメイン>/$1", "permanent": true}]}
```

## サイト（shirasu.yabu.me）

紹介・最近の通報・稼働状況・出典と利用条件のページです（[site/](../site/README.md)）。
静的ファイルだけで、通報と稼働状況はブラウザが`wss://yabu.me`から直接読み、ID と署名をブラウザで確かめてから表示します。
サーバー側に状態や鍵はありません。
イメージは非rootのnginx（UID 101、ポート8080）で、読み取り専用で動きます。CIはこの条件で起動とヘッダーを確かめます。

GHCRには公開していないので、置き場所で取得したcheckoutからビルドします。

```sh
git -C <checkout> checkout <commit>
python3 <checkout>/site/build.py          # licenses/README.md と assets/brand のアイコン・ロゴ・ファビコンを site/data/ へ写す
docker build -t shirasu-site:<commit> <checkout>/site
```

`/opt/shirasu-site/compose.yaml`の例です。`<…>`は既存のTraefikの設定（画像サービスのラベル）に合わせます。

```yaml
services:
  site:
    image: shirasu-site:<commit>
    restart: unless-stopped
    read_only: true
    tmpfs: [/tmp]                 # nginxのpidと一時ファイルだけ
    cap_drop: [ALL]
    security_opt: [no-new-privileges:true]
    mem_limit: 64m
    networks: [<Traefikのnetwork>]
    labels:
      traefik.enable: 'true'
      traefik.http.routers.shirasu-site.rule: Host(`shirasu.yabu.me`)
      traefik.http.routers.shirasu-site.entrypoints: <websecure>
      traefik.http.routers.shirasu-site.tls: 'true'
      traefik.http.routers.shirasu-site.tls.certresolver: <certresolver>   # *.yabu.me の証明書を使う既存の設定に合わせる
      traefik.http.routers.shirasu-site.service: shirasu-site
      traefik.http.services.shirasu-site.loadbalancer.server.port: '8080'
      # 稼働状況のページが読む /healthz/images を、画像サービスの /healthz につなぐ（同じオリジンなのでCORSは不要）
      traefik.http.routers.shirasu-site-images-health.rule: Host(`shirasu.yabu.me`) && Path(`/healthz/images`)
      traefik.http.routers.shirasu-site-images-health.entrypoints: <websecure>
      traefik.http.routers.shirasu-site-images-health.tls: 'true'
      traefik.http.routers.shirasu-site-images-health.tls.certresolver: <certresolver>
      traefik.http.routers.shirasu-site-images-health.middlewares: shirasu-images-healthz
      traefik.http.middlewares.shirasu-images-healthz.replacepath.path: /healthz
      traefik.http.routers.shirasu-site-images-health.service: <画像サービスのTraefikサービス名>@docker
networks:
  <Traefikのnetwork>:
    external: true
```

- `Path(/healthz/images)`のルーターはルールが長いので、Traefikの既定の優先度でサイト本体より先に当たります。
  ほかのパスは画像サービスへ届きません。
- ヘッダーはイメージ（`site/nginx.conf`）が付けます。Traefik側で重ねる必要はありません。
  - `Cache-Control: public, max-age=300`（`/icon-512.png`・`/icon-1024.png`への応答は、ファイルが無い404を除いて`max-age=86400`。Range付きの206・304・範囲外のRangeの416も含む）。画像サービスの`/healthz`は自分で`no-store`を返します。
  - `Content-Security-Policy: default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' https://shirasu-images.yabu.me https://shirasu-images.vercel.app; connect-src 'self' wss://yabu.me; worker-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'`
    （インラインのscript・style属性は使わない。`worker-src`は署名検証のWorker。旧画像URLの`shirasu-images.vercel.app`も許可。
    CIは配信されたヘッダーとこの記載が一致することを確かめます）
  - `X-Content-Type-Options: nosniff`、`Referrer-Policy: strict-origin-when-cross-origin`、`Permissions-Policy`
- Cloudflareのキャッシュ（Cache Rules、ホスト`shirasu.yabu.me`）:
  1. `/healthz/images`は「Bypass cache」。
  2. それ以外は「Eligible for cache」、Edge TTLは「Use cache-control header if present」。
     既定ではHTMLと`.md`はキャッシュされないので、この規則で5分キャッシュさせます。更新は最大5分で行き渡ります
     （急ぐときはCloudflareでURLをpurgeします）。
- 更新は新しいcommitでビルドし直し、`image`を替えて`docker compose up -d`するだけです。状態を持たないので切り戻しも`image`を戻すだけです。
- 公開後の確認:

```sh
curl -sS -o /dev/null -D - https://shirasu.yabu.me/                 # 200、CSP・Cache-Control
curl -sS https://shirasu.yabu.me/healthz/images                      # ok（画像サービスの /healthz）
curl -sS https://shirasu.yabu.me/data/licenses.md | head -3          # licenses/README.md と同じ
```

## 切り戻し

固定イメージと最新DBは維持し、`.env`の版・形式を`v4`／`png`に戻して受信サービスを再作成します。
画像を止める場合はorigin・key-id・署名鍵の3項目を空にします。

```sh
docker compose up -d --no-build --pull never shirasu
```

変更は新規投稿だけに適用されます。保存・投稿済みイベントのURLを生かすため、
画像サービスのv5/WebP経路と検証鍵は削除しません。

## 作り直し前のSHAとの対応

2026-12-06に、文書・テスト・コメントの例示の文言だけを置き換えて履歴を書き換え、リポジトリを作り直しました。
そのため、images-v5-r3以降の公開済みのRelease（`release.json`の`source_commit`、`candidate-manifest.json`の`source.commit`）は、このリポジトリにない作り直し前のSHAを指します。
公開済みのファイルは1バイトも変えていません（`candidate_manifest_sha256`で照合するため）。
復元（`restore_release_candidate`）はgitのSHAを使わず、GHCRのdigestで照合するので、そのまま使えます。
その版のcheckoutが必要な場合は、下の表の新しいSHA（またはタグ）を使います。2つのツリーの違いは例示の文言だけで、候補のファイルには入っていません。

| タグ | 作り直し前（`source_commit`） | このリポジトリ |
|---|---|---|
| images-v5-r1 | `241ee4b604012ebcfbb0ae39b96670ba90bf2f69` | 同じ |
| images-v5-r2 | `c15fe249175e5ea4b3ac7b3d5f8f37efbce82583` | 同じ |
| images-v5-r3 | `ab36119f2138be6d770db54d626d5b6af078a7b9` | `c128b0f1c02fa1a6ed29e3b01462f99af0285bb4` |
| images-v5-r4 | `cd9f281260b708fec4fd97fbddcd9588d8591e13` | `634a07bdc6fe39b03040e11a2420e14bd70584f4` |
| images-v5-r5 | `935d5792176de99779a176c1d344cc99d0b17123` | `a7e580cb3062dc77f86450c9bd19773dc3ca0fce` |
| images-v5-r6 | `30e0349157692a06f1f503de6871a443bc9fa385` | `46c8dd16fd5cdc9bc0ca21337963219b2ad4f00b` |
| images-v5-r7 | `2f18fbc6249a4e7bc95e0fcaaa080c108c3bca1b` | `04dd5a61d5181e9b57cfbaa5dd9088c3071f5210` |
| images-v5-r8 | `6bee862e260802511ac039e20e14e3298f1bdaa9` | `c692bb8f3caefa61df293dda340c8d7b725cd409` |
| images-v5-r9 | `75f65a8499a5527f204c947520ddbb863bc68dc1` | `c4f3778e426d8e286c80b95cd56251c0b9ad166f` |

`tools/ops/nonroot_migration snapshot --old-commit`のように作り直し前のSHAを`git show`で引く操作は、作り直し前のオブジェクトが残っているクローンで行います。
