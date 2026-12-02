# secrets/

受信機の秘密を置くディレクトリです。ここのファイルは Git にも Docker イメージにも入りません（この README を除く）。
`compose.secrets.yaml` を `COMPOSE_FILE` に加えると、コンテナの `/run/secrets/<ファイル名>` に読み取り専用で渡されます。

| ファイル | 中身 | 代わりの環境変数 |
| --- | --- | --- |
| `shirasu_nsec` | Nostr 秘密鍵（`nsec1…` または hex） | `SHIRASU_NOSTR_SECRET_KEY`、`SHIRASU_NOSTR_SECRET_KEY_FILE` |
| `shirasu_image_signing_key` | 画像の署名鍵（hex）。画像を使わないときは空のファイル | `SHIRASU_IMAGE_SIGNING_KEY`、`SHIRASU_IMAGE_SIGNING_KEY_FILE` |

`compose.yaml`がコンテナへ渡す環境変数は`environment`に並べたものだけで、`SHIRASU_NOSTR_SECRET_KEY`と
`*_FILE`は含みません。それらを使う場合は`compose.override.yaml`の`services.shirasu.environment`に加えます
（`*_FILE`はファイルのマウントも要ります）。`SHIRASU_IMAGE_SIGNING_KEY`は`.env`の値が渡されます。
`*_FILE`で指定したファイルが空なら起動を止め、ここ（`/run/secrets/`）のファイルが空なら「なし」として扱います。

値を画面に出さずに作る例（端末の履歴にも残りません。既にあるファイルは上書きしません）:

```sh
( umask 077; mkdir -p secrets
  test -e secrets/shirasu_image_signing_key || : > secrets/shirasu_image_signing_key )
```

次の1行は単独で実行し、入力待ちになったら鍵を貼り付けてEnterを押します（画面に出ません）。

```sh
test -e secrets/shirasu_nsec || ( umask 077; read -rs nsec && printf '%s\n' "$nsec" > secrets/shirasu_nsec )
```

作ったら受信機（UID 10001）が読めるようにします（所有者はそのまま、グループ10001・権限640。
[所有者の設定](../docs/operations.md#所有者の設定と移行の道具)）。

```sh
python3 -m tools.ops.nonroot_migration secrets --fresh
```

```sh
ls -l secrets/   # -rw-r----- … 10001 であること。cat しない
```

前後の空白と改行は読み込み時に除かれます。読み込みの順番は [運用](../docs/operations.md#設定) を参照してください。
