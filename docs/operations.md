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

## 実行ユーザーと所有者

受信機のイメージ（shirasu・metrics・backup）と画像サービスのイメージは、固定の非rootユーザー
**UID 10001・GID 10001**（名前`shirasu`）で動きます。`compose.yaml`は3サービスとも
`user: "10001:10001"`・`read_only: true`（ルートファイルシステムは読み取り専用）・`cap_drop: [ALL]`・
`no-new-privileges`にしています。`user`をComposeでも指定しているので、切り戻しで以前のrootのイメージを
固定した場合も10001で動きます。書き込めるのは次の場所だけです。

| 場所（コンテナ） | ホスト | 書くサービス |
| --- | --- | --- |
| `/data` | Docker volume `shirasu-state`（状態DB） | shirasu（metrics・backupもSQLiteの補助ファイルを作ることがある） |
| `/backups` | `backups/auto/` | backup（metricsは読み取り専用） |
| `/tmp` | tmpfs（コンテナごと・再起動で消える） | 全サービス（SQLiteの一時ファイル） |

ホストのファイルの所有者と権限は次のとおりです。`.env`はホストの`docker compose`が読むだけなので変えません。

| ホストのパス | 所有者:グループ | 権限 |
| --- | --- | --- |
| volume `shirasu-state`の中身、`backups/auto/` | 10001:10001 | ファイルは作成時のまま（バックアップは600） |
| `backups/manual/`（手動バックアップ） | 10001:10001 | 700 |
| `config.py`（移行期間）、`secrets/shirasu_nsec`、`secrets/shirasu_image_signing_key` | 運用者:10001 | 640 |
| `.env`、`backups/config-migration/` | 運用者 | 600・700 |

### 所有者の設定と移行の道具

所有者の変更・移行・切り戻しは`tools/ops/nonroot_migration.py`で行います（リポジトリルートで
`python3 -m tools.ops.nonroot_migration <手順> --state <控えのディレクトリ>`）。各手順は前提を確かめてから動き、
最後に`ok`と出ます。前提が合わないか途中で失敗すると`中止: …`と出て、その先は何もしません。同じ手順はやり直せます。

- 画面にはDockerやアプリのエラー出力を出しません（設定の値を含み得るため）。決まった文言だけを出し、
  詳細は控えのディレクトリの`tool.log`（600）に残します。
- 所有者の変更だけは受信機のイメージをroot（`--user 0:0`）で一度動かしますが、`--cap-drop ALL`のうえで
  `CHOWN`・`FOWNER`・`DAC_OVERRIDE`だけを足し、ネットワークなし・読み取り専用・`no-new-privileges`です。
  `sudo`は要りません（`docker`を使える運用者が実行します）。
- 再帰的に変えるのは、止まっているプロジェクトの状態volume（実体の名前を確かめたもの）と`backups/auto/`・`backups/manual/`だけです。
  `config.py`と`secrets/`は決まった名前（`shirasu_nsec`・`shirasu_image_signing_key`）のファイルだけを1つずつ変えます。
  シンボリックリンクがあれば止まります。
- 変えたあと、10001として状態・バックアップに書けること、全部が10001の所有であること（`find`の失敗も中止）、
  `config.py`・秘密のファイルとDBを読めることを確かめます。

| 手順 | すること |
| --- | --- |
| `snapshot` | 旧版を後で同じに起動するための控えを作る（下記）。控えがあれば作り直さず、中身を確かめて使う |
| `check` | 控え・今の設定・新しい設定（`--release`）で、project名・状態volumeの実体・bind元が同じこと、実際のコンテナ（3サービスとも）の`/data`・`/backups`・`config.py`のmountとイメージ、状態volumeをproject外のコンテナが使っていないこと、新しいイメージが10001で動くことを確かめる。何も変えない |
| `backup` | 旧版（控えの設定）で、動いたままの状態DBをバックアップして検証し、volume名・イベント数・SHA-256を記録する。置き場所は控えのディレクトリ |
| `stop` | 旧版（控えの設定）で3サービスを止め、実際のコンテナが止まった（pausedでもない）ことを確かめる |
| `own` | 記録したバックアップ（同じvolume・ファイルのハッシュが一致）があること、chownの直前にもう一度、実際のコンテナが止まっていてmountが想定どおりであることを確かめ、上の所有者・権限にそろえる |
| `start` | 同じバックアップの記録を前提に、`.env`の`COMPOSE_FILE`の最後（固定イメージ）を新しい版に替え、`--force-recreate --wait`（上限300秒）で起動する。3つともhealthy・UID/GIDが10001・`--status`のイベント数が記録したバックアップ以上・メトリクスで`shirasu_state_readable 1`と`shirasu_backup_state_readable 1`を成功の条件にする |
| `secrets` | `secrets/`の2つのファイルだけをグループ10001・640にする（動いたままでよい） |
| `rollback` | 旧イメージがあること・控えの旧版がrootの設定であること・戻す先を確かめ、**止める前に**、控えから組み立てた旧版の設定（project・volume・bind元・イメージ・ユーザー）・今の設定・実際のコンテナの3つが控えと一致することを確かめてから（ずれていれば何も止めずに中止）、止める → `.env`と`config.py`をそれぞれ原子的に控えへ戻す → 控えから組み立てた旧版（旧いベース・ホストのoverride・旧い固定イメージ・同じvolume）を`--force-recreate --wait`で起動し、上と同じ条件（ユーザーはroot）で確かめる。途中で止まってもやり直せる |

控え（`--state`のディレクトリ。700）の中身:

- `snapshot/`: 旧版の`COMPOSE_FILE`のファイル（リポジトリのファイルは旧版のcommitから、展開しないまま。
  `COMPOSE_FILE`には相対パスでも、`/opt/shirasu/compose.yaml`のようなデプロイのディレクトリの下の絶対パスでも書けます。
  旧版のcommitにないファイルと、ディレクトリの外のファイル（固定イメージの`compose.release.yaml`、外に置いたoverride）は
  その時点のものを写します。パスがディレクトリの下のシンボリックリンクや、外から中へのリンクを通る項目
  （指すファイルが変わり得る）と、`/`で終わる項目では止まります）、
  `env.before`（`.env`）・`config.py.before`、`before.json`（project名・状態volumeの実体・bind元・ユーザー・固定イメージだけ。
  設定の値は入れない）。一時ディレクトリに作ってから名前を替えて公開し、使うたびに全部が自分の所有・600（ディレクトリは700）で、
  余分なファイルやシンボリックリンクがないことを確かめます。途中で作られたもの（`.snapshot-tmp-…`）があれば止まります。
- `backup.json`と`db/`: 移行前のバックアップとその記録。`tool.log`: エラーの詳細。

控えから旧版を組み立てるときは、写したComposeのファイルと`env.before`（`--env-file`）を使い、デプロイのディレクトリを
project directoryにします。そのため、次のものは控えに入らず、その時点のものを引き継ぎます。旧版の起動（`backup`・`stop`・
`rollback`）までこれらを変えないでください。変わったときは、`rollback`が組み立てた結果を控えの`before.json`と比べて止めます。

- 道具を動かすシェルの環境変数（`.env`より優先して補間に使われます。`COMPOSE_`で始まるものは除きます）
- overrideが相対パスや絶対パスで参照する外部のファイル（`env_file`・bindの元・`extends`のファイルなど）

`env.before`・`config.py.before`・`tool.log`は鍵を含み得ます。控えに写したホストのoverride（展開していない
`compose.override.yaml`など）も、値を直接書いていれば秘密を含みます。控えのディレクトリはクラウド同期やホストの外部バックアップの
対象から外し（対象にするなら秘密鍵と同じ扱いにする）、要らなくなったら`shred -u`で消してからディレクトリを消します。
`shred`は同期先やバックアップに残ったコピーまでは消しません。

新しく設置するときは、`docker compose build`のあと`python3 -m tools.ops.nonroot_migration own --fresh`
（`secrets/`のファイルを作ったら`secrets --fresh`）を実行してから起動します。`own --fresh`は状態volumeにデータがあれば止まります。

### 非rootへの移行

rootで動いていた版から、この変更を含む版へ移る手順です。既存のvolumeと`backups/auto/`はroot所有なので、
**新しい版を起動する前に**所有者を変えます。[設定の移行](#configpyから環境変数への移行)（`config.py`→`.env`と`secrets/`）も
まだなら、同じ作業の中で続けて行えます（手順5）。CIはこの節と設定の移行の節のコマンドのブロックをそのまま、
images-v5-r7（root）が配送済みのイベントとWALを残した状態から、移行・設定の移行・rootへの切り戻し・
再移行・2回目の設定の移行まで通しで実行しています（`tools/release/check_nonroot_migration.py`）。

| 手順 | 内容 | 受信 |
| --- | --- | --- |
| 1 | 今のディレクトリを新しい版のcommitへ更新し、リリースの復元と`compose.release.yaml`の生成（`.env`はまだ替えない） | 動いたまま |
| 2 | `snapshot`・`check`・`backup` | 動いたまま |
| 3 | `stop`・`own` | 停止 |
| 4 | `start` | 再開 |
| 5 | [設定の移行](#configpyから環境変数への移行)の手順2〜9（済んでいれば不要） | 手順7・8の再作成の間だけ止まる |

止まるのは手順3〜4の間です。目安は、backupの停止の猶予（最大90秒。バックアップの最中なら待つ）、所有者の変更
（状態DBと`backups/auto/`のファイル数による。168世代で数秒〜数十秒）、起動してhealthyになるまで（1分ほど）で、
合わせて3〜5分です。手順5は受信サービスを2回再作成します（各10〜30秒）。
backupは再起動しても前回の成功から間隔を引き継ぎ、間隔がまだ過ぎていなければ起動直後にはバックアップを作りません
（[バックアップ](#バックアップ)）。
移行の直前のバックアップは手順2の`backup`で取り、`own`・`start`はその記録を前提にします。
画像サービスは状態を持たないので、所有者の移行は要りません（新しいイメージで再作成するだけです）。

- 手順1〜4は**同じディレクトリ**で行います（ディレクトリの名前がComposeのproject名で、状態volumeの名前になります）。
  別のcheckoutを使うと`snapshot`・`check`が止めます。
- 手順1のあと手順4までは、`docker compose up`・`run`で旧版を起動しないでください（新しい`compose.yaml`は旧いイメージも
  10001で動かすので、所有者を変える前はDBに書けません）。旧版を動かすのは道具が控えから組み立てた設定で行います。
- 途中で失敗したら、表示と`tool.log`で原因を直し、同じ手順からやり直します（控えとバックアップの記録はそのまま使われます）。

1. 今のディレクトリで新しい版のcommitへ更新し、[配布・デプロイ](deployment.md#受信機へ取得)の手順で復元と
   `compose.release.yaml`の生成まで行う。`.env`の`COMPOSE_FILE`はまだ旧版のままにします。

2. 控えを作り、照合とバックアップをする。`<旧版のcommit>`は今動いている版のReleaseの`source_commit`です。

   ```sh
   ( set -euo pipefail
     python3 -m tools.ops.nonroot_migration snapshot --state "$HOME/shirasu-nonroot" --old-commit <旧版のcommit>
     python3 -m tools.ops.nonroot_migration check --state "$HOME/shirasu-nonroot" \
       --release /absolute/path/to/new/compose.release.yaml
     python3 -m tools.ops.nonroot_migration backup --state "$HOME/shirasu-nonroot"
     echo ok )
   ```

   `check`が表示するproject名・volume・bind元・イメージ・コンテナが今の本番のものであることを目でも確かめます。

3. 止めて、所有者を変える。

   ```sh
   ( set -euo pipefail
     python3 -m tools.ops.nonroot_migration stop --state "$HOME/shirasu-nonroot"
     python3 -m tools.ops.nonroot_migration own --state "$HOME/shirasu-nonroot"
     echo ok )
   ```

4. 新しい版で起動して確かめる。

   ```sh
   ( set -euo pipefail
     python3 -m tools.ops.nonroot_migration start --state "$HOME/shirasu-nonroot" \
       --release /absolute/path/to/new/compose.release.yaml
     echo ok )
   ```

   Alloy（Prometheus）の取得が続いていることも確かめます。ポート（metricsの`127.0.0.1:9016`）・gpsd（hostネットワーク）・
   Traefikの設定は変わりません。

5. 設定の移行がまだなら、[設定の移行](#configpyから環境変数への移行)の手順2から続ける（手順3のあとに`secrets`を実行する）。

切り戻し（旧版のcheckout・旧い固定イメージ・同じvolumeで、rootで全サービスを再起動する）:

```sh
( set -euo pipefail
  python3 -m tools.ops.nonroot_migration rollback --state "$HOME/shirasu-nonroot"
  echo ok )
```

止める・`.env`と`config.py`を控えに戻す・控えから組み立てた旧版で起動する、を順に行い、それぞれ確かめます（設定の移行を
済ませていても、移行前の`.env`と`config.py`に戻ります）。rootは10001の所有するファイルも読み書きできるので、
所有者は戻しません。終わったら、checkoutも旧版のcommitへ戻します（以後の操作は旧版の手順で行う）。
`secrets/`のファイルと`backups/config-migration/`は残ります（旧版は使いません）。もう一度移すときは手順1から行います。
手順2の`snapshot`は控えをそのまま使い、旧版が作ったroot所有のファイルも`own`が変えます。そのあとの設定の移行では、
残っている控え・鍵のファイルが今のものと一致すればそのまま使い、違えば止まります（[設定の移行](#configpyから環境変数への移行)）。

## 設定

受信機の設定は環境変数（`.env`、例は[`.env.example`](../.env.example)）で渡し、秘密は
Docker secret のファイル（[`secrets/`](../secrets/README.md)と`compose.secrets.yaml`）で渡します。
`.env`は権限600、`secrets/`のファイルは受信機（UID 10001）が読めるようグループ10001・権限640にし（[所有者の設定](#所有者の設定と移行の道具)の`secrets`）、中身を画面に出さないでください。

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
| （新設） | `SHIRASU_STATUS_EVENT`（`1`で[稼働状況の公開](#稼働状況の公開kind-30078)を有効にする） | 無効 |
| （新設） | `SHIRASU_CHANNEL_ID`（[チャンネル](#チャンネルnip-28)のkind 40のID。空ならkind 1だけ） | 空 |
| （新設） | `SHIRASU_CHANNEL_RELAY`（サイトが読むリレー。`e`タグと作成の確認に使う） | `SHIRASU_RELAY_URLS`の最初の公開できるURL（チャンネル未設定時の[返信](#続報の返信)では空） |
| （新設） | `SHIRASU_FOLLOW_UP_REPLIES`（[続報の返信](#続報の返信)。`0`で無効） | 有効 |
| （新設） | `SHIRASU_CHANNEL_ONLY_REPEATS`（[繰り返しの発表はチャンネルだけ](#繰り返しの発表はチャンネルだけ)。`0`で無効） | 有効 |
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

本番での手順です。受信が止まるのは手順7・8の再作成の間だけです。
どのコマンドも秘密の値を画面・端末の履歴に出しません。

- 各ブロックは`( set -euo pipefail; …; echo ok )`の形です。**最後に`ok`と出たときだけ次のブロックへ進みます。**
  `中止:`と出るか、`ok`が出ずに終わったら先へ進まず、原因を直すか「切り戻し」を行います。
- ブロックは端末にそのまま貼り付けて実行します（`&&`や`||`につなぐと`set -e`が効きません）。
- 控えや鍵のファイルが既にあるときは上書きしません。中身が今のものと一致すればそのまま使い（やり直しや、
  [非rootへの移行](#非rootへの移行)の切り戻しのあとの2回目）、違えば`中止:`で止まります（残ったファイルを確かめてから退避します）。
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
     for name in config.py .env; do
       if [ -e "$dir/$name" ]; then
         cmp -s "$name" "$dir/$name" || stop "$dir/$name が今の $name と違う"
       else
         cp -p "$name" "$dir/"
       fi
       cmp -s "$name" "$dir/$name" || stop '控えが元と違う'
     done
     rm -f "$dir/settings-before.txt.new"
     docker compose exec -T shirasu python -m shirasu --check-settings > "$dir/settings-before.txt.new"
     if [ -e "$dir/settings-before.txt" ]; then
       cmp -s "$dir/settings-before.txt.new" "$dir/settings-before.txt" || stop '保存済みの実効設定と違う'
       rm "$dir/settings-before.txt.new"
     else
       mv "$dir/settings-before.txt.new" "$dir/settings-before.txt"
     fi
     echo ok )
   ```

3. 受信機が今使っている2つの鍵を、secretのファイルへ直接書き出す（画面に出さない）。画像を使っていなければ
   署名鍵のファイルは空になります。一時ファイルに書き出し、ファイルがまだなければその名前にします。既にあれば、
   中身が一致するときだけそのまま使い、違えば止まります。書き出しに失敗するかNostr鍵が空なら、一時ファイルを消して止まります。

   ```sh
   ( set -euo pipefail; umask 077; set -C
     stop() { echo "中止: $*" >&2; exit 1; }
     mkdir -p secrets
     for name in shirasu_nsec shirasu_image_signing_key; do
       if [ -e "secrets/$name.tmp" ]; then stop "secrets/$name.tmp が既にある"; fi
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
     for name in shirasu_nsec shirasu_image_signing_key; do
       if [ -e "secrets/$name" ]; then
         cmp -s "secrets/$name.tmp" "secrets/$name" || stop "secrets/$name が今の鍵と違う"
         rm "secrets/$name.tmp"
       else
         mv -n "secrets/$name.tmp" "secrets/$name"
       fi
     done
     ls -l secrets/   # 新しく作ったものは -rw-------、2回目は -rw-r----- … 10001。cat しない
     echo ok )
   ```

   続けて、2つのファイルを受信機（10001）が読めるようにする（グループ10001・640。受信機は動いたままで構いません）。
   鍵の2つのファイルだけを変える短い処理です。

   ```sh
   python3 -m tools.ops.nonroot_migration secrets --state "$HOME/shirasu-nonroot"
   ```

4. 秘密でない設定を、受信機の実効設定から新しい名前で書き出して表示する。
   `GPSD_HOST`の`host.docker.internal`は`compose.yaml`の`extra_hosts`で引き続き使えます。
   リレーURLに資格情報（ユーザー情報やqueryのトークン）を含む場合、この表示とファイルは共有しないでください。

   ```sh
   ( set -euo pipefail; umask 077; set -C
     stop() { echo "中止: $*" >&2; exit 1; }
     dir=backups/config-migration
     rm -f "$dir/env-additions.new"
     docker compose run --rm --no-deps -T shirasu python -c 'from shirasu import service
   s = service.Settings.load()
   for name, value in (("RELAY_URLS", s.relay_urls), ("GPSD_HOST", s.gpsd_host), ("GPSD_PORT", s.gpsd_port),
                       ("GPSD_READ_TIMEOUT", s.read_timeout), ("RETRY_MAX_AGE_SECONDS", s.retry_max_age),
                       ("DEDUP_SECONDS", s.dedup_seconds), ("MAX_PENDING", s.max_pending)):
       print(f"SHIRASU_{name}={value}")' > "$dir/env-additions.new"
     if [ "$(wc -l < "$dir/env-additions.new")" -ne 7 ]; then stop '書き出しが7行でない'; fi
     if [ -e "$dir/env-additions" ]; then
       cmp -s "$dir/env-additions.new" "$dir/env-additions" || stop '保存済みの env-additions と違う'
       rm "$dir/env-additions.new"
     else
       mv "$dir/env-additions.new" "$dir/env-additions"
     fi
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
     docker compose up -d --no-build --pull never --force-recreate --wait --wait-timeout 300 shirasu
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
     docker compose up -d --no-build --pull never --force-recreate --wait --wait-timeout 300 shirasu
     docker compose exec -T shirasu python -m shirasu --check-settings | diff -u "$dir/settings-before.txt" -
     docker compose exec -T shirasu python -m shirasu --status --format text
     logs=$(docker compose logs --tail 50 shirasu)
     if printf '%s\n' "$logs" | grep -qF 'config.py'; then stop 'ログに config.py の行がある'; fi
     echo ok )
   ```

9. `backups/config-migration/`は、この変更より前の版へ切り戻す可能性がなくなるまで（`config.py`の読み込みを外す版へ
   更新するまで）そのまま保管する。消すときは`shred -u backups/config-migration/{config.py,.env,env-additions}`のあとディレクトリを消す。
   ホストのバックアップに含める場合は、秘密鍵と同じ扱いにします。

切り戻し（同じ版のまま）: 控えの`config.py`と`.env`の両方を戻し、そのあと受信サービスを再作成します。
`.env`を戻すと`COMPOSE_FILE`（`compose.secrets.yaml`の追加）と画像の署名鍵も元に戻ります。
環境変数は`config.py`より優先されるので、`config.py`だけを戻しても`config.py`は使われません。
この変更より前の版（rootで動く版）へ戻す場合は、これではなく[非rootへの移行](#非rootへの移行)の`rollback`を使います
（移行前の`.env`・`config.py`と旧版のイメージ・設定で、全サービスを再起動します）。

まず設定を戻す（受信機は動いたまま。まだ読まれません）。

```sh
( set -euo pipefail
  stop() { echo "中止: $*" >&2; exit 1; }
  dir=backups/config-migration
  if [ ! -s "$dir/config.py" ] || [ ! -s "$dir/.env" ]; then stop '控えがない'; fi
  if [ ! -f config.py ]; then stop 'config.py がない'; fi
  # 上書きで config.py の所有者・権限（グループ10001・640）を保つ（-p は付けない）
  cp "$dir/config.py" config.py
  cp -p "$dir/.env" .env
  if ! cmp -s "$dir/config.py" config.py || ! cmp -s "$dir/.env" .env; then stop '戻せなかった'; fi
  docker compose config --quiet
  echo ok )
```

次に再作成して確かめる（`--force-recreate`で必ず作り直し、`--wait`でhealthyまで待つ）。

```sh
( set -euo pipefail
  dir=backups/config-migration
  docker compose up -d --no-build --pull never --force-recreate --wait --wait-timeout 300 shirasu
  docker compose exec -T shirasu python -m shirasu --check-settings | diff -u "$dir/settings-before.txt" -
  docker compose exec -T shirasu python -m shirasu --status --format text
  echo ok )
```

`secrets/`は使われなくなりますが、残して構いません。

## チャンネル（NIP-28）

`SHIRASU_CHANNEL_ID`を設定して起動すると、通報を[NIP-28](https://github.com/nostr-protocol/nips/blob/master/28.md)の公開チャンネルにも流します
（設計は[docs/design/nip28-channel.md](design/nip28-channel.md)）。

| 通報 | kind 1 | チャンネル（kind 42） |
| --- | --- | --- |
| 通常 | 出す | 出す（kind 1 の後） |
| テスト・訓練（DCRの分類7、版の分かるDCXのA1=0） | 出さない | 出す |
| 繰り返しの海上警報・気象（[条件](specification.md#繰り返しの発表はチャンネルだけ)） | 出さない | 出す（`channel-only`の旗） |

未設定なら今までどおり、テスト・訓練も含めてkind 1だけです。設定して起動したとき、配送の前に、保存済みで未送信のkind 1にも同じ規則を当てます
（通常は写しを足し、訓練は写しに置き換える）。kind 42はkind 1と同じ本文・作成時刻・タグに、先頭の`["e", <チャンネルID>, <リレー>, "root"]`を足して同じ鍵で署名します。

- 配送はFIFOのままです。写しはkind 1が終わってから（送信済み・期限切れ・拒否）送られ、期限は同じです。
- `SHIRASU_MAX_PENDING`は通報の数で数えます。`--status`・メトリクスの件数は配送イベント単位で、うちチャンネルの分は「うちチャンネル」と`channel_*_events`に出ます。
- `--history`の通報種別に「（チャンネル）」と出ます。

チャンネルは一度だけ作ります。作成は本番の操作です（kind 40を受信機の鍵で`SHIRASU_RELAY_URLS`へ送る）。

```sh
docker compose exec -T shirasu python -m shirasu --create-channel --dry-run   # 署名して保存し、送らずに表示
docker compose exec -T shirasu python -m shirasu --create-channel             # 保存したものを送り、チャンネルIDだけを表示
```

- 署名したkind 40は送る前に状態DBの隣（`<SHIRASU_STATE_PATH>.channel-creation.json`）に保存し、再実行ではいつも同じイベントを送り直します（チャンネルは2つできません）。並行実行は断ります。
- 成功は、サイトが読むリレー（`SHIRASU_CHANNEL_RELAY`、省略時は`SHIRASU_RELAY_URLS`の最初の公開できるURL）から鍵なしでイベントが返ることで判断します。返らなければ失敗です。もう一度実行してください。
- 出たIDを`.env`の`SHIRASU_CHANNEL_ID`に入れて受信機を作り直します。`SHIRASU_CHANNEL_ID`が設定済みなら作成は断ります。
- kind 40の`relays`には、利用者情報・パス・クエリ・フラグメントのない`SHIRASU_RELAY_URLS`だけを入れます。

戻すとき: `SHIRASU_CHANNEL_ID`を空にすると新しい通報はkind 1だけに戻ります（未送信の写しはそのまま送られます）。
チャンネルのない旧版へ戻すと、チャンネルだけに出た訓練を24時間以内にもう一度受信したとき、旧版はkind 1に出します（[設計6章](design/nip28-channel.md#6-本番に入れる手順と戻し方)）。

wss://yabu.me の書き込みの方針は、kind 1と30078を日本のIPから受け付けると確認済みです。kind 40・41・42も同じく通るはずですが、
許可リストには入っていません。作成の前に、kind 40・41・42を許可リストに入れてもらうか、受け付けられることを管理者に確かめてください。
kind 42が拒否されてもkind 1の配送は止まりませんが、訓練はどこにも出なくなります（`channel_rejected_events`）。

## 繰り返しの発表はチャンネルだけ

チャンネルがあるとき、内容が変わらない海上警報と気象の再発表はkind 42だけに出し、フォロワーのホームには流しません（条件は[仕様](specification.md#繰り返しの発表はチャンネルだけ)）。

- **公開の順序**: サイト（`channel-only`の写しを表示する版）を受信機より先に公開します。逆にすると、その間チャンネルだけの警報がサイトに出ません。
- チャンネルだけの投稿はkind 42がリレーに受け付けられることに頼ります。拒否されると公開の場所に出ません（`channel_rejected_events`で確かめてください）。
- 記録は状態DBの表`marine_volume`・`weather_volume`に7日間残り、再起動の後も同じ判定です。バックアップはこの表を含み、検証します。表のない古いバックアップもそのまま使えます。
- `--status`の「チャンネルだけに投稿」（メトリクスの`shirasu_channel_only_reports_total`）はその件数、「再発表を判定できず投稿」（`shirasu_volume_failures_total`）は判定できずkind 1に出した件数です。
- 戻すとき: `SHIRASU_CHANNEL_ONLY_REPEATS=0`で作り直すと、すべてkind 1に戻ります（保存済みで未送信の写しはそのまま送られます）。サイトはそのままで構いません。
  0で起動すると`marine_volume`・`weather_volume`の行はすべて消すので、1に戻すと記録なしから始まります。
  旧版へ戻しても表は使われないだけで、消す必要はありません。

## 続報の返信

追加・更新・解除などの続報は、元の投稿が記録されているとき、その返信にします（対象は[仕様](specification.md#続報の返信)）。

| 通報 | kind 1 | チャンネル（kind 42） |
| --- | --- | --- |
| 最初の投稿 | トップレベル | 写し |
| 続報（元が分かる） | 返信 | 写し（返信のタグなし） |
| テスト・訓練、繰り返しの発表（チャンネル設定時） | 出さない | 写しだけ |

- 返信の`e`タグのリレーは公開されます。チャンネル設定時はチャンネルと同じリレー、未設定時は`SHIRASU_CHANNEL_RELAY`を設定したときだけその値で、設定がなければ空です（`SHIRASU_RELAY_URLS`からは選びません）。
- 元の投稿は状態DBの表`post_threads`に7日間残ります。再起動や重複抑制（24時間）の後の解除も返信になります。
- バックアップはこの表を含み、検証します。表のない古いバックアップもそのまま使えます。
- `--status`の「返信にできず投稿」（メトリクスの`shirasu_thread_failures_total`）は、返信先を調べられずトップレベルで出した数です。
- 戻すとき: `SHIRASU_FOLLOW_UP_REPLIES=0`で作り直すと、新しい続報はトップレベルに戻ります（署名済みの返信は変わりません）。
  旧版へ戻しても`post_threads`は使われないだけで、消す必要はありません。

## 稼働状況の公開（kind 30078）

`SHIRASU_STATUS_EVENT=1`にすると、受信機は5分ごとに稼働状況を置き換え可能なイベント
（kind 30078、[NIP-78](https://github.com/nostr-protocol/nips/blob/master/78.md)、タグ`d`=`shirasu/status`）として、
通報と同じ鍵で`SHIRASU_RELAY_URLS`のリレーへ送ります。shirasu.yabu.meなどの状況表示はこれを読みます。
既定は無効です（受信機を動かす人が、通報以外のイベントを自分の鍵・リレーへ出すと決めたときだけ有効にします）。

NIP-78は、kind 30078を持ち主の私的なデータとして扱い、リレーはNIP-42の認証を求めて持ち主にだけ返すべき（SHOULD）としています。
このイベントはサイトが鍵なしで読むので、`SHIRASU_RELAY_URLS`に、kind 30078を認証なしで受け付けて誰にでも返すリレー
（サイトが読むリレー。今はwss://yabu.me）が要ります。持ち主にしか返さないリレーだけだと、送信は成功してもサイトからは「不明」に見えます。
有効にしたら、鍵なしの購読（kind 30078、`#d`=`shirasu/status`、author=受信機の公開鍵）でイベントが返ることを確かめてください。

中身（`content`）は次の4つだけのJSONです。IPアドレス、ホスト名、gpsdやリレーのURL、パス、エラー文は入れません。

```json
{"last_received_at":1796358000,"pending":0,"state":"ok","version":"3f9a1c0b7e42"}
```

| キー | 意味 |
| --- | --- |
| `state` | `ok`・`degraded`・`down`（下表） |
| `last_received_at` | 最後に電文（空の電文を含む）を受け取った時刻のUNIX秒。分単位に切り捨て。まだなければ`null` |
| `pending` | 配送待ち（未送信）の通報の件数 |
| `version` | 受信機のコード（`shirasu`パッケージの`.py`ファイル。リンクは除く）のSHA-256の先頭12桁。受信機にはまだリリース番号がないため |

`version`は公開されるので、誰でも公開ソースのハッシュと照らしてどの版かを確かめられます。手元で変更した版は、
ハッシュの対象（`shirasu`パッケージの`.py`）が変わった場合に限り、どの公開commitとも一致しない値になります
（変更の中身は分かりません）。設定・Dockerfile・依存など対象外のファイルだけを変えた版は、公開版と同じ値です。

`state`はヘルスチェック（`shirasu.health`）と同じ判定を、同じ保存済みの状態（約10秒ごとに保存）に当てて決めます。
そのため実際の状態より最大約10秒遅れます。同じ保存済みの状態を同じ時刻で評価すれば、ヘルスチェックやメトリクスと
食い違うことはありません。ただし読む側が表示するのは最後に届いたイベント（過去に出した値）なので、
その時点のヘルスチェックやメトリクスとは異なることがあります。

| `state` | 条件 |
| --- | --- |
| `ok` | ヘルスチェックが正常 |
| `down` | gpsdに接続していない、90秒以上何も受信していない、またはどのリレーにも接続していない（通報を受け取れない・出せない） |
| `degraded` | それ以外の異常（解消していない配送エラー、90秒以上送れていない通報） |

受信機が止まっている（プロセス・コンテナ・ホスト・回線が落ちている）ときはイベントを出せません。
そのため`down`は「受信機は動いているがgpsdかリレー、または受信が落ちている」場合に限られ、
リレーが全部落ちているときの`down`はたいてい届きません。読む側は、イベントの`created_at`から
15分（3回分）届いていなければ「不明」と表示してください。起動直後は接続を待つため、最初の送信は約1分後です。

送る間隔は5分ごとの定期送信だけで、状態が変わっても間を置かずには送りません。
読む側が「不明」を判断するには変化がなくても定期的に届く必要があり、変化時の送信を足すと
gpsdやリレーの接続が揺れたときに連続して送ることになるためです。置き換え可能なイベントなので、
リレーに残るのは最新の1件だけです（送信は通常は最大で約288件/日）。表示への反映が遅れるのは、通常は最大5分ほどです（目安）。
間隔は前の送信が終わってから数えるので、リレーの応答（ACK）を待った分（打ち切りまで最大30秒）だけ次の送信が後ろにずれ、
その間はこれより遅れます。

このイベントは通報の配送（保存・FIFO・重複抑制・再送）とは別で、保存も再送もしません。
送れなかった回は次の5分後まで待ち、ログ（`Status event not sent`）とメトリクス
（`shirasu_status_event_failures_total`、最後に受理された時刻`shirasu_status_event_published_timestamp_seconds`）に残すだけで、
通報の配送状態（再送・期限切れ・配送エラー）やヘルスチェックの判定は変えません。

ただし通報と同じNostrクライアント・リレーへの接続を使い、状態の読み出しと署名は受信機の処理の中で短時間行います。
リレーの応答（OK）を待つ間は通報の配送を止めません（応答を返さないリレーで、その間に通報が届くことを
`tests/integration`で確かめています）。送信の処理が想定外のエラーで終わった場合は
`Status event publisher stopped`をログに出し、受信機は状態の送信なしで動き続けます（再起動まで送りません）。

## バックアップ

`backup`サービスは既定で1時間ごとに取得し、`backups/auto/`に168世代を保持します。
作成と検証に成功した場合だけ古い自動バックアップを削除します。
再起動したときは、前回成功したバックアップのファイルを検証できれば、その時刻から間隔を引き継ぎ、次は前回の成功から
間隔が過ぎた時に作ります（まだ過ぎていなければ起動直後には作りません）。起動直後に作るのは、前回の成功から間隔が既に
過ぎているとき、前回の記録がない・前回が失敗した・ファイルがないか検証できない・時刻が先の記録があるときです。
再作成のあとすぐに新しいバックアップが要るときは、下の手動バックアップを取ります。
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

受信機は10001で動くので、手動バックアップは10001の所有する`backups/manual/`（700、ファイルは600）へ書きます
（[`own`](#所有者の設定と移行の道具)が作ります）。

```sh
backup_name="manual-$(date -u +%Y%m%dT%H%M%SZ).sqlite3"
docker compose run --rm --no-deps -T \
  -v "$PWD/backups/manual:/backups" \
  shirasu python -m shirasu --backup "/backups/$backup_name"
docker compose run --rm --no-deps -T \
  -v "$PWD/backups/manual:/backups:ro" \
  shirasu python -m shirasu --verify-backup "/backups/$backup_name"
```

以前の版でrootが`backups/`の直下に作った手動バックアップ（root所有・600）は、そのまま残して構いません。
検証するときは、rootのまま読み取り専用で渡します（ネットワークなし・権限なし。所有者なので読めます）。

```sh
docker compose run --rm --no-deps -T --user 0:0 -v "$PWD/backups:/old:ro" \
  shirasu python -m shirasu --verify-backup /old/<ファイル名>
```

別の保存先へ写すときは、ホストで`sudo`を使い、自分の所有・600で写してハッシュを比べます
（`backups/manual/`のファイルも同じです）。

```sh
( set -euo pipefail
  src=backups/manual/<ファイル名>; dst="$HOME/offsite/$(basename "$src")"
  mkdir -p -m 700 "$(dirname "$dst")"
  sudo install -m 600 -o "$(id -u)" -g "$(id -g)" "$src" "$dst"
  [ "$(sudo sha256sum "$src" | cut -d' ' -f1)" = "$(sha256sum "$dst" | cut -d' ' -f1)" ]
  echo ok )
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
   受信機は10001で動くので、配置も10001で行います（新しいvolumeはイメージの`/data`と同じく10001の所有で作られます）。

   ```sh
   docker run --rm --network none --user 10001:10001 -v <復元先のvolume名>:/data \
     -v "$PWD/backups/manual:/in:ro" --entrypoint cp <受信機のimage ID> /in/<ファイル名> /data/shirasu.sqlite3
   ```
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
