# ロゴ

吹き出しの中を泳ぐしらすに、右上の衛星から電波が届く図案です。
魚のしらすと、災危通報を「知らす（報す）」ことを表します。
shirasuのためのオリジナルの図案で、気象庁・内閣府・みちびき（QZSS）の公式ロゴではありません。
ライセンスはリポジトリと同じ[MIT](../../LICENSE)です。

![ロゴの一覧](overview.png)

## ファイル

| ファイル | 用途 |
| --- | --- |
| `logo.svg`、`logo-512.png` | 正式版。暗い背景用（生成り・琥珀） |
| `logo-on-light.svg`、`logo-on-light-512.png` | 明るい背景用（濃紺・濃い琥珀） |
| `logo-mono.svg`、`logo-mono-white.svg`、`logo-mono-512.png` | 単色（黒・白） |
| `icon.svg`、`icon-512.png`、`icon-1024.png` | Nostrのプロフィール画像。丸く切り抜いても欠けない余白 |
| `apple-touch-icon.png` | 180px。iOSのホーム画面 |
| `logo-small.svg`、`favicon.svg`、`favicon.ico`、`favicon-16.png`、`favicon-32.png` | 16〜48px用の簡略版（吹き出しとしらすだけ） |
| `watermark.svg`、`watermark-80.png`、`watermark-160.png` | 投稿画像の隅に置く版。不透明度50%を含み、明暗どちらの背景でも読める |

色は濃紺`#0E1A2E`、生成り`#F3EEE4`、琥珀`#F2B544`（明るい背景では`#C98212`）です。

投稿画像（1920×1080）の隅に置く場合は、`watermark-80.png`を右欄の凡例の下に置きます。
右端は右上の「SHIRASU」の文字の右端（x=1878）に、下端は出典表記の行（y=1058）に合わせます。
この位置なら、地図・凡例・文字・海岸線のどれにもかかりません。

## 作り直し

すべて`tools/assets/build_brand_assets.py`の図形から作ります（Pillowのみ。SVGの描画器は使いません）。
図案を変えるときはスクリプトを直し、作り直したファイルをコミットします。

```sh
.venv-images/bin/python -B -m tools.assets.build_brand_assets
```

`tests/assets/test_brand_assets.py`が作り直した結果と、コミットしたファイルを比べます。
SVGはバイト単位で比べます。PNG・ICOは画素ごとに比べ、差は2まで許します。
作り直しは、CIと同じ環境（`image_service`のPillow 13.0.0、amd64のimage-serviceジョブ）で行います。
差の許容は、同じ環境での細かい揺れのためのものです。ほかの環境で作った結果が一致するとは限りません。
