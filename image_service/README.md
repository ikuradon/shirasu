# 画像サービス

署名付きQZQSM URLを受け取り、PNG／可逆WebPを生成するWSGIアプリです。
受信機とは別の依存環境・プロセスで動作します。

- [仕様・対応する通報](../docs/specification.md)
- [開発環境・プレビュー・テスト](../docs/development.md)
- [公開・自前ホスト](../docs/deployment.md)
- [固定地図・フォント・出典](../vendor/README.md)

入口は`app.py`（HTTP）と`__main__.py`（オフライン描画）です。
`render.py`と`render_v*.py`は公開版、`render_preview.py`と`preview_*.py`は次の変更を確認する作業版です。
公開版の出力を維持しながら変更してください。

`render_v7.py`は未登録の作業版（v7）です。海上警報（取消を除く）だけを`preview_marine_v7.py`・`marine_regions_v7.py`で描き、
海域を警報の種類で色分けします。同じURLに発表時刻の古い海上警報の電文があれば、前回の発表として差（新規・今回は警報なし）を示します。
それ以外の画像はv6と同じバイトです。`shirasu/images/versions.py`とリリースのprofileには入っていません（オーナーの承認待ち）。
