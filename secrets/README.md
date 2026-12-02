# secrets/

受信機の秘密を置くディレクトリです。ここのファイルは Git にも Docker イメージにも入りません（この README を除く）。
`compose.secrets.yaml` を `COMPOSE_FILE` に加えると、コンテナの `/run/secrets/<ファイル名>` に読み取り専用で渡されます。

| ファイル | 中身 | 代わりの環境変数 |
| --- | --- | --- |
| `shirasu_nsec` | Nostr 秘密鍵（`nsec1…` または hex） | `SHIRASU_NOSTR_SECRET_KEY`、`SHIRASU_NOSTR_SECRET_KEY_FILE` |
| `shirasu_image_signing_key` | 画像の署名鍵（hex）。画像を使わないときは空のファイル | `SHIRASU_IMAGE_SIGNING_KEY`、`SHIRASU_IMAGE_SIGNING_KEY_FILE` |

値を画面に出さずに作る例（端末の履歴にも残りません）:

```sh
umask 077
mkdir -p secrets
read -rs nsec && printf '%s\n' "$nsec" > secrets/shirasu_nsec; unset nsec
: > secrets/shirasu_image_signing_key
ls -l secrets/   # -rw------- であること。cat しない
```

前後の空白と改行は読み込み時に除かれます。読み込みの順番は [運用](../docs/operations.md#設定) を参照してください。
