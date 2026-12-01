# Grafana アラート

`alerting/shirasu.yaml`は`../alerts.yml`の11ルールをGrafana Unified Alertingの形式にしたものです。
本番のGrafanaへはファイルでプロビジョニングせず、このファイルを元データとしてAPIで登録します。

- データソース: `uid: mimir`（Prometheus互換）。Alloyが`job="shirasu"`で収集したメトリクスを参照します。
- ルール: フォルダ`shirasu`、グループ`shirasu`、評価間隔1分。uidは`shirasu-*`で固定です。
- 通知: 各ルールの`notification_settings`で連絡先`shirasu-discord`へ直接送ります。
  通知ポリシーのツリーには触れません。
- Discord の Webhook URL は秘密のため書かず、`$__env{SHIRASU_DISCORD_WEBHOOK_URL}`としています。
  APIで登録するときは実際のURLに置き換えてください。

PromQLは`../alerts.yml`と同じです。変更するときは両方を揃え、`alerts.test.yml`でテストしてください。
クエリは発火する系列だけを返すため、条件は返った値をすべて発火とする式
（`is_number($A) || is_nan($A) || is_inf($A)`）で、結果なしは正常（`noDataState: OK`）です。
`ShirasuExporterDown`は`absent()`でメトリクスの欠落を検出します。
