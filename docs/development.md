# 開発

## 修正箇所

| 変更したいもの | 主なファイル |
| --- | --- |
| CLI引数・コマンドの振り分け | `shirasu/cli.py`、`shirasu/__main__.py` |
| 起動設定・受信から投稿までの統括・終了処理 | `shirasu/service.py` |
| gpsd接続・受信 | `shirasu/receiver.py` |
| 再送・重複抑制・保存形式 | `shirasu/outbox.py` |
| 投稿本文・DCXの指示・機械が読めるタグ | `shirasu/reports/format.py`、`shirasu/reports/dcx.py`、`shirasu/reports/tags.py` |
| 台風・南海トラフ・海上警報の集約 | `shirasu/reports/typhoon.py`、`shirasu/reports/nankai.py`、`shirasu/reports/marine.py` |
| 画像URL・ALT | `shirasu/images/protocol.py`、`publication.py`、`alt.py` |
| 状態CLI・監視・バックアップ・稼働状況の公開 | `shirasu/inspection.py`、`health.py`、`metrics.py`、`backup*.py`、`status_event.py` |
| 画像HTTP API | `image_service/app.py` |
| 既存版の描画 | `image_service/render.py`、`render_v2.py`〜`render_v4.py`、`render_v6.py`（v5にロゴ）、`render_v7.py`（v6の海上警報を描き直す） |
| 次の画像デザイン | `image_service/render_preview.py`、`preview_wide_*.py` |
| 縮尺・地名・ミニマップ | `image_service/preview_scale.py`、`preview_place_labels.py`、`preview_context.py` |
| 固定データの配置・再加工 | `tools/assets/`、`vendor/` |
| ギャラリー・比較・計測 | `tools/preview/` |
| 配布物の作成・検証・公開 | `tools/release/`、`.github/` |

`image_service`の公開済み描画と固定アセットは、同じURLの出力を維持するため分離しています。
新しいデザインは作業版で確認し、公開前に既存画像との互換性を検証してください。
受信処理へMatplotlib等の描画依存を追加しません。

## テスト

受信機・秘密鍵を使わずに実行できます。

```sh
docker build --target test -t shirasu:test .
docker run --rm --network none shirasu:test \
  python -B -m unittest discover -s tests/receiver -v
docker run --rm --network none shirasu:test \
  python -B -m unittest discover -s tests/integration -v
```

画像テストは描画用環境を作り、変更したテストファイルから実行します。

```sh
python3 -m tools.assets.prepare_vendor_assets
python3.12 -m venv .venv-images
.venv-images/bin/pip install --require-hashes -r image_service/requirements.txt
.venv-images/bin/python -B -m unittest discover -s tests/images -p 'test_image_renderer*.py'
```

`tests/receiver`・`images`・`assets`・`release`は対象別のテスト、`tests/integration`は接続・復旧テストです。

lint（ruff）、整形の確認（ruff format）と型検査（mypy、`shirasu`のみ）はCIの`lint`ジョブと同じ手順で実行します。
設定は`pyproject.toml`です。`per-file-ignores`は導入時に残っていた指摘の一時的な除外で、直したら行を消します。
新しいファイルには足しません。凍結した描画ファイルは整形の対象外です（`[tool.ruff.format]`の`exclude`）。
全体の整形のコミットは`.git-blame-ignore-revs`に載せているので、`git blame`では次の設定で飛ばせます。
`git config blame.ignoreRevsFile .git-blame-ignore-revs`

```sh
python3.12 -m venv .venv-lint
.venv-lint/bin/pip install --no-deps --require-hashes --only-binary :all: \
  -r requirements/lint.txt -r requirements/receiver.txt
.venv-lint/bin/ruff check .
.venv-lint/bin/ruff format --check .
.venv-lint/bin/mypy
```

カバレッジ（文＋分岐）はCIの`coverage`ジョブが`shirasu`と`image_service/app.py`について測り、
ジョブのログとジョブの要約に出します（下限は設けていません）。手元では次の手順です。
CLIや各`main()`をサブプロセスで起動するテストの分は測れないので、それらの関数は同じプロセスで呼ぶテストも置いています。

```sh
python3.12 -m venv .venv-coverage
.venv-coverage/bin/pip install --no-deps --require-hashes --only-binary :all: \
  -r requirements/receiver.txt -r requirements/test.txt -r requirements/coverage.txt
.venv-coverage/bin/coverage run -m unittest discover -s tests/receiver
.venv-coverage/bin/coverage run -m unittest discover -s tests/integration
.venv-coverage/bin/coverage run -m unittest tests.images.test_image_app tests.images.test_webp_http
.venv-coverage/bin/coverage combine
.venv-coverage/bin/coverage report
```

`tests/images/test_image_bytes.py`は、公開済みのv1〜v5（PNG）とv5のw1、加えてv6・v7（PNG・w1）が、ギャラリーの代表ケースで
`tests/images/image_bytes_amd64.json`のSHA-256と同じバイトを返すことを確かめます。
基準は本番の画像サービスと同じamd64で持ちます。arm64では一部の画像のバイトが変わるため、
CIのamd64ジョブだけが比較を必須にし（`check-images`の`compare-image-bytes`）、arm64の公開ジョブは比較しません。
描画を意図して変えたときだけ、CIと同じ作業版の画像（`check-images`の「Build the development renderer package」）を
amd64で作り、基準を書き直して差分を確認します。基準の書き直しはamd64以外では止まります。

```sh
python3 -B -m tools.assets.prepare_vendor_assets
python3 -B -m tools.release.prepare_image_service --include-preview dist/image-preview
docker build --platform linux/amd64 -f image_service/Dockerfile -t shirasu-images:preview dist/image-preview
docker run --rm --network none --platform linux/amd64 --volume "$PWD:/source" --workdir /source \
  --env PYTHONPATH=/source shirasu-images:preview python -B -m tests.images.test_image_bytes
```

v1〜v4の描画コードは、公開済みURLの画像を変えないために凍結しています。リリース検証
（`tools/release/prepare_release_baseline.py`）は`43e0fa4`の描画ファイルと候補を比べ、違えば止まります。
例外は`REVISED_RENDERERS`の固定リストだけで、載っているファイルが載っているSHA-256と一致するときに限り通します。
それ以外の変更や、リストのファイルのさらなる変更は従来どおり止まります。改訂したファイルの出力は、
改訂前のコードで作った上の基準（バイト比較）と、旧URLのHTTP比較（`check_release_images`）で確かめます。

**改訂リスト（ファイルと新しいSHA-256）と画像の基準（`image_bytes_amd64.json`）の追加・変更は、
オーナーの承認が要ります。** 承認を受けるときは、変えたファイル、変えない理由（画像のバイトが変わらないこと）、
改訂前のコードで基準を作ったことを示します。基準は改訂前のコード（`main`）で書き、改訂後のコードで比べます。

v6（`render_v6.py`）はv5の描画を呼び、仕上げの前にロゴを重ねます。描く間だけ右下の角を予約し
（`preview_wide_layout.RESERVED_CORNER`）、取消カードのミニマップを上げ、凡例をロゴの上で終えます。v5では予約しないので、
v5の画像は変わりません（バイトの基準で確かめます）。リリース検証は、候補の投稿の画像をv6でも描き、すべての画像にロゴが
同じ位置にあることと、ロゴの範囲の外がv5と同じ画素であることを確かめます。ミニマップなどを動かした画像は、
v6のロゴなしの描画（`render_scene`）と比べ、ロゴの範囲の外が同じであることを確かめます（地図を背景にした取消を必ず含めます）。
v6・w1を設定した受信機の投稿（南海トラフ1件）も、署名URL・imetaのMIMEからHTTPの画像まで通します。
PRごとのCIは、v6のバイト比較とHTTPの検証を代表のケース（種別ごとに1件、長い凡例、地図を背景にした取消、合成の端）で行い、
正式公開のworkflowは全件で行います
（`check-images`の`full-v6`、テストでは`SHIRASU_ALL_V6_IMAGE_BYTES=1`）。

v7（`render_v7.py`）は、取消でない海上警報だけを自分で描き、ほかはv6を呼びます（同じバイト）。
海域を警報の種類で色分けし、1つの海域に複数の警報があれば強い方（台風＞暴風＞強風＞風＞うねり＞着氷＞濃霧＞その他）で塗ります。
広域コードは中の海域ごとに展開するので、v6で地図にできない「広域と中の海域で色が違う」組も描けます。
URLに発表時刻の違う海上警報の電文があれば、最も新しい発表を今回、それより古いうち最も新しい発表を前回として、
前回になかった警報（白い太枠・【新】）と今回載らなくなった海域（破線・今回は警報なし）を示します。前回の電文がなければ差は描きません。
全国分の発表で右欄が収まらないときは、文字を小さく詰めた右欄にし、それでも収まらなければ差のない地図にします（文字の要旨にするのは今回の発表だけでも地図にできないときだけ）。
v7はv6と同じく、リリースのprofileでだけ登録します（`versions.py`はv1〜v4のまま）。バイトの基準はv6の代表ケース、
取消でない海上警報の電文を含むすべてのケース（電文の内容で選びます）、前回の発表を含むケースで持ち、毎回すべて比べます。リリース検証は、v6で描いた投稿をv7でも描き、
海上警報以外がv6と同じバイトであることを確かめます。v7・w1を設定した受信機の投稿（海上警報1件）もHTTPの画像まで通します。
テスト（`tests/images/test_marine_v7.py`）は`render_v7`を直接呼びます。

リリース候補のファイル一覧（`tools/release/layout.py`、`prepare_release_candidate.py`の`MANIFEST_SCHEMA`）は、
そのschemaで正式版を一度公開したら固定します（`SCHEMA5_*`はimages-v5-r8）。公開済みのschemaの一覧・版の設定を
書き換えると、その正式版の検証と復元が通らなくなります。候補のファイルを足すときは、mainのschemaが
まだ公開されていなければそのschemaに足し、公開済みなら番号を上げて前の一覧を`SCHEMA<n>_*`として残します。

全体の検証手順は`.github/actions/check-receiver/`と`check-images/`が基準です。
公開サンプルは`tests/fixtures/qzqsm/`、合成例は`image_service/examples/`と
`tools/preview/gallery_catalog.py`にあります。実受信例と合成訓練例を区別して追加してください。

## プレビュー

受信テキストを投稿せずに確認する例:

```sh
docker run --rm --network none shirasu:test \
  python -m shirasu --preview tests/fixtures/qzqsm/qzqsm_dcx_260917.log \
  --input-format nmea --received-at 2026-09-17T01:00:00+00:00
```

画像は描画用環境で生成します。コマンドは設定・秘密鍵・既存DBを読み込まず、Nostrへ投稿しません。
出力先は新規ファイル・ディレクトリを指定してください。

```sh
.venv-images/bin/python -m image_service --preview \
  --records image_service/examples/typhoon.json --output /tmp/typhoon.png
.venv-images/bin/python -m tools.preview.render_gallery --preview-only --output dist/preview
.venv-images/bin/python -m tools.preview.render_gallery \
  --baseline dist/preview --output dist/preview-next
.venv-images/bin/python -m tools.preview.render_timeline --output dist/timeline
```

ギャラリーの`index.html`では投稿本文・画像・ALT・SNS幅を確認できます。
`--baseline`は前回の作業版との差分、timelineは受信順と集約時刻を確認するためのものです。
`--list`でケース一覧、`--case`または`--scenario`で対象を絞れます。

描画時間・容量・形式の比較には`tools.preview.benchmark_images`、
WebPの比較には`tools.preview.benchmark_webp`を使います。どちらも`--help`でオプションを確認できます。

## 依存とデータの更新

受信依存は`requirements/receiver.in`、画像依存は`image_service/requirements.in`で管理します。
変更後は対応するハッシュ付きlockを再生成し、`pip check`と関連テストを実行します。
画像の依存変更では既存URLの出力比較も必要です。

通常のビルドは`vendor/`の固定データを検証・配置するだけで、外部GISを再取得しません。
データの更新方法、取得元、ライセンスは[データ更新手順](../vendor/README.md#データ更新)を参照してください。
`dist/`は生成物、`state/`・`backups/`は運用データです。後者をビルド掃除の対象にしないでください。
