# 運用

コマンドはリポジトリルートで実行します。固定イメージを利用している場合は、
`.env`の`COMPOSE_FILE`と既存のhost overrideを維持してください。
旧リリースのイメージでは、そのリリースの起動コマンドを使います（旧版は`python main.py`）。

## 状態と履歴

```sh
docker compose ps
docker compose logs --tail 100 -f shirasu
docker compose exec -T shirasu python -m shirasu --status --format text
docker compose exec -T shirasu python -m shirasu --history --state pending
docker compose exec -T shirasu python -m shirasu --show EVENT_ID
```

`--status`は接続状態、最終受信・送信、配送待ち、集約待ち、エラーを表示します。
`--history`は保存中の配送履歴、`--show`は保存当時の投稿本文とNMEAを表示します。
イベントIDは12桁以上の一意な先頭部分でも指定できます。`--format json`でJSON出力になります。
これらの確認操作はDBを読み取るだけで、投稿や配送状態の更新を行いません。

ヘルスチェックは本体・gpsd・リレー・受信・配送の状態を確認します。
配送エラーは、最後のエラーより後にリレーへの接続を確認でき、送信待ちが0件のとき解消扱いになります。
期限切れ・拒否の件数は`--status`とメトリクスに残り、期限切れは`ShirasuReportsExpired`で通知します。
Dockerの`unhealthy`だけでは再起動されません。通信断はアプリが再接続し、
プロセス終了はComposeの`restart: always`が再起動します。
ログは各コンテナ10MB×3世代に制限しています。

## 設定

受信機の設定は環境変数（`.env`、例は[`.env.example`](../.env.example)）で渡し、秘密は
Docker secret のファイル（[`secrets/`](../secrets/README.md)と`compose.secrets.yaml`）で渡します。
`.env`と`secrets/`のファイルは権限600にし、中身を画面に出さないでください。

| 旧`config.py` | 環境変数 | 既定 |
| --- | --- | --- |
| `SECRET_KEY` | `SHIRASU_NOSTR_SECRET_KEY`（秘密。ファイル`/run/secrets/shirasu_nsec`か`SHIRASU_NOSTR_SECRET_KEY_FILE`で渡す） | 必須 |
| `RELAY_URLS` | `SHIRASU_RELAY_URLS` | 必須 |
| `GPSD_HOST` | `SHIRASU_GPSD_HOST` | 必須 |
| `GPSD_PORT` | `SHIRASU_GPSD_PORT` | 必須 |
| `GPSD_READ_TIMEOUT` | `SHIRASU_GPSD_READ_TIMEOUT` | 30 |
| `RETRY_MAX_AGE_SECONDS` | `SHIRASU_RETRY_MAX_AGE_SECONDS` | 3600 |
| `DEDUP_SECONDS` | `SHIRASU_DEDUP_SECONDS` | 86400 |
| `MAX_PENDING` | `SHIRASU_MAX_PENDING` | 1000 |
| （環境変数のまま） | `SHIRASU_IMAGE_SIGNING_KEY`（秘密。`/run/secrets/shirasu_image_signing_key`か`SHIRASU_IMAGE_SIGNING_KEY_FILE`でも渡せる） | 空（画像なし） |

画像・待ち時間・パス・バックアップの環境変数（`SHIRASU_IMAGE_*`、`SHIRASU_*_WAIT_SECONDS`など）は今までどおりです。
値の検証（範囲、重複抑制が配送期限より60秒以上長いことなど）も変わりません。

設定ごとに、次の順で最初に見つかったものを使います。空の値は「なし」として扱います。

1. 環境変数（`SHIRASU_NOSTR_SECRET_KEY`など）
2. 秘密だけ: `<名前>_FILE`が指すファイル、次に`/run/secrets/`のファイル。
   `<名前>_FILE`で指定したファイルが空・読めない場合は起動を止めます（次の候補へ進みません）。
   `/run/secrets/`のファイルが空の場合は「なし」として次へ進みます（画像を使わないときの空の署名鍵ファイル）。
3. `config.py`（非推奨。旧い名前）
4. 既定値

`compose.yaml`がコンテナへ渡す環境変数は、`compose.yaml`の`environment`に並べたものだけです。
`SHIRASU_NOSTR_SECRET_KEY`と`*_FILE`は渡していません。秘密は`compose.secrets.yaml`（`/run/secrets/`）で渡し、
環境変数や`*_FILE`を使う場合は`compose.override.yaml`の`services.shirasu.environment`に加えてください
（`*_FILE`はそのファイルのマウントも要ります）。

起動時のログに、設定ごとの読み込み元（`Setting SHIRASU_RELAY_URLS from environment`など。値は出しません）と、
`config.py`から読んだ名前（`config.py is deprecated: move …`）、環境変数に上書きされた`config.py`の名前
（`config.py also sets …`）が出ます。`config.py`の構文の誤りなどは、行の内容を出さずに
`config.py could not be read`とだけ出ます。構文を確かめるときも、エラーの行（鍵を含み得る）を出さないように
結果だけを表示します。

```sh
python3 -m py_compile config.py >/dev/null 2>&1 && echo 'config.py: OK' || echo 'config.py: NG'
```

`python -m shirasu --check-settings`は、受信機が実際に使う設定を1行ずつ表示します。
鍵は値を出さず、Nostr秘密鍵は公開鍵（hex）、画像の署名鍵はSHA-256で表します（署名鍵は32 bytes以上のランダムな値なので、
ハッシュから鍵は分かりません）。リレーURLはユーザー情報とqueryを`<redacted>`に置き換え、URL全体のSHA-256を別の行に出します。
設定が読めない場合は終了コード1です。移行の前後でこの出力を比べ、鍵や設定の取り違えを検知します。
gpsdのホスト名や状態DBのパスはそのまま出るので、出力は必要以上に共有しません。

以前の版（`config.py`だけを読む版）からの違い:

- `config.py`は作業ディレクトリ（コンテナでは`/app`）の`config.py`を読みます。`sys.path`の別の場所は探しません。
- 空の環境変数は「なし」として既定値になります（以前は、例えば空の`SHIRASU_TYPHOON_WAIT_SECONDS`は起動エラー）。
- `GPSD_PORT`は整数に変換します（`"2947"`も`2947.0`も2947）。
- Nostr秘密鍵が不正な場合のエラーは固定の文言です（`The Nostr secret key is not a valid nsec or hex key`）。

### config.pyから環境変数への移行

`config.py`は移行期間だけ読みます。移行するまでは`config.py`のままで今までどおり動きます。
移行期間中は`compose.yaml`が`./config.py`を読み取り専用でマウントするので、
`config.py`を使わない場合も空のファイル（`: > config.py`）を置いてください。空の`config.py`は何も設定しません。

本番（satori）での手順です。受信が止まるのは手順7・8の再作成の間だけです。
どのコマンドも秘密の値を画面・端末の履歴に出しません。

- 各ブロックは`( set -euo pipefail; …; echo ok )`の形です。**最後に`ok`と出たときだけ次のブロックへ進みます。**
  `中止:`と出るか、`ok`が出ずに終わったら先へ進まず、原因を直すか「切り戻し」を行います。
- ブロックは端末にそのまま貼り付けて実行します（`&&`や`||`につなぐと`set -e`が効きません）。
- 控えや鍵のファイルが既にあるときは、上書きせずに`中止:`で止まります（やり直すときは、残ったファイルを確かめてから消します）。
- 控えは`backups/config-migration/`（Git・Dockerのビルドの対象外、権限700）に置きます。

1. この変更を含む版へ更新し、`config.py`のままで動いていることと、ログに非推奨の警告が出ていることを確認する。

   ```sh
   docker compose logs --tail 200 shirasu | grep -F 'config.py is deprecated'
   ```

2. 手動バックアップ（[バックアップ](#バックアップ)）を取る。次に`config.py`・`.env`の控えと、今の実効設定を保存する。

   ```sh
   ( set -euo pipefail; umask 077
     stop() { echo "中止: $*" >&2; exit 1; }
     dir=backups/config-migration
     mkdir -p "$dir"; chmod 700 "$dir"
     for name in config.py .env settings-before.txt; do
       if [ -e "$dir/$name" ]; then stop "$dir/$name が既にある"; fi
     done
     cp -p config.py .env "$dir/"
     if ! cmp -s config.py "$dir/config.py" || ! cmp -s .env "$dir/.env"; then stop '控えが元と違う'; fi
     set -C
     docker compose exec -T shirasu python -m shirasu --check-settings > "$dir/settings-before.txt"
     echo ok )
   ```

3. 受信機が今使っている2つの鍵を、secretのファイルへ直接書き出す（画面に出さない）。画像を使っていなければ
   署名鍵のファイルは空になります。ファイルは新規に作り（`set -C`。既にあれば止まる）、書き出しに失敗するか
   Nostr鍵が空なら、一時ファイルを消して止まります。

   ```sh
   ( set -euo pipefail; umask 077; set -C
     stop() { echo "中止: $*" >&2; exit 1; }
     mkdir -p secrets
     for name in shirasu_nsec shirasu_image_signing_key; do
       if [ -e "secrets/$name" ] || [ -e "secrets/$name.tmp" ]; then stop "secrets/$name(.tmp) が既にある"; fi
     done
     trap 'rm -f secrets/shirasu_nsec.tmp secrets/shirasu_image_signing_key.tmp' EXIT
     docker compose run --rm --no-deps -T shirasu python -c 'from shirasu import service
   s = service.Settings.load()
   service.nostr_keys(s.secret_key)
   print(s.secret_key)' > secrets/shirasu_nsec.tmp
     docker compose run --rm --no-deps -T shirasu python -c 'from shirasu import service
   s = service.Settings.load()
   print(s.images.secret.hex() if s.images else "")' > secrets/shirasu_image_signing_key.tmp
     if [ ! -s secrets/shirasu_nsec.tmp ]; then stop 'Nostr鍵が空'; fi
     mv -n secrets/shirasu_nsec.tmp secrets/shirasu_nsec
     mv -n secrets/shirasu_image_signing_key.tmp secrets/shirasu_image_signing_key
     ls -l secrets/   # 2つとも -rw------- であること。cat しない
     echo ok )
   ```

4. 秘密でない設定を、受信機の実効設定から新しい名前で書き出して表示する。
   `GPSD_HOST`の`host.docker.internal`は`compose.yaml`の`extra_hosts`で引き続き使えます。
   リレーURLに資格情報（ユーザー情報やqueryのトークン）を含む場合、この表示とファイルは共有しないでください。

   ```sh
   ( set -euo pipefail; umask 077; set -C
     stop() { echo "中止: $*" >&2; exit 1; }
     dir=backups/config-migration
     if [ -e "$dir/env-additions" ]; then stop "$dir/env-additions が既にある"; fi
     docker compose run --rm --no-deps -T shirasu python -c 'from shirasu import service
   s = service.Settings.load()
   for name, value in (("RELAY_URLS", s.relay_urls), ("GPSD_HOST", s.gpsd_host), ("GPSD_PORT", s.gpsd_port),
                       ("GPSD_READ_TIMEOUT", s.read_timeout), ("RETRY_MAX_AGE_SECONDS", s.retry_max_age),
                       ("DEDUP_SECONDS", s.dedup_seconds), ("MAX_PENDING", s.max_pending)):
       print(f"SHIRASU_{name}={value}")' > "$dir/env-additions"
     if [ "$(wc -l < "$dir/env-additions")" -ne 7 ]; then stop '書き出しが7行でない'; fi
     cat "$dir/env-additions"
     echo ok )
   ```

5. 手順4が`ok`で終わり、表示が正しいことを確かめてから、`.env`へ追記し、`.env`の`SHIRASU_IMAGE_SIGNING_KEY=`の値を空にする
   （署名鍵は手順3のファイルから読みます）。既に追記してあれば止まります。

   ```sh
   ( set -euo pipefail
     stop() { echo "中止: $*" >&2; exit 1; }
     dir=backups/config-migration
     if [ ! -s "$dir/env-additions" ] || [ ! -s secrets/shirasu_nsec ]; then stop '手順3・4が済んでいない'; fi
     if grep -q '^SHIRASU_RELAY_URLS=.' .env; then stop '.env に既に SHIRASU_RELAY_URLS がある'; fi
     cat "$dir/env-additions" >> .env
     sed -i 's/^SHIRASU_IMAGE_SIGNING_KEY=.*/SHIRASU_IMAGE_SIGNING_KEY=/' .env
     echo ok )
   ```

6. `.env`の`COMPOSE_FILE`へ、`compose.yaml`の直後に`compose.secrets.yaml`を加える。
   新しい設定だけ（`config.py`を読まない状態）で実効設定を作り、手順2と1文字も違わないことを確かめる。
   違いがあれば`diff`が鍵以外の値と鍵の指紋だけを表示して止まります。

   ```dotenv
   COMPOSE_FILE=compose.yaml:compose.secrets.yaml:compose.override.yaml:/absolute/path/to/compose.release.yaml
   ```

   ```sh
   ( set -euo pipefail; umask 077
     dir=backups/config-migration
     docker compose config --quiet
     # /tmp で動かすと /app/config.py を読まない
     docker compose run --rm --no-deps -T -w /tmp -e PYTHONPATH=/app shirasu \
       python -m shirasu --check-settings > "$dir/settings-after.txt"
     diff -u "$dir/settings-before.txt" "$dir/settings-after.txt"
     echo ok )
   ```

7. 受信サービスを再作成し、動いている受信機の実効設定が手順2と同じことと、受信・配送を確かめる。
   ログには`config.py also sets …`（`config.py`は使われていない）が出ます。

   ```sh
   ( set -euo pipefail
     dir=backups/config-migration
     docker compose up -d --no-build --pull never shirasu
     docker compose exec -T shirasu python -m shirasu --check-settings | diff -u "$dir/settings-before.txt" -
     docker compose exec -T shirasu python -m shirasu --status --format text
     echo ok )
   ```

8. `config.py`を空にしてもう一度再作成し、同じ確認をする。ログに`config.py`の行が出ないことも確かめる。

   ```sh
   ( set -euo pipefail
     stop() { echo "中止: $*" >&2; exit 1; }
     dir=backups/config-migration
     : > config.py
     docker compose up -d --no-build --pull never --force-recreate shirasu
     docker compose exec -T shirasu python -m shirasu --check-settings | diff -u "$dir/settings-before.txt" -
     docker compose exec -T shirasu python -m shirasu --status --format text
     logs=$(docker compose logs --tail 50 shirasu)
     if printf '%s\n' "$logs" | grep -qF 'config.py'; then stop 'ログに config.py の行がある'; fi
     echo ok )
   ```

9. `backups/config-migration/`は、この変更より前の版へ切り戻す可能性がなくなるまで（`config.py`の読み込みを外す版へ
   更新するまで）そのまま保管する。消すときは`shred -u backups/config-migration/{config.py,.env,env-additions}`のあとディレクトリを消す。
   ホストのバックアップに含める場合は、秘密鍵と同じ扱いにします。

切り戻し（同じ版でも、この変更より前の版へ戻す場合も）: 控えの`config.py`と`.env`の両方を戻します。
`.env`を戻すと`COMPOSE_FILE`（`compose.secrets.yaml`の追加）と画像の署名鍵も元に戻ります。
環境変数は`config.py`より優先されるので、`config.py`だけを戻しても`config.py`は使われません。

```sh
( set -euo pipefail
  stop() { echo "中止: $*" >&2; exit 1; }
  dir=backups/config-migration
  if [ ! -s "$dir/config.py" ] || [ ! -s "$dir/.env" ]; then stop '控えがない'; fi
  cp -p "$dir/config.py" config.py
  cp -p "$dir/.env" .env
  docker compose config --quiet
  docker compose up -d --no-build --pull never --force-recreate shirasu
  docker compose exec -T shirasu python -m shirasu --check-settings | diff -u "$dir/settings-before.txt" -
  docker compose exec -T shirasu python -m shirasu --status --format text
  echo ok )
```

この変更より前の版へ戻す場合は、上の`cp`の2行のあと、その版の手順でイメージを戻します（旧版には
`--check-settings`がないので`--status`で確かめます）。`secrets/`は旧版では使われないので残して構いません。

## バックアップ

`backup`サービスは既定で1時間ごとに取得し、`backups/auto/`に168世代を保持します。
作成と検証に成功した場合だけ古い自動バックアップを削除します。
間隔と保持数は`.env`で変更できます。

```dotenv
SHIRASU_BACKUP_INTERVAL_SECONDS=3600
SHIRASU_BACKUP_KEEP_COUNT=168
```

```sh
docker compose up -d backup
docker compose logs --tail 50 backup
```

手動バックアップは自動世代管理の対象外です。

```sh
mkdir -p backups
backup_name="manual-$(date -u +%Y%m%dT%H%M%SZ).sqlite3"
docker compose run --rm --no-deps -T \
  -v "$PWD/backups:/backups" \
  shirasu python -m shirasu --backup "/backups/$backup_name"
docker compose run --rm --no-deps -T \
  -v "$PWD/backups:/backups:ro" \
  shirasu python -m shirasu --verify-backup "/backups/$backup_name"
```

SQLiteのオンラインバックアップAPIでWAL内の確定済み変更もコピーし、
DB整合性・スキーマ・保存済みイベントの署名とIDを検証します。
出力は単体SQLiteファイルです。稼働中のDBファイルだけを通常コピーしないでください。
`config.py`、`.env`、`secrets/`、秘密鍵、gpsd設定は含まれないため別途保管します。
ホスト障害に備える場合は、検証済みファイルを別の保存先にもコピーします。

## DBの復元

古いバックアップを使う場合、取得後に送信した投稿の履歴が欠落します。
公開を再開する前に元DB等と送信履歴を照合してください。照合できなければ重複投稿を防げません。
切替後に投稿した場合、元volumeへ戻す際にも同じ確認が必要です。

1. `docker compose stop shirasu metrics backup`で全サービスを停止する。
2. 元DBが読める場合は停止後の最新版をバックアップし、復元元を`--verify-backup`で検証する。
3. 空の新規Docker volumeへ単体SQLiteを`shirasu.sqlite3`として配置する。元volumeとバックアップを残し、`-wal`・`-shm`はコピーしない。
4. 既存の`compose.override.yaml`へ下記のvolume割当を統合する。既存のネットワーク等は維持する。
5. `docker compose config --quiet`で構文を確認して起動し、状態・履歴を確認する。

```yaml
volumes:
  shirasu-state:
    external: true
    name: <復元先のvolume名>
```

```sh
docker compose up -d --no-build
docker compose exec -T shirasu python -m shirasu --status --format text
docker compose exec -T shirasu python -m shirasu --history
```

## 状態DB形式の更新（v1→v2）

配送の`rejected`（拒否）・`corrupt`（破損の隔離）と集約の`failed`（まとめ失敗）を記録するため、
状態DBの形式がv2になりました。新しい版は起動時に、配送・南海トラフ・台風の3つの記録を
それぞれ別のトランザクションでv2へ移行します。各移行は途中で止まっても元に戻りますが、
3つの間で止まると「配送はv2・台風はv1」のような途中の状態が残ります。この状態は新しい版を
もう一度起動すれば残りの移行が進みます。v1のバックアップも`--verify-backup`で検証できます。

1. `docker compose stop shirasu metrics backup`で全サービスを停止する。
2. 上記の手動バックアップを取り、`--verify-backup`で検証する（`--format json`では`schema_version`が1）。
   このバックアップは旧版へ戻すための唯一の手段なので、移行後も保管する。
3. 新しい版で起動し、`--status`で稼働を確認する。途中で止まった場合も新しい版で起動し直す。

旧版はv2（途中の状態を含む）のDBを開けません。旧版に戻すときは、手順2のバックアップを
「DBの復元」の手順で戻します。更新後に受信・送信した記録はすべて失われるため、
公開を再開する前に送信履歴と照合してください。

## 監視

`metrics`サービスは`http://127.0.0.1:9016/metrics`を公開します。
本体と別プロセスでDB・バックアップ状態を読み、本体停止も検出します。
収集設定は[`monitoring/prometheus.scrape.yml`](../monitoring/prometheus.scrape.yml)、
アラート条件は[`monitoring/alerts.yml`](../monitoring/alerts.yml)を参照してください。

既存PrometheusのDockerネットワークへ接続する例:

```sh
cp -n monitoring/compose.observer.yaml compose.override.yaml
# .envに SHIRASU_PROMETHEUS_NETWORK=<既存ネットワーク名> を設定する
docker compose config --quiet
docker compose up -d metrics
```

Prometheus側は`shirasu-metrics:9016`をscrapeします。受信・配送・状態更新・バックアップの
停滞や失敗を評価し、短い切断では通知しないルールを同梱しています。
メール等への配送には、別途Alertmanagerなどの通知先設定が必要です。
