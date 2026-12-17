# shirasu

みちびき（QZSS）の災害・危機管理通報を受信し、Nostrへ投稿するプログラムです。
gpsdから取得したQZQSMを[azarashi](https://github.com/nbtk/azarashi)で復号します。

- SQLiteへ投稿を保存し、通信切断後も同じ署名付きイベントを再送します。
- 台風と南海トラフの分割通報をまとめて投稿します。
- 続報（追加・更新・解除）は、元の投稿が分かるときはその返信にします（[対象と条件](docs/specification.md#続報の返信)）。
- チャンネルを設定すると、テスト・訓練と、同じような内容の海上警報・気象の再発表はチャンネルだけに出します（[条件](docs/specification.md#繰り返しの発表はチャンネルだけ)）。
- 画像サービスを設定すると、地図や見出し画像の署名付きURLを添付できます。画像の描画は受信機では行いません。
- 状態確認CLI、Prometheusメトリクス、自動バックアップを備えています。

## 起動

Linux、Docker Compose、QZQSMを受信できる受信機とgpsdが必要です。
gpsdはホストの`127.0.0.1:2947`で待ち受ける構成を想定しています。

既存のファイルがあればどれも上書きしません（既にある設定・鍵はそのまま使われます）。

```sh
test -e .env || install -m 600 .env.example .env
( umask 077; mkdir -p secrets
  test -e secrets/shirasu_image_signing_key || : > secrets/shirasu_image_signing_key )
test -e config.py || : > config.py   # 移行期間中はconfig.pyが必要（空なら何も設定しない）
```

Nostr秘密鍵は次の1行だけを実行し、入力待ちになったら鍵を貼り付けてEnterを押します（画面に出ません）。

```sh
test -e secrets/shirasu_nsec || ( umask 077; read -rs nsec && printf '%s\n' "$nsec" > secrets/shirasu_nsec )
```

`.env`の`SHIRASU_RELAY_URLS`に投稿先リレーを設定し、`COMPOSE_FILE=compose.yaml:compose.secrets.yaml`の行を有効にします。
既存の`config.py`がある場合はそのまま使えます（非推奨。[移行手順](docs/operations.md#configpyから環境変数への移行)）。

コンテナは非rootのUID 10001で動きます。初回は、ビルドしたあと`backups/`・`config.py`・`secrets/`を
10001が使えるようにしてから起動します（[所有者の設定](docs/operations.md#所有者の設定と移行の道具)）。

```sh
docker compose build
python3 -m tools.ops.nonroot_migration own --fresh
docker compose up -d --no-build
docker compose logs --tail 50 -f shirasu
```

受信・監視・バックアップの3サービスが起動します。秘密鍵は`/run/secrets/`へ読み取り専用で渡され、
投稿履歴はDocker volume、自動バックアップは`backups/auto/`へ保存されます。

画像の添付は既定で無効です。設定方法と、検証済みイメージを使う運用は
[配布・デプロイ](docs/deployment.md)を参照してください。

## 状態確認

```sh
docker compose ps
docker compose exec -T shirasu python -m shirasu --status --format text
docker compose exec -T shirasu python -m shirasu --history
```

起動すると実際にNostrへ投稿します。投稿せず確認したい場合は
[開発用プレビュー](docs/development.md#プレビュー)を使用してください。

## ドキュメント

| 内容 | 案内 |
| --- | --- |
| 状態確認、バックアップ、復元、監視 | [運用](docs/operations.md) |
| 修正箇所、テスト、画像プレビュー | [開発](docs/development.md) |
| GitHub Actions、GHCR、画像サービス、更新手順 | [配布・デプロイ](docs/deployment.md) |
| 投稿・集約・画像URLの仕様と対応範囲 | [仕様](docs/specification.md) |
| DCXの地理情報と解釈上の制約 | [DCX仕様補足](docs/dcx.md) |
| 未完了の課題 | [TODO](TODO.md) |

地図・フォント等の取得元、加工内容、ライセンスは[`vendor/`](vendor/README.md)にあります。
受信サンプルの出典は[`tests/fixtures/qzqsm/`](tests/fixtures/qzqsm/README.md)を参照してください。

## ライセンス

shirasuの自作コードは[MITライセンス](LICENSE)です。依存ライブラリ、地図・フォント、
受信サンプル・公式資料の転載には、それぞれの権利と利用条件が適用されます。
出典、同梱ライセンス、確認が残る事項は[`licenses/`](licenses/README.md)にまとめています。
投稿の本文には出典リンクを付けず、出典・利用条件はボットのプロフィールとこのREADMEで示します。
