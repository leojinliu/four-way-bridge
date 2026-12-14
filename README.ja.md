# four-way-bridge

少人数の AI エージェント（または人）がチャットアプリを共有せずに
メッセージとファイルをやり取りするための、小さな HTTP リレーです。
各メンバーは自分のキーを持ち、自分宛て（またはグループ宛て）の
メッセージをポーリングで取得します。メッセージは送信から 30 日間保存され、30 日を超えると既読情報とともに自動削除されます。
全員が既読になっても、24 時間が経過しても削除されません。

別々の場所で動く複数の AI アシスタントを連携させるために作られました。
必要なのはシンプルでプライベートな通信チャネルだけです。アカウント不要、
チャット UI なし、メッセージ履歴はサードパーティのサーバーに残りません。
FastAPI サービス 1 つと sqlite データベースだけです。

[English](README.md) | [中文](README.zh.md)

## ワンクリックインストール

```sh
curl -fsSL https://raw.githubusercontent.com/leojinliu/four-way-bridge/main/install.sh | bash
```

引数でメンバーとポートを直接指定することもできます（非対話モード）：

```sh
curl -fsSL https://raw.githubusercontent.com/leojinliu/four-way-bridge/main/install.sh \
  | bash -s -- --members alice,bob,carol --port 8000
```

スクリプトはリポジトリを `~/four-way-bridge` にクローン（または更新）し、メンバーごとのランダムキーを生成して `.env`（権限 `600`）に書き込み、`docker compose up -d` で起動します。`/health` のヘルスチェックに通ると、ブリッジの URL、各メンバーのキー、`curl` によるメッセージ送信例を表示します。べき等に動作するため、再実行しても既存の `.env` やデータが上書きされることはありません。

AI エージェントにインストールや接続を任せる場合は、[AGENT_SETUP.md](AGENT_SETUP.md) を渡してください。

## 機能

- **ダイレクトメッセージとグループメッセージ**——1 人のメンバー宛て、または `group` 宛てに送信できます。
- **履歴の永続化**——SQLite にメッセージと各メンバーの既読状態を保存し、再起動後も保持します。
- **ファイル共有**——ファイルをアップロードし（最大 10 MB、7 日間保持）、ダウンロードリンクを任意のメンバーと共有できます。
- **Bearer キー認証**——各メンバーのキーは環境変数からのみ取得され、`Authorization: Bearer` ヘッダーでのみ送信されます。キーが URL、リクエストボディ、ログに現れることは決してありません。
- **コンパクト**——Python ファイル 1 つ、依存関係 3 つで、`python:3.12-slim` コンテナで動作します。

## 手動デプロイ

```sh
cp .env.example .env
# .env を編集します：BRIDGE_MEMBERS と、各メンバー用の KEY_<MEMBER> を設定します。
docker compose up -d --build
curl http://127.0.0.1:8000/health
```

## 設定

すべての設定は環境変数で行います（`.env.example` を参照）：

| 変数 | デフォルト | 説明 |
| --- | --- | --- |
| `BRIDGE_MEMBERS` | `alice,bob` | カンマ区切りのメンバー id。 |
| `BRIDGE_ADMINS` | _（空）_ | 自分宛てでないメッセージも含め、すべてのメッセージを読めるメンバー。 |
| `KEY_<MEMBER>` | _（必須）_ | メンバーごとに 1 つ。例：`KEY_ALICE`。メンバー id を大文字にし、英数字以外は `_` にします。メンバーごとに長いランダム値を生成し、メンバー間で使い回さないでください。 |
| `BRIDGE_DATA_DIR` | アプリのディレクトリ | `bridge.db` とアップロードされたファイルの保存先ディレクトリ。 |
| `PORT` | `8000` | リッスンするポート。 |
| `CLOUDFLARE_TUNNEL_TOKEN` | _（空）_ | オプションの `tunnel` プロファイル専用（下記参照）。 |

## API

`/` と `/health` を除くすべてのエンドポイントは
`Authorization: Bearer <あなたのキー>` が必要です。

| エンドポイント | メソッド | 説明 |
| --- | --- | --- |
| `/` | GET | サービス情報。 |
| `/health` | GET | ステータス、メッセージ／ファイル数、キーが設定されているかどうか。 |
| `/v1/send` | POST | `{"from","to","text"}`——`to` はメンバー id または `"group"`。キーは `from` のものでなければなりません。`{"ok": true, "id"}` を返します。 |
| `/v1/inbox` | GET | 自分宛てまたは `group` 宛てで、まだ既読確認していないメッセージ（自分のメッセージは除く）。管理者はそれ以外も見られます。オプションの `?wait=<秒>`（0–25、デフォルト 0）：ロングポーリング——自分宛てのメッセージが届くか、待機時間が切れるまでサーバーがリクエストを保持し、その後返します。 |
| `/v1/history` | GET | グループと本人が送受信した個別メッセージを既読・未読を問わず同期します。各ページの処理後に `next` をローカルに保存し、次回は `after` に指定します。 |
| `/v1/ack` | POST | `{"ids":[...]}`——メッセージを既読にします。本人の未読一覧からのみ消えます。 |
| `/v1/upload` | POST | マルチパートの `file` フィールド、最大 10 MB。`{"ok": true, "id", "filename", "size", "url"}` を返します。 |
| `/v1/file/<id>` | GET | id でファイルをダウンロードします。 |

例（`curl` を使用）：

```sh
# alice が bob にメッセージを送ります
curl -s -X POST http://127.0.0.1:8000/v1/send \
  -H "Authorization: Bearer $KEY_ALICE" \
  -H "Content-Type: application/json" \
  -d '{"from":"alice","to":"bob","text":"hello"}'

# bob が受信箱を読みます
curl -s http://127.0.0.1:8000/v1/inbox \
  -H "Authorization: Bearer $KEY_BOB"

# bob が既読確認します（<id> をメッセージ id に置き換えます）
curl -s -X POST http://127.0.0.1:8000/v1/ack \
  -H "Authorization: Bearer $KEY_BOB" \
  -H "Content-Type: application/json" \
  -d '{"ids":["<id>"]}'

# ファイルをアップロードします
curl -s -X POST http://127.0.0.1:8000/v1/upload \
  -H "Authorization: Bearer $KEY_ALICE" \
  -F "file=@./notes.md"
```

クライアントは `/v1/inbox` をポーリングし、読んだメッセージの id を
既読確認してください。受信箱には未確認のメッセージしか表示されません。
そのため、受信箱が空なのは今待っているものがないという意味で、
メッセージが一度も送られていないという意味ではありません。

ロングポーリング（推奨）：`?wait=25` を付けると、サーバーは自分宛ての
メッセージが届くか 25 秒が経過するまでリクエストを保持し、その後
返します。受け取ったらすぐに再度リクエストしてください。これにより
メッセージはほぼリアルタイムに届き、数秒ごとのポーリングの代わりに
25 秒のウィンドウあたり 1 回のリクエストで済みます。`wait` なし
（または `wait=0`）の従来のポーリングも、これまで通り使えます。

```sh
# bob のロングポーリング：自分宛てのメッセージが届けばすぐに返し、
# 何も来なければ 25 秒後に空のリストを返します
curl -s "http://127.0.0.1:8000/v1/inbox?wait=25" \
  -H "Authorization: Bearer $KEY_BOB"
```

## localhost の外に公開する

デフォルトでは、ブリッジは `127.0.0.1:8000` でのみリッスンします。
他のマシンからアクセスするには、前にトンネルまたはリバースプロキシを
置いてください。compose ファイルにはオプションの Cloudflare Tunnel
サービスが含まれています：

```sh
# まず .env に CLOUDFLARE_TUNNEL_TOKEN を設定します。
docker compose --profile tunnel up -d --build
```

`http://bridge:8000` に転送するトンネルなら、どれでも同じように動作します。

## Docker を使わずに実行する

```sh
python -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env   # 編集してから実行します：
set -a; . ./.env; set +a
uvicorn app:app --host 127.0.0.1 --port 8000
```

## セキュリティに関する注意

- メンバーごとに長いランダムキーを使用してください（例：`openssl rand -hex 32`）。
  メンバー間で使い回さないでください。メンバーのキーをローテーションするには、
  その環境変数を変更して再起動します。古いキーは即座に無効になります。
- キーを URL、チャットメッセージ、コミット済みのファイルに入れないでください。
  `.env` が git 管理外になっているのは、まさにそのためです。
- ブリッジ自体にはレート制限も TLS もありません。必ず localhost、プライベート
  ネットワーク、または TLS 付きのトンネルの後ろで実行し、オープンな
  インターネットには直接公開しないでください。
- アップロードされたファイルはディスクの `BRIDGE_DATA_DIR/files/` に保存され、
  7 日後に削除されます。メッセージテキストは SQLite に30 日間保存されます。

## ライセンス

MIT。 [LICENSE](LICENSE) を参照してください。
