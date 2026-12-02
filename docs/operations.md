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
2. 秘密だけ: `<名前>_FILE`が指すファイル、次に`/run/secrets/`のファイル
3. `config.py`（非推奨。旧い名前）
4. 既定値

起動時のログに、設定ごとの読み込み元（`Setting SHIRASU_RELAY_URLS from environment`など。値は出しません）と、
`config.py`から読んだ名前（`config.py is deprecated: move …`）、環境変数に上書きされた`config.py`の名前
（`config.py also sets …`）が出ます。

### config.pyから環境変数への移行

`config.py`は移行期間だけ読みます。移行するまでは`config.py`のままで今までどおり動きます。
移行期間中は`compose.yaml`が`./config.py`を読み取り専用でマウントするので、
`config.py`を使わない場合も空のファイル（`: > config.py`）を置いてください。空の`config.py`は何も設定しません。

本番（satori）での手順です。受信が止まるのは手順6・7の再作成の間だけです。
コマンドはどれも秘密の値を画面・端末の履歴に出しません。

1. この変更を含む版へ更新し、`config.py`のままで動いていることと、ログに非推奨の警告が出ていることを確認する。

   ```sh
   docker compose logs --tail 200 shirasu | grep -F 'config.py is deprecated'
   ```

2. 手動バックアップ（[バックアップ](#バックアップ)）を取り、`config.py`と`.env`の控えを権限600で残す。

   ```sh
   cp -p config.py config.py.bak && chmod 600 config.py.bak
   cp -p .env .env.bak && chmod 600 .env.bak
   ```

3. Nostr秘密鍵をsecretのファイルへ移す（出力はファイルへ直接書く）。画像の署名鍵は`.env`に残してもよく、
   その場合も空のファイルを作る。移す場合は`.env`の値が引用符で囲まれていないことを確かめてから、下の2行で移して`.env`側を空にする。

   ```sh
   umask 077; mkdir -p secrets
   docker compose run --rm --no-deps -T shirasu python -c 'import runpy
   print(runpy.run_path("/app/config.py")["SECRET_KEY"])' > secrets/shirasu_nsec
   # 画像の署名鍵を移す場合（移さない場合は : > secrets/shirasu_image_signing_key）
   sed -n 's/^SHIRASU_IMAGE_SIGNING_KEY=//p' .env > secrets/shirasu_image_signing_key
   sed -i 's/^SHIRASU_IMAGE_SIGNING_KEY=.*/SHIRASU_IMAGE_SIGNING_KEY=/' .env
   ls -l secrets/   # 2つとも -rw------- であること
   ```

4. 秘密でない設定を`.env`へ書く。次のコマンドは`config.py`のうち秘密鍵以外を新しい名前で表示するので、
   確かめてから`.env`の末尾へ追記する（`>> .env`）。`GPSD_HOST`の`host.docker.internal`は`compose.yaml`の
   `extra_hosts`で引き続き使えます。

   ```sh
   docker compose run --rm --no-deps -T shirasu python -c 'import runpy
   c = runpy.run_path("/app/config.py")
   for old in ("RELAY_URLS", "GPSD_HOST", "GPSD_PORT", "GPSD_READ_TIMEOUT",
               "RETRY_MAX_AGE_SECONDS", "DEDUP_SECONDS", "MAX_PENDING"):
       old in c and print(f"SHIRASU_{old}={c[old]}")'
   ```

5. `.env`の`COMPOSE_FILE`へ、`compose.yaml`の直後に`compose.secrets.yaml`を加え、構成と鍵を確かめる。
   鍵の確認は「同じ鍵」「違う鍵」だけを表示します。

   ```dotenv
   COMPOSE_FILE=compose.yaml:compose.secrets.yaml:compose.override.yaml:/absolute/path/to/compose.release.yaml
   ```

   ```sh
   docker compose config --quiet
   docker compose run --rm --no-deps -T shirasu python -c 'import runpy
   from pathlib import Path
   from nostr_sdk import Keys
   new = Keys.parse(Path("/run/secrets/shirasu_nsec").read_text().strip()).public_key().to_hex()
   old = Keys.parse(runpy.run_path("/app/config.py")["SECRET_KEY"]).public_key().to_hex()
   print("同じ鍵" if new == old else "違う鍵")'
   ```

6. 受信サービスを再作成する。ログで全項目が`environment`か`/run/secrets/...`から読まれ、
   `config.py also sets …`（`config.py`は使われていない）が出ることを確かめ、`--status`で受信・配送を確かめる。

   ```sh
   docker compose up -d --no-build --pull never shirasu
   docker compose logs --tail 50 shirasu | grep -F -e 'Setting ' -e 'config.py'
   docker compose exec -T shirasu python -m shirasu --status --format text
   ```

7. `config.py`を空にして、もう一度再作成し、ログに`config.py`の行が出ないこと、`--status`が正常なことを確かめる。

   ```sh
   : > config.py
   docker compose up -d --no-build --pull never --force-recreate shirasu
   ```

8. しばらく（新しい投稿が届くまで）様子を見てから、`config.py.bak`と`.env.bak`を消す（`shred -u`など）。

切り戻し:

- 手順6・7の後でこの版のまま戻す: `cp -p config.py.bak config.py`、`cp -p .env.bak .env`（`COMPOSE_FILE`も元に戻る）で
  再作成する。環境変数は`config.py`より優先されるので、`.env`を戻さずに`config.py`だけ戻しても`config.py`は使われません。
- この変更より前の版へ戻す: 旧版は`config.py`だけを読むので、必ず`config.py.bak`を`config.py`へ戻してから
  その版の手順で戻す。`secrets/`と`.env`の追加分は旧版では無視されます。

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
